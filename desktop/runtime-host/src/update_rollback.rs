//! Post-update rollback engine for Avibe Desktop.

use std::ffi::OsStr;
use std::fs;
use std::io::{self, Write};
use std::path::{Component, Path, PathBuf};
use std::time::SystemTime;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use tempfile::NamedTempFile;

use crate::bootstrap::{BootstrapTrigger, RollbackStopOutcome};
use crate::migration::DatabaseRevisionCheck;
pub use crate::private_runtime::remove_path_no_follow;
use crate::status::{BootstrapNoticeCode, BootstrapPhase, BootstrapStatus};

pub const UPDATE_ROLLBACK_FILE: &str = "update-rollback.json";
pub const UPDATE_ROLLBACK_SCHEMA_VERSION: u32 = 1;
pub const MACOS_ROLLBACK_BACKUP_NAME: &str = ".avibe-rollback-previous.app";
pub const MACOS_ROLLBACK_DISPLACED_NAME: &str = ".avibe-rollback-previous.app.rollback-replaced";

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
    pub backup_path: PathBuf,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from_runtime_id: Option<String>,
    pub updated_at: String,
}

impl UpdateRollbackRecord {
    pub fn pending(
        from_version: impl Into<String>,
        to_version: impl Into<String>,
        backup_path: PathBuf,
        from_runtime_id: Option<String>,
        now: SystemTime,
    ) -> Self {
        Self {
            schema_version: UPDATE_ROLLBACK_SCHEMA_VERSION,
            state: UpdateRollbackState::PendingVerification,
            from_version: from_version.into(),
            to_version: to_version.into(),
            backup_path,
            from_runtime_id,
            updated_at: DateTime::<Utc>::from(now).to_rfc3339(),
        }
    }

    pub fn transition(&self, state: UpdateRollbackState, now: SystemTime) -> Self {
        Self {
            state,
            updated_at: DateTime::<Utc>::from(now).to_rfc3339(),
            ..self.clone()
        }
    }
}

/// Atomically writes bytes via sibling temporary file, fsync, and rename.
pub fn atomic_write_bytes(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing parent"))?;
    fs::create_dir_all(parent)?;
    let mut temp = NamedTempFile::new_in(parent)?;
    temp.write_all(bytes)?;
    temp.as_file().sync_all()?;
    temp.persist(path).map_err(|err| err.error)?;
    Ok(())
}

#[derive(Debug, Clone)]
pub struct UpdateRollbackStore {
    path: PathBuf,
}

impl UpdateRollbackStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    pub fn read(&self) -> io::Result<Option<UpdateRollbackRecord>> {
        let bytes = match fs::read(&self.path) {
            Ok(bytes) => bytes,
            Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(err),
        };
        let rec: UpdateRollbackRecord =
            serde_json::from_slice(&bytes).map_err(|err| io::Error::new(io::ErrorKind::InvalidData, err))?;
        if rec.schema_version != UPDATE_ROLLBACK_SCHEMA_VERSION
            || rec.from_version.trim().is_empty()
            || rec.to_version.trim().is_empty()
        {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "invalid rollback record"));
        }
        Ok(Some(rec))
    }

    pub fn write(&self, record: &UpdateRollbackRecord) -> io::Result<()> {
        let bytes = serde_json::to_vec_pretty(record).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        atomic_write_bytes(&self.path, &bytes)
    }

    pub fn clear(&self) -> io::Result<()> {
        match fs::remove_file(&self.path) {
            Ok(()) => Ok(()),
            Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
            Err(err) => Err(err),
        }
    }
}

pub fn is_safe_rollback_backup_path(backup_path: &Path, expected_app_parent: Option<&Path>) -> bool {
    if !backup_path.is_absolute() || backup_path.components().any(|c| matches!(c, Component::ParentDir)) {
        return false;
    }
    let Some(leaf) = backup_path.file_name().and_then(OsStr::to_str) else {
        return false;
    };
    expected_app_parent.is_some_and(|p| backup_path.parent() == Some(p) && leaf == MACOS_ROLLBACK_BACKUP_NAME)
}

/// Allowlist of startup failures that indicate a defect of the new version.
/// Long database migrations, ownership/external-service refusals, and registry
/// or take-over states return `false`.
pub fn is_version_failure_eligible_for_rollback(status: &BootstrapStatus) -> bool {
    status.phase == BootstrapPhase::Failed
        && matches!(
            status.notice.code,
            BootstrapNoticeCode::RuntimeNotFound
                | BootstrapNoticeCode::RuntimeInstallFailed
                | BootstrapNoticeCode::RuntimeDiscoveryFailed
                | BootstrapNoticeCode::RuntimeSpawnFailed
                | BootstrapNoticeCode::RuntimeStopFailed
                | BootstrapNoticeCode::LauncherExited
                | BootstrapNoticeCode::ReadyTimeout
        )
}

pub trait RollbackOps {
    fn stop_new_runtime(&self, allowed_from_runtime_id: Option<&str>) -> RollbackStopOutcome;
    fn check_old_bundle_and_db(&self, backup_path: &Path, expected_version: &str) -> Option<DatabaseRevisionCheck>;
    fn persist_skipped_and_settle(&self, bad_version: &str) -> io::Result<()>;
    fn swap_and_launch_old(&self, backup_path: &Path, expected_version: &str) -> Result<(), String>;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RollbackDecision {
    NotPending,
    NotEligible,
    RefusedOccupied,
    RefusedStopFailed,
    RefusedBackupInvalid,
    RefusedDatabaseIncompatible,
    RefusedDatabaseUnverifiable,
    FailedSkipPersist,
    FailedSwap,
    RolledBack,
}

impl RollbackDecision {
    pub fn as_log_str(self) -> &'static str {
        match self {
            Self::NotPending => "not_pending",
            Self::NotEligible => "not_eligible",
            Self::RefusedOccupied => "refused_occupied",
            Self::RefusedStopFailed => "refused_stop_failed",
            Self::RefusedBackupInvalid => "refused_backup_invalid",
            Self::RefusedDatabaseIncompatible => "refused_database_incompatible",
            Self::RefusedDatabaseUnverifiable => "refused_database_unverifiable",
            Self::FailedSkipPersist => "failed_skip_persist",
            Self::FailedSwap => "failed_swap",
            Self::RolledBack => "rolled_back",
        }
    }
}

pub fn run_rollback_if_eligible(
    store: &UpdateRollbackStore,
    current_version: &str,
    trigger: BootstrapTrigger,
    status: &BootstrapStatus,
    expected_app_parent: Option<&Path>,
    ops: &dyn RollbackOps,
) -> RollbackDecision {
    if !matches!(trigger, BootstrapTrigger::Launch | BootstrapTrigger::Retry) || status.phase != BootstrapPhase::Failed
    {
        return RollbackDecision::NotPending;
    }
    let Ok(Some(record)) = store.read() else {
        return RollbackDecision::NotPending;
    };
    if record.state != UpdateRollbackState::PendingVerification || record.to_version != current_version {
        return RollbackDecision::NotPending;
    }
    if !is_version_failure_eligible_for_rollback(status) {
        return RollbackDecision::NotEligible;
    }
    match ops.stop_new_runtime(record.from_runtime_id.as_deref()) {
        RollbackStopOutcome::Clear => {}
        RollbackStopOutcome::Occupied => return RollbackDecision::RefusedOccupied,
        RollbackStopOutcome::StopFailed | RollbackStopOutcome::Unverifiable => {
            return RollbackDecision::RefusedStopFailed;
        }
    }
    if !is_safe_rollback_backup_path(&record.backup_path, expected_app_parent) {
        return RollbackDecision::RefusedBackupInvalid;
    }
    match ops.check_old_bundle_and_db(&record.backup_path, &record.from_version) {
        None => return RollbackDecision::RefusedBackupInvalid,
        Some(DatabaseRevisionCheck::Compatible) => {}
        Some(DatabaseRevisionCheck::Ahead) => {
            let _ =
                store.write(&record.transition(UpdateRollbackState::RefusedDatabaseIncompatible, SystemTime::now()));
            return RollbackDecision::RefusedDatabaseIncompatible;
        }
        Some(DatabaseRevisionCheck::Unavailable) => return RollbackDecision::RefusedDatabaseUnverifiable,
    }
    // Requirement 3: persist skipped bad version and consume the one attempt BEFORE swap.
    if ops.persist_skipped_and_settle(&record.to_version).is_err() {
        return RollbackDecision::FailedSkipPersist;
    }
    let swapping = record.transition(UpdateRollbackState::Swapping, SystemTime::now());
    if store.write(&swapping).is_err() {
        return RollbackDecision::FailedSwap;
    }
    match ops.swap_and_launch_old(&record.backup_path, &record.from_version) {
        Ok(()) => {
            let _ = store.write(&swapping.transition(UpdateRollbackState::RolledBack, SystemTime::now()));
            RollbackDecision::RolledBack
        }
        Err(_) => {
            let _ = store.write(&swapping.transition(UpdateRollbackState::RollbackFailed, SystemTime::now()));
            RollbackDecision::FailedSwap
        }
    }
}

pub fn cleanup_on_ready(store: &UpdateRollbackStore, current_version: &str, app_parent_dir: Option<&Path>) {
    match store.read() {
        Ok(Some(record)) => {
            if is_safe_rollback_backup_path(&record.backup_path, app_parent_dir) {
                let _ = remove_path_no_follow(&record.backup_path);
            }
            match record.state {
                UpdateRollbackState::Swapping if record.from_version == current_version => {
                    let _ = store.write(&record.transition(UpdateRollbackState::RolledBack, SystemTime::now()));
                }
                UpdateRollbackState::RolledBack if record.from_version == current_version => {}
                _ => {
                    let _ = store.clear();
                }
            }
        }
        Ok(None) => {}
        Err(_) => {
            let _ = store.clear();
        }
    }
    let Some(entries) = app_parent_dir.and_then(|d| fs::read_dir(d).ok()) else {
        return;
    };
    for entry in entries.flatten() {
        let Some(name) = entry.file_name().to_str().map(str::to_owned) else {
            continue;
        };
        if name == MACOS_ROLLBACK_BACKUP_NAME
            || name == MACOS_ROLLBACK_DISPLACED_NAME
            || name.starts_with(".avibe-update-")
        {
            let _ = remove_path_no_follow(&entry.path());
        }
    }
}

pub trait SwapFs {
    fn remove_no_follow(&mut self, path: &Path) -> io::Result<()>;
    fn rename(&mut self, from: &Path, to: &Path) -> io::Result<()>;
    fn atomic_swap(&mut self, a: &Path, b: &Path) -> io::Result<()>;
}

/// Atomically exchanges two sibling bundle paths (`RENAME_SWAP` on macOS),
/// falling back to a 3-step rename through a sibling displaced path only on
/// `ErrorKind::Unsupported`.
pub fn swap_bundle_pair(fs: &mut impl SwapFs, current: &Path, other: &Path) -> Result<(), String> {
    swap_bundle_pair_inner(fs, current, other, false)
}

fn swap_bundle_pair_inner(
    fs: &mut impl SwapFs,
    current: &Path,
    other: &Path,
    require_backup_retained: bool,
) -> Result<(), String> {
    match fs.atomic_swap(current, other) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == io::ErrorKind::Unsupported => {
            let displaced = other.with_file_name(MACOS_ROLLBACK_DISPLACED_NAME);
            fs.remove_no_follow(&displaced)
                .map_err(|e| format!("swap cleanup failed: {e}"))?;
            fs.rename(current, &displaced)
                .map_err(|e| format!("application retained: {e}"))?;
            if let Err(error) = fs.rename(other, current) {
                fs.rename(&displaced, current).map_err(|restore| {
                    format!(
                        "swap failed: {error}; previous app retained at {}: {restore}",
                        displaced.display()
                    )
                })?;
                return Err(format!("swap failed; previous app restored: {error}"));
            }
            if !require_backup_retained {
                let _ = fs.rename(&displaced, other);
            } else if let Err(error) = fs.rename(&displaced, other) {
                if fs.rename(current, other).is_ok() {
                    let _ = fs.rename(&displaced, current);
                }
                return Err(format!("could not retain previous app at {}: {error}", other.display()));
            }
            Ok(())
        }
        Err(error) => Err(format!("atomic swap failed; current app retained: {error}")),
    }
}

pub fn atomic_swap_forward(
    fs: &mut impl SwapFs,
    current: &Path,
    replacement: &Path,
    backup: &Path,
    before_install: impl FnOnce() -> Result<(), String>,
) -> Result<(), String> {
    before_install()?;
    fs.remove_no_follow(backup)
        .map_err(|e| format!("could not clear previous backup: {e}"))?;
    fs.rename(replacement, backup)
        .map_err(|e| format!("application retained: {e}"))?;
    if let Err(error) = swap_bundle_pair_inner(fs, current, backup, true) {
        let _ = fs.rename(backup, replacement);
        return Err(error);
    }
    Ok(())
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

    struct FakeRollbackOps {
        stop_outcome: RollbackStopOutcome,
        bundle_check: Option<DatabaseRevisionCheck>,
        skip_result: Result<(), io::ErrorKind>,
        swap_result: Result<(), String>,
        events: RefCell<Vec<String>>,
    }

    impl Default for FakeRollbackOps {
        fn default() -> Self {
            Self {
                stop_outcome: RollbackStopOutcome::Clear,
                bundle_check: Some(DatabaseRevisionCheck::Compatible),
                skip_result: Ok(()),
                swap_result: Ok(()),
                events: RefCell::new(Vec::new()),
            }
        }
    }

    impl RollbackOps for FakeRollbackOps {
        fn stop_new_runtime(&self, allowed: Option<&str>) -> RollbackStopOutcome {
            self.events
                .borrow_mut()
                .push(format!("stop:{}", allowed.unwrap_or("none")));
            self.stop_outcome
        }

        fn check_old_bundle_and_db(
            &self,
            _backup_path: &Path,
            expected_version: &str,
        ) -> Option<DatabaseRevisionCheck> {
            self.events.borrow_mut().push(format!("check:{expected_version}"));
            self.bundle_check
        }

        fn persist_skipped_and_settle(&self, bad_version: &str) -> io::Result<()> {
            self.events.borrow_mut().push(format!("skip:{bad_version}"));
            self.skip_result.map_err(io::Error::from)
        }

        fn swap_and_launch_old(&self, _backup_path: &Path, expected_version: &str) -> Result<(), String> {
            self.events.borrow_mut().push(format!("swap:{expected_version}"));
            self.swap_result.clone()
        }
    }

    #[test]
    fn req1_ready_deletes_kept_backup_and_clears_interrupted_update_leftovers() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();

        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        let stale_staging = app_parent.join(".avibe-update-aborted");
        let stale_displaced = app_parent.join(MACOS_ROLLBACK_DISPLACED_NAME);
        let foreign_displaced = app_parent.join("OtherApp.rollback-replaced");
        let live_app = app_parent.join("Avibe.app");
        for dir in [&backup, &stale_staging, &stale_displaced, &foreign_displaced, &live_app] {
            fs::create_dir_all(dir).unwrap();
            fs::write(dir.join("marker"), b"ok").unwrap();
        }

        let store = UpdateRollbackStore::new(root.path().join("data").join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending(
                "3.2.15",
                "3.2.16",
                backup.clone(),
                Some("rt-old".into()),
                SystemTime::now(),
            ))
            .unwrap();

        cleanup_on_ready(&store, "3.2.16", Some(&app_parent));

        assert!(!backup.exists(), "kept backup must be deleted once Ready");
        assert!(!stale_staging.exists(), "interrupted staging dir must be cleared");
        assert!(!stale_displaced.exists(), "Avibe displaced dir must be cleared");
        assert!(
            foreign_displaced.exists(),
            "unrelated sibling ending in .rollback-replaced must never be deleted"
        );
        assert!(live_app.exists(), "live app must never be touched");
        assert_eq!(store.read().unwrap(), None, "normal good start leaves no record behind");
    }

    #[test]
    fn req2_and_req3_rollback_order_skip_before_swap_and_one_attempt_only() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        fs::create_dir_all(&backup).unwrap();

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending(
                "3.2.15",
                "3.2.16",
                backup,
                Some("rt-old".into()),
                SystemTime::now(),
            ))
            .unwrap();

        let ops = FakeRollbackOps::default();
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
            vec!["stop:rt-old", "check:3.2.15", "skip:3.2.16", "swap:3.2.15"]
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
    fn req2_incompatible_db_refuses_rollback_without_skip_or_swap() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        fs::create_dir_all(&backup).unwrap();

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending(
                "3.2.15",
                "3.2.16",
                backup,
                None,
                SystemTime::now(),
            ))
            .unwrap();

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
        assert_eq!(*ops.events.borrow(), vec!["stop:none", "check:3.2.15"]);
        assert_eq!(
            store.read().unwrap().unwrap().state,
            UpdateRollbackState::RefusedDatabaseIncompatible
        );
    }

    #[test]
    fn req3_failed_skip_write_aborts_before_swap() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        fs::create_dir_all(&app_parent).unwrap();
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        fs::create_dir_all(&backup).unwrap();

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending(
                "3.2.15",
                "3.2.16",
                backup,
                None,
                SystemTime::now(),
            ))
            .unwrap();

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
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        fs::create_dir_all(&backup).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending(
                "3.2.15",
                "3.2.16",
                backup,
                None,
                SystemTime::now(),
            ))
            .unwrap();

        // Long DB migration and foreign/external service notices must not trigger rollback.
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

        // Post-stop check proving another process holds the port or another service holds the lock.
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
    fn rejects_backup_path_outside_expected_location() {
        let root = tempfile::tempdir().unwrap();
        let app_parent = root.path().join("Applications");
        let outside = root.path().join("evil");
        fs::create_dir_all(&app_parent).unwrap();
        fs::create_dir_all(&outside).unwrap();

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending(
                "3.2.15",
                "3.2.16",
                outside.clone(),
                None,
                SystemTime::now(),
            ))
            .unwrap();

        let ops = FakeRollbackOps::default();
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                BootstrapTrigger::Launch,
                &failed_status(BootstrapNoticeCode::RuntimeSpawnFailed),
                Some(&app_parent),
                &ops,
            ),
            RollbackDecision::RefusedBackupInvalid
        );
        cleanup_on_ready(&store, "3.2.16", Some(&app_parent));
        assert!(outside.exists());
    }

    struct CrashInjectSwapFs {
        fail_at_step: Option<usize>,
        steps: usize,
        support_atomic_swap: bool,
    }

    impl CrashInjectSwapFs {
        fn tick(&mut self) -> io::Result<()> {
            self.steps += 1;
            if self.fail_at_step == Some(self.steps) {
                return Err(io::Error::new(io::ErrorKind::Interrupted, "simulated power cut"));
            }
            Ok(())
        }
    }

    impl SwapFs for CrashInjectSwapFs {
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
    fn req6_crash_at_every_step_of_forward_and_rollback_swap_leaves_one_startable_app() {
        // Atomic RENAME_SWAP forward swap stopping at every step (1, 2, 3, complete).
        for fail_at in [Some(1), Some(2), Some(3), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let replacement = root.path().join(".avibe-update-test/Avibe.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&replacement).unwrap();
            fs::write(current.join("version.txt"), "3.2.15").unwrap();
            fs::write(replacement.join("version.txt"), "3.2.16").unwrap();

            let mut swap_fs = CrashInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: true,
            };
            let result = atomic_swap_forward(&mut swap_fs, &current, &replacement, &backup, || Ok(()));
            let active = read_bundle_version(&current);
            if fail_at.is_some() {
                assert!(result.is_err());
                assert_eq!(active.as_deref(), Some("3.2.15"));
            } else {
                assert!(result.is_ok());
                assert_eq!(active.as_deref(), Some("3.2.16"));
                assert_eq!(read_bundle_version(&backup).as_deref(), Some("3.2.15"));
            }
        }

        // Atomic RENAME_SWAP rollback swap stopping at step 1 and complete.
        for fail_at in [Some(1), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&backup).unwrap();
            fs::write(current.join("version.txt"), "3.2.16").unwrap();
            fs::write(backup.join("version.txt"), "3.2.15").unwrap();

            let mut swap_fs = CrashInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: true,
            };
            let result = swap_bundle_pair(&mut swap_fs, &current, &backup);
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

        // ENOTSUP 3-step fallback forward swap stopping at every step (4, 5, 6, 7, complete).
        for fail_at in [Some(4), Some(5), Some(6), Some(7), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let replacement = root.path().join(".avibe-update-test/Avibe.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&replacement).unwrap();
            fs::write(current.join("version.txt"), "3.2.15").unwrap();
            fs::write(replacement.join("version.txt"), "3.2.16").unwrap();

            let mut swap_fs = CrashInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: false,
            };
            let result = atomic_swap_forward(&mut swap_fs, &current, &replacement, &backup, || Ok(()));
            let active = read_bundle_version(&current);
            if fail_at.is_some() {
                assert!(
                    result.is_err(),
                    "fallback failure at step {fail_at:?} must report error"
                );
                assert_eq!(
                    active.as_deref(),
                    Some("3.2.15"),
                    "fallback failure at step {fail_at:?} must keep/restore old app"
                );
            } else {
                assert!(result.is_ok());
                assert_eq!(active.as_deref(), Some("3.2.16"));
                assert_eq!(read_bundle_version(&backup).as_deref(), Some("3.2.15"));
            }
        }

        // ENOTSUP 3-step fallback rollback swap stopping at every step (2, 3, 4, 5, complete).
        for fail_at in [Some(2), Some(3), Some(4), Some(5), None] {
            let root = tempfile::tempdir().unwrap();
            let current = root.path().join("Avibe.app");
            let backup = root.path().join(MACOS_ROLLBACK_BACKUP_NAME);
            fs::create_dir_all(&current).unwrap();
            fs::create_dir_all(&backup).unwrap();
            fs::write(current.join("version.txt"), "3.2.16").unwrap();
            fs::write(backup.join("version.txt"), "3.2.15").unwrap();

            let mut swap_fs = CrashInjectSwapFs {
                fail_at_step: fail_at,
                steps: 0,
                support_atomic_swap: false,
            };
            let _ = swap_bundle_pair(&mut swap_fs, &current, &backup);
            let active = read_bundle_version(&current);
            assert!(matches!(active.as_deref(), Some("3.2.15") | Some("3.2.16")));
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
        let swapping = UpdateRollbackRecord::pending(
            "3.2.15",
            "3.2.16",
            backup.clone(),
            Some("rt-old".into()),
            SystemTime::now(),
        )
        .transition(UpdateRollbackState::Swapping, SystemTime::now());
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
}
