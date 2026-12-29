//! Post-update rollback engine for Avibe Desktop.

use std::fs::{self, File, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};
use std::time::SystemTime;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

use crate::bootstrap::{BootstrapTrigger, RollbackStopOutcome};
use crate::migration::DatabaseRevisionCheck;
pub use crate::private_runtime::remove_path_no_follow;
use crate::status::{BootstrapNoticeCode, BootstrapPhase, BootstrapStatus};
use crate::trampoline::atomic_write_bytes;

pub const UPDATE_ROLLBACK_FILE: &str = "update-rollback.json";
pub const UPDATE_ROLLBACK_SCHEMA_VERSION: u32 = 1;
pub const MACOS_ROLLBACK_BACKUP_NAME: &str = ".avibe-rollback-previous.app";
pub const WINDOWS_ROLLBACK_BACKUP_NAME: &str = ".avibe-rollback-previous";
pub const WINDOWS_ROLLBACK_BACKUP_STAGING_NAME: &str = ".avibe-rollback-previous.staging";
pub const WINDOWS_ROLLBACK_DISPLACED_NAME: &str = ".avibe-rollback-displaced";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UpdateRollbackState {
    PendingVerification,
    Swapping,
    RolledBack,
    RefusedDatabaseIncompatible,
    RollbackFailed,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct UpdateRollbackRecord {
    pub schema_version: u32,
    pub state: UpdateRollbackState,
    pub from_version: String,
    pub to_version: String,
    #[serde(default)]
    pub failed_starts: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from_runtime_id: Option<String>,
    /// Bundled Runtime manifest identity (`archive_sha256`) read from the
    /// installation's own `runtime-manifest.json` before copying the backup.
    /// Separate from `from_runtime_id` (which is the Runtime this process
    /// started itself, used by `stop_new_runtime`, and may be `None` when an
    /// already-running Runtime was adopted).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from_bundle_runtime_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub notified_at: Option<String>,
    pub updated_at: String,
}

impl UpdateRollbackRecord {
    pub fn pending(from: impl Into<String>, to: impl Into<String>, from_runtime_id: Option<String>) -> Self {
        Self {
            schema_version: UPDATE_ROLLBACK_SCHEMA_VERSION,
            state: UpdateRollbackState::PendingVerification,
            from_version: from.into(),
            to_version: to.into(),
            failed_starts: 0,
            from_runtime_id,
            from_bundle_runtime_id: None,
            notified_at: None,
            updated_at: DateTime::<Utc>::from(SystemTime::now()).to_rfc3339(),
        }
    }

    pub fn with_bundle_runtime_id(mut self, from_bundle_runtime_id: Option<String>) -> Self {
        self.from_bundle_runtime_id = from_bundle_runtime_id;
        self
    }

    pub fn transition(&self, state: UpdateRollbackState) -> Self {
        Self {
            state,
            updated_at: DateTime::<Utc>::from(SystemTime::now()).to_rfc3339(),
            ..self.clone()
        }
    }
}

#[derive(Debug, Clone)]
pub struct UpdateRollbackStore(PathBuf);

impl UpdateRollbackStore {
    pub fn new(path: PathBuf) -> Self {
        Self(path)
    }

    pub fn read(&self) -> io::Result<Option<UpdateRollbackRecord>> {
        let bytes = match fs::read(&self.0) {
            Ok(b) => b,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e),
        };
        let rec: UpdateRollbackRecord =
            serde_json::from_slice(&bytes).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        (rec.schema_version == UPDATE_ROLLBACK_SCHEMA_VERSION
            && !rec.from_version.trim().is_empty()
            && !rec.to_version.trim().is_empty())
        .then_some(Some(rec))
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "invalid rollback record"))
    }

    pub fn write(&self, record: &UpdateRollbackRecord) -> io::Result<()> {
        if let Some(parent) = self.0.parent() {
            fs::create_dir_all(parent)?;
        }
        let bytes = serde_json::to_vec_pretty(record).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        atomic_write_bytes(&self.0, &bytes, false, None)
    }

    pub fn clear(&self) -> io::Result<()> {
        remove_path_no_follow(&self.0)
    }

    /// Returns the failed version (`to_version`) when a completed rollback back
    /// to `current_version` has not yet been acknowledged by the user. Read-only:
    /// `notified_at` is stamped only when the user actually dismisses the notice.
    pub fn read_unnotified_rollback(&self, current_version: &str) -> Option<String> {
        let rec = self.read().ok().flatten()?;
        (rec.state == UpdateRollbackState::RolledBack
            && rec.from_version == current_version
            && rec.notified_at.is_none())
        .then_some(rec.to_version)
    }

    /// Stamps `notified_at` atomically once the user dismisses the post-rollback
    /// notice on `current_version`. Returns `Ok(true)` if the record changed.
    pub fn mark_notified(&self, current_version: &str) -> io::Result<bool> {
        let Some(rec) = self.read()? else {
            return Ok(false);
        };
        if rec.state != UpdateRollbackState::RolledBack
            || rec.from_version != current_version
            || rec.notified_at.is_some()
        {
            return Ok(false);
        }
        let mut updated = rec.transition(UpdateRollbackState::RolledBack);
        updated.notified_at = Some(updated.updated_at.clone());
        self.write(&updated)?;
        Ok(true)
    }
}

pub fn is_version_failure_eligible_for_rollback(status: &BootstrapStatus) -> bool {
    use BootstrapNoticeCode as C;
    status.phase == BootstrapPhase::Failed
        && matches!(
            status.notice.code,
            C::RuntimeNotFound
                | C::RuntimeInstallFailed
                | C::RuntimeDiscoveryFailed
                | C::RuntimeSpawnFailed
                | C::LauncherExited
                | C::ReadyTimeout
        )
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SwapOutcome {
    /// Replacement already completed in-process (macOS `renamex_np`).
    Swapped,
    /// Detached helper took ownership and will swap after exit (Windows); record
    /// stays `swapping` until the restored previous app reaches `Ready`.
    HandedOff,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LockFenceError {
    Held,
    Unavailable,
}

/// Exclusive nonblocking OS lock on `<avibe_home>/runtime/service.lock` held
/// across the final database compatibility check and bundle swap so no external
/// `vibe start` or database migration can interleave.
#[derive(Debug)]
pub struct ServiceLockFence {
    _file: Option<File>,
}

impl ServiceLockFence {
    pub fn try_acquire(avibe_home: &Path) -> Result<Self, LockFenceError> {
        if !fs::metadata(avibe_home).is_ok_and(|meta| meta.is_dir()) {
            return Err(LockFenceError::Unavailable);
        }
        let runtime_dir = avibe_home.join("runtime");
        if fs::create_dir_all(&runtime_dir).is_err() {
            return Err(LockFenceError::Unavailable);
        }
        let lock_path = runtime_dir.join("service.lock");
        let file = match OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&lock_path)
        {
            Ok(file) => file,
            #[cfg(windows)]
            Err(err) if err.kind() == io::ErrorKind::PermissionDenied || err.raw_os_error() == Some(32) => {
                return Err(LockFenceError::Held);
            }
            Err(_) => return Err(LockFenceError::Unavailable),
        };
        match file.try_lock() {
            Ok(()) => Ok(Self { _file: Some(file) }),
            Err(fs::TryLockError::WouldBlock) => Err(LockFenceError::Held),
            Err(_) => Err(LockFenceError::Unavailable),
        }
    }

    #[cfg(test)]
    pub fn dummy_for_test() -> Self {
        Self { _file: None }
    }
}

#[derive(Debug)]
pub enum HomeFenceOutcome {
    /// Target home is exclusively fenced on `service.lock` and `/ready` is `Absent`.
    Fenced(ServiceLockFence),
    /// This app's new Runtime became ready before the swap.
    NewRuntimeReady,
    /// Another service holds `service.lock` or answers the endpoint.
    Occupied,
    /// Home/origin could not be resolved or lock state could not be verified.
    Unavailable,
}

pub trait RollbackOps {
    fn is_exiting(&self) -> bool;
    fn has_uncollected_launch(&self) -> bool;
    /// Confirms that no Avibe service is listening on the endpoint and that the
    /// home's `service.lock` is free. Must fail closed (`false`) whenever the
    /// address or home cannot be resolved, a probe times out or returns
    /// anything other than `Absent`, or `service.lock` is held or unreadable.
    fn confirm_service_absent(&self) -> bool;
    /// Acquires an exclusive nonblocking home fence on `service.lock` and
    /// verifies `/ready` is `Absent` without dispatching a build-wide stop.
    fn fence_absent_home_for_swap(&self) -> HomeFenceOutcome;
    fn check_old_bundle_and_db(
        &self,
        backup_path: &Path,
        expected_version: &str,
        expected_bundle_runtime_id: Option<&str>,
    ) -> Option<DatabaseRevisionCheck>;
    fn stop_new_runtime(&self, allowed_from_runtime_id: Option<&str>, backup_path: &Path) -> RollbackStopOutcome;
    fn persist_skipped_version(&self, bad_version: &str) -> io::Result<()>;
    fn swap_and_launch_old(
        &self,
        backup_path: &Path,
        expected_version: &str,
        expected_bundle_runtime_id: Option<&str>,
    ) -> Result<SwapOutcome, String>;
    fn with_swap_lock(&self, f: &mut dyn FnMut() -> RollbackDecision) -> RollbackDecision {
        f()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RollbackDecision {
    NotPending,
    Exiting,
    NotEligible,
    WaitPendingLaunch,
    RetryBeforeRollback,
    NewRuntimeReady,
    RefusedOccupied,
    RefusedStopFailed,
    RefusedBackupInvalid,
    RefusedDatabaseIncompatible,
    RefusedDatabaseUnverifiable,
    FailedStateWrite,
    FailedSkipPersist,
    FailedSwap,
    RolledBack,
}

pub fn run_rollback_if_eligible(
    store: &UpdateRollbackStore,
    current_version: &str,
    trigger: BootstrapTrigger,
    status: &BootstrapStatus,
    backup_path: Option<&Path>,
    ops: &dyn RollbackOps,
) -> RollbackDecision {
    use {DatabaseRevisionCheck as Db, RollbackDecision as D, RollbackStopOutcome as Stop, UpdateRollbackState as S};
    if !matches!(trigger, BootstrapTrigger::Launch | BootstrapTrigger::Retry) || status.phase != BootstrapPhase::Failed
    {
        return D::NotPending;
    }
    if ops.is_exiting() {
        return D::Exiting;
    }
    let Some(rec) = store
        .read()
        .ok()
        .flatten()
        .filter(|r| r.state == S::PendingVerification && r.to_version == current_version)
    else {
        return D::NotPending;
    };
    let handover_stop_failed_with_absent_service =
        if status.notice.code == BootstrapNoticeCode::RuntimeStopFailed && status.attempt > 0 {
            let absent = ops.confirm_service_absent();
            if ops.is_exiting() {
                return D::Exiting;
            }
            absent
        } else {
            false
        };
    if !is_version_failure_eligible_for_rollback(status) && !handover_stop_failed_with_absent_service {
        return D::NotEligible;
    }
    if ops.has_uncollected_launch() {
        return D::WaitPendingLaunch;
    }
    if rec.failed_starts == 0 {
        let mut next = rec.transition(S::PendingVerification);
        next.failed_starts = 1;
        return if store.write(&next).is_ok() {
            D::RetryBeforeRollback
        } else {
            D::FailedStateWrite
        };
    }
    let Some(backup) = backup_path else {
        return D::RefusedBackupInvalid;
    };
    let verify_old_bundle_and_db =
        || match ops.check_old_bundle_and_db(backup, &rec.from_version, rec.from_bundle_runtime_id.as_deref()) {
            None => Some(D::RefusedBackupInvalid),
            Some(Db::Compatible) => None,
            Some(Db::Ahead) => {
                let _ = store.write(&rec.transition(S::RefusedDatabaseIncompatible));
                Some(D::RefusedDatabaseIncompatible)
            }
            Some(Db::Unavailable) => Some(D::RefusedDatabaseUnverifiable),
        };
    if let Some(refused) = verify_old_bundle_and_db() {
        return refused;
    }
    // Check whether the target home is already absent (exclusively fenced on
    // `service.lock` with `/ready == Absent`) BEFORE ever considering a
    // build-wide `stop_new_runtime`. That preserves absent-home protection
    // across both consecutive handover failures AND mixed failure sequences
    // (e.g. code 2 -> ordinary helper failure) so a live same-build service in
    // another home is never terminated and `service.lock` stays fenced through
    // the final DB preflight and swap.
    let mut pre_swap_fence = match ops.fence_absent_home_for_swap() {
        HomeFenceOutcome::Fenced(fence) => Some(fence),
        HomeFenceOutcome::NewRuntimeReady => return D::NewRuntimeReady,
        HomeFenceOutcome::Occupied if handover_stop_failed_with_absent_service => return D::RefusedOccupied,
        HomeFenceOutcome::Unavailable if handover_stop_failed_with_absent_service => return D::RefusedStopFailed,
        HomeFenceOutcome::Occupied | HomeFenceOutcome::Unavailable => {
            match ops.stop_new_runtime(rec.from_runtime_id.as_deref(), backup) {
                Stop::Clear => {}
                Stop::NewRuntimeReady => return D::NewRuntimeReady,
                Stop::Occupied => return D::RefusedOccupied,
                Stop::StopFailed => return D::RefusedStopFailed,
            }
            None
        }
    };
    ops.with_swap_lock(&mut || {
        let home_fence = pre_swap_fence.take();
        if ops.is_exiting() {
            return D::Exiting;
        }
        let still_current = store.read().ok().flatten().is_some_and(|f| {
            f.state == S::PendingVerification && f.from_version == rec.from_version && f.to_version == rec.to_version
        });
        if !still_current {
            return D::NotPending;
        }
        if let Some(refused) = verify_old_bundle_and_db() {
            return refused;
        }
        if ops.is_exiting() {
            return D::Exiting;
        }
        if ops.persist_skipped_version(&rec.to_version).is_err() {
            return D::FailedSkipPersist;
        }
        let swapping = rec.transition(S::Swapping);
        if store.write(&swapping).is_err() {
            return D::FailedSwap;
        }
        // On Windows, `swap_and_launch_old` hands ownership of `service.lock` to
        // the detached rollback helper (which acquires it exclusively before
        // signaling `ready`, lets the parent re-verify DB compatibility and
        // absence under that lock, and holds it through the actual directory
        // replacement). Drop the parent's fence here so the helper can take it.
        #[cfg(target_os = "windows")]
        drop(home_fence);
        match ops.swap_and_launch_old(backup, &rec.from_version, rec.from_bundle_runtime_id.as_deref()) {
            Ok(SwapOutcome::Swapped) => {
                let _ = store.write(&swapping.transition(S::RolledBack));
                #[cfg(not(target_os = "windows"))]
                drop(home_fence);
                D::RolledBack
            }
            Ok(SwapOutcome::HandedOff) => D::RolledBack,
            Err(_) => {
                let _ = store.write(&swapping.transition(S::RollbackFailed));
                #[cfg(not(target_os = "windows"))]
                drop(home_fence);
                D::FailedSwap
            }
        }
    })
}

pub fn cleanup_on_ready(store: &UpdateRollbackStore, current_version: &str, app_parent_dir: Option<&Path>) {
    use UpdateRollbackState as S;
    match store.read() {
        Ok(Some(rec)) if rec.state == S::Swapping && rec.from_version == current_version => {
            let _ = store.write(&rec.transition(S::RolledBack));
        }
        Ok(Some(rec)) if rec.state == S::RolledBack && rec.from_version == current_version => {}
        Ok(None) => {}
        _ => {
            let _ = store.clear();
        }
    }
    for entry in app_parent_dir
        .and_then(|d| fs::read_dir(d).ok())
        .into_iter()
        .flatten()
        .flatten()
    {
        if entry.file_name().to_str().is_some_and(|n| {
            matches!(
                n,
                MACOS_ROLLBACK_BACKUP_NAME
                    | WINDOWS_ROLLBACK_BACKUP_NAME
                    | WINDOWS_ROLLBACK_BACKUP_STAGING_NAME
                    | WINDOWS_ROLLBACK_DISPLACED_NAME
            ) || n.starts_with(".avibe-update-")
        }) {
            let _ = remove_path_no_follow(&entry.path());
        }
    }
}

pub trait SwapFs {
    fn remove_no_follow(&mut self, path: &Path) -> io::Result<()>;
    fn rename(&mut self, from: &Path, to: &Path) -> io::Result<()>;
    fn atomic_swap(&mut self, a: &Path, b: &Path) -> io::Result<()>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ForwardSwapOutcome {
    AtomicWithBackup,
    FallbackWithoutBackup,
}

pub fn atomic_swap_forward(
    fs: &mut impl SwapFs,
    current: &Path,
    replacement: &Path,
    backup: &Path,
    staging_backup: &Path,
    before_install: impl FnOnce() -> Result<(), String>,
) -> Result<ForwardSwapOutcome, String> {
    before_install()?;
    fs.remove_no_follow(backup)
        .map_err(|e| format!("backup cleanup: {e}"))?;
    fs.rename(replacement, backup)
        .map_err(|e| format!("application retained: {e}"))?;
    match fs.atomic_swap(current, backup) {
        Ok(()) => Ok(ForwardSwapOutcome::AtomicWithBackup),
        Err(err) if err.kind() == io::ErrorKind::Unsupported => {
            fs.rename(backup, replacement)
                .map_err(|e| format!("application retained: {e}"))?;
            fs.rename(current, staging_backup)
                .map_err(|e| format!("application retained: {e}"))?;
            if let Err(error) = fs.rename(replacement, current) {
                fs.rename(staging_backup, current).map_err(|r| {
                    format!(
                        "replacement failed: {error}; retained at {}: {r}",
                        staging_backup.display()
                    )
                })?;
                return Err(format!("replacement failed; previous app restored: {error}"));
            }
            Ok(ForwardSwapOutcome::FallbackWithoutBackup)
        }
        Err(error) => {
            let _ = fs.rename(backup, replacement);
            Err(format!("atomic swap failed; current app retained: {error}"))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::origin::LoopbackOrigin;
    use crate::status::BootstrapNotice;
    use std::cell::RefCell;

    fn sample_origin() -> LoopbackOrigin {
        LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap()
    }

    fn failed_status(code: BootstrapNoticeCode) -> BootstrapStatus {
        BootstrapStatus::failed(&sample_origin(), 1, BootstrapNotice::new(code), true)
    }

    fn seed_pending(store: &UpdateRollbackStore, failed_starts: u32) {
        let mut rec = UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some("rt-old".into()));
        rec.failed_starts = failed_starts;
        store.write(&rec).unwrap();
    }

    #[derive(Clone, Copy)]
    enum FakeFenceOutcome {
        Fenced,
        NewRuntimeReady,
        Occupied,
        Unavailable,
    }

    struct FakeRollbackOps {
        exiting: bool,
        exiting_during_absent_check: bool,
        exiting_after_recheck: bool,
        uncollected_launch: bool,
        service_absent: bool,
        fence_outcome: FakeFenceOutcome,
        stop_outcome: RollbackStopOutcome,
        bundle_check: Option<DatabaseRevisionCheck>,
        bundle_check_after_stop: Option<Option<DatabaseRevisionCheck>>,
        skip_result: Result<(), io::ErrorKind>,
        swap_result: Result<SwapOutcome, String>,
        concurrent_overwrite: Option<(UpdateRollbackStore, UpdateRollbackRecord)>,
        events: RefCell<Vec<String>>,
    }

    impl Default for FakeRollbackOps {
        fn default() -> Self {
            Self {
                exiting: false,
                exiting_during_absent_check: false,
                exiting_after_recheck: false,
                uncollected_launch: false,
                service_absent: false,
                fence_outcome: FakeFenceOutcome::Occupied,
                stop_outcome: RollbackStopOutcome::Clear,
                bundle_check: Some(DatabaseRevisionCheck::Compatible),
                bundle_check_after_stop: None,
                skip_result: Ok(()),
                swap_result: Ok(SwapOutcome::Swapped),
                concurrent_overwrite: None,
                events: RefCell::new(Vec::new()),
            }
        }
    }

    impl RollbackOps for FakeRollbackOps {
        fn is_exiting(&self) -> bool {
            self.exiting
                || (self.exiting_during_absent_check && self.events.borrow().iter().any(|e| e == "absent_check"))
                || (self.exiting_after_recheck
                    && self.events.borrow().iter().filter(|e| e.starts_with("check:")).count() >= 2)
        }

        fn has_uncollected_launch(&self) -> bool {
            self.uncollected_launch
        }

        fn confirm_service_absent(&self) -> bool {
            self.events.borrow_mut().push("absent_check".to_owned());
            self.service_absent
        }

        fn fence_absent_home_for_swap(&self) -> HomeFenceOutcome {
            match self.fence_outcome {
                FakeFenceOutcome::Fenced => {
                    self.events.borrow_mut().push("fence_home".to_owned());
                    HomeFenceOutcome::Fenced(ServiceLockFence::dummy_for_test())
                }
                FakeFenceOutcome::NewRuntimeReady => {
                    self.events.borrow_mut().push("fence_home".to_owned());
                    HomeFenceOutcome::NewRuntimeReady
                }
                FakeFenceOutcome::Occupied => {
                    if self.service_absent {
                        self.events.borrow_mut().push("fence_home".to_owned());
                    }
                    HomeFenceOutcome::Occupied
                }
                FakeFenceOutcome::Unavailable => {
                    if self.service_absent {
                        self.events.borrow_mut().push("fence_home".to_owned());
                    }
                    HomeFenceOutcome::Unavailable
                }
            }
        }

        fn check_old_bundle_and_db(
            &self,
            _backup_path: &Path,
            expected_version: &str,
            _expected_bundle_runtime_id: Option<&str>,
        ) -> Option<DatabaseRevisionCheck> {
            let checks_so_far = self.events.borrow().iter().filter(|e| e.starts_with("check:")).count();
            self.events.borrow_mut().push(format!("check:{expected_version}"));
            if checks_so_far > 0 {
                self.bundle_check_after_stop.unwrap_or(self.bundle_check)
            } else {
                self.bundle_check
            }
        }

        fn stop_new_runtime(&self, allowed: Option<&str>, _backup_path: &Path) -> RollbackStopOutcome {
            self.events
                .borrow_mut()
                .push(format!("stop:{}", allowed.unwrap_or("none")));
            self.stop_outcome
        }

        fn persist_skipped_version(&self, bad_version: &str) -> io::Result<()> {
            self.events.borrow_mut().push(format!("skip:{bad_version}"));
            self.skip_result.map_err(io::Error::from)
        }

        fn swap_and_launch_old(
            &self,
            _backup_path: &Path,
            expected_version: &str,
            _expected_bundle_runtime_id: Option<&str>,
        ) -> Result<SwapOutcome, String> {
            self.events.borrow_mut().push(format!("swap:{expected_version}"));
            self.swap_result.clone()
        }

        fn with_swap_lock(&self, f: &mut dyn FnMut() -> RollbackDecision) -> RollbackDecision {
            if let Some((store, replacement)) = &self.concurrent_overwrite {
                store.write(replacement).unwrap();
            }
            f()
        }
    }

    #[test]
    fn req1_ready_deletes_kept_backup_and_clears_interrupted_update_leftovers() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();

        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        let win_backup = app_parent.join(WINDOWS_ROLLBACK_BACKUP_NAME);
        let win_staging = app_parent.join(WINDOWS_ROLLBACK_BACKUP_STAGING_NAME);
        let win_displaced = app_parent.join(WINDOWS_ROLLBACK_DISPLACED_NAME);
        let stale_staging = app_parent.join(".avibe-update-aborted");
        let foreign_backup = app_parent.join("OtherApp.rollback-replaced");
        let live_app = app_parent.join("Avibe.app");
        for dir in [
            &backup,
            &win_backup,
            &win_staging,
            &win_displaced,
            &stale_staging,
            &foreign_backup,
            &live_app,
        ] {
            fs::create_dir_all(dir).unwrap();
            fs::write(dir.join("marker"), b"ok").unwrap();
        }

        let store = UpdateRollbackStore::new(root.path().join("data").join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 0);

        cleanup_on_ready(&store, "3.2.16", Some(&app_parent));

        for owned in [&backup, &win_backup, &win_staging, &win_displaced, &stale_staging] {
            assert!(
                !owned.exists(),
                "owned artifact {} must be deleted once Ready",
                owned.display()
            );
        }
        assert!(foreign_backup.exists(), "unrelated sibling must never be deleted");
        assert!(live_app.exists(), "live app must never be touched");
        assert_eq!(store.read().unwrap(), None, "normal good start leaves no record behind");
    }

    #[test]
    fn windows_handed_off_swap_stays_swapping_until_restored_old_app_reaches_ready() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Local");
        let backup = app_parent.join(WINDOWS_ROLLBACK_BACKUP_NAME);
        fs::create_dir_all(&backup).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        let ops = FakeRollbackOps {
            swap_result: Ok(SwapOutcome::HandedOff),
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeDiscoveryFailed),
                Some(&backup),
                &ops,
            ),
            RollbackDecision::RolledBack
        );
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::Swapping,
            "handed-off swap must remain swapping until restored A proves Ready"
        );
        // If restored A fails too (or helper crashed before swap), never attempt another rollback.
        let retry_ops = FakeRollbackOps::default();
        for ver in ["3.2.15", "3.2.16"] {
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    ver,
                    BootstrapTrigger::Launch,
                    &failed_status(BootstrapNoticeCode::RuntimeDiscoveryFailed),
                    Some(&backup),
                    &retry_ops,
                ),
                RollbackDecision::NotPending
            );
        }
        assert!(retry_ops.events.borrow().is_empty());
        // Once restored A reaches Ready, cleanup promotes swapping -> rolled_back and deletes leftovers.
        cleanup_on_ready(&store, "3.2.15", Some(&app_parent));
        assert!(!backup.exists());
        assert_eq!(store.read().unwrap().unwrap().state, UpdateRollbackState::RolledBack);
    }

    #[test]
    fn req1_finding1_healthy_slow_new_version_stays_after_first_failed_start_and_when_ready() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 0);

        // 1st failed start (e.g. single slow 5s probe -> RuntimeDiscoveryFailed) asks for retry, never stops.
        let ops = FakeRollbackOps::default();
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeDiscoveryFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RetryBeforeRollback
        );
        assert!(ops.events.borrow().is_empty());
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);

        // On 2nd failed start, if first probe sees new Runtime is actually Ready, keep new version!
        let ready_ops = FakeRollbackOps {
            stop_outcome: RollbackStopOutcome::NewRuntimeReady,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::ReadyTimeout),
                Some(&app_parent),
                &ready_ops,
            ),
            RollbackDecision::NewRuntimeReady
        );
        assert_eq!(*ready_ops.events.borrow(), vec!["check:3.2.15", "stop:rt-old"]);
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::PendingVerification
        );

        // Refused backup check NEVER calls stop_new_runtime!
        let bad_backup = FakeRollbackOps {
            bundle_check: None,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::ReadyTimeout),
                Some(&app_parent),
                &bad_backup,
            ),
            RollbackDecision::RefusedBackupInvalid
        );
        assert_eq!(*bad_backup.events.borrow(), vec!["check:3.2.15"]);
    }

    #[test]
    fn req2_finding2_handover_old_service_stop_failure_does_not_roll_back() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        let ops = FakeRollbackOps::default();
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::NotEligible
        );
        assert_eq!(*ops.events.borrow(), vec!["absent_check"]);
    }

    #[test]
    fn handover_stop_failed_with_confirmed_absence_collects_retries_then_rolls_back() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 0);

        // Uncollected launch must still be collected before counting failed_starts.
        let pending_ops = FakeRollbackOps {
            service_absent: true,
            uncollected_launch: true,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &pending_ops,
            ),
            RollbackDecision::WaitPendingLaunch
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

        // Once collected, first failed start records failed_starts = 1 and asks for one retry.
        let ops = FakeRollbackOps {
            service_absent: true,
            fence_outcome: FakeFenceOutcome::Fenced,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RetryBeforeRollback
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);
        assert_eq!(*ops.events.borrow(), vec!["absent_check"]);

        // Second failed start fences the home directly (no build-wide stop!) and runs guarded rollback.
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RolledBack
        );
        assert_eq!(
            *ops.events.borrow(),
            vec![
                "absent_check",
                "absent_check",
                "check:3.2.15",
                "fence_home",
                "check:3.2.15",
                "skip:3.2.16",
                "swap:3.2.15",
            ]
        );
        assert_eq!(store.read().unwrap().unwrap().state, UpdateRollbackState::RolledBack);

        // Mixed sequence: code-2 handover failure (absent) -> failed_starts = 1 -> ordinary
        // failure (RuntimeSpawnFailed) while home is STILL absent -> must still use home fence
        // and NEVER dispatch build-wide stop_new_runtime!
        seed_pending(&store, 0);
        let mixed_ops = FakeRollbackOps {
            service_absent: true,
            fence_outcome: FakeFenceOutcome::Fenced,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &mixed_ops,
            ),
            RollbackDecision::RetryBeforeRollback
        );
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &mixed_ops,
            ),
            RollbackDecision::RolledBack
        );
        assert_eq!(
            *mixed_ops.events.borrow(),
            vec![
                "absent_check",
                "check:3.2.15",
                "fence_home",
                "check:3.2.15",
                "skip:3.2.16",
                "swap:3.2.15",
            ]
        );

        // Neither version can loop into a second rollback.
        let after = FakeRollbackOps {
            service_absent: true,
            ..Default::default()
        };
        for ver in ["3.2.15", "3.2.16"] {
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    ver,
                    BootstrapTrigger::Launch,
                    &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                    Some(&app_parent),
                    &after,
                ),
                RollbackDecision::NotPending
            );
        }
        assert!(after.events.borrow().is_empty());
    }

    #[test]
    fn handover_stop_failed_preserves_guards_and_excludes_non_handover_cases() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        // User-requested stop (`BootstrapStatus::rejected`, attempt == 0) and `RuntimeStopped`
        // stay out even when no service is running, without even probing.
        let mut rejected_stop = BootstrapStatus::rejected(BootstrapNoticeCode::RuntimeStopFailed, true);
        rejected_stop.origin = sample_origin().as_str().to_owned();
        for status in [
            BootstrapStatus::rejected(BootstrapNoticeCode::RuntimeStopFailed, true),
            rejected_stop,
            failed_status(BootstrapNoticeCode::RuntimeStopped),
            BootstrapStatus::rejected(BootstrapNoticeCode::RuntimeStopped, true),
        ] {
            let ops = FakeRollbackOps {
                service_absent: true,
                ..Default::default()
            };
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &status,
                    Some(&app_parent),
                    &ops,
                ),
                RollbackDecision::NotEligible
            );
            assert!(ops.events.borrow().is_empty());
        }

        // Refused start, migration, and external-service failures stay out even if absent.
        for code in [
            BootstrapNoticeCode::RuntimeOwnershipLost,
            BootstrapNoticeCode::DatabaseMigrating,
            BootstrapNoticeCode::DatabaseMigrationTimeout,
            BootstrapNoticeCode::ExternalServiceUnavailable,
        ] {
            let ops = FakeRollbackOps {
                service_absent: true,
                ..Default::default()
            };
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &failed_status(code),
                    Some(&app_parent),
                    &ops,
                ),
                RollbackDecision::NotEligible,
                "must stay out for {code:?}"
            );
            assert!(ops.events.borrow().is_empty());
        }

        // Guarded rollback still refuses incompatible DB without stopping or swapping.
        let ahead_ops = FakeRollbackOps {
            service_absent: true,
            bundle_check: Some(DatabaseRevisionCheck::Ahead),
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &ahead_ops,
            ),
            RollbackDecision::RefusedDatabaseIncompatible
        );
        assert_eq!(*ahead_ops.events.borrow(), vec!["absent_check", "check:3.2.15"]);
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::RefusedDatabaseIncompatible
        );

        // App exiting in between aborts before checking absence or mutating state.
        seed_pending(&store, 0);
        let exiting_ops = FakeRollbackOps {
            exiting: true,
            service_absent: true,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &exiting_ops,
            ),
            RollbackDecision::Exiting
        );
        assert!(exiting_ops.events.borrow().is_empty());
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

        // Quitting during the bounded absence wait returns Exiting without mutating state.
        seed_pending(&store, 0);
        let exiting_during_wait = FakeRollbackOps {
            exiting_during_absent_check: true,
            service_absent: false,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &exiting_during_wait,
            ),
            RollbackDecision::Exiting
        );
        assert_eq!(*exiting_during_wait.events.borrow(), vec!["absent_check"]);
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

        // Home fence outcomes on second handover failure abort before DB recheck / skip / swap.
        for (fence_outcome, expected) in [
            (FakeFenceOutcome::Occupied, RollbackDecision::RefusedOccupied),
            (FakeFenceOutcome::NewRuntimeReady, RollbackDecision::NewRuntimeReady),
            (FakeFenceOutcome::Unavailable, RollbackDecision::RefusedStopFailed),
        ] {
            seed_pending(&store, 1);
            let fenced_ops = FakeRollbackOps {
                service_absent: true,
                fence_outcome,
                ..Default::default()
            };
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                    Some(&app_parent),
                    &fenced_ops,
                ),
                expected
            );
            assert_eq!(
                *fenced_ops.events.borrow(),
                vec!["absent_check", "check:3.2.15", "fence_home"]
            );
        }

        // Late exit during DB recheck still aborts before skip or swap.
        seed_pending(&store, 1);
        let exiting_late = FakeRollbackOps {
            exiting_after_recheck: true,
            service_absent: true,
            fence_outcome: FakeFenceOutcome::Fenced,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeStopFailed),
                Some(&app_parent),
                &exiting_late,
            ),
            RollbackDecision::Exiting
        );
        assert_eq!(
            *exiting_late.events.borrow(),
            vec!["absent_check", "check:3.2.15", "fence_home", "check:3.2.15"]
        );
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::PendingVerification
        );
    }

    #[test]
    fn req2_and_req3_rollback_order_backup_before_stop_skip_before_swap_and_one_attempt_only() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 0);

        let ops = FakeRollbackOps::default();
        // First failed start records failed_starts = 1 and requests a second full start.
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RetryBeforeRollback
        );
        // Second failed start verifies backup & DB BEFORE stopping, skips BEFORE swap, then swaps.
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RolledBack
        );
        assert_eq!(
            *ops.events.borrow(),
            vec![
                "check:3.2.15",
                "stop:rt-old",
                "check:3.2.15",
                "skip:3.2.16",
                "swap:3.2.15"
            ]
        );
        assert_eq!(store.read().unwrap().unwrap().state, UpdateRollbackState::RolledBack);

        // Neither the restored old app nor the bad version can trigger a second attempt.
        let ops_second = FakeRollbackOps::default();
        for ver in ["3.2.15", "3.2.16"] {
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    ver,
                    BootstrapTrigger::Launch,
                    &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                    Some(&app_parent),
                    &ops_second,
                ),
                RollbackDecision::NotPending
            );
        }
        assert!(ops_second.events.borrow().is_empty());
    }

    #[test]
    fn req2_incompatible_db_refuses_rollback_without_stopping_or_swapping() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        let ops = FakeRollbackOps {
            bundle_check: Some(DatabaseRevisionCheck::Ahead),
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::LauncherExited),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RefusedDatabaseIncompatible
        );
        // Must NOT call stop_new_runtime, skip, or swap when DB is incompatible!
        assert_eq!(*ops.events.borrow(), vec!["check:3.2.15"]);
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::RefusedDatabaseIncompatible
        );
    }

    #[test]
    fn req2_migration_finishing_before_stop_refuses_rollback_after_recheck() {
        for (after_stop, expected_decision, expected_state) in [
            (
                DatabaseRevisionCheck::Ahead,
                RollbackDecision::RefusedDatabaseIncompatible,
                UpdateRollbackState::RefusedDatabaseIncompatible,
            ),
            (
                DatabaseRevisionCheck::Unavailable,
                RollbackDecision::RefusedDatabaseUnverifiable,
                UpdateRollbackState::PendingVerification,
            ),
        ] {
            let root = tempfile::tempdir().unwrap();
            let app_parent = root.path().join("Applications");
            fs::create_dir_all(&app_parent).unwrap();
            let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
            seed_pending(&store, 1);

            let ops = FakeRollbackOps {
                bundle_check: Some(DatabaseRevisionCheck::Compatible),
                bundle_check_after_stop: Some(Some(after_stop)),
                ..Default::default()
            };
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &failed_status(BootstrapNoticeCode::RuntimeDiscoveryFailed),
                    Some(&app_parent),
                    &ops,
                ),
                expected_decision
            );
            assert_eq!(
                *ops.events.borrow(),
                vec!["check:3.2.15", "stop:rt-old", "check:3.2.15"]
            );
            assert_eq!(store.read().unwrap().unwrap().state, expected_state);
        }
    }

    #[test]
    fn req3_failed_skip_write_aborts_before_swap() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        let ops = FakeRollbackOps {
            skip_result: Err(io::ErrorKind::StorageFull),
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::FailedSkipPersist
        );
        assert!(!ops.events.borrow().iter().any(|e| e.starts_with("swap:")));
    }

    #[test]
    fn req5_occupied_port_or_service_lock_and_long_migration_never_trigger_rollback() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        for code in [
            BootstrapNoticeCode::DatabaseMigrationTimeout,
            BootstrapNoticeCode::DatabaseMigrating,
            BootstrapNoticeCode::RuntimeOwnershipLost,
            BootstrapNoticeCode::ExternalServiceUnavailable,
        ] {
            let ops = FakeRollbackOps::default();
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &failed_status(code),
                    Some(&app_parent),
                    &ops,
                ),
                RollbackDecision::NotEligible,
                "must not roll back for {code:?}"
            );
            assert!(ops.events.borrow().is_empty());
        }

        let occupied = FakeRollbackOps {
            stop_outcome: RollbackStopOutcome::Occupied,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::ReadyTimeout),
                Some(&app_parent),
                &occupied,
            ),
            RollbackDecision::RefusedOccupied
        );
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::PendingVerification
        );
    }

    #[test]
    fn finding7_exiting_shell_never_retries_or_rolls_back() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 0);

        let ops = FakeRollbackOps {
            exiting: true,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::LauncherExited),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::Exiting
        );
        assert!(ops.events.borrow().is_empty());
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

        // Log-out / quit beginning during the second DB check (up to 60 s) aborts before skip/swap.
        seed_pending(&store, 1);
        let exiting_late = FakeRollbackOps {
            exiting_after_recheck: true,
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::LauncherExited),
                Some(&app_parent),
                &exiting_late,
            ),
            RollbackDecision::Exiting
        );
        assert_eq!(
            *exiting_late.events.borrow(),
            vec!["check:3.2.15", "stop:rt-old", "check:3.2.15"]
        );
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::PendingVerification
        );
    }

    #[cfg(unix)]
    #[test]
    fn failed_starts_write_failure_returns_failed_state_write() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let store_dir = root.path().join("readonly");
        fs::create_dir_all(&store_dir).unwrap();
        let store = UpdateRollbackStore::new(store_dir.join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 0);
        fs::set_permissions(&store_dir, fs::Permissions::from_mode(0o555)).unwrap();

        let ops = FakeRollbackOps::default();
        let decision = run_rollback_if_eligible(
            &store,
            "3.2.16",
            BootstrapTrigger::Launch,
            &failed_status(BootstrapNoticeCode::LauncherExited),
            Some(root.path()),
            &ops,
        );
        fs::set_permissions(&store_dir, fs::Permissions::from_mode(0o755)).unwrap();

        assert_eq!(decision, RollbackDecision::FailedStateWrite);
        assert!(ops.events.borrow().is_empty());
    }

    #[test]
    fn finding_d_concurrent_manual_install_record_is_not_overwritten_by_rollback() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        seed_pending(&store, 1);

        let newer = UpdateRollbackRecord::pending("3.2.16", "3.2.17", Some("rt-mid".into()));
        let ops = FakeRollbackOps {
            concurrent_overwrite: Some((store.clone(), newer.clone())),
            ..Default::default()
        };
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::NotPending
        );
        assert!(!ops
            .events
            .borrow()
            .iter()
            .any(|e| e.starts_with("skip:") || e.starts_with("swap:")));
        assert_eq!(store.read().unwrap(), Some(newer));
    }

    struct FaultInjectSwapFs {
        fail_at_step: Option<usize>,
        steps: usize,
        support_atomic_swap: bool,
    }

    impl FaultInjectSwapFs {
        fn tick(&mut self) -> io::Result<()> {
            self.steps += 1;
            if self.fail_at_step == Some(self.steps) {
                return Err(io::Error::new(io::ErrorKind::Interrupted, "injected fs error"));
            }
            Ok(())
        }
    }

    impl SwapFs for FaultInjectSwapFs {
        fn remove_no_follow(&mut self, path: &Path) -> io::Result<()> {
            self.tick()?;
            remove_path_no_follow(path)
        }
        fn rename(&mut self, from: &Path, to: &Path) -> io::Result<()> {
            self.tick()?;
            fs::rename(from, to)
        }
        fn atomic_swap(&mut self, a: &Path, b: &Path) -> io::Result<()> {
            self.tick()?;
            if !self.support_atomic_swap {
                return Err(io::Error::new(io::ErrorKind::Unsupported, "no RENAME_SWAP"));
            }
            let tmp = a.with_extension("swap-kernel-emulation");
            fs::rename(a, &tmp)?;
            fs::rename(b, a)?;
            fs::rename(&tmp, b)?;
            Ok(())
        }
    }

    fn read_bundle_version(bundle: &Path) -> Option<String> {
        fs::read_to_string(bundle.join("version.txt")).ok()
    }

    #[test]
    fn req6_injected_failure_at_each_swap_step_and_unsupported_volume_fallback() {
        for fail_at in [Some(1), Some(2), Some(3), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let staging = root.path().join(".avibe-update-test");
            let replacement = staging.join("Avibe.app");
            let staging_backup = staging.join("previous.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&replacement).unwrap();
            fs::write(current.join("version.txt"), "3.2.15").unwrap();
            fs::write(replacement.join("version.txt"), "3.2.16").unwrap();

            let mut swap_fs = FaultInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: true,
            };
            let result = atomic_swap_forward(
                &mut swap_fs,
                &current,
                &replacement,
                &backup,
                &staging_backup,
                || Ok(()),
            );
            let active = read_bundle_version(&current);
            if fail_at.is_some() {
                assert!(result.is_err());
                assert_eq!(active.as_deref(), Some("3.2.15"));
            } else {
                assert_eq!(result, Ok(ForwardSwapOutcome::AtomicWithBackup));
                assert_eq!(active.as_deref(), Some("3.2.16"));
                assert_eq!(read_bundle_version(&backup).as_deref(), Some("3.2.15"));
            }
        }

        // Rollback atomic swap: failure retains current; success exchanges atomically.
        for fail_at in [Some(1), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&backup).unwrap();
            fs::write(current.join("version.txt"), "3.2.16").unwrap();
            fs::write(backup.join("version.txt"), "3.2.15").unwrap();

            let mut swap_fs = FaultInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: true,
            };
            let result = swap_fs.atomic_swap(&current, &backup);
            let active = read_bundle_version(&current);
            if fail_at.is_some() {
                assert!(result.is_err());
                assert_eq!(active.as_deref(), Some("3.2.16"));
            } else {
                assert!(result.is_ok());
                assert_eq!(active.as_deref(), Some("3.2.15"));
                assert_eq!(read_bundle_version(&backup).as_deref(), Some("3.2.16"));
            }
        }

        // Volume without RENAME_SWAP keeps 2-rename update and produces no rollback backup.
        for fail_at in [Some(4), Some(5), Some(6), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let staging = root.path().join(".avibe-update-test");
            let replacement = staging.join("Avibe.app");
            let staging_backup = staging.join("previous.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&replacement).unwrap();
            fs::write(current.join("version.txt"), "3.2.15").unwrap();
            fs::write(replacement.join("version.txt"), "3.2.16").unwrap();

            let mut swap_fs = FaultInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: false,
            };
            let result = atomic_swap_forward(
                &mut swap_fs,
                &current,
                &replacement,
                &backup,
                &staging_backup,
                || Ok(()),
            );
            let active = read_bundle_version(&current);
            if fail_at.is_some() {
                assert!(result.is_err());
                assert_eq!(active.as_deref(), Some("3.2.15"));
            } else {
                assert_eq!(result, Ok(ForwardSwapOutcome::FallbackWithoutBackup));
                assert_eq!(active.as_deref(), Some("3.2.16"));
                assert!(!backup.exists());
            }
        }
    }

    #[test]
    fn req6_crash_after_swap_before_rolled_back_write_promotes_and_cleans_on_ready() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        fs::create_dir_all(&backup).unwrap();

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        let swapping = UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some("rt-old".into()))
            .transition(UpdateRollbackState::Swapping);
        store.write(&swapping).unwrap();

        let ops = FakeRollbackOps::default();
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.15",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::NotPending
        );
        cleanup_on_ready(&store, "3.2.15", Some(&app_parent));
        assert!(!backup.exists());
        assert_eq!(store.read().unwrap().unwrap().state, UpdateRollbackState::RolledBack);
    }

    #[test]
    fn rollback_notice_reads_without_stamping_and_marks_notified_once_on_dismiss() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join(UPDATE_ROLLBACK_FILE);
        // Released #6161 shape without `notified_at` must deserialize and remain unread until dismissed.
        fs::write(
            &path,
            serde_json::to_vec(&serde_json::json!({
                "schema_version": 1,
                "state": "rolled_back",
                "from_version": "3.2.15-rc.17",
                "to_version": "3.2.15-rc.18",
                "failed_starts": 1,
                "updated_at": "2026-12-25T00:00:00Z"
            }))
            .unwrap(),
        )
        .unwrap();
        let store = UpdateRollbackStore::new(path);

        // Wrong running version sees nothing and cannot mark the record notified.
        assert_eq!(store.read_unnotified_rollback("3.2.15-rc.18"), None);
        assert!(!store.mark_notified("3.2.15-rc.18").unwrap());
        assert_eq!(store.read().unwrap().unwrap().notified_at, None);

        // Reading at Ready does NOT stamp `notified_at`, so a restart before dismissal still shows it.
        assert_eq!(
            store.read_unnotified_rollback("3.2.15-rc.17").as_deref(),
            Some("3.2.15-rc.18")
        );
        assert_eq!(store.read().unwrap().unwrap().notified_at, None);
        assert_eq!(
            store.read_unnotified_rollback("3.2.15-rc.17").as_deref(),
            Some("3.2.15-rc.18")
        );

        // Dismissing stamps `notified_at` once; later reads and launches see None.
        assert!(store.mark_notified("3.2.15-rc.17").unwrap());
        assert!(store.read().unwrap().unwrap().notified_at.is_some());
        assert!(!store.mark_notified("3.2.15-rc.17").unwrap());
        assert_eq!(store.read_unnotified_rollback("3.2.15-rc.17"), None);
    }
}
