//! Single-kernel CLI-to-Desktop Runtime take-over engine.
//!
//! When Desktop attaches to a pre-existing script-installed Avibe Runtime
//! (`#5882` window mode), this module implements the opt-in one-time take-over
//! into Desktop's built-in Runtime on the same Avibe home:
//!
//! 1. **Affirmative pre-checks before any mutation**: requires a real bundled
//!    Runtime, a bound `AVIBE_HOME`, fresh `Presence::Unmanaged` proof at the
//!    checked origin, a single verified stable script launcher with no
//!    unresolved conflicts, affirmative `VersionCompatibility::Compatible`
//!    via shared `pep440_key()`, and affirmative `DatabaseRevisionCheck::Compatible`
//!    from read-only SQLite/Alembic preflight (rejecting future unknown stamps
//!    and unavailable checks).
//! 2. **Crash/logout safety journal**: writes an atomic `in_progress` record
//!    into `<app_local_data_dir>/desktop-migration.json` BEFORE the first
//!    destructive step (`autostart off` / `vibe stop`), and clears it only
//!    after completion or verified rollback. Startup recovery reconciles any
//!    leftover journal before initial `Launch` bootstrap.
//! 3. **Bounded clean-env external verbs & full rollback**: every script CLI
//!    verb runs with explicit `AVIBE_HOME=<checked_home>`, all Desktop/Python
//!    variables stripped, bounded stderr capture, and a hard timeout. Any live
//!    failure settles/stops a partially started bundled Runtime, verifies lock
//!    and origin release, restarts the script service, re-verifies autostart
//!    restoration iff it was on, and restores both the `#5882` external fence
//!    and monitor adoption baseline.
//! 4. **Codes only**: IPC outcomes and `bootstrap.log` emit allowlisted codes
//!    and version identifiers only — never raw filesystem paths or stderr text.

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex as StdMutex};
use std::time::{Duration, SystemTime};

use async_trait::async_trait;
use chrono::{DateTime, Utc};
use semver::Version;
use serde::{Deserialize, Serialize};
use tempfile::NamedTempFile;
use tokio::time::{sleep, Instant};

use crate::bootstrap::{ExternalFenceToken, RuntimeHost};
use crate::bootstrap_log::BootstrapLog;
use crate::health::Presence;
use crate::instance_client::instance_update::pep440_key;
pub use crate::launcher::current_avibe_home;
use crate::launcher::{
    apply_clean_external_env, normalize_home_path, origin_hint_for_home, vibe_executable_candidates, AVIBE_HOME_ENV,
    UV_TOOL_BIN_DIR_ENV, VIBE_PATH_ENV,
};
use crate::login_path::{login_shell_path, LoginPath};
use crate::origin::LoopbackOrigin;
use crate::status::BootstrapStatus;

/// Sibling file under Desktop's local application data directory
/// (`~/Library/Application Support/bot.avibe.desktop/desktop-migration.json` on
/// macOS) that records per-home offer dismissal, crash-recovery journals, and
/// completed migration metadata.
pub const MIGRATION_STATE_FILE_NAME: &str = "desktop-migration.json";

/// Persisted schema version for [`MigrationStateFile`]. Files with a higher
/// version are never overwritten.
pub const MIGRATION_STATE_SCHEMA_VERSION: u32 = 1;

/// CLI-to-Desktop Runtime take-over is enabled on macOS and Windows;
/// Linux and other platforms stay in window mode with zero take-over actions.
pub const fn is_takeover_supported_platform() -> bool {
    cfg!(any(target_os = "macos", target_os = "windows"))
}

/// How long take-over waits for `service.lock` release and `/ready` `Absent`
/// after stopping a service.
pub const DEFAULT_RELEASE_WAIT_TIMEOUT: Duration = Duration::from_secs(30);

/// How long rollback waits for the restarted script service to answer
/// `Presence::Unmanaged` again.
pub const DEFAULT_ROLLBACK_READY_TIMEOUT: Duration = Duration::from_secs(45);

/// How long rollback waits for an in-flight bundled start helper to settle
/// before running identity-scoped stop.
pub const DEFAULT_BUNDLED_SETTLE_TIMEOUT: Duration = Duration::from_secs(15);

/// Hard timeout for one external script CLI verb (`autostart`, `stop`, `start`).
pub const DEFAULT_EXTERNAL_VERB_TIMEOUT: Duration = Duration::from_secs(45);

/// Safety margin added to [`DEFAULT_EXTERNAL_VERB_TIMEOUT`] when settling a
/// potentially surviving `vibe stop` subprocess during startup recovery (S3).
pub const DEFAULT_STOP_SETTLE_MARGIN: Duration = Duration::from_secs(10);

/// Poll cadence for release and rollback readiness waits.
pub const DEFAULT_MIGRATION_POLL_INTERVAL: Duration = Duration::from_millis(200);

const MAX_METADATA_BYTES: u64 = 64 * 1024;
const MAX_SHEBANG_BYTES: u64 = 4 * 1024;
const MAX_RECEIPT_BYTES: u64 = 128 * 1024;
const MAX_LAUNCHER_COPY_BYTES: u64 = 16 * 1024 * 1024;
const DESKTOP_RUNTIME_MARKER_NAME: &str = ".avibe-runtime.json";
#[cfg(target_os = "macos")]
const AUTOSTART_PLIST_NAME: &str = "bot.avibe.autostart.plist";
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

/// Journal entry persisted atomically BEFORE the first destructive take-over
/// step (`autostart off` / `vibe stop`) so a crash, force quit, or OS logout
/// mid-take-over is reconciled cleanly on next Desktop launch.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct InProgressTakeoverJournal {
    pub launcher: PathBuf,
    pub autostart_was_on: bool,
    pub started_at: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub origin: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub attempted_runtime_id: Option<String>,
    /// RFC 3339 UTC timestamp written atomically BEFORE spawning `vibe stop` so
    /// startup recovery settles any surviving stop child before declaring a
    /// healthy script service safe to adopt (S3).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stop_dispatched_at: Option<String>,
    /// Backup directory persisted BEFORE replacing the verified stable launcher
    /// with Desktop's terminal `vibe` trampoline so a crash mid-install or
    /// rollback can restore the original launcher verbatim.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub trampoline_backup_dir: Option<PathBuf>,
    /// Present ONLY when re-taking over an already-migrated home whose Desktop
    /// trampoline is still installed (`KeepInstalledTrampoline`): names the
    /// stable launcher slot holding the existing trampoline so neither completion
    /// nor rollback touches the trampoline or its backup.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub preserved_trampoline_path: Option<PathBuf>,
}

/// One home's persisted migration / offer record inside `desktop-migration.json`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct HomeMigrationRecord {
    #[serde(default)]
    pub offer_dismissed: bool,
    /// Set by "Not now" or a rollback on an already-migrated home so the
    /// take-back prompt shows once per occurrence, and cleared once Desktop runs
    /// its own managed service on this home again.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub reoffer_dismissed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub migrated_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub original_launcher: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub launcher_backup_path: Option<PathBuf>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub autostart_was_on: Option<bool>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub desktop_autostart_pending: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub in_progress: Option<InProgressTakeoverJournal>,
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

/// Serialized, atomic per-home persistence for `desktop-migration.json`.
#[derive(Debug, Clone)]
pub struct MigrationStore {
    path: PathBuf,
    lock: Arc<StdMutex<()>>,
}

impl MigrationStore {
    pub fn new(path: PathBuf) -> Self {
        Self {
            path,
            lock: Arc::new(StdMutex::new(())),
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn load_for_home(&self, avibe_home: &Path) -> Option<HomeMigrationRecord> {
        let _guard = self.lock.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        let key = home_key(avibe_home)?;
        let file = self.read_file().ok().flatten()?;
        if file.schema_version != MIGRATION_STATE_SCHEMA_VERSION {
            return None;
        }
        file.homes.get(&key).cloned()
    }

    /// Loads any persisted `in_progress` crash-recovery journal entries across
    /// all recorded homes (only for the current schema version).
    pub fn load_pending_journals(&self) -> Vec<(PathBuf, InProgressTakeoverJournal)> {
        let _guard = self.lock.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        let Ok(Some(file)) = self.read_file() else {
            return Vec::new();
        };
        if file.schema_version != MIGRATION_STATE_SCHEMA_VERSION {
            return Vec::new();
        }
        file.homes
            .into_iter()
            .filter_map(|(home, record)| record.in_progress.map(|journal| (PathBuf::from(home), journal)))
            .collect()
    }

    /// Whether the first-open offer should prompt for `avibe_home`.
    pub fn should_prompt_for_home(&self, avibe_home: &Path) -> bool {
        match self.load_for_home(avibe_home) {
            Some(record) => !record.offer_dismissed && record.migrated_at.is_none() && record.in_progress.is_none(),
            None => true,
        }
    }

    /// Whether an adopted unmanaged script service on `avibe_home` should show
    /// the take-over offer: once on a first-time home, and once per occurrence
    /// on an already-migrated home (`migrated_at.is_some()`).
    pub fn should_prompt_for_external_service(&self, avibe_home: &Path) -> bool {
        match self.load_for_home(avibe_home) {
            Some(record) if record.in_progress.is_some() => false,
            Some(record) if record.migrated_at.is_some() => !record.reoffer_dismissed,
            Some(record) => !record.offer_dismissed,
            None => true,
        }
    }

    pub fn has_pending_journal(&self, avibe_home: &Path) -> bool {
        self.load_for_home(avibe_home)
            .is_some_and(|record| record.in_progress.is_some())
    }

    pub fn dismiss_offer(&self, avibe_home: &Path) -> bool {
        self.try_update_home(avibe_home, |record| {
            record.offer_dismissed = true;
            if record.migrated_at.is_some() {
                record.reoffer_dismissed = true;
            }
            true
        })
    }

    /// Clears a prior "Not now" / rollback re-offer dismissal once Desktop runs
    /// its own managed service on `avibe_home` again. Read-only when not set.
    pub fn clear_reoffer_dismissed_if_set(&self, avibe_home: &Path) -> bool {
        if !self
            .load_for_home(avibe_home)
            .is_some_and(|record| record.migrated_at.is_some() && record.reoffer_dismissed)
        {
            return false;
        }
        self.try_update_home(avibe_home, |record| {
            record.reoffer_dismissed = false;
            true
        })
    }

    /// Atomically persists the crash-recovery journal BEFORE disabling
    /// autostart or stopping the script service. Fails closed (`false`) if an
    /// `in_progress` journal is already pending for `avibe_home` (preserving the
    /// prior recovery state such as `autostart_was_on`), on I/O error, or on a
    /// newer schema version.
    pub fn begin_in_progress(
        &self,
        avibe_home: &Path,
        launcher: PathBuf,
        autostart_was_on: bool,
        origin: Option<String>,
        attempted_runtime_id: Option<String>,
    ) -> bool {
        self.begin_in_progress_with_trampoline(
            avibe_home,
            launcher,
            autostart_was_on,
            origin,
            attempted_runtime_id,
            None,
        )
    }

    pub fn begin_in_progress_with_trampoline(
        &self,
        avibe_home: &Path,
        launcher: PathBuf,
        autostart_was_on: bool,
        origin: Option<String>,
        attempted_runtime_id: Option<String>,
        preserved_trampoline_path: Option<PathBuf>,
    ) -> bool {
        let started_at = utc_now_rfc3339();
        self.try_update_home(avibe_home, |record| {
            if record.in_progress.is_some() {
                return false;
            }
            record.in_progress = Some(InProgressTakeoverJournal {
                launcher,
                autostart_was_on,
                started_at,
                origin,
                attempted_runtime_id,
                stop_dispatched_at: None,
                trampoline_backup_dir: None,
                preserved_trampoline_path,
            });
            true
        })
    }

    /// Stamps `stop_dispatched_at` atomically onto the active `in_progress`
    /// journal BEFORE spawning the script `vibe stop` subprocess. Returns
    /// `false` if no `in_progress` journal exists or persistence fails.
    pub fn mark_stop_dispatched(&self, avibe_home: &Path) -> bool {
        let now = utc_now_rfc3339();
        self.try_update_home(avibe_home, |record| {
            let Some(journal) = record.in_progress.as_mut() else {
                return false;
            };
            journal.stop_dispatched_at = Some(now);
            true
        })
    }

    /// Persists the deterministic trampoline backup directory onto the active
    /// `in_progress` journal BEFORE replacing the stable launcher.
    pub fn mark_trampoline_backup(&self, avibe_home: &Path, backup_dir: PathBuf) -> bool {
        self.try_update_home(avibe_home, |record| {
            let Some(journal) = record.in_progress.as_mut() else {
                return false;
            };
            journal.trampoline_backup_dir = Some(backup_dir);
            true
        })
    }

    /// Clears the `in_progress` journal without dismissing the offer (used when
    /// a pre-stop target-changed refusal aborts before any rollback).
    pub fn clear_in_progress(&self, avibe_home: &Path) -> bool {
        self.try_update_home(avibe_home, |record| {
            record.in_progress = None;
            true
        })
    }

    /// Atomically clears the `in_progress` journal and marks the first-open
    /// offer answered (`offer_dismissed = true`) after a fully verified
    /// rollback, so neither an immediate nor a recovered rollback re-prompts on
    /// the next launch.
    pub fn record_rolled_back(&self, avibe_home: &Path) -> bool {
        self.try_update_home(avibe_home, |record| {
            record.in_progress = None;
            record.offer_dismissed = true;
            if record.migrated_at.is_some() {
                record.reoffer_dismissed = true;
            }
            true
        })
    }

    /// Atomically marks take-over complete and clears the `in_progress` journal.
    pub fn record_completed(
        &self,
        avibe_home: &Path,
        original_launcher: PathBuf,
        launcher_backup_path: Option<PathBuf>,
        autostart_was_on: bool,
    ) -> bool {
        self.complete_home(
            avibe_home,
            Some((original_launcher, launcher_backup_path)),
            autostart_was_on,
        )
    }

    /// Atomically marks a State A re-take-over complete while preserving the
    /// existing `original_launcher` and `launcher_backup_path` verbatim.
    pub fn record_completed_preserving_trampoline(&self, avibe_home: &Path, autostart_was_on: bool) -> bool {
        self.complete_home(avibe_home, None, autostart_was_on)
    }

    fn complete_home(
        &self,
        avibe_home: &Path,
        launcher_and_backup: Option<(PathBuf, Option<PathBuf>)>,
        autostart_was_on: bool,
    ) -> bool {
        let now = utc_now_rfc3339();
        self.try_update_home(avibe_home, |record| {
            record.offer_dismissed = true;
            record.reoffer_dismissed = false;
            record.migrated_at = Some(now);
            if let Some((original_launcher, launcher_backup_path)) = launcher_and_backup {
                record.original_launcher = Some(original_launcher);
                record.launcher_backup_path = launcher_backup_path;
                record.desktop_autostart_pending = autostart_was_on;
            } else {
                // State A preserves a waiting Start at Login hand-off from an
                // earlier DMG take-over rather than dropping it.
                record.desktop_autostart_pending |= autostart_was_on;
            }
            record.autostart_was_on = Some(autostart_was_on);
            record.in_progress = None;
            true
        })
    }

    /// Whether `avibe_home` completed take-over with script autostart on and
    /// still owes Desktop's one-shot Start at Login handoff.
    pub fn has_pending_desktop_autostart(&self, avibe_home: &Path) -> bool {
        self.load_for_home(avibe_home).is_some_and(|record| {
            record.migrated_at.is_some() && record.in_progress.is_none() && record.desktop_autostart_pending
        })
    }

    /// Clears the one-shot Desktop Start at Login handoff flag after the attempt
    /// settles so a later manual toggle-off is never overruled.
    pub fn clear_desktop_autostart_pending(&self, avibe_home: &Path) -> bool {
        self.try_update_home(avibe_home, |record| {
            record.desktop_autostart_pending = false;
            true
        })
    }

    fn try_update_home(&self, avibe_home: &Path, mutate: impl FnOnce(&mut HomeMigrationRecord) -> bool) -> bool {
        let _guard = self.lock.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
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
        if !mutate(entry) {
            return false;
        }
        entry.updated_at = Some(utc_now_rfc3339());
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

fn utc_now_rfc3339() -> String {
    DateTime::<Utc>::from(SystemTime::now())
        .format("%Y-%m-%dT%H:%M:%SZ")
        .to_string()
}

/// Computes how much of `max_window` remains since `stop_dispatched_at`.
/// Unparseable timestamps or clock skew into the future fail safe by returning
/// the full `max_window` (never truncating the settle wait to zero).
fn remaining_stop_settle_duration(stop_dispatched_at: &str, max_window: Duration) -> Duration {
    let Ok(parsed) = DateTime::parse_from_rfc3339(stop_dispatched_at) else {
        return max_window;
    };
    let now = DateTime::<Utc>::from(SystemTime::now());
    let elapsed = now.signed_duration_since(parsed.with_timezone(&Utc));
    if elapsed.num_milliseconds() < 0 {
        return max_window;
    }
    let elapsed_std = Duration::from_millis(elapsed.num_milliseconds() as u64);
    max_window.saturating_sub(elapsed_std)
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

/// Result of probing `runtime/service.lock` without mutating it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LockState {
    /// Confirmed no lock file or shared lock succeeded.
    Free,
    /// Confirmed exclusively locked by a live service.
    Held,
    /// Open or lock check failed with an unexpected I/O error (never treated as free).
    Unknown,
}

/// Tri-state observation of macOS CLI login autostart.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AutostartState {
    Enabled,
    Disabled,
    Unknown,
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
    JournalWrite,
    AutostartOff,
    StopScript,
    WaitRelease,
    StartBundled,
    BundledReady,
    InstallTrampoline,
    RecordCompleted,
}

impl TakeoverStep {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Precheck => "precheck",
            Self::JournalWrite => "journal_write",
            Self::AutostartOff => "autostart_off",
            Self::StopScript => "stop_script",
            Self::WaitRelease => "wait_release",
            Self::StartBundled => "start_bundled",
            Self::BundledReady => "bundled_ready",
            Self::InstallTrampoline => "install_trampoline",
            Self::RecordCompleted => "record_completed",
        }
    }
}

/// Allowlisted machine-readable failure reason codes (never raw stderr or paths).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TakeoverFailureReason {
    BundledUnavailable,
    ShellBusy,
    PendingRecovery,
    TargetChanged,
    StoreWriteFailed,
    AutostartQueryFailed,
    AutostartDisableFailed,
    AutostartRestoreFailed,
    StopCommandFailed,
    StopCommandTimedOut,
    StopCommandSpawnFailed,
    ReleaseTimedOut,
    OriginOccupied,
    BundledLaunchFailed,
    BundledNotReady,
    BundledRollbackFailed,
    PointerWriteFailed,
    TrampolineInstallFailed,
    ScriptRestartFailed,
    ScriptRestartTimedOut,
}

impl TakeoverFailureReason {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::BundledUnavailable => "bundled_unavailable",
            Self::ShellBusy => "shell_busy",
            Self::PendingRecovery => "pending_recovery",
            Self::TargetChanged => "target_changed",
            Self::StoreWriteFailed => "store_write_failed",
            Self::AutostartQueryFailed => "autostart_query_failed",
            Self::AutostartDisableFailed => "autostart_disable_failed",
            Self::AutostartRestoreFailed => "autostart_restore_failed",
            Self::StopCommandFailed => "stop_command_failed",
            Self::StopCommandTimedOut => "stop_command_timed_out",
            Self::StopCommandSpawnFailed => "stop_command_spawn_failed",
            Self::ReleaseTimedOut => "release_timed_out",
            Self::OriginOccupied => "origin_occupied",
            Self::BundledLaunchFailed => "bundled_launch_failed",
            Self::BundledNotReady => "bundled_not_ready",
            Self::BundledRollbackFailed => "bundled_rollback_failed",
            Self::PointerWriteFailed => "pointer_write_failed",
            Self::TrampolineInstallFailed => "trampoline_install_failed",
            Self::ScriptRestartFailed => "script_restart_failed",
            Self::ScriptRestartTimedOut => "script_restart_timed_out",
        }
    }
}

/// Typed terminal result of a take-over run. Contains codes and version
/// identifiers only — never filesystem paths, stderr text, or display prose.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "code", rename_all = "snake_case")]
pub enum TakeoverOutcome {
    Succeeded {
        origin: String,
    },
    RefusedUnsupportedPlatform,
    RefusedBundledUnavailable,
    RefusedTargetChanged,
    RefusedPendingRecovery,
    RefusedNewerRuntime {
        app_version: String,
        runtime_version: String,
    },
    RefusedVersionCheckUnavailable,
    RefusedDatabaseAhead,
    RefusedDatabaseCheckUnavailable,
    RefusedUnverifiedLauncher {
        reason: String,
    },
    FailedRestored {
        failed_step: TakeoverStep,
        #[serde(skip_serializing_if = "Option::is_none")]
        reason: Option<TakeoverFailureReason>,
    },
    FailedRestoreIncomplete {
        failed_step: TakeoverStep,
        #[serde(skip_serializing_if = "Option::is_none")]
        reason: Option<TakeoverFailureReason>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        unrecovered_kind: Option<UnrecoveredStateKind>,
    },
}

/// Typed status payload returned by `desktop_migration_status` to the Workbench.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TakeoverOfferStatus {
    pub eligible: bool,
    pub should_prompt: bool,
    pub in_progress: bool,
    #[serde(default)]
    pub managed_by_desktop: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub app_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub runtime_version: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refusal_code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_outcome_id: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_outcome: Option<TakeoverOutcome>,
}

/// Outcome of running startup crash-journal recovery.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JournalRecoveryOutcome {
    NonePending,
    CompletedAlreadyRunning,
    RolledBack,
    RollbackIncomplete,
}

/// Engine-derived classification of an unrecovered take-over state, matching
/// `docs/plans/desktop-migration-unrecovered-state-table.md` so the shell
/// picks the exact recovery card from engine facts rather than guessing.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UnrecoveredStateKind {
    /// Stages 1–2: script launcher is intact and bundled Runtime is not serving under the fence.
    CliLauncherIntact,
    /// Stages 3b & 4a-i/ii: bundled Runtime is serving (`Presence::Mine`) under the fence,
    /// so quitting and reopening Avibe Desktop enters case (a) to finish adoption.
    DesktopReopen,
    /// Stages 4a-iii & 4b: terminal trampoline is installed while `Presence::Mine` is NOT
    /// serving (service `Absent` and backup unrestorable), so relaunch alone loops on
    /// case (c) and only reinstalling the CLI restores a working script launcher.
    ReinstallCli,
}

/// Pure discriminator mapping verified engine facts (`Presence`, launcher kind,
/// and runtime pointer validity) to the three unrecovered card states:
/// - `DesktopReopen` ONLY when `Presence::Mine { ready: true }` is actively serving
///   (and if a trampoline is installed, its pointer is also usable).
/// - Every other state with a trampoline (`Absent`, `Unknown`, `Mine { ready: false }`,
///   or unusable pointer — including 4a-iii and 4b) yields `ReinstallCli`.
/// - Script-launcher states without `Mine { ready: true }` yield `CliLauncherIntact`.
pub fn classify_unrecovered_state(
    presence: &Presence,
    launcher_is_trampoline: bool,
    pointer_valid: bool,
) -> UnrecoveredStateKind {
    if launcher_is_trampoline {
        return if matches!(presence, Presence::Mine { ready: true }) && pointer_valid {
            UnrecoveredStateKind::DesktopReopen
        } else {
            UnrecoveredStateKind::ReinstallCli
        };
    }
    if matches!(presence, Presence::Mine { ready: true }) {
        return UnrecoveredStateKind::DesktopReopen;
    }
    UnrecoveredStateKind::CliLauncherIntact
}

/// Inspects live engine facts (presence, launcher kind, and runtime pointer
/// validity) to classify an unrecovered take-over state.
pub async fn inspect_unrecovered_state<O: TakeoverOps>(ops: &O, launcher: &Path) -> UnrecoveredStateKind {
    let presence = ops.probe_bundled_presence().await;
    let launcher_is_trampoline = ops.is_trampoline_launcher(launcher).await;
    let pointer_valid = if launcher_is_trampoline {
        ops.has_valid_trampoline_pointer().await
    } else {
        false
    };
    classify_unrecovered_state(&presence, launcher_is_trampoline, pointer_valid)
}

/// Result of running one clean-env external script CLI verb.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ExternalVerbOutcome {
    Ok,
    ExitedNonZero,
    TimedOut,
    SpawnFailed,
}

impl ExternalVerbOutcome {
    pub fn is_ok(self) -> bool {
        self == Self::Ok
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
        reason: Option<TakeoverFailureReason>,
        /// True ONLY if a bundled Runtime process was actually spawned in this
        /// attempt (false for pre-spawn rejections such as `OriginOccupied` or
        /// `BundledLaunchFailed`), so rollback never invokes a bundle-wide stop
        /// when nothing was spawned.
        spawned: bool,
    },
}

/// Timing knobs for take-over waits (kept small in unit tests via paused time).
#[derive(Debug, Clone, Copy)]
pub struct TakeoverTimeouts {
    pub release_timeout: Duration,
    pub rollback_ready_timeout: Duration,
    pub bundled_settle_timeout: Duration,
    pub external_verb_timeout: Duration,
    pub stop_settle_margin: Duration,
    pub poll_interval: Duration,
}

impl TakeoverTimeouts {
    pub fn stop_settle_window(&self) -> Duration {
        self.external_verb_timeout + self.stop_settle_margin
    }
}

impl Default for TakeoverTimeouts {
    fn default() -> Self {
        Self {
            release_timeout: DEFAULT_RELEASE_WAIT_TIMEOUT,
            rollback_ready_timeout: DEFAULT_ROLLBACK_READY_TIMEOUT,
            bundled_settle_timeout: DEFAULT_BUNDLED_SETTLE_TIMEOUT,
            external_verb_timeout: DEFAULT_EXTERNAL_VERB_TIMEOUT,
            stop_settle_margin: DEFAULT_STOP_SETTLE_MARGIN,
            poll_interval: DEFAULT_MIGRATION_POLL_INTERVAL,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResolvedTakeoverLauncher {
    ReplaceStable(PathBuf),
    KeepInstalledTrampoline {
        script_launcher: PathBuf,
        trampoline_path: PathBuf,
    },
}

impl ResolvedTakeoverLauncher {
    pub fn script_launcher(&self) -> &Path {
        match self {
            Self::ReplaceStable(p) | Self::KeepInstalledTrampoline { script_launcher: p, .. } => p,
        }
    }

    pub fn preserved_trampoline_path(&self) -> Option<&Path> {
        match self {
            Self::ReplaceStable(_) => None,
            Self::KeepInstalledTrampoline { trampoline_path, .. } => Some(trampoline_path),
        }
    }
}

/// Side-effect boundary for [`run_takeover`] and [`recover_pending_journal`],
/// injectable for step-by-step fault injection in tests and implemented against
/// [`RuntimeHost`] in production.
#[async_trait]
pub trait TakeoverOps: Send + Sync {
    /// Whether this platform supports CLI-to-Desktop Runtime take-over.
    fn is_supported_platform(&self) -> bool;
    fn origin(&self) -> LoopbackOrigin;
    /// Canonical Avibe home explicitly bound to the adopted external service.
    /// Must be `None` for unbound/override-only adoptions so take-over fails closed.
    fn bound_avibe_home(&self) -> Option<PathBuf>;
    fn has_bundled_runtime(&self) -> bool;
    fn bundled_runtime_version(&self) -> Option<String>;
    async fn expected_bundled_runtime_id(&self) -> Option<String> {
        None
    }
    async fn fetch_script_runtime_version(&self) -> Option<String>;
    async fn check_database_revision(&self, checked_home: &Path) -> DatabaseRevisionCheck;
    async fn resolve_verified_script_launcher(&self, checked_home: &Path)
        -> Result<PathBuf, LauncherVerificationError>;
    /// Resolves either a verified stable script launcher to replace (first
    /// take-over or State B) or, on an already-migrated home whose trampoline
    /// is still installed (State A), a verified generation script launcher while
    /// keeping the trampoline and its backup untouched.
    async fn resolve_verified_takeover_launcher(
        &self,
        checked_home: &Path,
        _existing_record: Option<&HomeMigrationRecord>,
    ) -> Result<ResolvedTakeoverLauncher, LauncherVerificationError> {
        self.resolve_verified_script_launcher(checked_home)
            .await
            .map(ResolvedTakeoverLauncher::ReplaceStable)
    }
    /// Re-verifies a recorded `journal.launcher` against `checked_home` before
    /// executing it during startup crash-journal recovery (rejecting drift).
    async fn verify_recorded_launcher(&self, checked_home: &Path, recorded: &Path) -> bool;
    /// Re-verifies a recorded State A generation `journal.launcher` during
    /// startup crash-journal recovery.
    async fn verify_recorded_re_takeover_launcher(&self, checked_home: &Path, recorded: &Path) -> bool {
        self.verify_recorded_launcher(checked_home, recorded).await
    }

    async fn autostart_state(&self, launcher: &Path, checked_home: &Path) -> AutostartState;
    async fn autostart_off(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome;
    async fn autostart_on(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome;
    async fn stop_script(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome;
    async fn start_script(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome;

    async fn service_lock_state(&self, checked_home: &Path) -> LockState;
    /// Proves that the live listener on `origin()` belongs to the service
    /// holding `checked_home/runtime/service.lock` (S2).
    async fn verify_origin_owned_by_home(&self, checked_home: &Path) -> bool;
    async fn probe_presence(&self) -> Presence;
    async fn probe_bundled_presence(&self) -> Presence {
        self.probe_presence().await
    }

    fn clear_external_fence(&self) -> Option<ExternalFenceToken>;
    fn restore_external_fence(&self, token: ExternalFenceToken);
    /// Re-adopts the restored `Presence::Unmanaged` service so `RuntimeHost::is_serving`
    /// stays true without triggering a 3-miss monitor flash.
    async fn restore_external_adoption(&self) -> bool;

    async fn start_bundled(&self, checked_home: &Path) -> BundledStartResult;
    /// Settles any pending helper and stops any started (even unadopted) bundled
    /// Runtime scoped to this app's identity on `checked_home`. Returns `true`
    /// iff no bundled Runtime of this app's identity remains running.
    async fn stop_bundled_for_rollback(&self, checked_home: &Path, settle_timeout: Duration) -> bool;

    /// Publishes `<app_local_data_dir>/current-runtime.json` for the active
    /// bundled Runtime slot BEFORE installing the terminal `vibe` trampoline.
    async fn publish_current_runtime_pointer(&self) -> bool;

    /// Deterministic backup directory path for `launcher`, persisted into the
    /// crash journal BEFORE modifying `launcher`.
    fn planned_trampoline_backup_dir(&self, launcher: &Path) -> Option<PathBuf>;

    /// Whether Desktop's terminal `vibe` trampoline is already installed for `launcher`.
    async fn is_trampoline_installed(&self, launcher: &Path) -> bool;

    /// Whether a recorded trampoline backup directory actually holds valid backup metadata.
    async fn trampoline_backup_exists(&self, backup_dir: &Path) -> bool;

    /// Re-verifies `launcher`, atomically backs it up, and installs the Desktop
    /// terminal `vibe` trampoline. Returns the backup directory path on success.
    async fn install_trampoline(&self, checked_home: &Path, launcher: &Path) -> Result<PathBuf, TakeoverFailureReason>;

    /// Executes the newly installed trampoline once with a harmless read-only
    /// subcommand (`version --json`) in a clean environment and verifies its
    /// reported version matches the published pointer BEFORE recording take-over
    /// completion (B4 / P0).
    async fn verify_installed_trampoline(&self, launcher: &Path, checked_home: &Path) -> bool;

    /// Restores the original script launcher from `backup_dir` (idempotent if
    /// `launcher` was not yet replaced). Returns `true` iff the original script
    /// launcher is in place.
    async fn restore_trampoline_backup(&self, launcher: &Path, backup_dir: &Path) -> bool;

    /// Reconciles trampoline state during startup recovery when `Presence::Mine`
    /// is already running, closing the Windows crash window between writing
    /// `vibe.cmd` and removing `vibe.exe`.
    async fn reconcile_trampoline_on_mine_recovery(
        &self,
        launcher: &Path,
        _backup_dir: Option<&Path>,
    ) -> crate::trampoline::TrampolineRecoveryState {
        if self.is_trampoline_installed(launcher).await {
            crate::trampoline::TrampolineRecoveryState::Installed
        } else {
            crate::trampoline::TrampolineRecoveryState::NeedsInstall
        }
    }

    /// Returns `true` iff `launcher` (or its Windows sibling `vibe.cmd` when
    /// `vibe.exe` was removed) is currently Desktop's terminal `vibe` trampoline.
    async fn is_trampoline_launcher(&self, launcher: &Path) -> bool {
        let path = launcher.to_path_buf();
        tokio::task::spawn_blocking(move || {
            if cfg!(windows) {
                let Some(cmd_path) = crate::trampoline::windows_trampoline_sibling_path(&path) else {
                    return false;
                };
                fs::symlink_metadata(&path).is_err() && crate::trampoline::is_desktop_trampoline(&cmd_path)
            } else {
                crate::trampoline::is_desktop_trampoline(&path)
            }
        })
        .await
        .unwrap_or(false)
    }

    /// Returns `true` iff `current-runtime.json` is readable, valid, and points
    /// at an existing bundled runtime root with its marker and Python interpreter.
    async fn has_valid_trampoline_pointer(&self) -> bool {
        false
    }
}

/// Executes the take-over state machine once, with affirmative pre-checks
/// before any mutation, an atomic crash-recovery journal written before the
/// first destructive step, and full verified rollback on any live failure.
///
/// Consent rule: tapping Accept in the offer dialog IS consent to interrupt
/// running work once; this engine never blocks on running Turns.
pub async fn run_takeover<O: TakeoverOps>(
    ops: &O,
    store: &MigrationStore,
    log: &BootstrapLog,
    timeouts: TakeoverTimeouts,
    on_progress: impl Fn(TakeoverProgressStep) + Send + Sync,
) -> (TakeoverOutcome, Option<BootstrapStatus>) {
    // Hard platform gate FIRST: zero launcher, trampoline, service, or store
    // actions ever run on unsupported platforms (e.g. Windows in 3.2.15).
    if !ops.is_supported_platform() {
        log.record(
            "migration.precheck",
            &[("outcome", "refused_unsupported_platform".into())],
        );
        return (TakeoverOutcome::RefusedUnsupportedPlatform, None);
    }
    on_progress(TakeoverProgressStep::Checking);
    let origin = ops.origin();

    // 0. Require a real bundled Runtime, an explicitly bound canonical home,
    //    and NO pending incomplete rollback journal for that home.
    if !ops.has_bundled_runtime() {
        log.record(
            "migration.precheck",
            &[("outcome", "refused_bundled_unavailable".into())],
        );
        return (TakeoverOutcome::RefusedBundledUnavailable, None);
    }
    let Some(checked_home) = ops.bound_avibe_home().and_then(|h| normalize_home_path(&h)) else {
        log.record("migration.precheck", &[("outcome", "refused_target_changed".into())]);
        return (TakeoverOutcome::RefusedTargetChanged, None);
    };
    if store.has_pending_journal(&checked_home) {
        log.record("migration.precheck", &[("outcome", "refused_pending_recovery".into())]);
        return (TakeoverOutcome::RefusedPendingRecovery, None);
    }

    // 1. Pre-check: affirmative version check FIRST (must have bundled version,
    //    live /api/version, and explicit VersionCompatibility::Compatible).
    let Some(bundled_version) = ops.bundled_runtime_version() else {
        log.record(
            "migration.precheck",
            &[("outcome", "refused_version_check_unavailable".into())],
        );
        return (TakeoverOutcome::RefusedVersionCheckUnavailable, None);
    };
    let Some(script_version) = ops.fetch_script_runtime_version().await else {
        log.record(
            "migration.precheck",
            &[("outcome", "refused_version_check_unavailable".into())],
        );
        return (TakeoverOutcome::RefusedVersionCheckUnavailable, None);
    };
    match compare_script_vs_bundled_version(&script_version, &bundled_version) {
        VersionCompatibility::Compatible => {}
        VersionCompatibility::ScriptNewer {
            app_version,
            runtime_version,
        } => {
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
        VersionCompatibility::Unparseable => {
            log.record(
                "migration.precheck",
                &[("outcome", "refused_version_check_unavailable".into())],
            );
            return (TakeoverOutcome::RefusedVersionCheckUnavailable, None);
        }
    }

    // 2. Pre-check: affirmative read-only SQLite / Alembic revision compatibility.
    match ops.check_database_revision(&checked_home).await {
        DatabaseRevisionCheck::Compatible => {}
        DatabaseRevisionCheck::Ahead => {
            log.record("migration.precheck", &[("outcome", "refused_database_ahead".into())]);
            return (TakeoverOutcome::RefusedDatabaseAhead, None);
        }
        DatabaseRevisionCheck::Unavailable => {
            log.record(
                "migration.precheck",
                &[("outcome", "refused_database_check_unavailable".into())],
            );
            return (TakeoverOutcome::RefusedDatabaseCheckUnavailable, None);
        }
    }

    // 3. Pre-check: discover and strictly verify the script launcher (or, on an
    //    already-migrated home with Desktop's trampoline intact, the verified
    //    generation script launcher while preserving the trampoline & backup).
    let existing_record = store.load_for_home(&checked_home);
    let resolved_launcher = match ops
        .resolve_verified_takeover_launcher(&checked_home, existing_record.as_ref())
        .await
    {
        Ok(resolved) => resolved,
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
    let launcher = resolved_launcher.script_launcher().to_path_buf();
    let preserved_trampoline_path = resolved_launcher.preserved_trampoline_path().map(Path::to_path_buf);

    // 4. Pre-check: freshly prove THAT checked home's service lock is Held,
    //    `origin` answers `Presence::Unmanaged`, AND the listener on `origin`
    //    actually belongs to `checked_home`'s lock-holder service (S2).
    if ops.service_lock_state(&checked_home).await != LockState::Held
        || ops.probe_presence().await != Presence::Unmanaged
        || !ops.verify_origin_owned_by_home(&checked_home).await
    {
        log.record("migration.precheck", &[("outcome", "refused_target_changed".into())]);
        return (TakeoverOutcome::RefusedTargetChanged, None);
    }

    // 5. Inspect autostart state before mutating; fail closed if unknown.
    let autostart_was_on = match ops.autostart_state(&launcher, &checked_home).await {
        AutostartState::Enabled => {
            // `vibe autostart on` refuses a generation binary, so State A could
            // not restore CLI login autostart on rollback. Refuse before mutating.
            if preserved_trampoline_path.is_some() {
                log.record(
                    "migration.precheck",
                    &[("outcome", "refused_state_a_autostart_on".into())],
                );
                return (
                    TakeoverOutcome::RefusedUnverifiedLauncher {
                        reason: LauncherVerificationError::LauncherUnverified.as_code().to_owned(),
                    },
                    None,
                );
            }
            true
        }
        AutostartState::Disabled => false,
        AutostartState::Unknown => {
            log.record(
                "migration.precheck",
                &[
                    ("outcome", "failed_autostart_query".into()),
                    ("reason", TakeoverFailureReason::AutostartQueryFailed.as_str().into()),
                ],
            );
            return (
                TakeoverOutcome::FailedRestored {
                    failed_step: TakeoverStep::Precheck,
                    reason: Some(TakeoverFailureReason::AutostartQueryFailed),
                },
                None,
            );
        }
    };

    log.record("migration.precheck", &[("outcome", "ok".into())]);

    let preserved_trampoline = preserved_trampoline_path.is_some();
    // 6. Persist crash/logout recovery journal BEFORE the first destructive step.
    let attempted_runtime_id = ops.expected_bundled_runtime_id().await;
    if !store.begin_in_progress_with_trampoline(
        &checked_home,
        launcher.clone(),
        autostart_was_on,
        Some(origin.as_str().to_owned()),
        attempted_runtime_id,
        preserved_trampoline_path.clone(),
    ) {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::JournalWrite.as_str().into()),
                ("outcome", "failed".into()),
            ],
        );
        return (
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::JournalWrite,
                reason: Some(TakeoverFailureReason::StoreWriteFailed),
            },
            None,
        );
    }

    // 7. Disable macOS CLI login autostart iff it was on, and VERIFY it is
    //    actually disabled (since `vibe autostart off` can exit 0 even when
    //    `unloaded=false` or fail after partial bootout).
    on_progress(TakeoverProgressStep::Stopping);
    if autostart_was_on {
        let off = ops.autostart_off(&launcher, &checked_home).await;
        let verified_off =
            off.is_ok() && ops.autostart_state(&launcher, &checked_home).await == AutostartState::Disabled;
        if !verified_off {
            log.record(
                "migration.step",
                &[
                    ("step", TakeoverStep::AutostartOff.as_str().into()),
                    ("outcome", "failed".into()),
                ],
            );
            let reconciled = reconcile_autostart_restored(ops, &launcher, &checked_home).await;
            let cleared = if reconciled {
                store.record_rolled_back(&checked_home)
            } else {
                false
            };
            let restored = reconciled && cleared;
            log.record(
                "migration.rollback",
                &[
                    ("step", TakeoverStep::AutostartOff.as_str().into()),
                    ("outcome", if restored { "restored" } else { "incomplete" }.into()),
                    ("autostart_restored", reconciled.to_string()),
                ],
            );
            let reason = Some(TakeoverFailureReason::AutostartDisableFailed);
            return if restored {
                (
                    TakeoverOutcome::FailedRestored {
                        failed_step: TakeoverStep::AutostartOff,
                        reason,
                    },
                    None,
                )
            } else {
                (
                    TakeoverOutcome::FailedRestoreIncomplete {
                        failed_step: TakeoverStep::AutostartOff,
                        reason,
                        unrecovered_kind: None,
                    },
                    None,
                )
            };
        }
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::AutostartOff.as_str().into()),
                ("outcome", "ok".into()),
            ],
        );
    }

    // 7b. Re-verify target home lock, Unmanaged presence, and live version
    //     immediately before stopping (in case the service changed during
    //     autostart_off).
    let still_same_target = ops.service_lock_state(&checked_home).await == LockState::Held
        && ops.probe_presence().await == Presence::Unmanaged
        && ops.verify_origin_owned_by_home(&checked_home).await
        && ops.fetch_script_runtime_version().await.is_some_and(|live_ver| {
            compare_script_vs_bundled_version(&live_ver, &bundled_version) == VersionCompatibility::Compatible
        })
        // A different process may have taken the port during the version read.
        && (!cfg!(target_os = "macos") || ops.verify_origin_owned_by_home(&checked_home).await);
    if !still_same_target {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::StopScript.as_str().into()),
                ("outcome", "target_changed".into()),
            ],
        );
        let autostart_restored = if autostart_was_on {
            reconcile_autostart_restored(ops, &launcher, &checked_home).await
        } else {
            true
        };
        let cleared = if autostart_restored {
            store.clear_in_progress(&checked_home)
        } else {
            false
        };
        return if autostart_restored && cleared {
            (TakeoverOutcome::RefusedTargetChanged, None)
        } else {
            (
                TakeoverOutcome::FailedRestoreIncomplete {
                    failed_step: TakeoverStep::StopScript,
                    reason: Some(TakeoverFailureReason::TargetChanged),
                    unrecovered_kind: None,
                },
                None,
            )
        };
    }

    // 8. Stamp `stop_dispatched_at` atomically into the journal BEFORE spawning
    //    `vibe stop` (S3), so a crash right after spawn triggers a bounded
    //    settle wait on relaunch instead of clearing early.
    if !store.mark_stop_dispatched(&checked_home) {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::JournalWrite.as_str().into()),
                ("outcome", "failed".into()),
            ],
        );
        let autostart_restored = if autostart_was_on {
            reconcile_autostart_restored(ops, &launcher, &checked_home).await
        } else {
            true
        };
        let cleared = if autostart_restored {
            store.record_rolled_back(&checked_home)
        } else {
            false
        };
        return if autostart_restored && cleared {
            (
                TakeoverOutcome::FailedRestored {
                    failed_step: TakeoverStep::JournalWrite,
                    reason: Some(TakeoverFailureReason::StoreWriteFailed),
                },
                None,
            )
        } else {
            (
                TakeoverOutcome::FailedRestoreIncomplete {
                    failed_step: TakeoverStep::JournalWrite,
                    reason: Some(TakeoverFailureReason::StoreWriteFailed),
                    unrecovered_kind: None,
                },
                None,
            )
        };
    }

    // Stop the script service through its own verified stable launcher on `checked_home`.
    let stop_result = ops.stop_script(&launcher, &checked_home).await;
    if !stop_result.is_ok() {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::StopScript.as_str().into()),
                ("outcome", "failed".into()),
            ],
        );
        let reason = match stop_result {
            ExternalVerbOutcome::TimedOut => Some(TakeoverFailureReason::StopCommandTimedOut),
            ExternalVerbOutcome::SpawnFailed => Some(TakeoverFailureReason::StopCommandSpawnFailed),
            _ => Some(TakeoverFailureReason::StopCommandFailed),
        };
        return rollback(
            ops,
            store,
            &checked_home,
            &launcher,
            None,
            preserved_trampoline,
            autostart_was_on,
            None,
            false,
            None,
            TakeoverStep::StopScript,
            reason,
            timeouts,
            log,
            &on_progress,
        )
        .await;
    }
    log.record(
        "migration.step",
        &[
            ("step", TakeoverStep::StopScript.as_str().into()),
            ("outcome", "ok".into()),
        ],
    );

    // 9. Wait for proved `LockState::Free` AND `/ready == Presence::Absent`.
    if !wait_for_release(ops, &checked_home, timeouts).await {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::WaitRelease.as_str().into()),
                ("outcome", "failed".into()),
            ],
        );
        return rollback(
            ops,
            store,
            &checked_home,
            &launcher,
            None,
            preserved_trampoline,
            autostart_was_on,
            None,
            false,
            None,
            TakeoverStep::WaitRelease,
            Some(TakeoverFailureReason::ReleaseTimedOut),
            timeouts,
            log,
            &on_progress,
        )
        .await;
    }
    log.record(
        "migration.step",
        &[
            ("step", TakeoverStep::WaitRelease.as_str().into()),
            ("outcome", "ok".into()),
        ],
    );

    // 10. Clear the `#5882` external fence and start the built-in Runtime on `checked_home` (no handover).
    on_progress(TakeoverProgressStep::Starting);
    let fence_token = ops.clear_external_fence();
    let (ready_status, runtime_id) = match ops.start_bundled(&checked_home).await {
        BundledStartResult::Ready { status, runtime_id } => {
            log.record(
                "migration.step",
                &[
                    ("step", TakeoverStep::StartBundled.as_str().into()),
                    ("outcome", "ok".into()),
                ],
            );
            (status, runtime_id)
        }
        BundledStartResult::Failed { step, reason, spawned } => {
            log.record(
                "migration.step",
                &[("step", step.as_str().into()), ("outcome", "failed".into())],
            );
            return rollback(
                ops,
                store,
                &checked_home,
                &launcher,
                None,
                preserved_trampoline,
                autostart_was_on,
                fence_token,
                spawned,
                None,
                step,
                reason,
                timeouts,
                log,
                &on_progress,
            )
            .await;
        }
    };

    // 10b. Publish `current-runtime.json` and install the terminal `vibe`
    //      trampoline over the verified stable script launcher (persisting the
    //      deterministic backup path into the crash journal BEFORE mutating the
    //      launcher).
    on_progress(TakeoverProgressStep::UpdatingCli);
    if !ops.publish_current_runtime_pointer().await {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::InstallTrampoline.as_str().into()),
                ("outcome", "pointer_failed".into()),
            ],
        );
        return rollback(
            ops,
            store,
            &checked_home,
            &launcher,
            None,
            preserved_trampoline,
            autostart_was_on,
            fence_token,
            true,
            Some(ready_status),
            TakeoverStep::InstallTrampoline,
            Some(TakeoverFailureReason::PointerWriteFailed),
            timeouts,
            log,
            &on_progress,
        )
        .await;
    }

    let backup_dir: Option<PathBuf> = if let Some(ref tramp_path) = preserved_trampoline_path {
        // State A re-take-over: trampoline is already installed; NEVER write or
        // touch the launcher or its backup. Verify the installed trampoline works
        // against the freshly published pointer before recording completion.
        if !ops.is_trampoline_installed(tramp_path).await
            || !ops.verify_installed_trampoline(tramp_path, &checked_home).await
        {
            log.record(
                "migration.step",
                &[
                    ("step", TakeoverStep::InstallTrampoline.as_str().into()),
                    ("outcome", "smoke_failed".into()),
                ],
            );
            return rollback(
                ops,
                store,
                &checked_home,
                &launcher,
                None,
                preserved_trampoline,
                autostart_was_on,
                fence_token,
                true,
                Some(ready_status),
                TakeoverStep::InstallTrampoline,
                Some(TakeoverFailureReason::TrampolineInstallFailed),
                timeouts,
                log,
                &on_progress,
            )
            .await;
        }
        None
    } else {
        if let Some(planned_backup) = ops.planned_trampoline_backup_dir(&launcher) {
            if !store.mark_trampoline_backup(&checked_home, planned_backup) {
                log.record(
                    "migration.step",
                    &[
                        ("step", TakeoverStep::InstallTrampoline.as_str().into()),
                        ("outcome", "journal_failed".into()),
                    ],
                );
                return rollback(
                    ops,
                    store,
                    &checked_home,
                    &launcher,
                    None,
                    preserved_trampoline,
                    autostart_was_on,
                    fence_token,
                    true,
                    Some(ready_status),
                    TakeoverStep::InstallTrampoline,
                    Some(TakeoverFailureReason::StoreWriteFailed),
                    timeouts,
                    log,
                    &on_progress,
                )
                .await;
            }
        }

        let backup_dir = match ops.install_trampoline(&checked_home, &launcher).await {
            Ok(backup_dir) => backup_dir,
            Err(reason) => {
                log.record(
                    "migration.step",
                    &[
                        ("step", TakeoverStep::InstallTrampoline.as_str().into()),
                        ("outcome", "failed".into()),
                    ],
                );
                let planned = ops.planned_trampoline_backup_dir(&launcher);
                return rollback(
                    ops,
                    store,
                    &checked_home,
                    &launcher,
                    planned.as_deref(),
                    preserved_trampoline,
                    autostart_was_on,
                    fence_token,
                    true,
                    Some(ready_status),
                    TakeoverStep::InstallTrampoline,
                    Some(reason),
                    timeouts,
                    log,
                    &on_progress,
                )
                .await;
            }
        };

        // Smoke-test the newly installed trampoline with a harmless `--version`
        // invocation BEFORE recording take-over completion (B4).
        if !ops.verify_installed_trampoline(&launcher, &checked_home).await {
            log.record(
                "migration.step",
                &[
                    ("step", TakeoverStep::InstallTrampoline.as_str().into()),
                    ("outcome", "smoke_failed".into()),
                ],
            );
            return rollback(
                ops,
                store,
                &checked_home,
                &launcher,
                Some(backup_dir.as_path()),
                preserved_trampoline,
                autostart_was_on,
                fence_token,
                true,
                Some(ready_status),
                TakeoverStep::InstallTrampoline,
                Some(TakeoverFailureReason::TrampolineInstallFailed),
                timeouts,
                log,
                &on_progress,
            )
            .await;
        }
        Some(backup_dir)
    };
    log.record(
        "migration.step",
        &[
            ("step", TakeoverStep::InstallTrampoline.as_str().into()),
            ("outcome", "ok".into()),
        ],
    );

    // 11. Persist per-home completion record (cloning `launcher` and
    //     `backup_dir` so rollback restores the original script launcher BEFORE
    //     restarting the script service if persistence fails!).
    let recorded = if preserved_trampoline_path.is_some() {
        store.record_completed_preserving_trampoline(&checked_home, autostart_was_on)
    } else {
        store.record_completed(&checked_home, launcher.clone(), backup_dir.clone(), autostart_was_on)
    };
    if !recorded {
        log.record(
            "migration.step",
            &[
                ("step", TakeoverStep::RecordCompleted.as_str().into()),
                ("outcome", "failed".into()),
            ],
        );
        return rollback(
            ops,
            store,
            &checked_home,
            &launcher,
            backup_dir.as_deref(),
            preserved_trampoline,
            autostart_was_on,
            fence_token,
            true,
            Some(ready_status),
            TakeoverStep::RecordCompleted,
            Some(TakeoverFailureReason::StoreWriteFailed),
            timeouts,
            log,
            &on_progress,
        )
        .await;
    }

    log.record(
        "migration.completed",
        &[("runtime_id", runtime_id.unwrap_or_else(|| "none".into()))],
    );

    let ready_origin = if ready_status.origin.is_empty() {
        origin.as_str().to_owned()
    } else {
        ready_status.origin.clone()
    };
    (TakeoverOutcome::Succeeded { origin: ready_origin }, Some(ready_status))
}

/// Reconciles a leftover `in_progress` journal entry at Desktop launch (after
/// an interrupted take-over caused by crash, force quit, or OS logout).
///
/// Startup recovery **NEVER stops anything** and **NEVER hands over**:
/// - **(a)** `checked_home`'s service lock is `Held`, origin answers
///   `Presence::Mine { ready: true }`, AND `journal.attempted_runtime_id`
///   matches THIS build's bundled runtime id -> take-over completed; record
///   completion and clear the journal.
/// - **(b)** `checked_home`'s service lock is `Held` AND origin answers
///   `Presence::Unmanaged` -> script service is running; if `autostart_was_on`,
///   re-verify `journal.launcher` and reconcile autostart, then clear journal.
/// - **(c)** `checked_home` is proved empty (`LockState::Free` AND
///   `Presence::Absent`) -> re-verify `journal.launcher`, start it on
///   `checked_home`, wait for `Presence::Unmanaged` + `LockState::Held`,
///   reconcile autostart iff `autostart_was_on`, and clear journal.
/// - **(d)** Anything else (unknown lock, unproved identity, different build's
///   runtime, failed launcher re-verification, failed start/ready/autostart) ->
///   do NOTHING destructive, preserve the journal, and return
///   [`JournalRecoveryOutcome::RollbackIncomplete`] so Desktop arms the `#5882`
///   external fence instead of falling into `Launch`.
pub async fn recover_pending_journal<O: TakeoverOps>(
    ops: &O,
    store: &MigrationStore,
    checked_home: &Path,
    journal: &InProgressTakeoverJournal,
    log: &BootstrapLog,
    timeouts: TakeoverTimeouts,
) -> JournalRecoveryOutcome {
    if !ops.is_supported_platform() {
        log.record(
            "migration.journal_recovery",
            &[("outcome", "refused_unsupported_platform".into())],
        );
        return JournalRecoveryOutcome::RollbackIncomplete;
    }
    let lock_state = ops.service_lock_state(checked_home).await;
    let bundled_presence = ops.probe_bundled_presence().await;

    // (a) Proved completed on THIS build's bundled Runtime for THIS home.
    if lock_state == LockState::Held && matches!(bundled_presence, Presence::Mine { ready: true }) {
        let current_id = ops.expected_bundled_runtime_id().await;
        let id_matches = match (journal.attempted_runtime_id.as_deref(), current_id.as_deref()) {
            (Some(recorded), Some(current)) => recorded == current,
            _ => false,
        };
        if id_matches && ops.verify_origin_owned_by_home(checked_home).await {
            // Require pointer publication AND verified/finished trampoline
            // installation before declaring take-over complete and clearing the
            // journal (a crash right after start_bundled may have preceded
            // install_trampoline).
            if !ops.publish_current_runtime_pointer().await {
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "incomplete_pointer_write".into())],
                );
                return JournalRecoveryOutcome::RollbackIncomplete;
            }
            if let Some(ref tramp_path) = journal.preserved_trampoline_path {
                if !ops.is_trampoline_installed(tramp_path).await
                    || !ops.verify_installed_trampoline(tramp_path, checked_home).await
                {
                    log.record(
                        "migration.journal_recovery",
                        &[("outcome", "incomplete_trampoline_smoke".into())],
                    );
                    return JournalRecoveryOutcome::RollbackIncomplete;
                }
                if store.record_completed_preserving_trampoline(checked_home, journal.autostart_was_on) {
                    log.record(
                        "migration.journal_recovery",
                        &[("outcome", "completed_already_running".into())],
                    );
                    return JournalRecoveryOutcome::CompletedAlreadyRunning;
                }
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "record_completed_failed".into())],
                );
                return JournalRecoveryOutcome::RollbackIncomplete;
            }
            let (backup_dir, installed_now) = match ops
                .reconcile_trampoline_on_mine_recovery(&journal.launcher, journal.trampoline_backup_dir.as_deref())
                .await
            {
                crate::trampoline::TrampolineRecoveryState::Installed => {
                    // Only record a backup path that actually exists on disk (S1).
                    let existing = match journal.trampoline_backup_dir.as_deref() {
                        Some(dir) if ops.trampoline_backup_exists(dir).await => Some(dir.to_path_buf()),
                        _ => None,
                    };
                    (existing, false)
                }
                crate::trampoline::TrampolineRecoveryState::NeedsInstall => {
                    if !ops.verify_recorded_launcher(checked_home, &journal.launcher).await {
                        log.record(
                            "migration.journal_recovery",
                            &[("outcome", "incomplete_launcher_drift".into())],
                        );
                        return JournalRecoveryOutcome::RollbackIncomplete;
                    }
                    if let Some(planned) = ops.planned_trampoline_backup_dir(&journal.launcher) {
                        if !store.mark_trampoline_backup(checked_home, planned) {
                            log.record(
                                "migration.journal_recovery",
                                &[("outcome", "incomplete_trampoline_journal".into())],
                            );
                            return JournalRecoveryOutcome::RollbackIncomplete;
                        }
                    }
                    match ops.install_trampoline(checked_home, &journal.launcher).await {
                        Ok(dir) => (Some(dir), true),
                        Err(_) => {
                            log.record(
                                "migration.journal_recovery",
                                &[("outcome", "incomplete_trampoline_install".into())],
                            );
                            return JournalRecoveryOutcome::RollbackIncomplete;
                        }
                    }
                }
                crate::trampoline::TrampolineRecoveryState::Incomplete => {
                    log.record(
                        "migration.journal_recovery",
                        &[("outcome", "incomplete_trampoline_state".into())],
                    );
                    return JournalRecoveryOutcome::RollbackIncomplete;
                }
            };
            if !ops.verify_installed_trampoline(&journal.launcher, checked_home).await {
                // If THIS recovery call just swapped in the trampoline and its
                // smoke check failed, restore the backup so we leave the
                // original script launcher intact instead of a broken shim (N2).
                if installed_now {
                    if let Some(ref dir) = backup_dir {
                        let _ = ops.restore_trampoline_backup(&journal.launcher, dir).await;
                    }
                }
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "incomplete_trampoline_smoke".into())],
                );
                return JournalRecoveryOutcome::RollbackIncomplete;
            }
            if store.record_completed(
                checked_home,
                journal.launcher.clone(),
                backup_dir,
                journal.autostart_was_on,
            ) {
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "completed_already_running".into())],
                );
                return JournalRecoveryOutcome::CompletedAlreadyRunning;
            }
            log.record(
                "migration.journal_recovery",
                &[("outcome", "record_completed_failed".into())],
            );
            return JournalRecoveryOutcome::RollbackIncomplete;
        }
        log.record(
            "migration.journal_recovery",
            &[("outcome", "incomplete_identity_mismatch".into())],
        );
        return JournalRecoveryOutcome::RollbackIncomplete;
    }

    // (b) Script service appears to be serving THIS home (`LockState::Held` +
    //     `Presence::Unmanaged`).
    //     S3: If `stop_dispatched_at` is set within the stop verb's maximum
    //     lifetime (`external_verb_timeout + stop_settle_margin`), an orphaned
    //     `vibe stop` child from before the crash may STILL be about to kill
    //     this service. Wait (bounded) until the settle window expires or the
    //     lock releases — NEVER clear the journal early!
    let mut lock_state = lock_state;
    let mut bundled_presence = bundled_presence;
    if lock_state == LockState::Held && bundled_presence == Presence::Unmanaged {
        if let Some(ref dispatched_at) = journal.stop_dispatched_at {
            let remaining_settle = remaining_stop_settle_duration(dispatched_at, timeouts.stop_settle_window());
            if !remaining_settle.is_zero() {
                let deadline = Instant::now() + remaining_settle;
                loop {
                    let now = Instant::now();
                    if now >= deadline {
                        break;
                    }
                    sleep(timeouts.poll_interval.min(deadline - now)).await;
                    bundled_presence = ops.probe_bundled_presence().await;
                    lock_state = ops.service_lock_state(checked_home).await;
                    // Keep waiting while the surviving stop is mid-teardown
                    // (e.g. listener closed just before service.lock released)
                    // until EITHER lock_state == Free && Absent OR deadline expires.
                    if lock_state == LockState::Free && bundled_presence == Presence::Absent {
                        break;
                    }
                    if lock_state != LockState::Held && bundled_presence != Presence::Unmanaged {
                        break;
                    }
                }
            }
        }
    }

    // Re-check (b) after any S3 settle wait: only clear if STILL Held + Unmanaged
    // AND the live listener at `origin` is affirmatively proved to belong to
    // `checked_home`'s lock holder (S2b). Otherwise keep journal and route as case (d).
    if lock_state == LockState::Held && bundled_presence == Presence::Unmanaged {
        if !ops.verify_origin_owned_by_home(checked_home).await {
            log.record(
                "migration.journal_recovery",
                &[("outcome", "incomplete_origin_mismatch".into())],
            );
            return JournalRecoveryOutcome::RollbackIncomplete;
        }
        if let Some(ref backup_dir) = journal.trampoline_backup_dir {
            if !ops.restore_trampoline_backup(&journal.launcher, backup_dir).await {
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "incomplete_trampoline_restore".into())],
                );
                return JournalRecoveryOutcome::RollbackIncomplete;
            }
        }
        let autostart_restored = if journal.autostart_was_on {
            if !verify_journal_launcher(ops, checked_home, journal).await {
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "incomplete_launcher_drift".into())],
                );
                return JournalRecoveryOutcome::RollbackIncomplete;
            }
            reconcile_autostart_restored(ops, &journal.launcher, checked_home).await
        } else {
            true
        };
        if autostart_restored && store.record_rolled_back(checked_home) {
            log.record(
                "migration.journal_recovery",
                &[
                    ("outcome", "rolled_back".into()),
                    ("autostart_restored", autostart_restored.to_string()),
                ],
            );
            return JournalRecoveryOutcome::RolledBack;
        }
        log.record(
            "migration.journal_recovery",
            &[
                ("outcome", "incomplete".into()),
                ("autostart_restored", autostart_restored.to_string()),
            ],
        );
        return JournalRecoveryOutcome::RollbackIncomplete;
    }

    // (c) Home is proved empty (`LockState::Free` AND `Presence::Absent`):
    //     restore any trampoline backup first, then re-verify launcher strictly.
    if lock_state == LockState::Free && bundled_presence == Presence::Absent {
        if let Some(ref backup_dir) = journal.trampoline_backup_dir {
            if !ops.restore_trampoline_backup(&journal.launcher, backup_dir).await {
                log.record(
                    "migration.journal_recovery",
                    &[("outcome", "incomplete_trampoline_restore".into())],
                );
                return JournalRecoveryOutcome::RollbackIncomplete;
            }
        }
        if !verify_journal_launcher(ops, checked_home, journal).await {
            log.record(
                "migration.journal_recovery",
                &[("outcome", "incomplete_launcher_drift".into())],
            );
            return JournalRecoveryOutcome::RollbackIncomplete;
        }
        let service_restored = ops.start_script(&journal.launcher, checked_home).await.is_ok()
            && wait_for_unmanaged_ready(ops, checked_home, timeouts).await;
        if !service_restored {
            log.record(
                "migration.journal_recovery",
                &[("outcome", "incomplete_script_restart".into())],
            );
            return JournalRecoveryOutcome::RollbackIncomplete;
        }
        let autostart_restored = if journal.autostart_was_on {
            reconcile_autostart_restored(ops, &journal.launcher, checked_home).await
        } else {
            true
        };
        if autostart_restored && store.record_rolled_back(checked_home) {
            log.record(
                "migration.journal_recovery",
                &[
                    ("outcome", "rolled_back".into()),
                    ("autostart_restored", autostart_restored.to_string()),
                ],
            );
            return JournalRecoveryOutcome::RolledBack;
        }
        log.record(
            "migration.journal_recovery",
            &[
                ("outcome", "incomplete".into()),
                ("autostart_restored", autostart_restored.to_string()),
            ],
        );
        return JournalRecoveryOutcome::RollbackIncomplete;
    }

    // (d) Anything else (LockState::Unknown, foreign/migrating/starting/stale
    //     port): do NOTHING destructive and preserve the journal.
    log.record(
        "migration.journal_recovery",
        &[("outcome", "incomplete_unproved_state".into())],
    );
    JournalRecoveryOutcome::RollbackIncomplete
}

async fn verify_journal_launcher<O: TakeoverOps>(
    ops: &O,
    checked_home: &Path,
    journal: &InProgressTakeoverJournal,
) -> bool {
    if journal.preserved_trampoline_path.is_some() {
        ops.verify_recorded_re_takeover_launcher(checked_home, &journal.launcher)
            .await
    } else {
        ops.verify_recorded_launcher(checked_home, &journal.launcher).await
    }
}

async fn reconcile_autostart_restored<O: TakeoverOps>(ops: &O, launcher: &Path, checked_home: &Path) -> bool {
    if ops.autostart_state(launcher, checked_home).await == AutostartState::Enabled {
        return true;
    }
    if !ops.autostart_on(launcher, checked_home).await.is_ok() {
        return false;
    }
    ops.autostart_state(launcher, checked_home).await == AutostartState::Enabled
}

#[allow(clippy::too_many_arguments)]
async fn rollback<O: TakeoverOps>(
    ops: &O,
    store: &MigrationStore,
    checked_home: &Path,
    launcher: &Path,
    trampoline_backup_dir: Option<&Path>,
    preserved_trampoline: bool,
    autostart_was_on: bool,
    fence_token: Option<ExternalFenceToken>,
    stop_bundled: bool,
    bundled_ready: Option<BootstrapStatus>,
    failed_step: TakeoverStep,
    reason: Option<TakeoverFailureReason>,
    timeouts: TakeoverTimeouts,
    log: &BootstrapLog,
    on_progress: &(impl Fn(TakeoverProgressStep) + Send + Sync),
) -> (TakeoverOutcome, Option<BootstrapStatus>) {
    on_progress(TakeoverProgressStep::RollingBack);

    // 0. If the stable script launcher was replaced (or partially replaced) by
    //    Desktop's trampoline, restore AND re-verify the original launcher FIRST
    //    while any healthy bundled Runtime is still untouched. If restoration or
    //    verification fails, NEVER tear down a healthy bundled Runtime or invoke
    //    an unverified launcher (B3, GPT #2/#6).
    let trampoline_restored = match trampoline_backup_dir {
        Some(backup_dir) => ops.restore_trampoline_backup(launcher, backup_dir).await,
        None => true,
    };
    let launcher_verified = trampoline_restored
        && if preserved_trampoline {
            ops.verify_recorded_re_takeover_launcher(checked_home, launcher).await
        } else {
            ops.verify_recorded_launcher(checked_home, launcher).await
        };
    if !launcher_verified {
        // N1: If our healthy bundled Runtime is preserved (`bundled_ready` is
        // `Some`), leave the `#5882` external fence OFF so Desktop continues
        // serving `Presence::Mine` cleanly instead of triggering a fenced
        // `Recovery` cycle (`RuntimeOwnershipLost`). Only restore the external
        // fence when no healthy bundled Runtime is serving.
        if bundled_ready.is_none() {
            if let Some(token) = fence_token {
                ops.restore_external_fence(token);
            }
        }
        log.record(
            "migration.rollback",
            &[
                ("step", failed_step.as_str().into()),
                ("outcome", "incomplete".into()),
                (
                    "reason",
                    if !trampoline_restored {
                        TakeoverFailureReason::TrampolineInstallFailed.as_str()
                    } else {
                        TakeoverFailureReason::TargetChanged.as_str()
                    }
                    .into(),
                ),
            ],
        );
        return (
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step,
                reason: reason.or(Some(if !trampoline_restored {
                    TakeoverFailureReason::TrampolineInstallFailed
                } else {
                    TakeoverFailureReason::TargetChanged
                })),
                unrecovered_kind: None,
            },
            bundled_ready,
        );
    }

    // 1. Only AFTER the original script launcher is verified back on disk,
    //    settle/stop any spawned bundled Runtime and prove release BEFORE
    //    restarting anything.
    let mut bundled_reconciled = true;
    if stop_bundled {
        let stopped = ops
            .stop_bundled_for_rollback(checked_home, timeouts.bundled_settle_timeout)
            .await;
        let released = stopped && wait_for_release(ops, checked_home, timeouts).await;
        bundled_reconciled = released;
    }

    if let Some(token) = fence_token {
        ops.restore_external_fence(token);
    }

    if !bundled_reconciled {
        log.record(
            "migration.rollback",
            &[
                ("step", failed_step.as_str().into()),
                ("outcome", "incomplete".into()),
                ("reason", TakeoverFailureReason::BundledRollbackFailed.as_str().into()),
            ],
        );
        return (
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step,
                reason: Some(TakeoverFailureReason::BundledRollbackFailed),
                unrecovered_kind: None,
            },
            None,
        );
    }

    // 2. Determine whether THIS home's script service is still serving, or
    //    whether we must prove release before running ANY start (including
    //    `autostart_on`, which carries `RunAtLoad=true` on macOS).
    let already_serving = ops.service_lock_state(checked_home).await == LockState::Held
        && ops.probe_presence().await == Presence::Unmanaged;
    let service_restored = if already_serving {
        true
    } else if wait_for_release(ops, checked_home, timeouts).await {
        let started = ops.start_script(launcher, checked_home).await;
        started.is_ok() && wait_for_unmanaged_ready(ops, checked_home, timeouts).await
    } else {
        // Release is UNPROVED (e.g. LockState::Unknown or still held by an
        // unverified process): do NOT start_script or autostart_on!
        log.record(
            "migration.rollback",
            &[
                ("step", failed_step.as_str().into()),
                ("outcome", "incomplete".into()),
                ("reason", TakeoverFailureReason::ReleaseTimedOut.as_str().into()),
            ],
        );
        return (
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step,
                reason: reason.or(Some(TakeoverFailureReason::ReleaseTimedOut)),
                unrecovered_kind: None,
            },
            None,
        );
    };

    // 3. Re-adopt the verified Unmanaged service into RuntimeHost so
    //    is_serving() stays true immediately without a 3-miss flash.
    let adoption_restored = if service_restored {
        ops.restore_external_adoption().await
    } else {
        false
    };

    // 4. Re-enable and VERIFY autostart iff it was on before take-over AND the
    //    script service is safely restored (never trigger RunAtLoad while release
    //    or service state is uncertain).
    let autostart_restored = if autostart_was_on {
        if service_restored {
            reconcile_autostart_restored(ops, launcher, checked_home).await
        } else {
            false
        }
    } else {
        true
    };

    // 5. Clear the journal ONLY when ALL checks (service + adoption + autostart)
    //    succeeded (preserve pending journal if any restoration check failed).
    let all_restored = service_restored && adoption_restored && autostart_restored;
    let journal_cleared = if all_restored {
        store.record_rolled_back(checked_home)
    } else {
        false
    };

    let restored = all_restored && journal_cleared;
    log.record(
        "migration.rollback",
        &[
            ("step", failed_step.as_str().into()),
            ("outcome", if restored { "restored" } else { "incomplete" }.into()),
            ("autostart_restored", autostart_restored.to_string()),
        ],
    );

    let outcome = if restored {
        TakeoverOutcome::FailedRestored { failed_step, reason }
    } else {
        TakeoverOutcome::FailedRestoreIncomplete {
            failed_step,
            reason,
            unrecovered_kind: None,
        }
    };
    (outcome, None)
}

async fn wait_for_release<O: TakeoverOps>(ops: &O, checked_home: &Path, timeouts: TakeoverTimeouts) -> bool {
    let deadline = Instant::now() + timeouts.release_timeout;
    loop {
        let lock_state = ops.service_lock_state(checked_home).await;
        let presence = ops.probe_presence().await;
        if lock_state == LockState::Free && presence == Presence::Absent {
            return true;
        }
        let now = Instant::now();
        if now >= deadline {
            return false;
        }
        sleep(timeouts.poll_interval.min(deadline - now)).await;
    }
}

async fn wait_for_unmanaged_ready<O: TakeoverOps>(ops: &O, checked_home: &Path, timeouts: TakeoverTimeouts) -> bool {
    let deadline = Instant::now() + timeouts.rollback_ready_timeout;
    loop {
        if ops.service_lock_state(checked_home).await == LockState::Held
            && ops.probe_presence().await == Presence::Unmanaged
        {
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
    bound_home: Option<PathBuf>,
    http: reqwest::Client,
    external_verb_timeout: Duration,
    platform_supported: bool,
}

impl HostTakeoverOps {
    pub fn new(
        host: Arc<RuntimeHost>,
        origin: LoopbackOrigin,
        bound_home: Option<PathBuf>,
    ) -> Result<Self, reqwest::Error> {
        let http = reqwest::Client::builder()
            .timeout(Duration::from_secs(5))
            .redirect(reqwest::redirect::Policy::none())
            .no_proxy()
            .build()?;
        Ok(Self {
            host,
            origin,
            bound_home,
            http,
            external_verb_timeout: DEFAULT_EXTERNAL_VERB_TIMEOUT,
            platform_supported: is_takeover_supported_platform(),
        })
    }

    #[cfg(test)]
    pub(crate) fn with_platform_supported(mut self, supported: bool) -> Self {
        self.platform_supported = supported;
        self
    }

    /// Creates a `HostTakeoverOps` for startup crash-journal recovery using the
    /// persisted origin (or config-derived origin hint for `checked_home`).
    pub fn for_journal_recovery(
        host: Arc<RuntimeHost>,
        checked_home: &Path,
        journal: &InProgressTakeoverJournal,
    ) -> Option<Self> {
        let origin = journal
            .origin
            .as_deref()
            .and_then(|raw| LoopbackOrigin::parse(raw).ok())
            .or_else(|| origin_hint_for_home(checked_home))?;
        Self::new(host, origin, Some(checked_home.to_path_buf())).ok()
    }

    async fn verify_recorded_inner(&self, checked_home: &Path, recorded: &Path, require_stable: bool) -> bool {
        let avibe_home = checked_home.to_path_buf();
        let private_install_root = self.host.private_install_root().unwrap_or_default();
        let recorded_owned = recorded.to_path_buf();
        tokio::task::spawn_blocking(move || {
            if require_stable {
                verify_single_recorded_launcher(&avibe_home, &private_install_root, &recorded_owned, cfg!(windows))
            } else {
                verify_single_recorded_re_takeover_launcher(
                    &avibe_home,
                    &private_install_root,
                    &recorded_owned,
                    cfg!(windows),
                )
            }
        })
        .await
        .unwrap_or(false)
    }
}

#[async_trait]
impl TakeoverOps for HostTakeoverOps {
    fn is_supported_platform(&self) -> bool {
        self.platform_supported
    }

    fn origin(&self) -> LoopbackOrigin {
        self.origin.clone()
    }

    fn bound_avibe_home(&self) -> Option<PathBuf> {
        self.bound_home.clone()
    }

    fn has_bundled_runtime(&self) -> bool {
        self.host.has_bundled_runtime()
    }

    fn bundled_runtime_version(&self) -> Option<String> {
        self.host.bundled_runtime_version()
    }

    async fn expected_bundled_runtime_id(&self) -> Option<String> {
        self.host.expected_bundled_runtime_id().await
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

    async fn check_database_revision(&self, checked_home: &Path) -> DatabaseRevisionCheck {
        self.host.check_bundled_database_compatibility(checked_home).await
    }

    async fn verify_recorded_launcher(&self, checked_home: &Path, recorded: &Path) -> bool {
        self.verify_recorded_inner(checked_home, recorded, true).await
    }

    async fn verify_recorded_re_takeover_launcher(&self, checked_home: &Path, recorded: &Path) -> bool {
        self.verify_recorded_inner(checked_home, recorded, false).await
    }

    async fn resolve_verified_script_launcher(
        &self,
        checked_home: &Path,
    ) -> Result<PathBuf, LauncherVerificationError> {
        let avibe_home = checked_home.to_path_buf();
        let private_install_root = self.host.private_install_root().unwrap_or_default();
        tokio::task::spawn_blocking(move || {
            discover_verified_script_launcher(&build_host_discovery_context(avibe_home, private_install_root))
        })
        .await
        .unwrap_or(Err(LauncherVerificationError::LauncherUnverified))
    }

    async fn resolve_verified_takeover_launcher(
        &self,
        checked_home: &Path,
        existing_record: Option<&HomeMigrationRecord>,
    ) -> Result<ResolvedTakeoverLauncher, LauncherVerificationError> {
        let avibe_home = checked_home.to_path_buf();
        let private_install_root = self.host.private_install_root().unwrap_or_default();
        let existing_owned = existing_record.cloned();
        tokio::task::spawn_blocking(move || {
            let cmd = read_running_service_command(&avibe_home);
            let ctx = build_host_discovery_context(avibe_home, private_install_root);
            discover_verified_takeover_launcher(&ctx, existing_owned.as_ref(), cmd.as_deref())
        })
        .await
        .unwrap_or(Err(LauncherVerificationError::LauncherUnverified))
    }

    async fn autostart_state(&self, launcher: &Path, checked_home: &Path) -> AutostartState {
        #[cfg(target_os = "macos")]
        {
            query_macos_autostart_state(
                launcher.to_path_buf(),
                checked_home.to_path_buf(),
                self.external_verb_timeout,
            )
            .await
        }
        #[cfg(not(target_os = "macos"))]
        {
            let _ = (launcher, checked_home);
            AutostartState::Disabled
        }
    }

    async fn autostart_off(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
        run_external_cli_verb(
            launcher.to_path_buf(),
            checked_home.to_path_buf(),
            &["autostart", "off"],
            false,
            self.external_verb_timeout,
        )
        .await
    }

    async fn autostart_on(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
        run_external_cli_verb(
            launcher.to_path_buf(),
            checked_home.to_path_buf(),
            &["autostart", "on"],
            false,
            self.external_verb_timeout,
        )
        .await
    }

    async fn stop_script(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
        run_external_cli_verb(
            launcher.to_path_buf(),
            checked_home.to_path_buf(),
            &["stop"],
            false,
            self.external_verb_timeout,
        )
        .await
    }

    async fn start_script(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
        let outcome = run_external_cli_verb(
            launcher.to_path_buf(),
            checked_home.to_path_buf(),
            &["start", "--no-open-browser"],
            true,
            self.external_verb_timeout,
        )
        .await;
        if outcome == ExternalVerbOutcome::ExitedNonZero {
            // An older generation deliberately started with `--allow-downgrade`
            // refuses plain `vibe start` with exit 1; retry once with
            // `--allow-downgrade` so rollback and journal recovery restore the
            // exact verified generation that was running before take-over.
            return run_external_cli_verb(
                launcher.to_path_buf(),
                checked_home.to_path_buf(),
                &["start", "--no-open-browser", "--allow-downgrade"],
                true,
                self.external_verb_timeout,
            )
            .await;
        }
        outcome
    }

    async fn service_lock_state(&self, checked_home: &Path) -> LockState {
        let lock_path = checked_home.join("runtime").join("service.lock");
        tokio::task::spawn_blocking(move || probe_service_lock_state(&lock_path))
            .await
            .unwrap_or(LockState::Unknown)
    }

    async fn verify_origin_owned_by_home(&self, checked_home: &Path) -> bool {
        self.host.verify_origin_owned_by_home(checked_home, &self.origin).await
    }

    async fn probe_presence(&self) -> Presence {
        self.host.probe_origin_presence(&self.origin).await
    }

    async fn probe_bundled_presence(&self) -> Presence {
        self.host.probe_bundled_presence(&self.origin).await
    }

    fn clear_external_fence(&self) -> Option<ExternalFenceToken> {
        self.host.take_external_fence_for_takeover()
    }

    fn restore_external_fence(&self, token: ExternalFenceToken) {
        self.host.restore_external_fence(token);
    }

    async fn restore_external_adoption(&self) -> bool {
        self.host.restore_external_adoption_after_rollback(&self.origin).await
    }

    async fn start_bundled(&self, checked_home: &Path) -> BundledStartResult {
        self.host.start_bundled_for_takeover(&self.origin, checked_home).await
    }

    async fn stop_bundled_for_rollback(&self, checked_home: &Path, settle_timeout: Duration) -> bool {
        self.host
            .stop_bundled_for_takeover_rollback(&self.origin, checked_home, settle_timeout)
            .await
    }

    async fn publish_current_runtime_pointer(&self) -> bool {
        self.host.publish_current_runtime_pointer().await
    }

    fn planned_trampoline_backup_dir(&self, launcher: &Path) -> Option<PathBuf> {
        let install_root = self.host.private_install_root()?;
        let backup_root = crate::trampoline::backup_root_for_install_root(&install_root)?;
        Some(crate::trampoline::backup_dir_for_launcher(&backup_root, launcher))
    }

    async fn is_trampoline_installed(&self, launcher: &Path) -> bool {
        let launcher_owned = launcher.to_path_buf();
        tokio::task::spawn_blocking(move || {
            let Some(installed) = crate::trampoline::installed_trampoline_path_for(&launcher_owned, cfg!(windows))
            else {
                return false;
            };
            if cfg!(windows) {
                fs::symlink_metadata(&launcher_owned).is_err()
                    && crate::trampoline::is_desktop_trampoline_file(&installed)
            } else {
                crate::trampoline::is_desktop_trampoline_file(&installed)
            }
        })
        .await
        .unwrap_or(false)
    }

    async fn trampoline_backup_exists(&self, backup_dir: &Path) -> bool {
        let backup_owned = backup_dir.to_path_buf();
        tokio::task::spawn_blocking(move || crate::trampoline::trampoline_backup_exists(&backup_owned))
            .await
            .unwrap_or(false)
    }

    async fn install_trampoline(&self, checked_home: &Path, launcher: &Path) -> Result<PathBuf, TakeoverFailureReason> {
        if !self.is_supported_platform() {
            return Err(TakeoverFailureReason::TrampolineInstallFailed);
        }
        let Some(install_root) = self.host.private_install_root() else {
            return Err(TakeoverFailureReason::BundledUnavailable);
        };
        let Some(pointer_path) = crate::trampoline::pointer_path_for_install_root(&install_root) else {
            return Err(TakeoverFailureReason::PointerWriteFailed);
        };
        let Some(backup_root) = crate::trampoline::backup_root_for_install_root(&install_root) else {
            return Err(TakeoverFailureReason::TrampolineInstallFailed);
        };
        let avibe_home = checked_home.to_path_buf();
        let launcher_owned = launcher.to_path_buf();
        tokio::task::spawn_blocking(move || {
            // Re-verify the original script launcher immediately before backing
            // it up and replacing it (GPT #7).
            if !verify_single_recorded_launcher(&avibe_home, &install_root, &launcher_owned, cfg!(windows)) {
                return Err(crate::trampoline::TrampolineError::InstallFailed);
            }
            crate::trampoline::backup_and_install_trampoline(&launcher_owned, &pointer_path, &backup_root)
        })
        .await
        .map_err(|_| TakeoverFailureReason::TrampolineInstallFailed)?
        .map_err(|_| TakeoverFailureReason::TrampolineInstallFailed)
    }

    async fn verify_installed_trampoline(&self, launcher: &Path, checked_home: &Path) -> bool {
        let launcher_owned = launcher.to_path_buf();
        let home_owned = checked_home.to_path_buf();
        let timeout = self.external_verb_timeout;
        let expected_version = self
            .host
            .private_install_root()
            .and_then(|root| crate::trampoline::pointer_path_for_install_root(&root))
            .and_then(|ptr| crate::trampoline::read_current_runtime_pointer(&ptr))
            .map(|p| p.runtime_version)
            .or_else(|| self.host.bundled_runtime_version());
        tokio::task::spawn_blocking(move || {
            let mut command = if cfg!(windows) {
                let Some(cmd_path) = crate::trampoline::windows_trampoline_sibling_path(&launcher_owned) else {
                    return false;
                };
                // Invoke `.cmd` directly via std::process::Command (Rust 1.77.2+ safely
                // wraps `.cmd`/`.bat` arguments even when the path contains spaces and
                // special characters like `(` `)` `&`).
                let mut cmd = Command::new(&cmd_path);
                cmd.args(["version", "--json"]);
                cmd
            } else {
                let mut cmd = Command::new(&launcher_owned);
                cmd.args(["version", "--json"]);
                cmd
            };
            apply_clean_external_env(&mut command, std::env::vars_os());
            command
                .env(AVIBE_HOME_ENV, &home_owned)
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::null());
            #[cfg(windows)]
            {
                use std::os::windows::process::CommandExt;
                command.creation_flags(CREATE_NO_WINDOW);
            }
            match run_bounded_process(command, timeout, MAX_METADATA_BYTES) {
                BoundedProcessResult::Exited { code: Some(0), stdout } => {
                    let Ok(value) = serde_json::from_slice::<serde_json::Value>(&stdout) else {
                        return false;
                    };
                    let Some(actual) = value.get("version").and_then(|v| v.as_str()).map(str::trim) else {
                        return false;
                    };
                    if actual.is_empty() {
                        return false;
                    }
                    match expected_version.as_deref().map(str::trim) {
                        Some(expected) if !expected.is_empty() => {
                            if actual == expected {
                                true
                            } else {
                                matches!(
                                    (normalize_to_pep440(actual), normalize_to_pep440(expected)),
                                    (Some(a), Some(e)) if a == e
                                )
                            }
                        }
                        _ => true,
                    }
                }
                BoundedProcessResult::Exited { .. }
                | BoundedProcessResult::TimedOut
                | BoundedProcessResult::SpawnFailed => false,
            }
        })
        .await
        .unwrap_or(false)
    }

    async fn restore_trampoline_backup(&self, launcher: &Path, backup_dir: &Path) -> bool {
        let launcher_owned = launcher.to_path_buf();
        let backup_owned = backup_dir.to_path_buf();
        tokio::task::spawn_blocking(move || {
            if cfg!(windows) {
                // On Windows, whenever backup metadata was persisted, ALWAYS
                // delegate to the verified backup restore bound to
                // `launcher_owned` so both `vibe.exe` and sibling `vibe.cmd`
                // are checked against recorded hashes/symlink target before
                // writing or deleting anything (GPT Blocking 6).
                if crate::trampoline::trampoline_backup_exists(&backup_owned) {
                    return crate::trampoline::restore_trampoline_from_backup_for_launcher(
                        &backup_owned,
                        Some(&launcher_owned),
                    );
                }
                if crate::trampoline::is_desktop_trampoline(&launcher_owned)
                    || fs::symlink_metadata(&launcher_owned).is_err()
                {
                    return false;
                }
                return !crate::trampoline::has_windows_trampoline_collision(&launcher_owned);
            }
            // POSIX: preserve the non-trampoline guard so a repaired or
            // upgraded launcher installed via `install.sh` is NEVER overwritten
            // by an older backup during rollback or journal recovery (Codex P2 /
            // GPT Blocking 1 / Opus P2). Caller still re-verifies the launcher.
            if !crate::trampoline::is_desktop_trampoline(&launcher_owned)
                && fs::symlink_metadata(&launcher_owned).is_ok()
            {
                return true;
            }
            crate::trampoline::restore_trampoline_from_backup_for_launcher(&backup_owned, Some(&launcher_owned))
        })
        .await
        .unwrap_or(false)
    }

    async fn reconcile_trampoline_on_mine_recovery(
        &self,
        launcher: &Path,
        backup_dir: Option<&Path>,
    ) -> crate::trampoline::TrampolineRecoveryState {
        let launcher_owned = launcher.to_path_buf();
        let backup_owned = backup_dir.map(Path::to_path_buf);
        tokio::task::spawn_blocking(move || {
            crate::trampoline::reconcile_installed_trampoline_on_mine_recovery(
                &launcher_owned,
                backup_owned.as_deref(),
                cfg!(windows),
            )
        })
        .await
        .unwrap_or(crate::trampoline::TrampolineRecoveryState::Incomplete)
    }

    async fn has_valid_trampoline_pointer(&self) -> bool {
        let Some(install_root) = self.host.private_install_root() else {
            return false;
        };
        tokio::task::spawn_blocking(move || {
            let Some(pointer_path) = crate::trampoline::pointer_path_for_install_root(&install_root) else {
                return false;
            };
            crate::trampoline::is_current_runtime_pointer_usable(&pointer_path)
        })
        .await
        .unwrap_or(false)
    }
}

#[cfg(target_os = "macos")]
fn is_default_macos_autostart_home(checked_home: &Path) -> bool {
    let Some(user_home) = user_home_dir() else {
        return false;
    };
    let default_home = user_home.join(".avibe");
    match (normalize_home_path(checked_home), normalize_home_path(&default_home)) {
        (Some(checked), Some(default)) => checked == default,
        _ => false,
    }
}

#[cfg(target_os = "macos")]
async fn query_macos_autostart_state(launcher: PathBuf, checked_home: PathBuf, timeout: Duration) -> AutostartState {
    if !is_default_macos_autostart_home(&checked_home) {
        // `vibe/login_autostart.py` manages only the default `~/.avibe` home
        // (launchd starts without AVIBE_HOME). Never query or alter the default
        // home's LaunchAgent when taking over a custom or standalone legacy home.
        return AutostartState::Disabled;
    }
    tokio::task::spawn_blocking(move || {
        // Ask the script CLI itself (`vibe autostart status --json`) so both
        // plist presence AND launchctl loaded status are verified accurately.
        let mut command = Command::new(&launcher);
        apply_clean_external_env(&mut command, std::env::vars_os());
        command
            .env(AVIBE_HOME_ENV, &checked_home)
            .args(["autostart", "status", "--json"])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        match run_bounded_process(command, timeout, MAX_METADATA_BYTES) {
            BoundedProcessResult::Exited { code: Some(0), stdout } => {
                let Ok(value) = serde_json::from_slice::<serde_json::Value>(&stdout) else {
                    return AutostartState::Unknown;
                };
                match (
                    value.get("enabled").and_then(|v| v.as_bool()),
                    value.get("loaded").and_then(|v| v.as_bool()),
                ) {
                    (Some(true), Some(true)) => AutostartState::Enabled,
                    (Some(false), Some(false)) => AutostartState::Disabled,
                    // Half-state or `loaded: null` (launchctl failed/unanswered):
                    // never fabricate affirmative Enabled/Disabled!
                    _ => AutostartState::Unknown,
                }
            }
            // argparse exits 2 on older CLI builds that lack `autostart status --json`.
            BoundedProcessResult::Exited { code: Some(2), .. } => {
                match macos_autostart_plist_path(user_home_dir().as_deref()) {
                    Some(plist) => match fs::symlink_metadata(&plist) {
                        Err(err) if err.kind() == std::io::ErrorKind::NotFound => AutostartState::Disabled,
                        Ok(_) => AutostartState::Unknown,
                        Err(_) => AutostartState::Unknown,
                    },
                    None => AutostartState::Unknown,
                }
            }
            // Any other non-zero exit, timeout, or spawn failure -> Unknown (fail closed).
            _ => AutostartState::Unknown,
        }
    })
    .await
    .unwrap_or(AutostartState::Unknown)
}

/// Runs one external script CLI verb with a strictly clean environment (every
/// `AVIBE_DESKTOP_*`, `VIBE_SHOW_RUNTIME_NODE_BIN`, and `PYTHON*` removed;
/// never sets `AVIBE_DESKTOP_SHELL=1`), explicitly pinned `AVIBE_HOME`,
/// null stdio (so a descendant holding a pipe open can never block return),
/// and a hard timeout.
async fn run_external_cli_verb(
    launcher: PathBuf,
    checked_home: PathBuf,
    args: &'static [&'static str],
    use_login_path: bool,
    timeout: Duration,
) -> ExternalVerbOutcome {
    tokio::task::spawn_blocking(move || {
        let mut command = Command::new(&launcher);
        apply_clean_external_env(&mut command, std::env::vars_os());
        command.env(AVIBE_HOME_ENV, &checked_home);
        if use_login_path {
            if let LoginPath::Resolved(path) = login_shell_path() {
                command.env("PATH", path);
            }
        }
        command
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        run_bounded_verb(command, timeout)
    })
    .await
    .unwrap_or(ExternalVerbOutcome::SpawnFailed)
}

fn run_bounded_verb(mut command: Command, timeout: Duration) -> ExternalVerbOutcome {
    let Ok(mut child) = command.spawn() else {
        return ExternalVerbOutcome::SpawnFailed;
    };
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return if status.success() {
                    ExternalVerbOutcome::Ok
                } else {
                    ExternalVerbOutcome::ExitedNonZero
                };
            }
            Ok(None) if std::time::Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(25));
            }
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return ExternalVerbOutcome::TimedOut;
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return ExternalVerbOutcome::ExitedNonZero;
            }
        }
    }
}

enum BoundedProcessResult {
    Exited { code: Option<i32>, stdout: Vec<u8> },
    TimedOut,
    SpawnFailed,
}

fn run_bounded_process(mut command: Command, timeout: Duration, max_stdout_bytes: u64) -> BoundedProcessResult {
    let Ok(mut child) = command.spawn() else {
        return BoundedProcessResult::SpawnFailed;
    };
    let Some(stdout) = child.stdout.take() else {
        let _ = child.kill();
        let _ = child.wait();
        return BoundedProcessResult::SpawnFailed;
    };
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stdout.take(max_stdout_bytes).read_to_end(&mut buf);
        let _ = tx.send(buf);
    });
    let deadline = std::time::Instant::now() + timeout;
    let code = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status.code(),
            Ok(None) if std::time::Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(20));
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return BoundedProcessResult::TimedOut;
            }
        }
    };
    // Bounded pipe drain so a descendant holding stdout open never hangs the caller.
    let drain_budget = deadline
        .saturating_duration_since(std::time::Instant::now())
        .min(Duration::from_millis(500));
    match rx.recv_timeout(drain_budget) {
        Ok(output) => BoundedProcessResult::Exited { code, stdout: output },
        Err(_) => BoundedProcessResult::TimedOut,
    }
}

/// Cached results of the read-only heavy pre-checks (database revision and
/// verified script launcher) so passive status polls and Settings opens do not
/// respawn Python or a login shell once computed for `(home, app_version, runtime_version)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CachedHeavyPrecheck {
    pub home: PathBuf,
    pub app_version: String,
    pub runtime_version: String,
    pub db_check: DatabaseRevisionCheck,
    pub launcher_ok: bool,
}

/// Evaluates whether the current external adoption is eligible for take-over
/// without modifying any state. Surfaces typed refusal codes upfront when the
/// build has no bundle, the adoption is unbound, or any pre-check refuses.
pub async fn inspect_offer_status<O: TakeoverOps>(
    ops: &O,
    store: &MigrationStore,
    has_external_adoption: bool,
    in_progress: bool,
    last_outcome: Option<TakeoverOutcome>,
) -> TakeoverOfferStatus {
    let (status, _) =
        inspect_offer_status_cached(ops, store, has_external_adoption, in_progress, last_outcome, None).await;
    status
}

/// Like [`inspect_offer_status`], reusing `cached` when `(home, app_version,
/// runtime_version)` matches so passive Settings opens and status polls spawn
/// zero subprocesses, and returning any freshly computed cache entry.
pub async fn inspect_offer_status_cached<O: TakeoverOps>(
    ops: &O,
    store: &MigrationStore,
    has_external_adoption: bool,
    in_progress: bool,
    last_outcome: Option<TakeoverOutcome>,
    cached: Option<&CachedHeavyPrecheck>,
) -> (TakeoverOfferStatus, Option<CachedHeavyPrecheck>) {
    if !ops.is_supported_platform() {
        return (
            TakeoverOfferStatus {
                eligible: false,
                should_prompt: false,
                in_progress: false,
                managed_by_desktop: false,
                app_version: None,
                runtime_version: None,
                refusal_code: Some("unsupported_platform".to_owned()),
                last_outcome_id: None,
                last_outcome,
            },
            None,
        );
    }
    let app_version = ops.bundled_runtime_version();
    if !has_external_adoption || !ops.has_bundled_runtime() {
        return (
            TakeoverOfferStatus {
                eligible: false,
                should_prompt: false,
                in_progress,
                managed_by_desktop: false,
                app_version,
                runtime_version: None,
                refusal_code: (!ops.has_bundled_runtime() && has_external_adoption)
                    .then(|| "bundled_unavailable".to_owned()),
                last_outcome_id: None,
                last_outcome,
            },
            None,
        );
    }

    let Some(avibe_home) = ops.bound_avibe_home().and_then(|h| normalize_home_path(&h)) else {
        return (
            TakeoverOfferStatus {
                eligible: false,
                should_prompt: false,
                in_progress,
                managed_by_desktop: false,
                app_version,
                runtime_version: None,
                refusal_code: Some("target_changed".to_owned()),
                last_outcome_id: None,
                last_outcome,
            },
            None,
        );
    };

    let has_pending = store.has_pending_journal(&avibe_home);
    let existing_record = store.load_for_home(&avibe_home);
    let should_prompt = store.should_prompt_for_external_service(&avibe_home);
    let raw_runtime_version = ops.fetch_script_runtime_version().await;
    let valid_app_version = app_version.filter(|v| normalize_to_pep440(v).is_some());
    let valid_runtime_version = raw_runtime_version.filter(|v| normalize_to_pep440(v).is_some());

    let mut fresh_cache: Option<CachedHeavyPrecheck> = None;
    let refusal_code = if has_pending {
        Some("pending_recovery".to_owned())
    } else {
        let version_refusal = match (valid_runtime_version.as_deref(), valid_app_version.as_deref()) {
            (Some(script_ver), Some(bundled_ver)) => match compare_script_vs_bundled_version(script_ver, bundled_ver) {
                VersionCompatibility::Compatible => None,
                VersionCompatibility::ScriptNewer { .. } => Some("newer_runtime".to_owned()),
                VersionCompatibility::Unparseable => Some("version_check_unavailable".to_owned()),
            },
            _ => Some("version_check_unavailable".to_owned()),
        };
        if version_refusal.is_some() {
            version_refusal
        } else {
            let (app_ver, script_ver) = (
                valid_app_version.as_deref().unwrap_or_default(),
                valid_runtime_version.as_deref().unwrap_or_default(),
            );
            let cache_hit = cached.filter(|entry| {
                entry.home == avibe_home && entry.app_version == app_ver && entry.runtime_version == script_ver
            });
            let (db_check, launcher_ok) = if let Some(hit) = cache_hit {
                (hit.db_check, hit.launcher_ok)
            } else {
                let db_check = ops.check_database_revision(&avibe_home).await;
                let launcher_ok = if db_check == DatabaseRevisionCheck::Compatible {
                    match ops
                        .resolve_verified_takeover_launcher(&avibe_home, existing_record.as_ref())
                        .await
                    {
                        Ok(resolved) if resolved.preserved_trampoline_path().is_some() => {
                            ops.autostart_state(resolved.script_launcher(), &avibe_home).await
                                == AutostartState::Disabled
                        }
                        Ok(_) => true,
                        Err(_) => false,
                    }
                } else {
                    false
                };
                // Cache only stable results (all checks passed, or database ahead of
                // this app version — which invalidates automatically when app_version
                // changes). Never cache transient `Unavailable` or `unverified_launcher`
                // failures so re-running the install script or clearing a transient
                // timeout recovers immediately when Settings › General reopens.
                let cacheable = db_check == DatabaseRevisionCheck::Ahead
                    || (db_check == DatabaseRevisionCheck::Compatible && launcher_ok);
                if cacheable {
                    fresh_cache = Some(CachedHeavyPrecheck {
                        home: avibe_home.clone(),
                        app_version: app_ver.to_owned(),
                        runtime_version: script_ver.to_owned(),
                        db_check,
                        launcher_ok,
                    });
                }
                (db_check, launcher_ok)
            };
            match db_check {
                DatabaseRevisionCheck::Ahead => Some("database_ahead".to_owned()),
                DatabaseRevisionCheck::Unavailable => Some("database_check_unavailable".to_owned()),
                DatabaseRevisionCheck::Compatible => {
                    if launcher_ok {
                        None
                    } else {
                        Some("unverified_launcher".to_owned())
                    }
                }
            }
        }
    };

    (
        TakeoverOfferStatus {
            eligible: true,
            should_prompt: should_prompt && refusal_code.is_none(),
            in_progress,
            managed_by_desktop: false,
            app_version: valid_app_version,
            runtime_version: valid_runtime_version,
            refusal_code,
            last_outcome_id: None,
            last_outcome,
        },
        fresh_cache,
    )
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
/// Avibe home.
///
/// Fail-closed provenance rules:
/// - Rejects Desktop's own `trees.noindex`/`.avibe-runtime.json`.
/// - Rejects source checkouts and editable installs (using the logical venv
///   path so symlinked venv interpreters do not lose `pyvenv.cfg`/receipts).
/// - Rejects ANY unresolved conflict: a conflicting source checkout, unresolved
///   Windows shim, or unverified `vibe` candidate (including an unverified
///   autostart plist launcher) beside a verified candidate fails closed instead
///   of letting one candidate silently win.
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

    // If an autostart plist exists with an explicit launcher path that fails
    // verification, never ignore it and fall back to another PATH entry.
    if let Some(ref plist_path) = plist_launcher {
        match verify_candidate_launcher(
            plist_path,
            &ctx.avibe_home,
            &generations_root,
            &valid_generations,
            &ctx.private_install_root,
            ctx.is_windows,
            true,
        ) {
            CandidateOutcome::Verified(_) => {}
            CandidateOutcome::SourceCheckout => return Err(LauncherVerificationError::SourceCheckout),
            CandidateOutcome::WindowsShimUnresolved => return Err(LauncherVerificationError::WindowsShimUnresolved),
            CandidateOutcome::Unverified | CandidateOutcome::NotAvibe => {
                return Err(LauncherVerificationError::LauncherUnverified);
            }
        }
    }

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
    if let Some(plist) = plist_launcher {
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
            &ctx.avibe_home,
            &generations_root,
            &valid_generations,
            &ctx.private_install_root,
            ctx.is_windows,
            true,
        ) {
            CandidateOutcome::Verified(found) => verified.push(found),
            CandidateOutcome::SourceCheckout => saw_source_checkout = true,
            CandidateOutcome::WindowsShimUnresolved => saw_windows_shim_unresolved = true,
            CandidateOutcome::Unverified => saw_unverified = true,
            CandidateOutcome::NotAvibe => {}
        }
    }

    // Fail closed if ANY unresolved conflict exists beside verified candidates.
    if saw_source_checkout {
        return Err(LauncherVerificationError::SourceCheckout);
    }
    if saw_windows_shim_unresolved {
        return Err(LauncherVerificationError::WindowsShimUnresolved);
    }
    if saw_unverified {
        return Err(LauncherVerificationError::LauncherUnverified);
    }

    let distinct_identities: HashSet<&Path> = verified.iter().map(|v| v.install_identity.as_path()).collect();
    if distinct_identities.len() > 1 {
        return Err(LauncherVerificationError::MultipleInstalls);
    }

    if let Some(chosen) = verified.first() {
        if ctx.is_windows && crate::trampoline::check_windows_launcher_preconditions(&chosen.stable_path, true).is_err()
        {
            return Err(LauncherVerificationError::LauncherUnverified);
        }
        return Ok(chosen.stable_path.clone());
    }
    Err(LauncherVerificationError::LauncherMissing)
}

fn build_host_discovery_context(avibe_home: PathBuf, private_install_root: PathBuf) -> ScriptLauncherDiscoveryContext {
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
    ScriptLauncherDiscoveryContext {
        avibe_home,
        private_install_root,
        autostart_plist,
        candidate_launchers: candidates,
        is_windows: cfg!(windows),
    }
}

fn read_running_service_command(avibe_home: &Path) -> Option<String> {
    let raw = read_bounded_utf8(&avibe_home.join("runtime").join("service.lock"), MAX_METADATA_BYTES)?;
    serde_json::from_str::<serde_json::Value>(&raw)
        .ok()?
        .get("command")?
        .as_str()
        .map(str::to_owned)
}

/// Parses argv tokens from `service.lock`'s `command` string:
/// POSIX shell quoting (`shlex.join` on macOS/Unix) or Windows `list2cmdline`
/// double-quoting. Returns `None` on empty input or unterminated quotes/escapes.
fn parse_command_args(command: &str, is_windows: bool) -> Option<Vec<String>> {
    let mut args = Vec::new();
    let mut chars = command.chars().peekable();
    while chars.peek().is_some_and(|c| c.is_ascii_whitespace()) {
        chars.next();
    }
    chars.peek()?;

    if is_windows {
        while chars.peek().is_some() {
            let mut token = String::new();
            let mut in_quotes = false;
            while let Some(c) = chars.next() {
                match c {
                    '\\' => {
                        let mut slashes = 1usize;
                        while chars.peek() == Some(&'\\') {
                            chars.next();
                            slashes += 1;
                        }
                        if chars.peek() == Some(&'"') {
                            for _ in 0..(slashes / 2) {
                                token.push('\\');
                            }
                            if slashes % 2 == 1 {
                                chars.next();
                                token.push('"');
                            } else {
                                chars.next();
                                in_quotes = !in_quotes;
                            }
                        } else {
                            for _ in 0..slashes {
                                token.push('\\');
                            }
                        }
                    }
                    '"' => in_quotes = !in_quotes,
                    c if !in_quotes && c.is_ascii_whitespace() => break,
                    c => token.push(c),
                }
            }
            if in_quotes {
                return None;
            }
            args.push(token);
            while chars.peek().is_some_and(|c| c.is_ascii_whitespace()) {
                chars.next();
            }
        }
        return (!args.is_empty()).then_some(args);
    }

    while chars.peek().is_some() {
        let mut token = String::new();
        let mut in_single = false;
        let mut in_double = false;
        while let Some(c) = chars.next() {
            if in_single {
                if c == '\'' {
                    in_single = false;
                } else {
                    token.push(c);
                }
            } else if in_double {
                if c == '"' {
                    in_double = false;
                } else if c == '\\' {
                    match chars.peek().copied() {
                        Some(esc @ ('"' | '\\' | '$' | '`')) => {
                            chars.next();
                            token.push(esc);
                        }
                        _ => token.push('\\'),
                    }
                } else {
                    token.push(c);
                }
            } else {
                match c {
                    '\'' => in_single = true,
                    '"' => in_double = true,
                    '\\' => {
                        let esc = chars.next()?;
                        token.push(esc);
                    }
                    c if c.is_ascii_whitespace() => break,
                    c => token.push(c),
                }
            }
        }
        if in_single || in_double {
            return None;
        }
        args.push(token);
        while chars.peek().is_some_and(|c| c.is_ascii_whitespace()) {
            chars.next();
        }
    }
    (!args.is_empty()).then_some(args)
}

/// Extracts the script entrypoint path argument from Python argv (`args[1..]`),
/// mirroring `vibe/runtime.py:_service_entry_arg_from_argv`. Returns `None` for
/// `-m`/`-c` invocations or when no script path is present.
fn extract_service_entry_arg(args: &[String]) -> Option<&str> {
    let mut i = 0;
    while i < args.len() {
        let arg = args[i].as_str();
        if arg == "-c" || arg == "-m" {
            return None;
        }
        if arg == "--" {
            return args.get(i + 1).map(String::as_str).filter(|s| !s.is_empty());
        }
        if matches!(arg, "-W" | "-X" | "--check-hash-based-pycs") {
            i += 2;
            continue;
        }
        if arg.starts_with('-') {
            i += 1;
            continue;
        }
        return (!arg.is_empty()).then_some(arg);
    }
    None
}

fn is_service_main_entry(path: &Path, is_windows: bool) -> bool {
    let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
        return false;
    };
    let Some(parent) = path.parent().and_then(|p| p.file_name()).and_then(|n| n.to_str()) else {
        return false;
    };
    if is_windows {
        name.eq_ignore_ascii_case("service_main.py") && parent.eq_ignore_ascii_case("vibe")
    } else {
        name == "service_main.py" && parent == "vibe"
    }
}

fn path_starts_with_dir(exe: &Path, dir: &Path, is_windows: bool) -> bool {
    let (hay, needle) = if is_windows {
        let e = exe.to_string_lossy().replace('/', "\\");
        let d = dir.to_string_lossy().replace('/', "\\");
        (
            e.strip_prefix(r"\\?\").unwrap_or(&e).to_ascii_lowercase(),
            d.strip_prefix(r"\\?\").unwrap_or(&d).to_ascii_lowercase(),
        )
    } else {
        (exe.to_string_lossy().into_owned(), dir.to_string_lossy().into_owned())
    };
    hay.strip_prefix(&needle)
        .is_some_and(|rest| rest.starts_with('/') || rest.starts_with('\\'))
}

fn verify_generation_script_launcher(
    candidate: &Path,
    avibe_home: &Path,
    generations_root: &Path,
    valid_generations: &[ValidGeneration],
    private_install_root: &Path,
    is_windows: bool,
) -> Option<PathBuf> {
    let outcome = verify_candidate_launcher(
        candidate,
        avibe_home,
        generations_root,
        valid_generations,
        private_install_root,
        is_windows,
        false,
    );
    if !matches!(outcome, CandidateOutcome::Verified(_)) {
        return None;
    }
    let canonical = fs::canonicalize(candidate).ok()?;
    if !is_windows && (!is_owned_user_launcher_dir(&canonical, avibe_home) || !script_invokes_vibe_cli(&canonical)) {
        return None;
    }
    Some(canonical)
}

pub fn verify_single_recorded_re_takeover_launcher(
    avibe_home: &Path,
    private_install_root: &Path,
    recorded_launcher: &Path,
    is_windows: bool,
) -> bool {
    let generations_root = avibe_home.join("runtime").join("install-generations");
    let valid = discover_valid_generations(&generations_root);
    verify_generation_script_launcher(
        recorded_launcher,
        avibe_home,
        &generations_root,
        &valid,
        private_install_root,
        is_windows,
    )
    .is_some()
}

pub fn discover_verified_takeover_launcher(
    ctx: &ScriptLauncherDiscoveryContext,
    existing_record: Option<&HomeMigrationRecord>,
    running_service_command: Option<&str>,
) -> Result<ResolvedTakeoverLauncher, LauncherVerificationError> {
    let err = match discover_verified_script_launcher(ctx) {
        Ok(stable) => return Ok(ResolvedTakeoverLauncher::ReplaceStable(stable)),
        Err(err) => err,
    };
    let Some(record) = existing_record.filter(|r| r.migrated_at.is_some()) else {
        return Err(err);
    };
    if matches!(
        err,
        LauncherVerificationError::SourceCheckout | LauncherVerificationError::MultipleInstalls
    ) {
        return Err(err);
    }

    let generations_root = ctx.avibe_home.join("runtime").join("install-generations");
    let valid_generations = discover_valid_generations(&generations_root);
    let mut found_slot: Option<PathBuf> = None;
    let plist_launcher = ctx
        .autostart_plist
        .as_deref()
        .filter(|p| fs::symlink_metadata(p).is_ok())
        .and_then(parse_autostart_plist_launcher);
    for candidate in plist_launcher.iter().chain(ctx.candidate_launchers.iter()) {
        if crate::trampoline::is_desktop_trampoline(candidate) {
            let is_cmd = ctx.is_windows
                && candidate
                    .extension()
                    .and_then(|e| e.to_str())
                    .is_some_and(|e| e.eq_ignore_ascii_case("cmd"));
            found_slot.get_or_insert_with(|| {
                if is_cmd {
                    candidate.with_extension("exe")
                } else {
                    candidate.to_path_buf()
                }
            });
            continue;
        }
        match verify_candidate_launcher(
            candidate,
            &ctx.avibe_home,
            &generations_root,
            &valid_generations,
            &ctx.private_install_root,
            ctx.is_windows,
            true,
        ) {
            CandidateOutcome::NotAvibe => {}
            CandidateOutcome::SourceCheckout => return Err(LauncherVerificationError::SourceCheckout),
            CandidateOutcome::WindowsShimUnresolved => return Err(LauncherVerificationError::WindowsShimUnresolved),
            CandidateOutcome::Unverified | CandidateOutcome::Verified(_) => {
                return Err(LauncherVerificationError::LauncherUnverified)
            }
        }
    }

    let trampoline_path = record
        .original_launcher
        .as_deref()
        .filter(|orig| {
            crate::trampoline::installed_trampoline_path_for(orig, ctx.is_windows).is_some_and(|inst| {
                (!ctx.is_windows || fs::symlink_metadata(orig).is_err())
                    && crate::trampoline::is_desktop_trampoline_file(&inst)
            })
        })
        .map(Path::to_path_buf)
        .or(found_slot)
        .ok_or(err)?;

    let exe_name = if ctx.is_windows { "vibe.exe" } else { "vibe" };
    // When `service.lock` recorded a command, verify IT and NEVER silently fall
    // back to the old backup if the running service belongs elsewhere (checkout,
    // external venv, pip install, or Desktop private runtime).
    let candidate = if let Some(cmd) = running_service_command.filter(|c| !c.trim().is_empty()) {
        let argv = parse_command_args(cmd, ctx.is_windows).ok_or(LauncherVerificationError::LauncherUnverified)?;
        let exe_path = PathBuf::from(&argv[0]);
        let canonical_exe = fs::canonicalize(&exe_path).unwrap_or_else(|_| exe_path.clone());
        let entry_path = extract_service_entry_arg(&argv[1..]).map(PathBuf::from);
        let canonical_entry = entry_path
            .as_deref()
            .map(|p| fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf()));

        if is_source_checkout_path(&exe_path)
            || is_source_checkout_path(&canonical_exe)
            || venv_is_editable_avibe_checkout(&exe_path)
            || entry_path.as_deref().is_some_and(is_source_checkout_path)
            || canonical_entry.as_deref().is_some_and(is_source_checkout_path)
        {
            return Err(LauncherVerificationError::SourceCheckout);
        }
        if is_inside_desktop_private_runtime(&exe_path, &ctx.private_install_root)
            || is_inside_desktop_private_runtime(&canonical_exe, &ctx.private_install_root)
            || entry_path
                .as_deref()
                .is_some_and(|p| is_inside_desktop_private_runtime(p, &ctx.private_install_root))
            || canonical_entry
                .as_deref()
                .is_some_and(|p| is_inside_desktop_private_runtime(p, &ctx.private_install_root))
        {
            return Err(LauncherVerificationError::LauncherUnverified);
        }

        let exe_matches: Vec<_> = valid_generations
            .iter()
            .filter(|g| {
                path_starts_with_dir(&exe_path, &g.dir, ctx.is_windows)
                    || path_starts_with_dir(&canonical_exe, &g.dir, ctx.is_windows)
            })
            .collect();
        // On macOS, Framework Python (`bin/python3`) re-execs to
        // `.../Python.app/Contents/MacOS/Python`, so `argv[0]` is outside
        // `install-generations/` while `argv[1]` is `<gen>/<env>/.../vibe/service_main.py`.
        // Verify the script entrypoint whenever present (and reject any
        // mixed-generation or external-script mismatch).
        let matched = if let Some(ref ep) = entry_path {
            if !is_service_main_entry(ep, ctx.is_windows) {
                return Err(LauncherVerificationError::LauncherUnverified);
            }
            let entry_matches: Vec<_> = valid_generations
                .iter()
                .filter(|g| {
                    path_starts_with_dir(ep, &g.env_dir, ctx.is_windows)
                        || canonical_entry
                            .as_deref()
                            .is_some_and(|ce| path_starts_with_dir(ce, &g.env_dir, ctx.is_windows))
                })
                .collect();
            if entry_matches.len() != 1 {
                return Err(LauncherVerificationError::LauncherUnverified);
            }
            if !exe_matches.is_empty() && (exe_matches.len() != 1 || exe_matches[0].dir != entry_matches[0].dir) {
                return Err(LauncherVerificationError::LauncherUnverified);
            }
            entry_matches[0]
        } else {
            if exe_matches.len() != 1 {
                return Err(LauncherVerificationError::LauncherUnverified);
            }
            exe_matches[0]
        };
        matched.bin_dir.join(exe_name)
    } else {
        record
            .launcher_backup_path
            .as_deref()
            .and_then(|dir| crate::trampoline::read_backup_generation_launcher(dir, &generations_root, ctx.is_windows))
            .ok_or(LauncherVerificationError::LauncherUnverified)?
    };

    let script_launcher = verify_generation_script_launcher(
        &candidate,
        &ctx.avibe_home,
        &generations_root,
        &valid_generations,
        &ctx.private_install_root,
        ctx.is_windows,
    )
    .ok_or(LauncherVerificationError::LauncherUnverified)?;

    Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
        script_launcher,
        trampoline_path,
    })
}

fn launcher_dedup_key(path: &Path, is_windows: bool) -> String {
    let raw = path.to_string_lossy();
    if is_windows {
        raw.replace('/', "\\").to_ascii_lowercase()
    } else {
        raw.into_owned()
    }
}

#[derive(Debug, Clone)]
struct ValidGeneration {
    dir: PathBuf,
    bin_dir: PathBuf,
    env_dir: PathBuf,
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
        if let Some(valid) = parse_valid_generation(&canonical_gen) {
            found.push(valid);
        }
    }
    found
}

fn parse_valid_generation(generation: &Path) -> Option<ValidGeneration> {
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
    let bin_dir = fs::canonicalize(generation.join("bin")).ok()?;
    let pyvenv_meta = fs::symlink_metadata(env_dir.join("pyvenv.cfg")).ok()?;
    let receipt_path = env_dir.join("uv-receipt.toml");
    let receipt_meta = fs::symlink_metadata(&receipt_path).ok()?;
    if !pyvenv_meta.is_file() || pyvenv_meta.file_type().is_symlink() || receipt_meta.file_type().is_symlink() {
        return None;
    }
    let receipt = read_bounded_utf8(&receipt_path, MAX_RECEIPT_BYTES)?;
    let export_names = parse_uv_receipt_exports(&receipt, pkg_name, Some(&bin_dir))?;
    Some(ValidGeneration {
        dir: generation.to_path_buf(),
        bin_dir,
        env_dir,
        export_names,
    })
}

/// Strictly parses `uv-receipt.toml` requiring `[tool]`, an exact package
/// requirement matching `expected_package` (`avibe-os` or `vibe-remote`), and
/// an exported entrypoint named `vibe` or `vibe.exe` whose `install-path`
/// matches `expected_bin_dir` (when provided).
fn parse_uv_receipt_exports(
    receipt: &str,
    expected_package: &str,
    expected_bin_dir: Option<&Path>,
) -> Option<Vec<String>> {
    if !receipt.contains("[tool]") {
        return None;
    }
    let lower_pkg = expected_package.to_ascii_lowercase();
    let has_exact_requirement = receipt.split('{').skip(1).any(|segment| {
        let Some(block) = segment.split('}').next() else {
            return false;
        };
        extract_toml_string_field(block, "name").is_some_and(|name| name.eq_ignore_ascii_case(&lower_pkg))
    });
    if !has_exact_requirement {
        return None;
    }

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
        if let Some(canonical_bin) = expected_bin_dir {
            let exported_parent = exported.parent().and_then(|p| fs::canonicalize(p).ok());
            if exported_parent.as_deref() != Some(canonical_bin) {
                return None;
            }
        }
        exports.push(file_name.to_owned());
    }
    (!exports.is_empty()).then_some(exports)
}

fn extract_toml_string_field(block: &str, key: &str) -> Option<String> {
    let idx = block.find(key)?;
    if idx > 0 {
        let prev = block.as_bytes()[idx - 1];
        if prev.is_ascii_alphanumeric() || prev == b'_' || prev == b'-' {
            return None;
        }
    }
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

/// Logical AND resolved interpreter paths parsed from a console-script shebang.
/// Preserving `logical` prevents canonicalizing a symlinked venv `bin/python`
/// out to a shared system Python and losing `pyvenv.cfg` / `uv-receipt.toml` /
/// editable `.dist-info/direct_url.json`.
struct ParsedInterpreter {
    logical: PathBuf,
    canonical: PathBuf,
}

fn verify_candidate_launcher(
    candidate: &Path,
    avibe_home: &Path,
    generations_root: &Path,
    valid_generations: &[ValidGeneration],
    private_install_root: &Path,
    is_windows: bool,
    require_stable_path: bool,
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

    if crate::trampoline::is_desktop_trampoline(candidate) {
        return CandidateOutcome::Unverified;
    }
    if require_stable_path && !is_stable_launcher_path(candidate, generations_root) {
        return CandidateOutcome::Unverified;
    }
    if !is_windows && !is_owned_user_launcher_dir(candidate, avibe_home) {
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
        if is_inside_desktop_private_runtime(&interp.canonical, private_install_root)
            || is_inside_desktop_private_runtime(&interp.logical, private_install_root)
        {
            return CandidateOutcome::Unverified;
        }
    }
    if is_source_checkout_path(&canonical_candidate)
        || interpreter
            .as_ref()
            .is_some_and(|i| is_source_checkout_path(&i.logical) || is_source_checkout_path(&i.canonical))
        || interpreter
            .as_ref()
            .is_some_and(|i| venv_is_editable_avibe_checkout(&i.logical))
    {
        return CandidateOutcome::SourceCheckout;
    }
    if is_windows && (lower_name == "vibe.cmd" || lower_name == "vibe.bat") {
        return CandidateOutcome::WindowsShimUnresolved;
    }

    if let Some(generation) = match_launcher_to_generation(
        candidate,
        &canonical_candidate,
        interpreter.as_ref(),
        valid_generations,
        is_windows,
    ) {
        return CandidateOutcome::Verified(VerifiedLauncher {
            stable_path: candidate.to_path_buf(),
            install_identity: generation.dir.clone(),
        });
    }
    if !require_stable_path {
        return CandidateOutcome::Unverified;
    }

    if let Some(ref interp) = interpreter {
        if let Some(env_root) = verified_avibe_python_env(candidate, &interp.logical, &canonical_candidate) {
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
    if script_looks_like_avibe(candidate) {
        return CandidateOutcome::Unverified;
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
    !launcher
        .parent()
        .and_then(Path::parent)
        .is_some_and(|root| root.join("pyvenv.cfg").is_file())
}

/// Rejects shared multi-user prefixes (e.g. `/opt/homebrew/bin`, `/usr/local/bin`,
/// `/usr/bin`) and directories not owned by the current user (S7), so replacing a
/// stable launcher with a per-user Desktop trampoline can never break other local
/// users on the same Mac.
fn is_owned_user_launcher_dir(candidate: &Path, avibe_home: &Path) -> bool {
    const SHARED_SYSTEM_PREFIXES: &[&str] = &[
        "/bin",
        "/sbin",
        "/usr/bin",
        "/usr/sbin",
        "/usr/local/bin",
        "/usr/local/sbin",
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/opt/local/bin",
        "/opt/local/sbin",
    ];
    let Some(parent) = candidate.parent() else {
        return false;
    };
    let canonical_parent = fs::canonicalize(parent).ok();
    for dir in [Some(parent), canonical_parent.as_deref()].into_iter().flatten() {
        let s = dir.to_string_lossy();
        let trimmed = s.trim_end_matches('/');
        if SHARED_SYSTEM_PREFIXES.contains(&trimmed) {
            return false;
        }
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let Ok(parent_meta) = fs::metadata(parent) else {
            return false;
        };
        let Ok(home_meta) = fs::metadata(avibe_home) else {
            return false;
        };
        if parent_meta.uid() != home_meta.uid() {
            return false;
        }
        if (parent_meta.mode() & 0o002) != 0 {
            return false;
        }
    }
    #[cfg(not(unix))]
    let _ = avibe_home;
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

fn venv_is_editable_avibe_checkout(logical_interpreter: &Path) -> bool {
    let Some(env_root) = python_env_root(logical_interpreter) else {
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

/// Verifies a legacy (pre-generation) uv/pip virtualenv interpreter strictly:
/// requires either a valid `uv-receipt.toml` naming `avibe-os`/`vibe-remote`
/// with an exported `vibe` command, OR matching `avibe_os-*.dist-info` /
/// `vibe_remote-*.dist-info` `entry_points.txt` declaring `vibe = vibe.cli:main`
/// AND the console script itself invoking `vibe.cli`.
/// Re-verifies a single persisted `journal.launcher` path against `avibe_home`
/// during startup crash-journal recovery, rejecting any drift (repointed
/// symlink, source checkout, private runtime, or unrelated script).
pub fn verify_single_recorded_launcher(
    avibe_home: &Path,
    private_install_root: &Path,
    recorded_launcher: &Path,
    is_windows: bool,
) -> bool {
    let generations_root = avibe_home.join("runtime").join("install-generations");
    let valid_generations = discover_valid_generations(&generations_root);
    matches!(
        verify_candidate_launcher(
            recorded_launcher,
            avibe_home,
            &generations_root,
            &valid_generations,
            private_install_root,
            is_windows,
            true,
        ),
        CandidateOutcome::Verified(_)
    )
}

fn verified_avibe_python_env(candidate: &Path, logical_interpreter: &Path, canonical_script: &Path) -> Option<PathBuf> {
    if !script_invokes_vibe_cli(canonical_script) {
        return None;
    }
    let env_root = python_env_root(logical_interpreter)?;
    let receipt_path = env_root.join("uv-receipt.toml");
    if receipt_path.is_file() {
        let receipt = read_bounded_utf8(&receipt_path, MAX_RECEIPT_BYTES)?;
        let candidate_parent = candidate.parent().and_then(|p| fs::canonicalize(p).ok())?;
        for pkg in ["avibe-os", "vibe-remote"] {
            if let Some(exports) = parse_uv_receipt_exports(&receipt, pkg, Some(&candidate_parent)) {
                if candidate
                    .file_name()
                    .and_then(|n| n.to_str())
                    .is_some_and(|name| export_name_matches(name, &exports, false))
                {
                    return Some(env_root);
                }
            }
        }
        return None;
    }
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
            let Some(ep) = read_bounded_utf8(&entry.path().join("entry_points.txt"), MAX_METADATA_BYTES) else {
                continue;
            };
            if entry_points_declares_vibe_cli(&ep) {
                return Some(env_root);
            }
        }
    }
    None
}

fn entry_points_declares_vibe_cli(text: &str) -> bool {
    let mut in_console_scripts = false;
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.starts_with('[') && trimmed.ends_with(']') {
            in_console_scripts = trimmed.eq_ignore_ascii_case("[console_scripts]");
            continue;
        }
        if !in_console_scripts {
            continue;
        }
        if let Some((lhs, rhs)) = trimmed.split_once('=') {
            let target = rhs.trim();
            if lhs.trim() == "vibe" && (target.starts_with("vibe.cli:") || target.starts_with("vibe._fast_cli:")) {
                return true;
            }
        }
    }
    false
}

fn script_invokes_vibe_cli(script: &Path) -> bool {
    read_bounded_utf8(script, MAX_SHEBANG_BYTES).is_some_and(|text| {
        text.contains("from vibe.cli import")
            || text.contains("vibe.cli")
            || text.contains("from vibe._fast_cli import")
            || text.contains("vibe._fast_cli")
    })
}

/// Locates the virtualenv root using the LOGICAL interpreter path (without
/// following symlinks from `venv/bin/python` to a shared system Python).
fn python_env_root(logical_interpreter: &Path) -> Option<PathBuf> {
    let root = logical_interpreter.parent()?.parent()?;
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

fn parse_script_interpreter(script: &Path) -> Option<ParsedInterpreter> {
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
    let logical = PathBuf::from(&interpreter);
    if !logical.is_absolute() {
        return None;
    }
    let canonical = fs::canonicalize(&logical).ok()?;
    Some(ParsedInterpreter { logical, canonical })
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
    read_bounded_utf8(path, MAX_SHEBANG_BYTES).is_some_and(|text| {
        text.contains("vibe.cli")
            || text.contains("vibe._fast_cli")
            || text.contains("avibe-os")
            || text.contains("avibe_os")
    })
}

/// Strictly matches a launcher to one verified generation's exact exported bin
/// file (never an arbitrary file under the generation directory).
fn match_launcher_to_generation<'a>(
    launcher: &Path,
    canonical_launcher: &Path,
    interpreter: Option<&ParsedInterpreter>,
    valid_generations: &'a [ValidGeneration],
    is_windows: bool,
) -> Option<&'a ValidGeneration> {
    let file_name = launcher.file_name()?.to_str()?;

    for gen in valid_generations {
        if !export_name_matches(file_name, &gen.export_names, is_windows) {
            continue;
        }
        let expected_exported = gen.bin_dir.join(file_name);
        if fs::canonicalize(&expected_exported).ok().as_deref() == Some(canonical_launcher) {
            return Some(gen);
        }
        // Console script pointing directly into this generation's verified venv
        // AND invoking vibe.cli.
        if let Some(interp) = interpreter {
            if python_env_root(&interp.logical).as_deref() == Some(gen.env_dir.as_path())
                && script_invokes_vibe_cli(canonical_launcher)
            {
                return Some(gen);
            }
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
                if let Ok(cand_meta) = fs::metadata(gen.bin_dir.join(file_name)) {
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
    if files_have_identical_bytes(launcher, &gen.bin_dir.join(file_name)) {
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

/// Probes `runtime/service.lock` distinguishing confirmed free (`NotFound` or
/// shared lock succeeded), confirmed held (`WouldBlock`/sharing violation), and
/// unexpected I/O error (`Unknown` — never treated as free).
pub(crate) fn probe_service_lock_state(path: &Path) -> LockState {
    let file = match File::open(path) {
        Ok(file) => file,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return LockState::Free,
        #[cfg(windows)]
        Err(err) if err.kind() == std::io::ErrorKind::PermissionDenied || err.raw_os_error() == Some(32) => {
            return LockState::Held;
        }
        Err(_) => return LockState::Unknown,
    };
    #[cfg(windows)]
    {
        let mut byte = [0u8; 1];
        if let Err(err) = (&file).read(&mut byte) {
            if err.kind() == std::io::ErrorKind::PermissionDenied || err.raw_os_error() == Some(33) {
                return LockState::Held;
            }
        }
    }
    match file.try_lock_shared() {
        Ok(()) => LockState::Free,
        Err(std::fs::TryLockError::WouldBlock) => LockState::Held,
        Err(_) => LockState::Unknown,
    }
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
            release_timeout: Duration::from_secs(2),
            rollback_ready_timeout: Duration::from_secs(2),
            bundled_settle_timeout: Duration::from_secs(1),
            external_verb_timeout: Duration::from_secs(2),
            stop_settle_margin: Duration::from_secs(1),
            poll_interval: Duration::from_millis(20),
        }
    }

    #[derive(Default)]
    struct FaultConfig {
        has_bundled: Option<bool>,
        bound_home_missing: bool,
        bundled_version: Option<Option<String>>,
        script_version: Option<Option<String>>,
        expected_runtime_id: Option<Option<String>>,
        db_check: Option<DatabaseRevisionCheck>,
        launcher_result: Option<Result<PathBuf, LauncherVerificationError>>,
        takeover_launcher_result: Option<Result<ResolvedTakeoverLauncher, LauncherVerificationError>>,
        recorded_launcher_valid: Option<bool>,
        initial_presence: Option<Presence>,
        initial_lock: Option<LockState>,
        initial_autostart: Option<AutostartState>,
        fail_autostart_off: bool,
        autostart_off_leaves_loaded: bool,
        autostart_booted_out_on_failed_off: bool,
        fail_autostart_on: bool,
        fail_stop_script: Option<ExternalVerbOutcome>,
        hold_lock_forever: bool,
        lock_state_unknown: bool,
        unknown_with_absent_after_stop: bool,
        bundled_result: Option<BundledStartResult>,
        fail_bundled_rollback: bool,
        fail_start_script_rollback: bool,
        rollback_never_ready: bool,
        fail_restore_adoption: bool,
        corrupt_store_on_bundled_start: Option<PathBuf>,
        corrupt_store_on_trampoline_install: Option<PathBuf>,
        origin_owned_by_home: Option<bool>,
        flip_origin_owner_after_autostart_off: bool,
        flip_origin_owner_during_version_recheck: bool,
        late_stop_drops_after_polls: Option<usize>,
        fail_publish_pointer: bool,
        fail_install_trampoline: bool,
        unsupported_platform: bool,
        fail_restore_trampoline: bool,
        fail_verify_trampoline: bool,
        trampoline_already_installed: Option<bool>,
        trampoline_backup_missing: bool,
        mine_recovery_trampoline_state: Option<crate::trampoline::TrampolineRecoveryState>,
    }

    struct FakeTakeoverOps {
        origin: LoopbackOrigin,
        home: PathBuf,
        cfg: FaultConfig,
        events: Mutex<Vec<String>>,
        presence: Mutex<Presence>,
        bundled_presence: Mutex<Presence>,
        autostart: Mutex<AutostartState>,
        lock_state: Mutex<LockState>,
        fence_cleared: AtomicBool,
        fence_restored: AtomicBool,
        adoption_restored: AtomicBool,
        bundled_stopped_for_rollback: AtomicBool,
        origin_owned: AtomicBool,
        presence_polls: std::sync::atomic::AtomicUsize,
    }

    impl FakeTakeoverOps {
        fn new(home: PathBuf, cfg: FaultConfig) -> Self {
            let presence = cfg.initial_presence.clone().unwrap_or(Presence::Unmanaged);
            let autostart = cfg.initial_autostart.unwrap_or(AutostartState::Disabled);
            let lock_state = if let Some(l) = cfg.initial_lock {
                l
            } else if cfg.lock_state_unknown {
                LockState::Unknown
            } else {
                LockState::Held
            };
            let origin_owned = cfg.origin_owned_by_home.unwrap_or(true);
            Self {
                origin: test_origin(),
                home,
                cfg,
                events: Mutex::new(Vec::new()),
                presence: Mutex::new(presence),
                bundled_presence: Mutex::new(Presence::Absent),
                autostart: Mutex::new(autostart),
                lock_state: Mutex::new(lock_state),
                fence_cleared: AtomicBool::new(false),
                fence_restored: AtomicBool::new(false),
                adoption_restored: AtomicBool::new(false),
                bundled_stopped_for_rollback: AtomicBool::new(false),
                origin_owned: AtomicBool::new(origin_owned),
                presence_polls: std::sync::atomic::AtomicUsize::new(0),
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
        fn is_supported_platform(&self) -> bool {
            !self.cfg.unsupported_platform
        }
        fn origin(&self) -> LoopbackOrigin {
            self.origin.clone()
        }
        fn bound_avibe_home(&self) -> Option<PathBuf> {
            if self.cfg.bound_home_missing {
                None
            } else {
                Some(self.home.clone())
            }
        }
        fn has_bundled_runtime(&self) -> bool {
            self.cfg.has_bundled.unwrap_or(true)
        }
        fn bundled_runtime_version(&self) -> Option<String> {
            match &self.cfg.bundled_version {
                Some(v) => v.clone(),
                None => Some("3.2.15-rc.5".into()),
            }
        }
        async fn expected_bundled_runtime_id(&self) -> Option<String> {
            match &self.cfg.expected_runtime_id {
                Some(v) => v.clone(),
                None => Some("desktop-bundle-id".into()),
            }
        }
        async fn fetch_script_runtime_version(&self) -> Option<String> {
            if self.cfg.flip_origin_owner_during_version_recheck && self.events().iter().any(|e| e == "autostart_off") {
                self.origin_owned.store(false, Ordering::SeqCst);
            }
            match &self.cfg.script_version {
                Some(v) => v.clone(),
                None => Some("3.2.15rc5".into()),
            }
        }
        async fn check_database_revision(&self, _checked_home: &Path) -> DatabaseRevisionCheck {
            self.cfg.db_check.unwrap_or(DatabaseRevisionCheck::Compatible)
        }
        async fn resolve_verified_script_launcher(
            &self,
            _checked_home: &Path,
        ) -> Result<PathBuf, LauncherVerificationError> {
            self.cfg
                .launcher_result
                .clone()
                .unwrap_or_else(|| Ok(PathBuf::from("/Users/test/.local/bin/vibe")))
        }
        async fn resolve_verified_takeover_launcher(
            &self,
            checked_home: &Path,
            _existing_record: Option<&HomeMigrationRecord>,
        ) -> Result<ResolvedTakeoverLauncher, LauncherVerificationError> {
            if let Some(res) = self.cfg.takeover_launcher_result.clone() {
                return res;
            }
            self.resolve_verified_script_launcher(checked_home)
                .await
                .map(ResolvedTakeoverLauncher::ReplaceStable)
        }
        async fn verify_recorded_launcher(&self, _checked_home: &Path, recorded: &Path) -> bool {
            // Mirror real `verify_single_recorded_launcher`: reject generation paths.
            if recorded
                .components()
                .any(|c| c == std::path::Component::Normal(std::ffi::OsStr::new("install-generations")))
            {
                return false;
            }
            self.cfg.recorded_launcher_valid.unwrap_or(true)
        }
        async fn verify_recorded_re_takeover_launcher(&self, _checked_home: &Path, _recorded: &Path) -> bool {
            self.cfg.recorded_launcher_valid.unwrap_or(true)
        }
        async fn autostart_state(&self, _launcher: &Path, _checked_home: &Path) -> AutostartState {
            *self.autostart.lock().unwrap()
        }
        async fn autostart_off(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            self.record("autostart_off");
            if self.cfg.fail_autostart_off {
                if self.cfg.autostart_booted_out_on_failed_off {
                    *self.autostart.lock().unwrap() = AutostartState::Unknown;
                }
                return ExternalVerbOutcome::ExitedNonZero;
            }
            if self.cfg.autostart_off_leaves_loaded {
                // Simulate exit 0 while launchd still has the agent loaded (`unloaded=false`).
                *self.autostart.lock().unwrap() = AutostartState::Unknown;
                return ExternalVerbOutcome::Ok;
            }
            *self.autostart.lock().unwrap() = AutostartState::Disabled;
            if self.cfg.flip_origin_owner_after_autostart_off {
                self.origin_owned.store(false, Ordering::SeqCst);
            }
            ExternalVerbOutcome::Ok
        }
        async fn autostart_on(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            self.record("autostart_on");
            if self.cfg.fail_autostart_on {
                return ExternalVerbOutcome::ExitedNonZero;
            }
            *self.autostart.lock().unwrap() = AutostartState::Enabled;
            ExternalVerbOutcome::Ok
        }
        async fn stop_script(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            self.record("stop_script");
            if let Some(outcome) = self.cfg.fail_stop_script {
                return outcome;
            }
            if self.cfg.unknown_with_absent_after_stop {
                *self.lock_state.lock().unwrap() = LockState::Unknown;
                *self.presence.lock().unwrap() = Presence::Absent;
                return ExternalVerbOutcome::Ok;
            }
            if !self.cfg.hold_lock_forever && !self.cfg.lock_state_unknown {
                *self.lock_state.lock().unwrap() = LockState::Free;
                *self.presence.lock().unwrap() = Presence::Absent;
            }
            ExternalVerbOutcome::Ok
        }
        async fn start_script(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            self.record("start_script");
            if self.cfg.fail_start_script_rollback {
                return ExternalVerbOutcome::ExitedNonZero;
            }
            *self.lock_state.lock().unwrap() = LockState::Held;
            if !self.cfg.rollback_never_ready {
                *self.presence.lock().unwrap() = Presence::Unmanaged;
            }
            ExternalVerbOutcome::Ok
        }
        async fn service_lock_state(&self, _checked_home: &Path) -> LockState {
            *self.lock_state.lock().unwrap()
        }
        async fn verify_origin_owned_by_home(&self, _checked_home: &Path) -> bool {
            self.origin_owned.load(Ordering::SeqCst)
        }
        async fn probe_presence(&self) -> Presence {
            self.presence.lock().unwrap().clone()
        }
        async fn probe_bundled_presence(&self) -> Presence {
            let poll = self.presence_polls.fetch_add(1, Ordering::SeqCst);
            if let Some(drop_at) = self.cfg.late_stop_drops_after_polls {
                if poll >= drop_at {
                    *self.lock_state.lock().unwrap() = LockState::Free;
                    *self.presence.lock().unwrap() = Presence::Absent;
                    *self.bundled_presence.lock().unwrap() = Presence::Absent;
                }
            }
            self.bundled_presence.lock().unwrap().clone()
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
        async fn restore_external_adoption(&self) -> bool {
            self.record("restore_adoption");
            if self.cfg.fail_restore_adoption {
                false
            } else {
                self.adoption_restored.store(true, Ordering::SeqCst);
                true
            }
        }
        async fn start_bundled(&self, _checked_home: &Path) -> BundledStartResult {
            self.record("start_bundled");
            if let Some(ref store_path) = self.cfg.corrupt_store_on_bundled_start {
                // Force store.record_completed to fail by replacing with newer schema_version!
                let _ = fs::write(store_path, r#"{"schema_version": 99, "homes": {}}"#);
            }
            if let Some(ref res) = self.cfg.bundled_result {
                if let BundledStartResult::Failed { spawned: true, .. } = res {
                    *self.lock_state.lock().unwrap() = LockState::Held;
                }
                return res.clone();
            }
            *self.lock_state.lock().unwrap() = LockState::Held;
            *self.presence.lock().unwrap() = Presence::Mine { ready: true };
            *self.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
            BundledStartResult::Ready {
                status: BootstrapStatus::ready(&self.origin, 1, crate::BootstrapNoticeCode::Ready),
                runtime_id: Some("desktop-bundle-id".into()),
            }
        }
        async fn stop_bundled_for_rollback(&self, _checked_home: &Path, _settle_timeout: Duration) -> bool {
            self.record("stop_bundled_for_rollback");
            self.bundled_stopped_for_rollback.store(true, Ordering::SeqCst);
            if self.cfg.fail_bundled_rollback {
                return false;
            }
            if !self.cfg.hold_lock_forever && !self.cfg.lock_state_unknown {
                let mut pres = self.presence.lock().unwrap();
                if *pres != Presence::Unmanaged {
                    *self.lock_state.lock().unwrap() = LockState::Free;
                    *pres = Presence::Absent;
                }
            }
            true
        }
        async fn publish_current_runtime_pointer(&self) -> bool {
            self.record("publish_pointer");
            !self.cfg.fail_publish_pointer
        }
        fn planned_trampoline_backup_dir(&self, _launcher: &Path) -> Option<PathBuf> {
            Some(self.home.join("fake-backup"))
        }
        async fn is_trampoline_installed(&self, _launcher: &Path) -> bool {
            self.cfg.trampoline_already_installed.unwrap_or(true)
        }
        async fn trampoline_backup_exists(&self, _backup_dir: &Path) -> bool {
            !self.cfg.trampoline_backup_missing
        }
        async fn install_trampoline(
            &self,
            _checked_home: &Path,
            _launcher: &Path,
        ) -> Result<PathBuf, TakeoverFailureReason> {
            self.record("install_trampoline");
            if let Some(ref store_path) = self.cfg.corrupt_store_on_trampoline_install {
                let _ = fs::write(store_path, r#"{"schema_version": 99, "homes": {}}"#);
            }
            if self.cfg.fail_install_trampoline {
                Err(TakeoverFailureReason::TrampolineInstallFailed)
            } else {
                Ok(self.home.join("fake-backup"))
            }
        }
        async fn verify_installed_trampoline(&self, _launcher: &Path, _checked_home: &Path) -> bool {
            self.record("verify_trampoline");
            !self.cfg.fail_verify_trampoline
        }
        async fn restore_trampoline_backup(&self, _launcher: &Path, _backup_dir: &Path) -> bool {
            self.record("restore_trampoline");
            !self.cfg.fail_restore_trampoline
        }
        async fn reconcile_trampoline_on_mine_recovery(
            &self,
            _launcher: &Path,
            _backup_dir: Option<&Path>,
        ) -> crate::trampoline::TrampolineRecoveryState {
            if let Some(ref state) = self.cfg.mine_recovery_trampoline_state {
                return state.clone();
            }
            if self.cfg.trampoline_already_installed.unwrap_or(true) {
                crate::trampoline::TrampolineRecoveryState::Installed
            } else {
                crate::trampoline::TrampolineRecoveryState::NeedsInstall
            }
        }
    }

    #[test]
    fn version_comparison_normalizes_semver_and_pep440_rc_versions() {
        assert_eq!(normalize_to_pep440("3.2.15-rc.5").as_deref(), Some("3.2.15rc5"));
        assert_eq!(normalize_to_pep440("3.2.15rc5").as_deref(), Some("3.2.15rc5"));
        assert_eq!(normalize_to_pep440("v3.2.15").as_deref(), Some("3.2.15"));
        assert_eq!(normalize_to_pep440("3.2.15+meta"), None);
        assert_eq!(normalize_to_pep440("3.2.15-alpha.1"), None);

        assert_eq!(
            compare_script_vs_bundled_version("3.2.15rc4", "3.2.15-rc.5"),
            VersionCompatibility::Compatible
        );
        assert_eq!(
            compare_script_vs_bundled_version("3.2.15rc5", "3.2.15-rc.5"),
            VersionCompatibility::Compatible
        );
        assert_eq!(
            compare_script_vs_bundled_version("3.2.15rc10", "3.2.15-rc.5"),
            VersionCompatibility::ScriptNewer {
                app_version: "3.2.15-rc.5".into(),
                runtime_version: "3.2.15rc10".into(),
            }
        );
        assert_eq!(
            compare_script_vs_bundled_version("3.2.15", "3.2.15-rc.5"),
            VersionCompatibility::ScriptNewer {
                app_version: "3.2.15-rc.5".into(),
                runtime_version: "3.2.15".into(),
            }
        );
        assert_eq!(
            compare_script_vs_bundled_version("not-a-version", "3.2.15"),
            VersionCompatibility::Unparseable
        );
    }

    #[test]
    fn migration_store_persists_per_home_journal_blocks_overwrite_and_preserves_newer_schema() {
        let root = tempfile::tempdir().unwrap();
        let home_a = root.path().join("home-a");
        let home_b = root.path().join("home-b");
        fs::create_dir_all(&home_a).unwrap();
        fs::create_dir_all(&home_b).unwrap();

        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        assert!(store.should_prompt_for_home(&home_a));
        assert!(store.should_prompt_for_home(&home_b));

        assert!(store.dismiss_offer(&home_a));
        assert!(!store.should_prompt_for_home(&home_a));
        assert!(store.should_prompt_for_home(&home_b));

        assert!(store.begin_in_progress(
            &home_b,
            PathBuf::from("/usr/local/bin/vibe"),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        assert!(store.has_pending_journal(&home_b));
        // Second begin_in_progress MUST NOT overwrite the pending autostart_was_on=true journal!
        assert!(!store.begin_in_progress(
            &home_b,
            PathBuf::from("/usr/local/bin/vibe"),
            false,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        assert!(
            store
                .load_for_home(&home_b)
                .unwrap()
                .in_progress
                .unwrap()
                .autostart_was_on
        );

        assert!(store.record_completed(&home_b, PathBuf::from("/usr/local/bin/vibe"), None, true));
        assert!(store.load_pending_journals().is_empty());
        let rec_b = store.load_for_home(&home_b).unwrap();
        assert!(rec_b.migrated_at.is_some());
        assert!(rec_b.in_progress.is_none());
        assert_eq!(rec_b.autostart_was_on, Some(true));
        assert!(rec_b.desktop_autostart_pending);
        assert!(store.has_pending_desktop_autostart(&home_b));
        assert!(store.clear_desktop_autostart_pending(&home_b));
        assert!(!store.has_pending_desktop_autostart(&home_b));
        assert!(
            !fs::read_to_string(store.path())
                .unwrap()
                .contains("desktop_autostart_pending"),
            "cleared flag must be omitted on disk to preserve the released v1 JSON shape"
        );

        // Released v1 record lacking `desktop_autostart_pending` loads as false without rewriting.
        assert!(store.record_completed(&home_a, PathBuf::from("/usr/local/bin/vibe"), None, false));
        assert!(!store.has_pending_desktop_autostart(&home_a));
        let key_a = home_key(&home_a).unwrap();
        let legacy_json = serde_json::json!({
            "schema_version": 1,
            "homes": {
                key_a: {
                    "offer_dismissed": true,
                    "migrated_at": "2026-12-20T00:00:00Z",
                    "autostart_was_on": true
                }
            }
        })
        .to_string();
        fs::write(store.path(), &legacy_json).unwrap();
        assert!(!store.has_pending_desktop_autostart(&home_a));
        assert_eq!(fs::read_to_string(store.path()).unwrap(), legacy_json);

        // Newer schema file must never be overwritten.
        let newer_json = r#"{"schema_version": 99, "homes": {"/x": {"future": true}}}"#;
        fs::write(store.path(), newer_json).unwrap();
        assert!(!store.dismiss_offer(&home_a));
        assert!(!store.begin_in_progress(&home_a, PathBuf::from("/x/vibe"), false, None, None));
        assert!(!store.record_completed(&home_a, PathBuf::from("/x/vibe"), None, false));
        assert_eq!(fs::read_to_string(store.path()).unwrap(), newer_json);
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_happy_path_journals_disables_autostart_stops_script_starts_bundled_and_returns_codes_only() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let log_path = root.path().join("bootstrap.log");
        let log = BootstrapLog::at(log_path.clone());

        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                ..Default::default()
            },
        );
        let steps = Mutex::new(Vec::new());
        let (outcome, ready) = run_takeover(&ops, &store, &log, fast_timeouts(), |step| {
            steps.lock().unwrap().push(step);
        })
        .await;

        assert_eq!(
            outcome,
            TakeoverOutcome::Succeeded {
                origin: "http://127.0.0.1:5123".into(),
            }
        );
        assert!(ready.is_some());
        assert_eq!(
            *steps.lock().unwrap(),
            vec![
                TakeoverProgressStep::Checking,
                TakeoverProgressStep::Stopping,
                TakeoverProgressStep::Starting,
                TakeoverProgressStep::UpdatingCli,
            ]
        );
        assert_eq!(
            ops.events(),
            vec![
                "autostart_off",
                "stop_script",
                "clear_fence",
                "start_bundled",
                "publish_pointer",
                "install_trampoline",
                "verify_trampoline",
            ]
        );
        assert_eq!(
            store.load_for_home(&home).unwrap().launcher_backup_path,
            Some(home.join("fake-backup"))
        );
        assert!(!ops.fence_restored.load(Ordering::SeqCst));
        assert!(!store.should_prompt_for_home(&home));
        assert!(store.load_pending_journals().is_empty());
        assert!(store.has_pending_desktop_autostart(&home));

        let serialized = serde_json::to_string(&outcome).unwrap();
        assert!(!serialized.contains("/Users/test"));
        let log_text = fs::read_to_string(&log_path).unwrap();
        assert!(log_text.contains("migration.precheck"));
        assert!(log_text.contains("migration.completed"));
        assert!(!log_text.contains("/Users/test"));
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_requires_affirmative_prechecks_and_refuses_before_touching_anything() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));

        // 1. No bundled runtime
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                has_bundled: Some(false),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedBundledUnavailable);
        assert!(ops.events().is_empty());

        // 2. Unbound adoption
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                bound_home_missing: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedTargetChanged);
        assert!(ops.events().is_empty());

        // 3. Pending journal blocks second Accept (preserves original autostart_was_on=true!)
        assert!(store.begin_in_progress(
            &home,
            PathBuf::from("/Users/test/.local/bin/vibe"),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let ops = FakeTakeoverOps::new(home.clone(), FaultConfig::default());
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedPendingRecovery);
        assert!(ops.events().is_empty());
        let status = inspect_offer_status(&ops, &store, true, false, None).await;
        assert_eq!(status.refusal_code.as_deref(), Some("pending_recovery"));
        assert!(!status.should_prompt);
        assert!(store.clear_in_progress(&home));

        // 4. Version missing / unparseable -> refused & filtered out of status
        for cfg in [
            FaultConfig {
                script_version: Some(None),
                ..Default::default()
            },
            FaultConfig {
                bundled_version: Some(None),
                ..Default::default()
            },
            FaultConfig {
                script_version: Some(Some("bad+meta".into())),
                ..Default::default()
            },
        ] {
            let ops = FakeTakeoverOps::new(home.clone(), cfg);
            let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
            assert_eq!(outcome, TakeoverOutcome::RefusedVersionCheckUnavailable);
            assert!(ops.events().is_empty());
            let status = inspect_offer_status(&ops, &store, true, false, None).await;
            assert_eq!(status.refusal_code.as_deref(), Some("version_check_unavailable"));
            assert_ne!(status.runtime_version.as_deref(), Some("bad+meta"));
        }

        // 5. Script newer
        let ops_newer = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                bundled_version: Some(Some("3.2.15-rc.5".into())),
                script_version: Some(Some("3.2.15rc6".into())),
                initial_autostart: Some(AutostartState::Enabled),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops_newer, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::RefusedNewerRuntime {
                app_version: "3.2.15-rc.5".into(),
                runtime_version: "3.2.15rc6".into(),
            }
        );
        assert!(ops_newer.events().is_empty());

        // 6. Database revision ahead OR unavailable
        for (check, expected) in [
            (DatabaseRevisionCheck::Ahead, TakeoverOutcome::RefusedDatabaseAhead),
            (
                DatabaseRevisionCheck::Unavailable,
                TakeoverOutcome::RefusedDatabaseCheckUnavailable,
            ),
        ] {
            let ops_db = FakeTakeoverOps::new(
                home.clone(),
                FaultConfig {
                    db_check: Some(check),
                    initial_autostart: Some(AutostartState::Enabled),
                    ..Default::default()
                },
            );
            let (outcome, _) = run_takeover(&ops_db, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
            assert_eq!(outcome, expected);
            assert!(ops_db.events().is_empty());
        }

        // 7. Unverified launcher
        let ops_unverified = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                launcher_result: Some(Err(LauncherVerificationError::SourceCheckout)),
                initial_autostart: Some(AutostartState::Enabled),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(
            &ops_unverified,
            &store,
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

        // 8. Lock Free despite Unmanaged on port (another home owns the port!) -> RefusedTargetChanged
        let ops_other_home = FakeTakeoverOps::new(
            home,
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Unmanaged),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(
            &ops_other_home,
            &store,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert_eq!(outcome, TakeoverOutcome::RefusedTargetChanged);
        assert!(ops_other_home.events().is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_fault_injection_covers_all_rollback_safety_invariants() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));

        // Fault 1a: autostart_off exits 0 but launchd STILL has it loaded -> treated as failure + reconciled!
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                autostart_off_leaves_loaded: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::AutostartOff,
                reason: Some(TakeoverFailureReason::AutostartDisableFailed),
            }
        );
        assert!(ops.events().contains(&"autostart_on".to_owned()));
        assert!(!ops.events().contains(&"stop_script".to_owned()));
        assert!(store.load_pending_journals().is_empty());

        // Fault 1b: autostart_off booted out launchd before failing unlink, and autostart_on ALSO fails -> FailedRestoreIncomplete + journal KEPT!
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                fail_autostart_off: true,
                autostart_booted_out_on_failed_off: true,
                fail_autostart_on: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::AutostartOff,
                reason: Some(TakeoverFailureReason::AutostartDisableFailed),
                unrecovered_kind: None,
            }
        );
        assert!(!store.load_pending_journals().is_empty());
        assert!(store.clear_in_progress(&home));

        // Fault 2: WaitRelease with LockState::Unknown + Presence::Absent MUST NOT treat Unknown as Free
        //          and MUST NOT run start_script or autostart_on (stays FailedRestoreIncomplete + keeps journal)!
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                unknown_with_absent_after_stop: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::WaitRelease,
                reason: Some(TakeoverFailureReason::ReleaseTimedOut),
                unrecovered_kind: None,
            }
        );
        assert!(
            !ops.events().contains(&"start_script".to_owned()),
            "must NEVER start_script with Unknown lock"
        );
        assert!(
            !ops.events().contains(&"autostart_on".to_owned()),
            "must NEVER run autostart_on (RunAtLoad) with Unknown lock"
        );
        assert!(store.has_pending_journal(&home));
        assert!(store.clear_in_progress(&home));

        // Fault 3: OriginOccupied BEFORE bundled spawn (spawned=false) -> MUST NOT invoke stop_bundled_for_rollback!
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Disabled),
                bundled_result: Some(BundledStartResult::Failed {
                    step: TakeoverStep::StartBundled,
                    reason: Some(TakeoverFailureReason::OriginOccupied),
                    spawned: false,
                }),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::StartBundled,
                reason: Some(TakeoverFailureReason::OriginOccupied),
            }
        );
        assert!(
            !ops.bundled_stopped_for_rollback.load(Ordering::SeqCst),
            "must NOT send bundle-wide stop when no bundled runtime was spawned"
        );
        assert!(store.load_pending_journals().is_empty());

        // Fault 4: spawned=true bundled readiness failure -> stops bundled, restores fence + adoption + script + autostart iff on
        for (failed_step, autostart_on) in [(TakeoverStep::BundledReady, false), (TakeoverStep::BundledReady, true)] {
            let ops = FakeTakeoverOps::new(
                home.clone(),
                FaultConfig {
                    initial_autostart: Some(if autostart_on {
                        AutostartState::Enabled
                    } else {
                        AutostartState::Disabled
                    }),
                    bundled_result: Some(BundledStartResult::Failed {
                        step: failed_step,
                        reason: Some(TakeoverFailureReason::BundledNotReady),
                        spawned: true,
                    }),
                    ..Default::default()
                },
            );
            let (outcome, ready) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
            assert!(ready.is_none());
            assert_eq!(
                outcome,
                TakeoverOutcome::FailedRestored {
                    failed_step,
                    reason: Some(TakeoverFailureReason::BundledNotReady),
                }
            );
            assert!(ops.bundled_stopped_for_rollback.load(Ordering::SeqCst));
            assert!(ops.fence_restored.load(Ordering::SeqCst));
            assert!(ops.adoption_restored.load(Ordering::SeqCst));
            assert!(ops.events().contains(&"start_script".to_owned()));
            assert_eq!(ops.events().contains(&"autostart_on".to_owned()), autostart_on);
            assert!(store.load_pending_journals().is_empty());
        }

        // Fault 5: store becomes unreadable/newer right after bundled start (during mark_trampoline_backup)
        // -> rollback STILL keeps verified launcher in memory and runs stop_bundled + start_script + autostart_on!
        let store_path = root.path().join("corrupt-mid-flight.json");
        let corrupt_store = MigrationStore::new(store_path.clone());
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                corrupt_store_on_bundled_start: Some(store_path),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &corrupt_store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::InstallTrampoline,
                reason: Some(TakeoverFailureReason::StoreWriteFailed),
                unrecovered_kind: None,
            }
        );
        assert!(ops.events().contains(&"stop_bundled_for_rollback".to_owned()));
        assert!(
            ops.events().contains(&"start_script".to_owned()),
            "launcher must stay in memory on store write failure"
        );
        assert!(
            ops.events().contains(&"autostart_on".to_owned()),
            "autostart must still be restored on store write failure"
        );

        // Fault 6: restore_external_adoption fails -> FailedRestoreIncomplete AND journal MUST BE PRESERVED (not erased!)
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                bundled_result: Some(BundledStartResult::Failed {
                    step: TakeoverStep::BundledReady,
                    reason: Some(TakeoverFailureReason::BundledNotReady),
                    spawned: true,
                }),
                fail_restore_adoption: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::BundledReady,
                reason: Some(TakeoverFailureReason::BundledNotReady),
                unrecovered_kind: None,
            }
        );
        assert!(
            store.has_pending_journal(&home),
            "journal must NOT be cleared when adoption restore fails"
        );
        assert!(store.clear_in_progress(&home));

        // Fault 7: rollback_never_ready + fail_autostart_on
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                bundled_result: Some(BundledStartResult::Failed {
                    step: TakeoverStep::BundledReady,
                    reason: Some(TakeoverFailureReason::BundledNotReady),
                    spawned: true,
                }),
                rollback_never_ready: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert!(matches!(outcome, TakeoverOutcome::FailedRestoreIncomplete { .. }));
        assert!(
            !ops.events().contains(&"autostart_on".to_owned()),
            "must not run autostart_on when script never came up"
        );
        assert!(store.clear_in_progress(&home));
    }

    #[tokio::test(start_paused = true)]
    async fn startup_journal_recovery_never_stops_anything_verifies_home_identity_and_launcher_drift() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");

        // Case (a): Home lock Held + Mine + matching attempted_runtime_id -> CompletedAlreadyRunning (NO stop!)
        assert!(store.begin_in_progress(
            &home,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();
        let ops_mine = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                ..Default::default()
            },
        );
        *ops_mine.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_mine,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::CompletedAlreadyRunning
        );
        assert_eq!(ops_mine.events(), vec!["publish_pointer", "verify_trampoline"]);
        assert!(store.load_for_home(&home).unwrap().migrated_at.is_some());
        assert!(store.has_pending_desktop_autostart(&home));

        // Case (a-mismatch): Journal from a PREVIOUS release (different attempted_runtime_id) -> RollbackIncomplete, NO stop!
        let home2 = root.path().join(".avibe-prev");
        fs::create_dir_all(&home2).unwrap();
        assert!(store.begin_in_progress(
            &home2,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("older-release-id".into()),
        ));
        let journal2 = store.load_for_home(&home2).unwrap().in_progress.unwrap();
        let ops_mismatch = FakeTakeoverOps::new(
            home2.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                expected_runtime_id: Some(Some("newer-release-id".into())),
                ..Default::default()
            },
        );
        *ops_mismatch.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_mismatch,
                &store,
                &home2,
                &journal2,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(
            ops_mismatch.events().is_empty(),
            "startup recovery must NEVER stop anything"
        );
        assert!(store.has_pending_journal(&home2));

        // Case (b-other-home): Home A lock Free, unrelated Home B answers Unmanaged on same port -> MUST NOT clear A!
        let home_a = root.path().join(".avibe-a");
        fs::create_dir_all(&home_a).unwrap();
        assert!(store.begin_in_progress(
            &home_a,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal_a = store.load_for_home(&home_a).unwrap().in_progress.unwrap();
        let ops_stale_port = FakeTakeoverOps::new(
            home_a.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Unmanaged),
                ..Default::default()
            },
        );
        *ops_stale_port.bundled_presence.lock().unwrap() = Presence::Unmanaged;
        assert_eq!(
            recover_pending_journal(
                &ops_stale_port,
                &store,
                &home_a,
                &journal_a,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(ops_stale_port.events().is_empty());
        assert!(
            store.has_pending_journal(&home_a),
            "unrelated home on same port must NOT clear A's journal"
        );

        // Case (c-ok): Home empty (LockState::Free + Absent), launcher re-verified -> start_script + wait_for_unmanaged_ready + autostart_on + clear!
        let ops_empty = FakeTakeoverOps::new(
            home_a.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                initial_autostart: Some(AutostartState::Disabled),
                ..Default::default()
            },
        );
        *ops_empty.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_empty,
                &store,
                &home_a,
                &journal_a,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RolledBack
        );
        assert_eq!(ops_empty.events(), vec!["start_script", "autostart_on"]);
        assert!(!store.has_pending_journal(&home_a));

        // Case (c-never-ready): Home empty, start_script exits 0 but NEVER reaches Unmanaged -> RollbackIncomplete (kills deleting startup readiness wait!)
        assert!(store.begin_in_progress(
            &home_a,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal_a = store.load_for_home(&home_a).unwrap().in_progress.unwrap();
        let ops_never_ready = FakeTakeoverOps::new(
            home_a.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                rollback_never_ready: true,
                ..Default::default()
            },
        );
        *ops_never_ready.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_never_ready,
                &store,
                &home_a,
                &journal_a,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert_eq!(ops_never_ready.events(), vec!["start_script"]);
        assert!(store.has_pending_journal(&home_a));

        // Case (c-drift): Home empty, recorded launcher drifted since crash -> RollbackIncomplete, NEVER executes launcher!
        let ops_drift = FakeTakeoverOps::new(
            home_a.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                recorded_launcher_valid: Some(false),
                ..Default::default()
            },
        );
        *ops_drift.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_drift,
                &store,
                &home_a,
                &journal_a,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(ops_drift.events().is_empty(), "drifted launcher must never be executed");

        // Case (d-unknown): LockState::Unknown + Absent -> RollbackIncomplete, zero destructive actions!
        let ops_unknown = FakeTakeoverOps::new(
            home_a.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Unknown),
                initial_presence: Some(Presence::Absent),
                ..Default::default()
            },
        );
        *ops_unknown.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_unknown,
                &store,
                &home_a,
                &journal_a,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(ops_unknown.events().is_empty());
    }

    #[cfg(unix)]
    #[test]
    fn verified_script_launcher_handles_symlinked_venv_python_and_rejects_all_conflicts_and_wrong_exports() {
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
        assert!(verify_single_recorded_launcher(&home, &private_root, &link_a, false));

        // Legacy uv virtualenv whose bin/python symlinks to a shared Python interpreter
        let shared_py = root.path().join("shared-python3");
        fs::write(&shared_py, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&shared_py, fs::Permissions::from_mode(0o755)).unwrap();
        let legacy_venv = root.path().join("legacy-uv-venv");
        fs::create_dir_all(legacy_venv.join("bin")).unwrap();
        fs::write(legacy_venv.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
        let venv_py = legacy_venv.join("bin").join("python3");
        std::os::unix::fs::symlink(&shared_py, &venv_py).unwrap();
        let legacy_bin = root.path().join("legacy-bin");
        fs::create_dir_all(&legacy_bin).unwrap();
        let legacy_vibe = legacy_bin.join("vibe");
        fs::write(
            &legacy_vibe,
            format!("#!{}\nfrom vibe.cli import main\nmain()\n", venv_py.display()),
        )
        .unwrap();
        fs::set_permissions(&legacy_vibe, fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(
            legacy_venv.join("uv-receipt.toml"),
            format!(
                "[tool]\nrequirements = [{{ name = \"avibe-os\" }}]\nentrypoints = [{{ name = \"vibe\", install-path = {:?} }}]\n",
                legacy_vibe.to_string_lossy()
            ),
        )
        .unwrap();
        let legacy_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![legacy_vibe.clone()],
            is_windows: false,
        };
        assert_eq!(discover_verified_script_launcher(&legacy_ctx), Ok(legacy_vibe));

        // Unrelated script named `vibe` in a DIFFERENT dir pointing at legacy_venv whose receipt exports `legacy-bin/vibe`:
        // MUST be rejected (GPT P1-4)!
        let impostor_dir = root.path().join("impostor-bin");
        fs::create_dir_all(&impostor_dir).unwrap();
        let impostor = impostor_dir.join("vibe");
        fs::write(&impostor, format!("#!{}\nprint('not avibe')\n", venv_py.display())).unwrap();
        fs::set_permissions(&impostor, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(!verify_single_recorded_launcher(&home, &private_root, &impostor, false));

        // Conflicting source checkout beside a verified launcher MUST fail closed!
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
        let conflict_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![link_a.clone(), dev_link],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&conflict_ctx),
            Err(LauncherVerificationError::SourceCheckout)
        );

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
            candidate_launchers: vec![link_a.clone(), link_b],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&multi_ctx),
            Err(LauncherVerificationError::MultipleInstalls)
        );

        // Launcher inside trees.noindex -> LauncherUnverified (even beside verified link_a!)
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
            candidate_launchers: vec![link_a, sneaky],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&prov_ctx),
            Err(LauncherVerificationError::LauncherUnverified)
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

    /// Negative test for S2: even when home A's lock is `Held` AND A's saved
    /// port answers `Presence::Unmanaged`, if the port listener does NOT belong
    /// to A's lock holder (e.g. A rebound elsewhere and B reused A's old port),
    /// take-over MUST refuse (`RefusedTargetChanged`) BEFORE stopping A — both
    /// at initial precheck AND on the re-check immediately before `stop_script`.
    #[tokio::test(start_paused = true)]
    async fn s2_refuses_when_listener_and_lock_holder_do_not_belong_to_each_other() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));

        // 1. Mismatch at initial precheck: Held + Unmanaged, yet listener != lock holder
        let ops_initial = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                origin_owned_by_home: Some(false),
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops_initial, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedTargetChanged);
        assert!(
            ops_initial.events().is_empty(),
            "must stop nothing when listener != lock holder"
        );

        // 2. Mismatch introduced DURING autostart_off right before stop_script:
        //    must restore autostart, clear journal, and NEVER call stop_script!
        let ops_late_swap = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                initial_autostart: Some(AutostartState::Enabled),
                origin_owned_by_home: Some(true),
                flip_origin_owner_after_autostart_off: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(
            &ops_late_swap,
            &store,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert_eq!(outcome, TakeoverOutcome::RefusedTargetChanged);
        assert!(
            !ops_late_swap.events().contains(&"stop_script".to_owned()),
            "must NEVER call stop_script after listener-owner re-check fails"
        );
        assert!(ops_late_swap.events().contains(&"autostart_on".to_owned()));
        assert!(!store.has_pending_journal(&home));

        // On macOS a change during the final version fetch must also prevent stop.
        #[cfg(target_os = "macos")]
        {
            let ops = FakeTakeoverOps::new(
                home.clone(),
                FaultConfig {
                    initial_autostart: Some(AutostartState::Enabled),
                    flip_origin_owner_during_version_recheck: true,
                    ..Default::default()
                },
            );
            let (outcome, _) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
            assert_eq!(outcome, TakeoverOutcome::RefusedTargetChanged);
            assert_eq!(ops.events(), ["autostart_off", "autostart_on"]);
            assert!(!store.has_pending_journal(&home));
        }
    }

    /// Negative test for S3: when Desktop crashed AFTER dispatching `vibe stop`
    /// (`stop_dispatched_at` stamped before spawn), a quick relaunch that sees
    /// `Held + Unmanaged` MUST wait out the stop settle window instead of
    /// clearing the journal early; if the surviving stop kills the service
    /// mid-settle, recovery detects the release and restarts the script service
    /// cleanly (never leaving the user's service stopped with a cleared journal).
    #[tokio::test(start_paused = true)]
    async fn s3_startup_recovery_settles_surviving_stop_before_declaring_rollback_complete() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");

        // Case 1: Late surviving stop kills the script service on poll #3 during settle window!
        assert!(store.begin_in_progress(
            &home,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        assert!(store.mark_stop_dispatched(&home));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();
        assert!(journal.stop_dispatched_at.is_some());

        let ops_late_kill = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                initial_autostart: Some(AutostartState::Disabled),
                late_stop_drops_after_polls: Some(3),
                ..Default::default()
            },
        );
        *ops_late_kill.bundled_presence.lock().unwrap() = Presence::Unmanaged;
        let outcome = recover_pending_journal(
            &ops_late_kill,
            &store,
            &home,
            &journal,
            &BootstrapLog::disabled(),
            fast_timeouts(),
        )
        .await;
        assert_eq!(outcome, JournalRecoveryOutcome::RolledBack);
        assert!(
            ops_late_kill.events().contains(&"start_script".to_owned()),
            "must catch the late surviving stop during settle wait and restart the script service"
        );
        assert!(ops_late_kill.events().contains(&"autostart_on".to_owned()));
        assert!(!store.has_pending_journal(&home));

        // Case 2: Service stays healthy through the entire settle window -> clears & adopts WITHOUT restarting!
        assert!(store.begin_in_progress(
            &home,
            launcher,
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        assert!(store.mark_stop_dispatched(&home));
        let journal2 = store.load_for_home(&home).unwrap().in_progress.unwrap();

        let ops_stayed_healthy = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                initial_autostart: Some(AutostartState::Disabled),
                ..Default::default()
            },
        );
        *ops_stayed_healthy.bundled_presence.lock().unwrap() = Presence::Unmanaged;
        let t0 = Instant::now();
        let outcome2 = recover_pending_journal(
            &ops_stayed_healthy,
            &store,
            &home,
            &journal2,
            &BootstrapLog::disabled(),
            fast_timeouts(),
        )
        .await;
        assert_eq!(outcome2, JournalRecoveryOutcome::RolledBack);
        // `fast_timeouts().stop_settle_window()` is 3 s (2 s + 1 s), but
        // `mark_stop_dispatched` writes whole-second RFC 3339 (truncating up to
        // 999 ms) and flushes to disk before `recover_pending_journal` reads
        // wall-clock `SystemTime::now()` in `remaining_stop_settle_duration`.
        // On Windows (NTFS `sync_all` latency + ~15.6 ms timer granularity),
        // crossing a second boundary can leave `remaining_settle` slightly
        // below 2 s (observed 1.975 s). Assert a lower bound with explicit
        // tolerance that still proves the settle wait ran (skipping it elapses
        // 0 ms under paused Tokio time).
        let elapsed = t0.elapsed();
        assert!(
            elapsed >= Duration::from_millis(1500),
            "must wait out the stop settle window before clearing (elapsed={elapsed:?})",
        );
        assert!(
            !ops_stayed_healthy.events().contains(&"start_script".to_owned()),
            "must NOT restart a healthy service that survived the settle window"
        );
        assert!(ops_stayed_healthy.events().contains(&"autostart_on".to_owned()));
        assert!(!store.has_pending_journal(&home));
    }

    #[cfg(unix)]
    #[test]
    fn env_shebang_avibe_script_beside_verified_launcher_is_classified_unverified_and_refused() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        let private_root = root.path().join("bot.avibe.desktop").join("runtime");
        fs::create_dir_all(&private_root).unwrap();

        let gen_dir = home.join("runtime").join("install-generations").join("3.2.15-gen");
        let env_dir = gen_dir.join("uv").join("tools").join("avibe-os");
        let bin_dir = gen_dir.join("bin");
        fs::create_dir_all(&env_dir).unwrap();
        fs::create_dir_all(&bin_dir).unwrap();
        fs::write(env_dir.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
        let exported = bin_dir.join("vibe");
        fs::write(&exported, "#!/bin/sh\necho fake-vibe\n").unwrap();
        fs::set_permissions(&exported, fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(
            env_dir.join("uv-receipt.toml"),
            format!(
                "[tool]\nrequirements = [{{ name = \"avibe-os\" }}]\nentrypoints = [{{ name = \"vibe\", install-path = {:?} }}]\n",
                exported.to_string_lossy()
            ),
        )
        .unwrap();

        let bin_a = root.path().join("bin-a");
        fs::create_dir_all(&bin_a).unwrap();
        let link_a = bin_a.join("vibe");
        std::os::unix::fs::symlink(&exported, &link_a).unwrap();

        // Spaced `#!/usr/bin/env python3` Avibe script beside the verified launcher
        let bin_env = root.path().join("bin-env");
        fs::create_dir_all(&bin_env).unwrap();
        let env_vibe = bin_env.join("vibe");
        fs::write(&env_vibe, "#!/usr/bin/env python3\nfrom vibe.cli import main\nmain()\n").unwrap();
        fs::set_permissions(&env_vibe, fs::Permissions::from_mode(0o755)).unwrap();

        let ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home,
            private_install_root: private_root,
            autostart_plist: None,
            candidate_launchers: vec![link_a, env_vibe],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&ctx),
            Err(LauncherVerificationError::LauncherUnverified)
        );
    }

    #[cfg(target_os = "macos")]
    #[tokio::test]
    async fn non_default_macos_home_skips_unsupported_autostart_query() {
        let root = tempfile::tempdir().unwrap();
        let custom_home = root.path().join("custom-avibe-home");
        fs::create_dir_all(&custom_home).unwrap();
        let bogus_launcher = root.path().join("nonexistent-vibe");
        assert!(!is_default_macos_autostart_home(&custom_home));
        assert_eq!(
            query_macos_autostart_state(bogus_launcher, custom_home, Duration::from_secs(1)).await,
            AutostartState::Disabled
        );
    }

    /// Negative test for S2b: during startup crash-journal recovery, if home A
    /// still holds its `service.lock` while ANOTHER home took A's old origin
    /// (answering `Unmanaged` or even `Mine`), `verify_origin_owned_by_home`
    /// returns false and startup recovery MUST NOT clear the journal or run
    /// `autostart_on`, returning `RollbackIncomplete` so Desktop routes to
    /// case (d) (`#5882` fence + `Recovery`).
    #[tokio::test(start_paused = true)]
    async fn s2b_startup_recovery_refuses_to_clear_journal_when_origin_listener_is_not_owned_by_home() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");

        assert!(store.begin_in_progress(
            &home,
            launcher,
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();

        // Held + Unmanaged at origin, but listener belongs to another home -> MUST NOT clear!
        let ops_unmanaged_other = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                initial_autostart: Some(AutostartState::Disabled),
                origin_owned_by_home: Some(false),
                ..Default::default()
            },
        );
        *ops_unmanaged_other.bundled_presence.lock().unwrap() = Presence::Unmanaged;
        assert_eq!(
            recover_pending_journal(
                &ops_unmanaged_other,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(
            ops_unmanaged_other.events().is_empty(),
            "must do nothing destructive on origin mismatch"
        );
        assert!(
            store.has_pending_journal(&home),
            "must preserve journal when origin listener != home lock holder"
        );

        // Held + Mine at origin (same bundle SHA!), but listener belongs to another home -> MUST NOT complete!
        let ops_mine_other = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                origin_owned_by_home: Some(false),
                ..Default::default()
            },
        );
        *ops_mine_other.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_mine_other,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(ops_mine_other.events().is_empty());
        assert!(store.has_pending_journal(&home));
        assert!(store.load_for_home(&home).unwrap().migrated_at.is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn takeover_trampoline_fault_injection_and_startup_backup_restore() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));

        // 1. Pointer write failure -> rolls back bundled, restores script + autostart, never calls install_trampoline
        let ops_ptr = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                fail_publish_pointer: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops_ptr, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::InstallTrampoline,
                reason: Some(TakeoverFailureReason::PointerWriteFailed),
            }
        );
        assert!(!ops_ptr.events().contains(&"install_trampoline".to_owned()));
        assert!(ops_ptr.events().contains(&"stop_bundled_for_rollback".to_owned()));
        assert!(ops_ptr.events().contains(&"start_script".to_owned()));
        assert!(ops_ptr.events().contains(&"autostart_on".to_owned()));

        // 2. Trampoline install failure -> restores backup, stops bundled, restarts script, clears journal
        let ops_tramp = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                fail_install_trampoline: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(&ops_tramp, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::InstallTrampoline,
                reason: Some(TakeoverFailureReason::TrampolineInstallFailed),
            }
        );
        let events = ops_tramp.events();
        let restore_idx = events
            .iter()
            .position(|e| e == "restore_trampoline")
            .expect("restore_trampoline");
        let start_idx = events.iter().position(|e| e == "start_script").expect("start_script");
        assert!(
            restore_idx < start_idx,
            "trampoline backup must be restored BEFORE start_script: {events:?}"
        );

        // 3. Trampoline install failure AND restore_trampoline fails -> FailedRestoreIncomplete WITHOUT running start_script!
        let ops_tramp_fail_restore = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                fail_install_trampoline: true,
                fail_restore_trampoline: true,
                ..Default::default()
            },
        );
        let (outcome, _) = run_takeover(
            &ops_tramp_fail_restore,
            &store,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::InstallTrampoline,
                reason: Some(TakeoverFailureReason::TrampolineInstallFailed),
                unrecovered_kind: None,
            }
        );
        assert!(
            !ops_tramp_fail_restore.events().contains(&"start_script".to_owned()),
            "must NOT run start_script if original launcher could not be restored"
        );
        assert!(store.clear_in_progress(&home));

        // 4. Startup crash recovery after trampoline was installed (empty home, case c) ->
        //    restores trampoline backup BEFORE starting script!
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");
        assert!(store.begin_in_progress(
            &home,
            launcher,
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        assert!(store.mark_trampoline_backup(&home, home.join("fake-backup")));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();
        let ops_crash = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                initial_autostart: Some(AutostartState::Disabled),
                ..Default::default()
            },
        );
        *ops_crash.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_crash,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RolledBack
        );
        assert_eq!(
            ops_crash.events(),
            vec!["restore_trampoline", "start_script", "autostart_on"]
        );
        assert!(!store.has_pending_journal(&home));
    }

    #[cfg(unix)]
    #[test]
    fn desktop_trampoline_is_rejected_as_script_launcher_candidate() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        let private_root = root.path().join("bot.avibe.desktop").join("runtime");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&private_root).unwrap();

        let bin = root.path().join("bin");
        fs::create_dir_all(&bin).unwrap();
        let tramp = bin.join("vibe");
        let body = crate::trampoline::render_unix_trampoline(&root.path().join("current-runtime.json")).unwrap();
        fs::write(&tramp, body).unwrap();
        fs::set_permissions(&tramp, fs::Permissions::from_mode(0o755)).unwrap();

        let ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home,
            private_install_root: private_root,
            autostart_plist: None,
            candidate_launchers: vec![tramp],
            is_windows: false,
        };
        assert_eq!(
            discover_verified_script_launcher(&ctx),
            Err(LauncherVerificationError::LauncherUnverified)
        );
    }

    #[tokio::test(start_paused = true)]
    async fn startup_recovery_case_a_requires_pointer_and_finishes_missing_trampoline() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");

        // 1. Pointer write fails -> keeps journal, returns RollbackIncomplete
        assert!(store.begin_in_progress(
            &home,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();
        let ops_ptr_fail = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                fail_publish_pointer: true,
                ..Default::default()
            },
        );
        *ops_ptr_fail.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_ptr_fail,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(
            store.has_pending_journal(&home),
            "must retain journal if pointer publication fails"
        );

        // 2. Crash happened after Mine came up but BEFORE trampoline was installed:
        //    recovery must verify launcher and install trampoline BEFORE completing!
        let ops_finish_tramp = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                trampoline_already_installed: Some(false),
                ..Default::default()
            },
        );
        *ops_finish_tramp.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_finish_tramp,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::CompletedAlreadyRunning
        );
        assert_eq!(
            ops_finish_tramp.events(),
            vec!["publish_pointer", "install_trampoline", "verify_trampoline"]
        );
        let rec = store.load_for_home(&home).unwrap();
        assert!(rec.migrated_at.is_some());
        assert_eq!(rec.launcher_backup_path, Some(home.join("fake-backup")));
        assert!(!store.has_pending_journal(&home));
    }

    #[tokio::test]
    async fn host_takeover_ops_respects_platform_gate_and_refuses_unsupported_platform() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let host = Arc::new(
            crate::bundled_runtime_host(
                root.path().join("bundle"),
                root.path().join("runtime"),
                root.path().join("backends"),
                BootstrapLog::disabled(),
            )
            .unwrap(),
        );
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        let ops = HostTakeoverOps::new(host, origin, Some(home.clone()))
            .unwrap()
            .with_platform_supported(false);
        let status = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(!status.eligible);
        assert!(!status.should_prompt);
        assert_eq!(status.refusal_code.as_deref(), Some("unsupported_platform"));
        let (outcome, ready) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedUnsupportedPlatform);
        assert!(ready.is_none());
    }

    #[tokio::test]
    async fn host_takeover_ops_default_platform_gate_matches_target_os() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let host = Arc::new(
            crate::bundled_runtime_host(
                root.path().join("bundle"),
                root.path().join("runtime"),
                root.path().join("backends"),
                BootstrapLog::disabled(),
            )
            .unwrap(),
        );
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        let ops = HostTakeoverOps::new(host, origin, Some(home.clone())).unwrap();
        let fake_ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                unsupported_platform: !is_takeover_supported_platform(),
                ..Default::default()
            },
        );

        #[cfg(any(target_os = "macos", target_os = "windows"))]
        {
            assert!(is_takeover_supported_platform());
            assert!(ops.is_supported_platform());
            let host_status = inspect_offer_status(&ops, &store, true, false, None).await;
            assert_ne!(host_status.refusal_code.as_deref(), Some("unsupported_platform"));

            let status = inspect_offer_status(&fake_ops, &store, true, false, None).await;
            assert!(status.eligible);
            assert!(status.should_prompt);
            assert_eq!(status.refusal_code, None);
        }

        #[cfg(not(any(target_os = "macos", target_os = "windows")))]
        {
            assert!(!is_takeover_supported_platform());
            assert!(!ops.is_supported_platform());
            let host_status = inspect_offer_status(&ops, &store, true, false, None).await;
            assert!(!host_status.eligible);
            assert!(!host_status.should_prompt);
            assert_eq!(host_status.refusal_code.as_deref(), Some("unsupported_platform"));
            let (outcome, ready) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
            assert_eq!(outcome, TakeoverOutcome::RefusedUnsupportedPlatform);
            assert!(ready.is_none());

            let status = inspect_offer_status(&fake_ops, &store, true, false, None).await;
            assert!(!status.eligible);
            assert!(!status.should_prompt);
            assert_eq!(status.refusal_code.as_deref(), Some("unsupported_platform"));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn unsupported_platform_stub_refuses_status_takeover_and_recovery_with_zero_actions() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store_path = root.path().join(MIGRATION_STATE_FILE_NAME);
        let store = MigrationStore::new(store_path.clone());

        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                unsupported_platform: true,
                ..Default::default()
            },
        );

        let status = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(!status.eligible);
        assert!(!status.should_prompt);
        assert_eq!(status.refusal_code.as_deref(), Some("unsupported_platform"));
        assert!(
            ops.events().is_empty(),
            "status check must execute zero ops on unsupported platforms"
        );

        let (outcome, ready) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(outcome, TakeoverOutcome::RefusedUnsupportedPlatform);
        assert!(ready.is_none());
        assert!(
            ops.events().is_empty(),
            "run_takeover must execute zero ops on unsupported platforms"
        );
        assert!(
            !store_path.exists(),
            "must write zero state files on unsupported platforms"
        );

        let journal = InProgressTakeoverJournal {
            launcher: PathBuf::from("/Users/test/.local/bin/vibe"),
            autostart_was_on: false,
            started_at: utc_now_rfc3339(),
            origin: Some("http://127.0.0.1:5123".into()),
            attempted_runtime_id: Some("desktop-bundle-id".into()),
            stop_dispatched_at: None,
            trampoline_backup_dir: None,
            preserved_trampoline_path: None,
        };
        assert_eq!(
            recover_pending_journal(
                &ops,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(ops.events().is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn rollback_preserves_healthy_bundle_when_restore_or_reverification_fails() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store_path = root.path().join(MIGRATION_STATE_FILE_NAME);
        let store = MigrationStore::new(store_path.clone());

        // Case 1: record_completed fails AND restore_trampoline_backup fails ->
        // must NOT stop the healthy bundled Runtime! (B3 / GPT #2)
        let ops_restore_fail = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                corrupt_store_on_trampoline_install: Some(store_path.clone()),
                fail_restore_trampoline: true,
                ..Default::default()
            },
        );
        let (outcome, kept_ready) = run_takeover(
            &ops_restore_fail,
            &store,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestoreIncomplete {
                failed_step: TakeoverStep::RecordCompleted,
                reason: Some(TakeoverFailureReason::StoreWriteFailed),
                unrecovered_kind: None,
            }
        );
        assert!(
            kept_ready.is_some(),
            "keeping healthy bundled Runtime must return its Ready status (N1)"
        );
        assert!(
            !ops_restore_fail.fence_restored.load(Ordering::SeqCst),
            "keeping healthy bundled Runtime must NOT restore #5882 external fence (N1)"
        );
        assert!(
            !ops_restore_fail.bundled_stopped_for_rollback.load(Ordering::SeqCst),
            "must NOT tear down healthy bundled Runtime when trampoline restore fails"
        );
        assert!(!ops_restore_fail.events().contains(&"start_script".to_owned()));

        // Case 2: record_completed fails, restore returns true, BUT restored launcher
        // fails strict verify_recorded_launcher -> must NOT stop healthy bundle or
        // execute unverified launcher! (GPT #6 / N1)
        fs::remove_file(&store_path).unwrap();
        let ops_verify_fail = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                corrupt_store_on_trampoline_install: Some(store_path.clone()),
                recorded_launcher_valid: Some(false),
                ..Default::default()
            },
        );
        let (outcome2, kept_ready2) = run_takeover(
            &ops_verify_fail,
            &store,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert!(matches!(outcome2, TakeoverOutcome::FailedRestoreIncomplete { .. }));
        assert!(kept_ready2.is_some());
        assert!(!ops_verify_fail.fence_restored.load(Ordering::SeqCst));
        assert!(
            !ops_verify_fail.bundled_stopped_for_rollback.load(Ordering::SeqCst),
            "must NOT tear down healthy bundle if restored launcher fails verification"
        );
        assert!(!ops_verify_fail.events().contains(&"start_script".to_owned()));
    }

    #[tokio::test(start_paused = true)]
    async fn trampoline_smoke_test_failure_rolls_back_cleanly_before_record_completed() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));

        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                fail_verify_trampoline: true,
                ..Default::default()
            },
        );
        let (outcome, ready) = run_takeover(&ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert!(ready.is_none());
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::InstallTrampoline,
                reason: Some(TakeoverFailureReason::TrampolineInstallFailed),
            }
        );
        assert!(ops.events().contains(&"verify_trampoline".to_owned()));
        assert!(ops.events().contains(&"restore_trampoline".to_owned()));
        assert!(ops.bundled_stopped_for_rollback.load(Ordering::SeqCst));
        assert!(ops.events().contains(&"start_script".to_owned()));
        assert!(!store.has_pending_journal(&home));
        assert!(store.load_for_home(&home).and_then(|r| r.migrated_at).is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn startup_recovery_case_a_clears_missing_backup_dir_and_requires_trampoline_smoke() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");

        assert!(store.begin_in_progress(
            &home,
            launcher,
            false,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        assert!(store.mark_trampoline_backup(&home, home.join("stale-nonexistent-backup")));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();

        // 1. Trampoline smoke test fails -> keeps journal, returns RollbackIncomplete (B4)
        let ops_bad_smoke = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                fail_verify_trampoline: true,
                ..Default::default()
            },
        );
        *ops_bad_smoke.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_bad_smoke,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(store.has_pending_journal(&home));

        // 1b. Crash happened BEFORE trampoline was installed (`trampoline_already_installed = false`),
        //     case (a) installs it, and smoke fails -> MUST restore the backup we just created (N2)!
        let ops_install_smoke_fail = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                trampoline_already_installed: Some(false),
                fail_verify_trampoline: true,
                ..Default::default()
            },
        );
        *ops_install_smoke_fail.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_install_smoke_fail,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert_eq!(
            ops_install_smoke_fail.events(),
            vec![
                "publish_pointer",
                "install_trampoline",
                "verify_trampoline",
                "restore_trampoline"
            ]
        );
        assert!(store.has_pending_journal(&home));

        // 2. Trampoline smoke passes, but planned backup dir is missing -> completes with backup_path=None (S1)
        let ops_ok = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                trampoline_backup_missing: true,
                ..Default::default()
            },
        );
        *ops_ok.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops_ok,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::CompletedAlreadyRunning
        );
        let rec = store.load_for_home(&home).unwrap();
        assert!(rec.migrated_at.is_some());
        assert_eq!(
            rec.launcher_backup_path, None,
            "must not record a missing planned backup dir"
        );
    }

    #[cfg(unix)]
    #[test]
    fn shared_system_prefix_launchers_are_rejected_as_unverified() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        assert!(!is_owned_user_launcher_dir(Path::new("/opt/homebrew/bin/vibe"), &home));
        assert!(!is_owned_user_launcher_dir(Path::new("/usr/local/bin/vibe"), &home));
        assert!(!is_owned_user_launcher_dir(Path::new("/usr/bin/vibe"), &home));
        let user_bin = root.path().join("bin");
        fs::create_dir_all(&user_bin).unwrap();
        assert!(is_owned_user_launcher_dir(&user_bin.join("vibe"), &home));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn production_bridge_host_takeover_ops_installs_smokes_and_restores_real_launcher() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        let app_dir = root.path().join("Application Support").join("bot.avibe.desktop");
        let install_root = app_dir.join("runtime");
        let rt_root = install_root
            .join("trees.noindex")
            .join("3.2.15")
            .join("aaaaaaaaaaaaaaaa");
        let py_bin = rt_root.join("python").join("bin").join("python3");
        let rt_bin = rt_root.join("bin");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(py_bin.parent().unwrap()).unwrap();
        fs::create_dir_all(&rt_bin).unwrap();
        fs::write(rt_root.join(".avibe-runtime.json"), "{}\n").unwrap();
        // Stub python3 matching real `vibe/cli.py`: accepts `version --json`
        // and explicitly REJECTS `--version` with exit 2 (P0 regression guard).
        fs::write(
            &py_bin,
            "#!/bin/sh\nif [ \"$*\" = \"-I -B -m vibe version --json\" ]; then printf '{\"ok\":true,\"command\":\"version\",\"version\":\"3.2.15\"}\n'; exit 0; fi\nexit 2\n",
        )
        .unwrap();
        fs::set_permissions(&py_bin, fs::Permissions::from_mode(0o755)).unwrap();

        // Write valid current-runtime.json pointer for the stub bundle.
        let pointer_path = crate::trampoline::pointer_path_for_install_root(&install_root).unwrap();
        let pointer = crate::trampoline::CurrentRuntimePointer::new(
            "3.2.15".into(),
            "a".repeat(64),
            rt_root.clone(),
            py_bin.clone(),
            rt_root.join("tools/bin/node"),
            rt_root.join("tools/npm/bin/npm-cli.js"),
            app_dir.join("backends"),
        );
        crate::trampoline::write_current_runtime_pointer(&pointer_path, &pointer).unwrap();

        // Build a verified install-generation script launcher in a user-owned bin dir.
        let gen_dir = home.join("runtime").join("install-generations").join("20261221-01");
        let gen_bin = gen_dir.join("bin");
        let gen_env = gen_dir.join("tools").join("avibe-os");
        let gen_py = gen_env.join("bin").join("python3");
        fs::create_dir_all(&gen_bin).unwrap();
        fs::create_dir_all(gen_py.parent().unwrap()).unwrap();
        fs::write(gen_env.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
        fs::write(&gen_py, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&gen_py, fs::Permissions::from_mode(0o755)).unwrap();
        let gen_vibe = gen_bin.join("vibe");
        fs::write(
            &gen_vibe,
            format!("#!{}\nfrom vibe.cli import main\nmain()\n", gen_py.display()),
        )
        .unwrap();
        fs::set_permissions(&gen_vibe, fs::Permissions::from_mode(0o755)).unwrap();
        let canonical_gen_vibe = fs::canonicalize(&gen_vibe).unwrap();
        fs::write(
            gen_env.join("uv-receipt.toml"),
            format!(
                "[tool]\nrequirements = [{{ name = \"avibe-os\" }}]\nentrypoints = [{{ name = \"vibe\", install-path = {:?} }}]\n",
                canonical_gen_vibe.to_string_lossy()
            ),
        )
        .unwrap();

        let stable_bin = root.path().join("local-bin");
        fs::create_dir_all(&stable_bin).unwrap();
        let stable_vibe = stable_bin.join("vibe");
        std::os::unix::fs::symlink(&gen_vibe, &stable_vibe).unwrap();

        let host = Arc::new(
            crate::bundled_runtime_host(
                root.path().join("bundle"),
                install_root.clone(),
                app_dir.join("backends"),
                BootstrapLog::disabled(),
            )
            .unwrap(),
        );
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        let ops = HostTakeoverOps::new(host, origin, Some(home.clone()))
            .unwrap()
            .with_platform_supported(true);

        // 1. Real HostTakeoverOps::install_trampoline re-verifies launcher, backs it up, and installs trampoline.
        let backup_dir = ops.install_trampoline(&home, &stable_vibe).await.expect("install");
        assert!(ops.is_trampoline_installed(&stable_vibe).await);
        assert!(ops.trampoline_backup_exists(&backup_dir).await);

        // 2. Real HostTakeoverOps::verify_installed_trampoline executes the POSIX trampoline `version --json`
        //    and checks the reported version against `current-runtime.json`; `--version` must fail (P0).
        assert!(ops.verify_installed_trampoline(&stable_vibe, &home).await);
        let bad_flag = Command::new(&stable_vibe)
            .arg("--version")
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .expect("run --version");
        assert!(!bad_flag.success(), "stub must reject --version so P0 cannot regress");

        // 3. Real HostTakeoverOps::restore_trampoline_backup actually restores the original symlink on disk!
        assert!(ops.restore_trampoline_backup(&stable_vibe, &backup_dir).await);
        assert!(!ops.is_trampoline_installed(&stable_vibe).await);
        assert_eq!(fs::read_link(&stable_vibe).unwrap(), gen_vibe);
        assert!(ops.verify_recorded_launcher(&home, &stable_vibe).await);
    }

    #[test]
    fn windows_sibling_cmd_collision_refused_in_discovery_before_stop() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        let private_root = root.path().join("bot.avibe.desktop").join("runtime");
        let gen_dir = home.join("runtime").join("install-generations").join("gen-1");
        let gen_bin = gen_dir.join("bin");
        let env_dir = gen_dir.join("uv").join("tools").join("avibe-os");
        fs::create_dir_all(&gen_bin).unwrap();
        fs::create_dir_all(&env_dir).unwrap();
        fs::create_dir_all(&private_root).unwrap();
        fs::write(env_dir.join("pyvenv.cfg"), "home = C:\\Python312\r\n").unwrap();
        let gen_exe = gen_bin.join("vibe.exe");
        fs::write(&gen_exe, b"MZ-verified-gen-vibe").unwrap();
        let canonical_gen_exe = fs::canonicalize(&gen_exe).unwrap();
        let receipt_path_str = canonical_gen_exe.to_string_lossy().replace('\\', "\\\\");
        fs::write(
            env_dir.join("uv-receipt.toml"),
            format!(
                "[tool]\nrequirements = [ {{ name = \"avibe-os\" }} ]\nentrypoints = [ {{ name = \"vibe.exe\", install-path = \"{receipt_path_str}\" }} ]\n"
            ),
        )
        .unwrap();

        let stable_bin = root.path().join("local-bin");
        fs::create_dir_all(&stable_bin).unwrap();
        let vibe_exe = stable_bin.join("vibe.exe");
        fs::write(&vibe_exe, b"MZ-verified-gen-vibe").unwrap();
        fs::write(
            stable_bin.join(".vibe.exe.avibe-generation"),
            format!("{}\n", gen_dir.display()),
        )
        .unwrap();

        let ctx = ScriptLauncherDiscoveryContext {
            avibe_home: home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![vibe_exe.clone()],
            is_windows: true,
        };
        assert_eq!(discover_verified_script_launcher(&ctx), Ok(vibe_exe.clone()));

        let sibling_cmd = stable_bin.join("vibe.cmd");
        fs::write(&sibling_cmd, b"@echo off\r\necho unrelated\r\n").unwrap();
        assert_eq!(
            discover_verified_script_launcher(&ctx),
            Err(LauncherVerificationError::LauncherUnverified)
        );
        assert_eq!(fs::read(&sibling_cmd).unwrap(), b"@echo off\r\necho unrelated\r\n");
    }

    #[tokio::test(start_paused = true)]
    async fn startup_recovery_mine_incomplete_trampoline_keeps_journal_without_stopping_bundle() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));
        assert!(store.begin_in_progress(
            &home,
            PathBuf::from("C:\\Users\\Alice\\.local\\bin\\vibe.exe"),
            false,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();
        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Mine { ready: true }),
                mine_recovery_trampoline_state: Some(crate::trampoline::TrampolineRecoveryState::Incomplete),
                ..Default::default()
            },
        );
        *ops.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &ops,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        assert!(store.has_pending_journal(&home));
        assert!(!ops.events().contains(&"stop_bundled_for_rollback".to_owned()));
    }

    #[tokio::test(start_paused = true)]
    async fn rolled_back_takeover_marks_offer_answered_across_immediate_and_recovery_paths() {
        let root = tempfile::tempdir().unwrap();
        let launcher = PathBuf::from("/Users/test/.local/bin/vibe");

        // 1. Immediate rollback (post-stop `BundledReady` -> `FailedRestored`):
        //    marks `offer_dismissed = true`, clears journal, keeps `migrated_at = None`,
        //    suppresses first-open Ask (`should_prompt = false`), and leaves Settings eligible.
        let home_imm = root.path().join("home-immediate");
        fs::create_dir_all(&home_imm).unwrap();
        let store_imm = MigrationStore::new(root.path().join("store-immediate.json"));
        let ops_imm = FakeTakeoverOps::new(
            home_imm.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Disabled),
                bundled_result: Some(BundledStartResult::Failed {
                    step: TakeoverStep::BundledReady,
                    reason: Some(TakeoverFailureReason::BundledNotReady),
                    spawned: true,
                }),
                ..Default::default()
            },
        );
        let (outcome, ready) =
            run_takeover(&ops_imm, &store_imm, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert!(ready.is_none());
        assert_eq!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::BundledReady,
                reason: Some(TakeoverFailureReason::BundledNotReady),
            }
        );
        let rec_imm = store_imm
            .load_for_home(&home_imm)
            .expect("record after immediate rollback");
        assert!(rec_imm.offer_dismissed, "immediate rollback must mark offer answered");
        assert!(rec_imm.in_progress.is_none());
        assert!(rec_imm.migrated_at.is_none());
        let status_imm = inspect_offer_status(&ops_imm, &store_imm, true, false, None).await;
        assert!(status_imm.eligible, "Settings > General row must remain eligible");
        assert!(!status_imm.should_prompt, "first-open Ask must not re-offer");
        assert!(!status_imm.managed_by_desktop);
        assert!(status_imm.refusal_code.is_none());

        // 2. Immediate rollback (pre-stop `AutostartOff` -> `FailedRestored`):
        let home_as = root.path().join("home-autostart");
        fs::create_dir_all(&home_as).unwrap();
        let store_as = MigrationStore::new(root.path().join("store-autostart.json"));
        let ops_as = FakeTakeoverOps::new(
            home_as.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                autostart_off_leaves_loaded: true,
                ..Default::default()
            },
        );
        let (outcome_as, _) =
            run_takeover(&ops_as, &store_as, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert_eq!(
            outcome_as,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::AutostartOff,
                reason: Some(TakeoverFailureReason::AutostartDisableFailed),
            }
        );
        let rec_as = store_as
            .load_for_home(&home_as)
            .expect("record after autostart rollback");
        assert!(rec_as.offer_dismissed, "autostart rollback must mark offer answered");
        assert!(rec_as.in_progress.is_none());
        assert!(rec_as.migrated_at.is_none());
        assert!(!store_as.should_prompt_for_home(&home_as));

        // 3. Recovery rollback Case (b): crashed attempt left journal, script service stayed Held + Unmanaged.
        let home_rec_b = root.path().join("home-recovery-b");
        fs::create_dir_all(&home_rec_b).unwrap();
        let store_rec_b = MigrationStore::new(root.path().join("store-recovery-b.json"));
        assert!(store_rec_b.begin_in_progress(
            &home_rec_b,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal_b = store_rec_b.load_for_home(&home_rec_b).unwrap().in_progress.unwrap();
        let ops_rec_b = FakeTakeoverOps::new(
            home_rec_b.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                initial_autostart: Some(AutostartState::Disabled),
                ..Default::default()
            },
        );
        *ops_rec_b.bundled_presence.lock().unwrap() = Presence::Unmanaged;
        assert_eq!(
            recover_pending_journal(
                &ops_rec_b,
                &store_rec_b,
                &home_rec_b,
                &journal_b,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::RolledBack
        );
        let rec_b = store_rec_b.load_for_home(&home_rec_b).expect("record after case (b)");
        assert!(
            rec_b.offer_dismissed,
            "case (b) recovery rollback must mark offer answered"
        );
        assert!(rec_b.in_progress.is_none());
        assert!(rec_b.migrated_at.is_none());
        let status_b = inspect_offer_status(&ops_rec_b, &store_rec_b, true, false, None).await;
        assert!(
            status_b.eligible,
            "Settings > General row must remain eligible after recovery"
        );
        assert!(
            !status_b.should_prompt,
            "relaunch after case (b) rollback must not re-offer Ask"
        );
        assert!(status_b.refusal_code.is_none());

        // 4. Recovery rollback Case (c): crashed attempt left journal, home empty (Free + Absent) -> restarted script.
        let home_rec_c = root.path().join("home-recovery-c");
        fs::create_dir_all(&home_rec_c).unwrap();
        let store_rec_c = MigrationStore::new(root.path().join("store-recovery-c.json"));
        assert!(store_rec_c.begin_in_progress(
            &home_rec_c,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal_c = store_rec_c.load_for_home(&home_rec_c).unwrap().in_progress.unwrap();
        let ops_rec_c = FakeTakeoverOps::new(
            home_rec_c.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                initial_autostart: Some(AutostartState::Disabled),
                ..Default::default()
            },
        );
        *ops_rec_c.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_rec_c,
                &store_rec_c,
                &home_rec_c,
                &journal_c,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::RolledBack
        );
        let rec_c = store_rec_c.load_for_home(&home_rec_c).expect("record after case (c)");
        assert!(
            rec_c.offer_dismissed,
            "case (c) recovery rollback must mark offer answered"
        );
        assert!(rec_c.in_progress.is_none());
        assert!(rec_c.migrated_at.is_none());
        let status_c = inspect_offer_status(&ops_rec_c, &store_rec_c, true, false, None).await;
        assert!(
            status_c.eligible,
            "Settings > General row must remain eligible after case (c)"
        );
        assert!(
            !status_c.should_prompt,
            "relaunch after case (c) rollback must not re-offer Ask"
        );
        assert!(status_c.refusal_code.is_none());

        // 5. Negative: incomplete rollback (live `FailedRestoreIncomplete` AND recovery `RollbackIncomplete`)
        //    must NEVER mark `offer_dismissed = true` and must preserve `in_progress`.
        let home_inc_live = root.path().join("home-incomplete-live");
        fs::create_dir_all(&home_inc_live).unwrap();
        let store_inc_live = MigrationStore::new(root.path().join("store-incomplete-live.json"));
        let ops_inc_live = FakeTakeoverOps::new(
            home_inc_live.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                unknown_with_absent_after_stop: true,
                ..Default::default()
            },
        );
        let (outcome_inc, _) = run_takeover(
            &ops_inc_live,
            &store_inc_live,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert!(matches!(outcome_inc, TakeoverOutcome::FailedRestoreIncomplete { .. }));
        let rec_inc_live = store_inc_live
            .load_for_home(&home_inc_live)
            .expect("incomplete live record");
        assert!(rec_inc_live.in_progress.is_some());
        assert!(
            !rec_inc_live.offer_dismissed,
            "incomplete live rollback must not set offer_dismissed"
        );

        let home_inc_rec = root.path().join("home-incomplete-rec");
        fs::create_dir_all(&home_inc_rec).unwrap();
        let store_inc_rec = MigrationStore::new(root.path().join("store-incomplete-rec.json"));
        assert!(store_inc_rec.begin_in_progress(
            &home_inc_rec,
            launcher.clone(),
            true,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal_inc = store_inc_rec.load_for_home(&home_inc_rec).unwrap().in_progress.unwrap();
        let ops_inc_rec = FakeTakeoverOps::new(
            home_inc_rec.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                rollback_never_ready: true,
                ..Default::default()
            },
        );
        *ops_inc_rec.bundled_presence.lock().unwrap() = Presence::Absent;
        assert_eq!(
            recover_pending_journal(
                &ops_inc_rec,
                &store_inc_rec,
                &home_inc_rec,
                &journal_inc,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
        let rec_inc = store_inc_rec
            .load_for_home(&home_inc_rec)
            .expect("incomplete recovery record");
        assert!(rec_inc.in_progress.is_some());
        assert!(
            !rec_inc.offer_dismissed,
            "incomplete recovery rollback must not set offer_dismissed"
        );

        // 6. Negative: fail-closed when atomic rollback persistence fails (newer schema version) ->
        //    recovery returns `RollbackIncomplete` rather than clearing without persisting `offer_dismissed`.
        let home_fc = root.path().join("home-fail-closed");
        fs::create_dir_all(&home_fc).unwrap();
        let store_fc_path = root.path().join("store-fail-closed.json");
        let store_fc = MigrationStore::new(store_fc_path.clone());
        assert!(store_fc.begin_in_progress(
            &home_fc,
            launcher,
            false,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
        ));
        let journal_fc = store_fc.load_for_home(&home_fc).unwrap().in_progress.unwrap();
        fs::write(&store_fc_path, r#"{"schema_version": 99, "homes": {}}"#).unwrap();
        let ops_fc = FakeTakeoverOps::new(
            home_fc.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                initial_presence: Some(Presence::Unmanaged),
                ..Default::default()
            },
        );
        *ops_fc.bundled_presence.lock().unwrap() = Presence::Unmanaged;
        assert_eq!(
            recover_pending_journal(
                &ops_fc,
                &store_fc,
                &home_fc,
                &journal_fc,
                &BootstrapLog::disabled(),
                fast_timeouts(),
            )
            .await,
            JournalRecoveryOutcome::RollbackIncomplete
        );
    }

    #[cfg(windows)]
    #[tokio::test]
    async fn host_takeover_ops_windows_install_verify_and_restore_roundtrip() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let install_root = app_dir.join("runtime");
        let rt_root = install_root
            .join("trees.noindex")
            .join("3.2.15")
            .join("aaaaaaaaaaaaaaaa");
        let py_bin = rt_root.join("python").join("python.cmd");
        fs::create_dir_all(py_bin.parent().unwrap()).unwrap();
        fs::create_dir_all(rt_root.join("bin")).unwrap();
        fs::write(rt_root.join(".avibe-runtime.json"), "{}\r\n").unwrap();
        fs::write(&py_bin, "@echo off\r\necho {\"version\":\"3.2.15\"}\r\nexit /b 0\r\n").unwrap();

        let pointer_path = crate::trampoline::pointer_path_for_install_root(&install_root).unwrap();
        let pointer = crate::trampoline::CurrentRuntimePointer::new(
            "3.2.15".into(),
            "a".repeat(64),
            rt_root.clone(),
            py_bin.clone(),
            rt_root.join("tools").join("node.exe"),
            rt_root.join("tools").join("npm-cli.js"),
            app_dir.join("backends"),
        );
        crate::trampoline::write_current_runtime_pointer(&pointer_path, &pointer).unwrap();

        let gen_dir = home.join("runtime").join("install-generations").join("20261221-win");
        let gen_bin = gen_dir.join("bin");
        let gen_env = gen_dir.join("uv").join("tools").join("avibe-os");
        fs::create_dir_all(&gen_bin).unwrap();
        fs::create_dir_all(&gen_env).unwrap();
        fs::write(gen_env.join("pyvenv.cfg"), "home = C:\\Python312\r\n").unwrap();
        let gen_exe = gen_bin.join("vibe.exe");
        fs::write(&gen_exe, b"MZ-verified-win-gen-vibe").unwrap();
        let canonical_gen_exe = fs::canonicalize(&gen_exe).unwrap();
        let receipt_path_str = canonical_gen_exe.to_string_lossy().replace('\\', "\\\\");
        fs::write(
            gen_env.join("uv-receipt.toml"),
            format!(
                "[tool]\nrequirements = [ {{ name = \"avibe-os\" }} ]\nentrypoints = [ {{ name = \"vibe.exe\", install-path = \"{receipt_path_str}\" }} ]\n"
            ),
        )
        .unwrap();

        let stable_bin = root.path().join("local-bin");
        fs::create_dir_all(&stable_bin).unwrap();
        let stable_exe = stable_bin.join("vibe.exe");
        fs::write(&stable_exe, b"MZ-verified-win-gen-vibe").unwrap();
        fs::write(
            stable_bin.join(".vibe.exe.avibe-generation"),
            format!("{}\n", gen_dir.display()),
        )
        .unwrap();

        let host = Arc::new(
            crate::bundled_runtime_host(
                root.path().join("bundle"),
                install_root.clone(),
                app_dir.join("backends"),
                BootstrapLog::disabled(),
            )
            .unwrap(),
        );
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        let ops = HostTakeoverOps::new(host, origin, Some(home.clone()))
            .unwrap()
            .with_platform_supported(true);

        let backup_dir = ops
            .install_trampoline(&home, &stable_exe)
            .await
            .expect("install win trampoline");
        assert!(ops.is_trampoline_installed(&stable_exe).await);
        assert!(ops.trampoline_backup_exists(&backup_dir).await);
        assert!(!stable_exe.exists());

        // Real cmd.exe smoke-test via HostTakeoverOps::verify_installed_trampoline!
        assert!(ops.verify_installed_trampoline(&stable_exe, &home).await);

        // Real HostTakeoverOps::restore_trampoline_backup restores vibe.exe and deletes vibe.cmd!
        assert!(ops.restore_trampoline_backup(&stable_exe, &backup_dir).await);
        assert!(!ops.is_trampoline_installed(&stable_exe).await);
        assert_eq!(fs::read(&stable_exe).unwrap(), b"MZ-verified-win-gen-vibe");
        assert!(ops.verify_recorded_launcher(&home, &stable_exe).await);
    }

    /// Host-level Windows rehearsal exercised on a hosted `windows-latest`
    /// runner (`scripts/smoke_windows_desktop_takeover.ps1`) against a real
    /// `install.ps1` script install, a real running Windows script service,
    /// and a real extracted Desktop bundled Runtime.
    ///
    /// Runs three real cases in sequence with ZERO production test hooks:
    ///   1. DECLINE (`dismiss_offer`): script service & `vibe.exe` untouched.
    ///   2. FAILED COMPLETION (fault injected ONLY by this test's wrapper
    ///      making the test's `desktop-migration.json` unreadable right before
    ///      `record_completed`): real `rollback(...)` restores `vibe.exe`,
    ///      removes `vibe.cmd`, stops bundled Runtime, and leaves the real
    ///      script service running and healthy.
    ///   3. ACCEPT: real `run_takeover` succeeds end-to-end, leaving the
    ///      bundled Runtime serving (`Presence::Mine`), `vibe.cmd` installed,
    ///      `current-runtime.json` written, and `vibe.exe` removed.
    #[cfg(windows)]
    #[ignore]
    #[tokio::test]
    async fn windows_hosted_takeover_rehearsal() {
        struct CorruptStoreBeforeCompleteOps {
            inner: HostTakeoverOps,
            store_path: PathBuf,
            armed: AtomicBool,
        }

        #[async_trait]
        impl TakeoverOps for CorruptStoreBeforeCompleteOps {
            fn is_supported_platform(&self) -> bool {
                self.inner.is_supported_platform()
            }
            fn origin(&self) -> LoopbackOrigin {
                self.inner.origin()
            }
            fn bound_avibe_home(&self) -> Option<PathBuf> {
                self.inner.bound_avibe_home()
            }
            fn has_bundled_runtime(&self) -> bool {
                self.inner.has_bundled_runtime()
            }
            fn bundled_runtime_version(&self) -> Option<String> {
                self.inner.bundled_runtime_version()
            }
            async fn expected_bundled_runtime_id(&self) -> Option<String> {
                self.inner.expected_bundled_runtime_id().await
            }
            async fn fetch_script_runtime_version(&self) -> Option<String> {
                self.inner.fetch_script_runtime_version().await
            }
            async fn check_database_revision(&self, checked_home: &Path) -> DatabaseRevisionCheck {
                self.inner.check_database_revision(checked_home).await
            }
            async fn resolve_verified_script_launcher(
                &self,
                checked_home: &Path,
            ) -> Result<PathBuf, LauncherVerificationError> {
                self.inner.resolve_verified_script_launcher(checked_home).await
            }
            async fn verify_recorded_launcher(&self, avibe_home: &Path, recorded: &Path) -> bool {
                self.inner.verify_recorded_launcher(avibe_home, recorded).await
            }
            async fn autostart_state(&self, launcher: &Path, checked_home: &Path) -> AutostartState {
                self.inner.autostart_state(launcher, checked_home).await
            }
            async fn autostart_off(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
                self.inner.autostart_off(launcher, checked_home).await
            }
            async fn autostart_on(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
                self.inner.autostart_on(launcher, checked_home).await
            }
            async fn stop_script(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
                self.inner.stop_script(launcher, checked_home).await
            }
            async fn start_script(&self, launcher: &Path, checked_home: &Path) -> ExternalVerbOutcome {
                self.inner.start_script(launcher, checked_home).await
            }
            async fn service_lock_state(&self, checked_home: &Path) -> LockState {
                self.inner.service_lock_state(checked_home).await
            }
            async fn verify_origin_owned_by_home(&self, checked_home: &Path) -> bool {
                self.inner.verify_origin_owned_by_home(checked_home).await
            }
            async fn probe_presence(&self) -> Presence {
                self.inner.probe_presence().await
            }
            async fn probe_bundled_presence(&self) -> Presence {
                self.inner.probe_bundled_presence().await
            }
            fn clear_external_fence(&self) -> Option<ExternalFenceToken> {
                self.inner.clear_external_fence()
            }
            fn restore_external_fence(&self, token: ExternalFenceToken) {
                self.inner.restore_external_fence(token)
            }
            async fn restore_external_adoption(&self) -> bool {
                self.inner.restore_external_adoption().await
            }
            async fn start_bundled(&self, checked_home: &Path) -> BundledStartResult {
                self.inner.start_bundled(checked_home).await
            }
            async fn stop_bundled_for_rollback(&self, checked_home: &Path, settle_timeout: Duration) -> bool {
                self.inner.stop_bundled_for_rollback(checked_home, settle_timeout).await
            }
            async fn publish_current_runtime_pointer(&self) -> bool {
                self.inner.publish_current_runtime_pointer().await
            }
            fn planned_trampoline_backup_dir(&self, launcher: &Path) -> Option<PathBuf> {
                self.inner.planned_trampoline_backup_dir(launcher)
            }
            async fn is_trampoline_installed(&self, launcher: &Path) -> bool {
                self.inner.is_trampoline_installed(launcher).await
            }
            async fn trampoline_backup_exists(&self, backup_dir: &Path) -> bool {
                self.inner.trampoline_backup_exists(backup_dir).await
            }
            async fn install_trampoline(
                &self,
                checked_home: &Path,
                launcher: &Path,
            ) -> Result<PathBuf, TakeoverFailureReason> {
                self.inner.install_trampoline(checked_home, launcher).await
            }
            async fn verify_installed_trampoline(&self, launcher: &Path, checked_home: &Path) -> bool {
                let ok = self.inner.verify_installed_trampoline(launcher, checked_home).await;
                if ok && self.armed.swap(false, Ordering::SeqCst) {
                    // Host-level test fault: make store.record_completed fail with NewerSchema!
                    let _ = fs::write(&self.store_path, r#"{"schema_version": 99, "homes": {}}"#);
                }
                ok
            }
            async fn restore_trampoline_backup(&self, launcher: &Path, backup_dir: &Path) -> bool {
                self.inner.restore_trampoline_backup(launcher, backup_dir).await
            }
            async fn reconcile_trampoline_on_mine_recovery(
                &self,
                launcher: &Path,
                backup_dir: Option<&Path>,
            ) -> crate::trampoline::TrampolineRecoveryState {
                self.inner
                    .reconcile_trampoline_on_mine_recovery(launcher, backup_dir)
                    .await
            }
        }

        let home = PathBuf::from(std::env::var("AVIBE_WIN_REHEARSAL_HOME").expect("AVIBE_WIN_REHEARSAL_HOME"));
        let origin_raw = std::env::var("AVIBE_WIN_REHEARSAL_ORIGIN").expect("AVIBE_WIN_REHEARSAL_ORIGIN");
        let bundle_dir =
            PathBuf::from(std::env::var("AVIBE_WIN_REHEARSAL_BUNDLE_DIR").expect("AVIBE_WIN_REHEARSAL_BUNDLE_DIR"));
        let install_root =
            PathBuf::from(std::env::var("AVIBE_WIN_REHEARSAL_INSTALL_ROOT").expect("AVIBE_WIN_REHEARSAL_INSTALL_ROOT"));
        let backends_root = PathBuf::from(
            std::env::var("AVIBE_WIN_REHEARSAL_BACKENDS_ROOT").expect("AVIBE_WIN_REHEARSAL_BACKENDS_ROOT"),
        );
        let launcher =
            PathBuf::from(std::env::var("AVIBE_WIN_REHEARSAL_LAUNCHER").expect("AVIBE_WIN_REHEARSAL_LAUNCHER"));
        let result_path =
            PathBuf::from(std::env::var("AVIBE_WIN_REHEARSAL_RESULT_JSON").expect("AVIBE_WIN_REHEARSAL_RESULT_JSON"));

        let origin = LoopbackOrigin::parse(&origin_raw).expect("parse origin");
        let sibling_cmd = crate::trampoline::windows_trampoline_sibling_path(&launcher).expect("sibling cmd");
        let app_dir = install_root.parent().expect("app dir").to_path_buf();
        let store_path = app_dir.join(MIGRATION_STATE_FILE_NAME);
        let _ = fs::remove_file(&store_path);

        let host = Arc::new(
            crate::bundled_runtime_host(
                bundle_dir,
                install_root.clone(),
                backends_root,
                BootstrapLog::disabled(),
            )
            .expect("bundled_runtime_host"),
        );
        let ops = HostTakeoverOps::new(host.clone(), origin.clone(), Some(home.clone()))
            .expect("HostTakeoverOps")
            .with_platform_supported(true);
        let store = MigrationStore::new(store_path.clone());
        let timeouts = TakeoverTimeouts::default();

        // 0. Prove ownership & discovery on real Windows install.ps1 service (USERPROFILE default home).
        assert!(
            ops.verify_origin_owned_by_home(&home).await,
            "VERIFY_ORIGIN_OWNER_SCRIPT must accept real Windows script service"
        );
        let discovered = ops
            .resolve_verified_script_launcher(&home)
            .await
            .expect("discover real install.ps1 vibe.exe");
        assert_eq!(
            fs::canonicalize(&discovered).unwrap(),
            fs::canonicalize(&launcher).unwrap()
        );

        // 1. DECLINE path: inspect eligible + should_prompt -> dismiss_offer -> should_prompt becomes false,
        //    vibe.exe untouched, no vibe.cmd, script service remains Unmanaged + lock Held.
        let status_before_decline = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(
            status_before_decline.eligible && status_before_decline.should_prompt,
            "expected eligible offer before decline: {status_before_decline:?}"
        );
        assert!(store.dismiss_offer(&home));
        let status_after_decline = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(
            !status_after_decline.should_prompt,
            "dismissed offer must not re-prompt"
        );
        assert!(launcher.exists() && !sibling_cmd.exists());
        assert_eq!(ops.probe_presence().await, Presence::Unmanaged);
        assert_eq!(ops.service_lock_state(&home).await, LockState::Held);

        // 2. FAILED COMPLETION path (host-level fault at RecordCompleted):
        //    use a fresh store path for the fault case so we can corrupt it right after trampoline verify.
        let fault_store_path = app_dir.join("desktop-migration-fault-test.json");
        let _ = fs::remove_file(&fault_store_path);
        let fault_store = MigrationStore::new(fault_store_path.clone());
        let fault_ops = CorruptStoreBeforeCompleteOps {
            inner: HostTakeoverOps::new(host.clone(), origin.clone(), Some(home.clone()))
                .expect("fault ops")
                .with_platform_supported(true),
            store_path: fault_store_path.clone(),
            armed: AtomicBool::new(true),
        };
        let (fault_outcome, fault_ready) =
            run_takeover(&fault_ops, &fault_store, &BootstrapLog::disabled(), timeouts, |_| {}).await;
        assert!(fault_ready.is_none());
        // Note: `record_completed` fails AND `clear_in_progress` also sees the
        // schema-99 file, so rollback restores the script service + vibe.exe
        // and reports `FailedRestoreIncomplete` (or `FailedRestored`). The key
        // invariant: original `vibe.exe` is restored, `vibe.cmd` is removed,
        // and the REAL script service is RUNNING and HEALTHY (`Unmanaged` + `Held`)!
        assert!(
            matches!(
                fault_outcome,
                TakeoverOutcome::FailedRestored {
                    failed_step: TakeoverStep::RecordCompleted,
                    ..
                } | TakeoverOutcome::FailedRestoreIncomplete {
                    failed_step: TakeoverStep::RecordCompleted,
                    ..
                }
            ),
            "unexpected fault outcome: {fault_outcome:?}"
        );
        assert!(launcher.exists(), "rollback MUST restore original vibe.exe");
        assert!(!sibling_cmd.exists(), "rollback MUST remove vibe.cmd");
        assert_eq!(
            ops.probe_presence().await,
            Presence::Unmanaged,
            "failed completion MUST leave the script service running and healthy"
        );
        assert_eq!(ops.service_lock_state(&home).await, LockState::Held);
        assert!(ops.verify_origin_owned_by_home(&home).await);
        let _ = fs::remove_file(&fault_store_path);

        // 3. ACCEPT path: fresh store -> real run_takeover succeeds end-to-end!
        let _ = fs::remove_file(&store_path);
        let accept_store = MigrationStore::new(store_path.clone());
        let accept_ops = HostTakeoverOps::new(host.clone(), origin.clone(), Some(home.clone()))
            .expect("accept ops")
            .with_platform_supported(true);
        let (accept_outcome, accept_ready) =
            run_takeover(&accept_ops, &accept_store, &BootstrapLog::disabled(), timeouts, |_| {}).await;
        assert!(
            matches!(accept_outcome, TakeoverOutcome::Succeeded { .. }),
            "ACCEPT take-over must succeed: {accept_outcome:?}"
        );
        assert!(accept_ready.is_some());
        assert!(!launcher.exists(), "vibe.exe must be removed after ACCEPT");
        assert!(
            crate::trampoline::is_desktop_trampoline_file(&sibling_cmd),
            "vibe.cmd trampoline must be installed after ACCEPT"
        );
        assert!(
            matches!(
                accept_ops.probe_bundled_presence().await,
                Presence::Mine { ready: true }
            ),
            "bundled Runtime must be serving Presence::Mine after ACCEPT"
        );

        let runtime_id = accept_ops.expected_bundled_runtime_id().await.expect("runtime_id");
        let summary = serde_json::json!({
            "origin_owner_verified": true,
            "decline_ok": true,
            "failed_completion_restored_script_service": true,
            "accept_ok": true,
            "runtime_id": runtime_id,
        });
        fs::write(&result_path, serde_json::to_string_pretty(&summary).unwrap()).expect("write summary");
    }

    #[tokio::test(start_paused = true)]
    async fn reoffer_dismissed_clears_when_desktop_manages_again_and_prompts_once_per_occurrence() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        let fresh_home = root.path().join(".avibe-fresh");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&fresh_home).unwrap();
        let store_path = root.path().join(MIGRATION_STATE_FILE_NAME);
        let store = MigrationStore::new(store_path.clone());

        // Desktop-only home: clear_reoffer_dismissed_if_set is strictly read-only.
        assert!(!store.clear_reoffer_dismissed_if_set(&fresh_home));
        assert!(!store_path.exists());

        // Legacy rc8-rc14 migrated record (migrated_at set, offer_dismissed=true,
        // no reoffer_dismissed field): prompts ONCE when an unmanaged script service appears.
        let key = home_key(&home).unwrap();
        let legacy_migrated = serde_json::json!({
            "schema_version": 1,
            "homes": {
                key: {
                    "offer_dismissed": true,
                    "migrated_at": "2026-12-22T10:00:00Z",
                    "original_launcher": "/Users/test/.local/bin/vibe",
                    "launcher_backup_path": "/Users/test/backup"
                }
            }
        });
        fs::write(&store_path, legacy_migrated.to_string()).unwrap();

        let ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                takeover_launcher_result: Some(Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                    script_launcher: home.join("runtime/install-generations/gen1/bin/vibe"),
                    trampoline_path: PathBuf::from("/Users/test/.local/bin/vibe"),
                })),
                ..Default::default()
            },
        );
        let first_offer = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(first_offer.eligible);
        assert!(first_offer.should_prompt);
        assert_eq!(first_offer.refusal_code, None);

        // User clicks "Not now" -> stops prompting across reloads, Settings remains eligible.
        assert!(store.dismiss_offer(&home));
        let after_decline = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(after_decline.eligible);
        assert!(!after_decline.should_prompt);
        assert_eq!(after_decline.refusal_code, None);
        let migrated_before = store.load_for_home(&home).unwrap().migrated_at.clone();

        // User later stops the script service and reopens Desktop so Desktop manages the
        // home again (migrated_at unchanged) -> reoffer_dismissed clears.
        assert!(store.clear_reoffer_dismissed_if_set(&home));
        assert!(!store.clear_reoffer_dismissed_if_set(&home));
        assert_eq!(store.load_for_home(&home).unwrap().migrated_at, migrated_before);

        // Weeks later the script service is started again -> prompts once again!
        let second_occurrence = inspect_offer_status(&ops, &store, true, false, None).await;
        assert!(second_occurrence.eligible);
        assert!(second_occurrence.should_prompt);
        assert_eq!(second_occurrence.refusal_code, None);
    }

    #[cfg(unix)]
    #[test]
    fn state_a_and_state_b_launcher_discovery_verifies_generation_and_fails_closed_on_conflicts() {
        use std::os::unix::fs::{symlink, PermissionsExt};

        let root = tempfile::tempdir().unwrap();
        let avibe_home = root.path().join(".avibe");
        let bin_dir = root.path().join("bin");
        let private_root = root.path().join("private-runtime");
        let pointer_path = root.path().join("current-runtime.json");
        let backup_root = root.path().join("launcher-backups");
        fs::create_dir_all(&avibe_home).unwrap();
        fs::create_dir_all(&bin_dir).unwrap();
        fs::create_dir_all(&private_root).unwrap();
        fs::write(&pointer_path, "{}\n").unwrap();

        // Build one valid install generation under `<avibe_home>/runtime/install-generations/gen1`.
        let gen_dir = avibe_home.join("runtime/install-generations/gen1");
        let gen_bin = gen_dir.join("bin");
        let env_dir = gen_dir.join("tools/avibe-os");
        let env_bin = env_dir.join("bin");
        fs::create_dir_all(&gen_bin).unwrap();
        fs::create_dir_all(&env_bin).unwrap();
        let py = env_bin.join("python3");
        fs::write(&py, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&py, fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(env_dir.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
        let gen_vibe = gen_bin.join("vibe");
        let canonical_gen_bin = fs::canonicalize(&gen_bin).unwrap();
        let receipt = format!(
            "[tool]\nrequirements = [{{ name = \"avibe-os\" }}]\nentrypoints = [{{ name = \"vibe\", install-path = \"{}\" }}]\n",
            canonical_gen_bin.join("vibe").display()
        );
        fs::write(env_dir.join("uv-receipt.toml"), receipt).unwrap();
        fs::write(
            &gen_vibe,
            format!("#!{}\nfrom vibe.cli import main\nmain()\n", py.display()),
        )
        .unwrap();
        fs::set_permissions(&gen_vibe, fs::Permissions::from_mode(0o755)).unwrap();

        // Stable symlink -> install trampoline + real backup (simulating completed Take-over #1).
        let stable_vibe = bin_dir.join("vibe");
        symlink(&gen_vibe, &stable_vibe).unwrap();
        let backup_dir =
            crate::trampoline::backup_and_install_trampoline(&stable_vibe, &pointer_path, &backup_root).unwrap();
        assert!(crate::trampoline::is_desktop_trampoline(&stable_vibe));
        let backup_meta_before = fs::read(backup_dir.join("backup.json")).unwrap();

        let record = HomeMigrationRecord {
            offer_dismissed: true,
            reoffer_dismissed: false,
            migrated_at: Some("2026-12-23T00:00:00Z".into()),
            original_launcher: Some(stable_vibe.clone()),
            launcher_backup_path: Some(backup_dir.clone()),
            autostart_was_on: Some(false),
            desktop_autostart_pending: false,
            in_progress: None,
            updated_at: None,
        };
        let ctx = ScriptLauncherDiscoveryContext {
            avibe_home: avibe_home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![stable_vibe.clone()],
            is_windows: false,
        };

        // First-time home (migrated_at=None) still refuses a Desktop trampoline.
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, None, None),
            Err(LauncherVerificationError::LauncherUnverified)
        );

        // State A (1): running command matches valid generation -> KeepInstalledTrampoline!
        let canonical_gen_dir = fs::canonicalize(&gen_dir).unwrap();
        let canonical_gen_vibe = fs::canonicalize(&gen_vibe).unwrap();
        let running_cmd = format!(
            "{}/tools/avibe-os/bin/python3 -m vibe.service_main",
            canonical_gen_dir.display()
        );
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&running_cmd)),
            Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                script_launcher: canonical_gen_vibe.clone(),
                trampoline_path: stable_vibe.clone(),
            })
        );
        assert!(verify_single_recorded_re_takeover_launcher(
            &avibe_home,
            &private_root,
            &canonical_gen_vibe,
            false
        ));

        // State A (2): running command unavailable -> falls back to verified backup target.
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), None),
            Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                script_launcher: canonical_gen_vibe.clone(),
                trampoline_path: stable_vibe.clone(),
            })
        );

        // Fail closed when running service command comes from a source checkout
        // (including POSIX shlex single-quoted paths with spaces!).
        let checkout = root.path().join("My Projects/src-checkout");
        fs::create_dir_all(checkout.join("storage")).unwrap();
        fs::write(checkout.join("pyproject.toml"), "[project]\nname='avibe-os'\n").unwrap();
        fs::write(checkout.join("storage/migrations.py"), "").unwrap();
        let checkout_cmd = format!("'{}/.venv/bin/python3' -m vibe.service_main", checkout.display());
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&checkout_cmd)),
            Err(LauncherVerificationError::SourceCheckout)
        );

        // Fail closed when running service command points to an external venv
        // or Desktop private runtime ("Application Support"): NEVER fall back to backup!
        let ext_venv_cmd = format!(
            "'{}/other venv/bin/python3' -m vibe.service_main",
            root.path().display()
        );
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&ext_venv_cmd)),
            Err(LauncherVerificationError::LauncherUnverified)
        );
        let private_cmd = "'/Users/alice/Library/Application Support/bot.avibe.desktop/runtime/trees.noindex/3.2.15/abc/python/bin/python3' -m vibe.service_main";
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(private_cmd)),
            Err(LauncherVerificationError::LauncherUnverified)
        );

        // POSIX shlex single-quoted home WITH A SPACE matches its generation cleanly!
        let space_home = root.path().join("My Home/.avibe");
        let space_gen = space_home.join("runtime/install-generations/gen1");
        let space_gen_bin = space_gen.join("bin");
        let space_env = space_gen.join("tools/avibe-os");
        fs::create_dir_all(&space_gen_bin).unwrap();
        fs::create_dir_all(space_env.join("bin")).unwrap();
        let space_py = space_env.join("bin/python3");
        fs::write(&space_py, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&space_py, fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(space_env.join("pyvenv.cfg"), "home = /usr/bin\n").unwrap();
        let space_vibe = space_gen_bin.join("vibe");
        let canonical_space_bin = fs::canonicalize(&space_gen_bin).unwrap();
        let space_receipt = format!(
            "[tool]\nrequirements = [{{ name = \"avibe-os\" }}]\nentrypoints = [{{ name = \"vibe\", install-path = \"{}\" }}]\n",
            canonical_space_bin.join("vibe").display()
        );
        fs::write(space_env.join("uv-receipt.toml"), space_receipt).unwrap();
        fs::write(
            &space_vibe,
            format!(
                "#!/bin/sh\n'''exec' '{}' \"$0\" \"$@\"\nfrom vibe._fast_cli import main\nmain()\n",
                space_py.display()
            ),
        )
        .unwrap();
        fs::set_permissions(&space_vibe, fs::Permissions::from_mode(0o755)).unwrap();
        let space_ctx = ScriptLauncherDiscoveryContext {
            avibe_home: space_home.clone(),
            private_install_root: private_root.clone(),
            autostart_plist: None,
            candidate_launchers: vec![stable_vibe.clone()],
            is_windows: false,
        };
        let canonical_space_gen = fs::canonicalize(&space_gen).unwrap();
        let canonical_space_vibe = fs::canonicalize(&space_vibe).unwrap();
        let space_cmd = format!(
            "'{}/tools/avibe-os/bin/python3' -m vibe.service_main",
            canonical_space_gen.display()
        );
        assert_eq!(
            discover_verified_takeover_launcher(&space_ctx, Some(&record), Some(&space_cmd)),
            Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                script_launcher: canonical_space_vibe,
                trampoline_path: stable_vibe.clone(),
            })
        );

        // macOS Framework Python (`Python.app/Contents/MacOS/Python`) puts the
        // generation path in `argv[1]` (`.../vibe/service_main.py`) instead of `argv[0]`.
        let framework_gen_cmd = format!(
            "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python {}/tools/avibe-os/lib/python3.12/site-packages/vibe/service_main.py",
            canonical_gen_dir.display()
        );
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&framework_gen_cmd)),
            Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                script_launcher: canonical_gen_vibe.clone(),
                trampoline_path: stable_vibe.clone(),
            })
        );
        // Framework Python running a source checkout `main.py` or checkout `.venv`
        // `service_main.py` must be rejected as SourceCheckout.
        let framework_checkout_cmd = format!(
            "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python '{}/main.py'",
            checkout.display()
        );
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&framework_checkout_cmd)),
            Err(LauncherVerificationError::SourceCheckout)
        );
        // Generation interpreter running an external script (outside `g.env_dir`)
        // or Framework Python running Desktop's private runtime must fail closed.
        let mixed_script_cmd = format!(
            "{}/tools/avibe-os/bin/python3 '{}/other venv/lib/python3.12/site-packages/vibe/service_main.py'",
            canonical_gen_dir.display(),
            root.path().display()
        );
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&mixed_script_cmd)),
            Err(LauncherVerificationError::LauncherUnverified)
        );
        let framework_private_cmd = "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python '/Users/alice/Library/Application Support/bot.avibe.desktop/runtime/trees.noindex/3.2.15/abc/python/lib/python3.12/site-packages/vibe/service_main.py'";
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(framework_private_cmd)),
            Err(LauncherVerificationError::LauncherUnverified)
        );

        // Relative symlink target in `backup.json` resolves against `original_path.parent()`.
        let rel_backup = root.path().join("rel-backup");
        fs::create_dir_all(&rel_backup).unwrap();
        let rel_target = Path::new("../.avibe/runtime/install-generations/gen1/bin/vibe");
        fs::write(
            rel_backup.join("backup.json"),
            serde_json::json!({
                "schema_version": 1,
                "original_path": stable_vibe,
                "installed_trampoline_path": stable_vibe,
                "is_windows": false,
                "kind": "symlink",
                "target": rel_target,
                "trampoline_sha256": null,
                "backed_up_at": "2026-12-23T00:00:00Z",
            })
            .to_string(),
        )
        .unwrap();
        let rel_resolved = crate::trampoline::read_backup_generation_launcher(
            &rel_backup,
            &avibe_home.join("runtime/install-generations"),
            false,
        )
        .expect("relative symlink backup target resolves");
        assert_eq!(fs::canonicalize(&rel_resolved).unwrap(), canonical_gen_vibe);
        let rel_record = HomeMigrationRecord {
            launcher_backup_path: Some(rel_backup),
            ..record.clone()
        };
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&rel_record), None),
            Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                script_launcher: canonical_gen_vibe.clone(),
                trampoline_path: stable_vibe.clone(),
            })
        );

        // Windows `\\?\` verbatim canonical prefix and BOM-prefixed absolute generation marker.
        assert!(path_starts_with_dir(
            Path::new(r"C:\Users\My User\.avibe\runtime\install-generations\gen1\tools\avibe-os\Scripts\python.exe"),
            Path::new(r"\\?\C:\Users\My User\.avibe\runtime\install-generations\gen1"),
            true,
        ));
        assert_eq!(
            parse_command_args(
                r#""C:\Users\My User\.avibe\python.exe" "C:\Users\My User\.avibe\vibe\service_main.py""#,
                true
            ),
            Some(vec![
                r"C:\Users\My User\.avibe\python.exe".to_owned(),
                r"C:\Users\My User\.avibe\vibe\service_main.py".to_owned(),
            ])
        );
        let win_backup = root.path().join("win-backup");
        fs::create_dir_all(&win_backup).unwrap();
        fs::write(
            win_backup.join("backup.json"),
            serde_json::json!({
                "schema_version": 1,
                "original_path": r"C:\Users\Alice\.local\bin\vibe.exe",
                "installed_trampoline_path": r"C:\Users\Alice\.local\bin\vibe.cmd",
                "is_windows": true,
                "kind": "file",
                "mode": null,
                "trampoline_sha256": null,
                "generation_marker_name": ".vibe.exe.avibe-generation",
                "generation_marker_content": "\u{feff}C:\\Users\\Alice\\.avibe\\runtime\\install-generations\\gen1\r\n",
                "backed_up_at": "2026-12-23T00:00:00Z"
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(
            crate::trampoline::read_backup_generation_launcher(
                &win_backup,
                Path::new(r"C:\Users\Alice\.avibe\runtime\install-generations"),
                true,
            ),
            Some(
                PathBuf::from(r"C:\Users\Alice\.avibe\runtime\install-generations\gen1")
                    .join("bin")
                    .join("vibe.exe")
            )
        );

        // Fail closed if an unrelated unverified Avibe launcher sits beside the trampoline.
        let rogue_dir = root.path().join("rogue-bin");
        fs::create_dir_all(&rogue_dir).unwrap();
        let rogue = rogue_dir.join("vibe");
        fs::write(&rogue, "#!/usr/bin/env python3\nfrom vibe.cli import main\nmain()\n").unwrap();
        fs::set_permissions(&rogue, fs::Permissions::from_mode(0o755)).unwrap();
        let conflict_ctx = ScriptLauncherDiscoveryContext {
            candidate_launchers: vec![stable_vibe.clone(), rogue],
            ..ScriptLauncherDiscoveryContext {
                avibe_home: avibe_home.clone(),
                private_install_root: private_root.clone(),
                autostart_plist: None,
                candidate_launchers: vec![],
                is_windows: false,
            }
        };
        assert_eq!(
            discover_verified_takeover_launcher(&conflict_ctx, Some(&record), Some(&running_cmd)),
            Err(LauncherVerificationError::LauncherUnverified)
        );

        // State B (install.sh re-run replaced trampoline with a real script symlink):
        // returns ReplaceStable, and backup_and_install_trampoline never accepts a trampoline.
        assert_eq!(
            crate::trampoline::backup_and_install_trampoline(&stable_vibe, &pointer_path, &backup_root),
            Err(crate::trampoline::TrampolineError::AlreadyTrampoline)
        );
        assert_eq!(fs::read(backup_dir.join("backup.json")).unwrap(), backup_meta_before);
        fs::remove_file(&stable_vibe).unwrap();
        symlink(&gen_vibe, &stable_vibe).unwrap();
        assert_eq!(
            discover_verified_takeover_launcher(&ctx, Some(&record), Some(&running_cmd)),
            Ok(ResolvedTakeoverLauncher::ReplaceStable(stable_vibe.clone()))
        );
    }

    #[tokio::test(start_paused = true)]
    async fn state_a_retakeover_preserves_trampoline_and_backup_and_restores_script_on_failure() {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let store = MigrationStore::new(root.path().join(MIGRATION_STATE_FILE_NAME));

        let orig_stable = PathBuf::from("/Users/test/.local/bin/vibe");
        let orig_backup = root.path().join("preserved-backup");
        let gen_vibe = home.join("runtime/install-generations/gen1/bin/vibe");
        // Seed Take-over #1 with desktop_autostart_pending=true (simulating an
        // earlier DMG take-over whose Start at Login hand-off is still waiting).
        assert!(store.record_completed(&home, orig_stable.clone(), Some(orig_backup.clone()), true));
        assert!(store.has_pending_desktop_autostart(&home));

        // 0. State A with CLI login autostart ON refuses before mutating anything
        //    (vibe autostart on cannot run from an install generation on rollback).
        let autostart_on_ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_autostart: Some(AutostartState::Enabled),
                takeover_launcher_result: Some(Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                    script_launcher: gen_vibe.clone(),
                    trampoline_path: orig_stable.clone(),
                })),
                ..Default::default()
            },
        );
        let offer_autostart = inspect_offer_status(&autostart_on_ops, &store, true, false, None).await;
        assert_eq!(offer_autostart.refusal_code.as_deref(), Some("unverified_launcher"));
        assert!(!offer_autostart.should_prompt);
        let (refused_outcome, _) = run_takeover(
            &autostart_on_ops,
            &store,
            &BootstrapLog::disabled(),
            fast_timeouts(),
            |_| {},
        )
        .await;
        assert!(matches!(
            refused_outcome,
            TakeoverOutcome::RefusedUnverifiedLauncher { .. }
        ));
        assert!(autostart_on_ops.events().is_empty());

        // 1. Failed take-back in State A (start_bundled fails):
        //    rolls back cleanly, restarts script service, NEVER touches trampoline or backup,
        //    and sets reoffer_dismissed=true while preserving migrated_at & backup path.
        let fail_ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                takeover_launcher_result: Some(Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                    script_launcher: gen_vibe.clone(),
                    trampoline_path: orig_stable.clone(),
                })),
                bundled_result: Some(BundledStartResult::Failed {
                    step: TakeoverStep::StartBundled,
                    reason: Some(TakeoverFailureReason::BundledLaunchFailed),
                    spawned: false,
                }),
                ..Default::default()
            },
        );
        let (fail_outcome, fail_ready) =
            run_takeover(&fail_ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert!(matches!(
            fail_outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::StartBundled,
                ..
            }
        ));
        assert!(fail_ready.is_none());
        assert_eq!(fail_ops.probe_presence().await, Presence::Unmanaged);
        assert_eq!(fail_ops.service_lock_state(&home).await, LockState::Held);
        assert!(fail_ops.events().contains(&"start_script".to_owned()));
        assert!(!fail_ops.events().contains(&"install_trampoline".to_owned()));
        assert!(!fail_ops.events().contains(&"restore_trampoline".to_owned()));
        let rec_after_fail = store.load_for_home(&home).unwrap();
        assert!(rec_after_fail.migrated_at.is_some());
        assert!(rec_after_fail.reoffer_dismissed);
        assert_eq!(rec_after_fail.original_launcher, Some(orig_stable.clone()));
        assert_eq!(rec_after_fail.launcher_backup_path, Some(orig_backup.clone()));

        // 2. Happy-path take-back in State A (e.g. triggered from Settings):
        //    stops script, starts bundled, publishes pointer, verifies trampoline,
        //    NEVER calls install_trampoline, preserves original_launcher & backup path,
        //    and clears reoffer_dismissed.
        let ok_ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                takeover_launcher_result: Some(Ok(ResolvedTakeoverLauncher::KeepInstalledTrampoline {
                    script_launcher: gen_vibe.clone(),
                    trampoline_path: orig_stable.clone(),
                })),
                ..Default::default()
            },
        );
        let (ok_outcome, ok_ready) =
            run_takeover(&ok_ops, &store, &BootstrapLog::disabled(), fast_timeouts(), |_| {}).await;
        assert!(matches!(ok_outcome, TakeoverOutcome::Succeeded { .. }));
        assert!(ok_ready.is_some());
        assert_eq!(
            ok_ops.events(),
            vec![
                "stop_script",
                "clear_fence",
                "start_bundled",
                "publish_pointer",
                "verify_trampoline",
            ]
        );
        let rec_after_ok = store.load_for_home(&home).unwrap();
        assert!(rec_after_ok.migrated_at.is_some());
        assert!(!rec_after_ok.reoffer_dismissed);
        assert!(
            rec_after_ok.desktop_autostart_pending,
            "State A take-back must preserve a waiting desktop_autostart_pending flag"
        );
        assert_eq!(rec_after_ok.original_launcher, Some(orig_stable.clone()));
        assert_eq!(rec_after_ok.launcher_backup_path, Some(orig_backup.clone()));

        // 3. Crash-journal recovery in State A (Case a: Mine already running):
        //    verifies existing trampoline, never installs/touches backup, preserves backup path.
        assert!(store.begin_in_progress_with_trampoline(
            &home,
            gen_vibe.clone(),
            false,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
            Some(orig_stable.clone()),
        ));
        let journal = store.load_for_home(&home).unwrap().in_progress.unwrap();
        let rec_mine_ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Held),
                ..Default::default()
            },
        );
        *rec_mine_ops.bundled_presence.lock().unwrap() = Presence::Mine { ready: true };
        assert_eq!(
            recover_pending_journal(
                &rec_mine_ops,
                &store,
                &home,
                &journal,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::CompletedAlreadyRunning
        );
        assert_eq!(rec_mine_ops.events(), vec!["publish_pointer", "verify_trampoline"]);
        assert_eq!(
            store.load_for_home(&home).unwrap().launcher_backup_path,
            Some(orig_backup.clone())
        );

        // 4. Crash-journal recovery in State A (Case c: home empty):
        //    restarts script service via generation launcher, never touches trampoline/backup.
        assert!(store.begin_in_progress_with_trampoline(
            &home,
            gen_vibe,
            false,
            Some("http://127.0.0.1:5123".into()),
            Some("desktop-bundle-id".into()),
            Some(orig_stable),
        ));
        let journal_c = store.load_for_home(&home).unwrap().in_progress.unwrap();
        let rec_empty_ops = FakeTakeoverOps::new(
            home.clone(),
            FaultConfig {
                initial_lock: Some(LockState::Free),
                initial_presence: Some(Presence::Absent),
                ..Default::default()
            },
        );
        assert_eq!(
            recover_pending_journal(
                &rec_empty_ops,
                &store,
                &home,
                &journal_c,
                &BootstrapLog::disabled(),
                fast_timeouts()
            )
            .await,
            JournalRecoveryOutcome::RolledBack
        );
        assert_eq!(rec_empty_ops.events(), vec!["start_script"]);
        let rec_after_c = store.load_for_home(&home).unwrap();
        assert!(rec_after_c.reoffer_dismissed);
        assert_eq!(rec_after_c.launcher_backup_path, Some(orig_backup));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn start_script_retries_with_allow_downgrade_when_plain_start_refuses() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join(".avibe");
        fs::create_dir_all(&home).unwrap();
        let calls_log = root.path().join("calls.log");
        let stub = root.path().join("vibe");
        fs::write(
            &stub,
            format!(
                "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{}'\ncase \" $* \" in\n  *\" --allow-downgrade \"*) exit 0 ;;\n  *) exit 1 ;;\nesac\n",
                calls_log.display()
            ),
        )
        .unwrap();
        fs::set_permissions(&stub, fs::Permissions::from_mode(0o755)).unwrap();

        let host = Arc::new(
            crate::bundled_runtime_host(
                root.path().join("bundle"),
                root.path().join("runtime"),
                root.path().join("backends"),
                BootstrapLog::disabled(),
            )
            .unwrap(),
        );
        let ops = HostTakeoverOps::new(host, test_origin(), Some(home.clone())).unwrap();
        assert_eq!(ops.start_script(&stub, &home).await, ExternalVerbOutcome::Ok);
        let calls = fs::read_to_string(&calls_log).unwrap();
        assert_eq!(
            calls.lines().collect::<Vec<_>>(),
            vec!["start --no-open-browser", "start --no-open-browser --allow-downgrade"]
        );
    }
}
