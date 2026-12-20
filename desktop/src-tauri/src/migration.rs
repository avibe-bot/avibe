//! Workbench IPC commands and startup crash-journal recovery for one-time
//! opt-in take-over of a script-installed Avibe Runtime into Desktop's built-in
//! Runtime.
//!
//! All four commands are restricted to the main Workbench WebView on the
//! active loopback origin (`capabilities/main-desktop-migration.json` +
//! `pet::is_workbench`), and return only structured codes/versions — never raw
//! filesystem paths, stderr text, or localized display prose.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use avibe_runtime_host::migration::{
    current_avibe_home, inspect_offer_status, is_takeover_supported_platform, recover_pending_journal, run_takeover,
    HostTakeoverOps, JournalRecoveryOutcome, MigrationStore, TakeoverOfferStatus, TakeoverOutcome,
    TakeoverProgressStep, TakeoverTimeouts,
};
use avibe_runtime_host::{BootstrapNoticeCode, BootstrapStatus, LoopbackOrigin};
use tauri::{AppHandle, Manager, Webview};
use tokio::sync::Notify;

use crate::{
    instance_client, open_workbench, pet, publish_bootstrap_status, refresh_runtime_tray, return_to_bootstrap,
    start_runtime_monitor, Shell, TrayRuntimeState, ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, ACTIVITY_MONITOR,
};

/// Custom DOM event dispatched to the active Workbench WebView during take-over.
/// Carries only `{ step: "<code_string>" }` — never localized prose.
pub(crate) const PROGRESS_EVENT: &str = "avibe:desktop-migration-progress";

/// Outcome of running startup or retry crash-journal recovery.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum StartupRecoveryResult {
    /// No pending `in_progress` journal existed in `desktop-migration.json`.
    NonePending,
    /// Pending journal(s) existed and were reconciled (completed or rolled back).
    Recovered,
    /// Current home still has an unrecovered journal; `#5882` external fence is
    /// armed and the shell must show the `takeover_unrecovered` failure card.
    Unrecovered,
}

pub(crate) struct MigrationController {
    store: MigrationStore,
    in_progress: Arc<AtomicBool>,
    finished: Arc<Notify>,
    last_outcome: Mutex<Option<TakeoverOutcome>>,
}

impl MigrationController {
    pub(crate) fn new(record_path: PathBuf) -> Self {
        Self {
            store: MigrationStore::new(record_path),
            in_progress: Arc::new(AtomicBool::new(false)),
            finished: Arc::new(Notify::new()),
            last_outcome: Mutex::new(None),
        }
    }

    pub(crate) fn is_in_progress(&self) -> bool {
        self.in_progress.load(Ordering::SeqCst)
    }

    /// Read-only check for any persisted `in_progress` crash-recovery journal.
    /// Never creates or mutates `desktop-migration.json`.
    pub(crate) fn has_pending_journals(&self) -> bool {
        !self.store.load_pending_journals().is_empty()
    }

    /// Awaits completion of an in-flight take-over without borrowing `tauri::State`
    /// across an `.await` point (used by macOS session-end shutdown).
    #[cfg(target_os = "macos")]
    pub(crate) fn wait_until_idle(&self) -> Option<impl std::future::Future<Output = ()> + Send + 'static> {
        if !self.is_in_progress() {
            return None;
        }
        let in_progress = self.in_progress.clone();
        let finished = self.finished.clone();
        Some(async move {
            loop {
                let notified = finished.notified();
                if !in_progress.load(Ordering::SeqCst) {
                    break;
                }
                notified.await;
            }
        })
    }

    fn last_outcome(&self) -> Option<TakeoverOutcome> {
        self.last_outcome.lock().ok().and_then(|g| g.clone())
    }

    fn set_last_outcome(&self, outcome: TakeoverOutcome) {
        if let Ok(mut guard) = self.last_outcome.lock() {
            *guard = Some(outcome);
        }
    }

    fn clear_last_outcome(&self) {
        if let Ok(mut guard) = self.last_outcome.lock() {
            *guard = None;
        }
    }
}

/// Pure read-only check used by `bootstrap_retry` so Desktops with no pending
/// journal execute the exact existing `BootstrapTrigger::Retry` path without
/// touching `desktop-migration.json`.
pub(crate) fn has_pending_journals(app: &AppHandle) -> bool {
    if !is_takeover_supported_platform() {
        return false;
    }
    app.try_state::<MigrationController>()
        .is_some_and(|controller| controller.has_pending_journals())
}

/// Maps a live take-over progress step to the bootstrap card notice code shown
/// while the Workbench's server is down. `Checking` stays in the Workbench
/// dialog and returns `None`.
pub(crate) const fn progress_notice_code(step: TakeoverProgressStep) -> Option<BootstrapNoticeCode> {
    match step {
        TakeoverProgressStep::Checking => None,
        TakeoverProgressStep::Stopping => Some(BootstrapNoticeCode::TakeoverStopping),
        TakeoverProgressStep::Starting => Some(BootstrapNoticeCode::TakeoverStarting),
        TakeoverProgressStep::UpdatingCli => Some(BootstrapNoticeCode::TakeoverUpdatingCli),
        TakeoverProgressStep::RollingBack => Some(BootstrapNoticeCode::TakeoverRollingBack),
    }
}

/// Runs startup or retry crash-recovery for any persisted `in_progress`
/// take-over journal entries BEFORE initial bootstrap starts.
///
/// Startup recovery NEVER stops anything and NEVER hands over. When at least
/// one pending journal exists, publishes `takeover_recovering` to the shell's
/// bootstrap card first. If the current home ends `RollbackIncomplete` (or
/// could not be probed), arms a `#5882` external fence on `Shell.host` and
/// returns [`StartupRecoveryResult::Unrecovered`] so the shell displays the
/// `takeover_unrecovered` failure card and never falls into `Launch`.
pub(crate) async fn recover_pending_journals_on_startup(app: &AppHandle) -> StartupRecoveryResult {
    if !is_takeover_supported_platform() {
        return StartupRecoveryResult::NonePending;
    }
    let (store, host, diagnostics) = {
        let Some(controller) = app.try_state::<MigrationController>() else {
            return StartupRecoveryResult::NonePending;
        };
        let Some(shell) = app.try_state::<Shell>() else {
            return StartupRecoveryResult::NonePending;
        };
        (controller.store.clone(), shell.host.clone(), shell.diagnostics.clone())
    };
    let pending = store.load_pending_journals();
    if pending.is_empty() {
        return StartupRecoveryResult::NonePending;
    }
    publish_bootstrap_status(
        app,
        BootstrapStatus::takeover_progress(BootstrapNoticeCode::TakeoverRecovering),
    );
    let current_home = current_avibe_home();
    let timeouts = TakeoverTimeouts::default();
    let mut fence_current_home = false;
    for (home, journal) in pending {
        let is_current_home = current_home.as_deref() == Some(home.as_path());
        let Some(ops) = HostTakeoverOps::for_journal_recovery(host.clone(), &home, &journal) else {
            if is_current_home {
                let fallback_origin = journal
                    .origin
                    .as_deref()
                    .and_then(|raw| LoopbackOrigin::parse(raw).ok())
                    .or_else(|| LoopbackOrigin::parse("http://127.0.0.1:5123").ok());
                if let Some(origin) = fallback_origin {
                    host.arm_external_fence_for_startup_recovery(origin, home.clone());
                }
                fence_current_home = true;
            }
            continue;
        };
        let outcome = recover_pending_journal(&ops, &store, &home, &journal, &diagnostics, timeouts).await;
        if is_current_home && outcome == JournalRecoveryOutcome::RollbackIncomplete {
            let origin = journal
                .origin
                .as_deref()
                .and_then(|raw| LoopbackOrigin::parse(raw).ok())
                .unwrap_or_else(|| avibe_runtime_host::migration::TakeoverOps::origin(&ops));
            host.arm_external_fence_for_startup_recovery(origin, home.clone());
            fence_current_home = true;
        }
    }
    if fence_current_home {
        StartupRecoveryResult::Unrecovered
    } else {
        // Recovery proved the journal is cleared and a live service is running
        // (either Desktop's built-in Runtime or the restored script service).
        // Release any temporary startup-recovery external fence so `Launch`
        // bootstrap adopts the live service cleanly with full metadata.
        let _ = host.take_external_fence_for_takeover();
        StartupRecoveryResult::Recovered
    }
}

fn ensure_workbench(window: &Webview) -> Result<(), String> {
    if pet::is_workbench(window) {
        Ok(())
    } else {
        Err("not_workbench".to_owned())
    }
}

fn active_origin_matches(shell: &Shell, expected: &LoopbackOrigin) -> bool {
    shell
        .active_origin
        .lock()
        .ok()
        .and_then(|guard| guard.clone())
        .is_some_and(|active| active == *expected)
}

fn dispatch_progress(app: &AppHandle, step: TakeoverProgressStep, navigated: &AtomicBool) {
    if let Some(notice_code) = progress_notice_code(step) {
        if navigated
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            let _ = return_to_bootstrap(app);
        }
        publish_bootstrap_status(app, BootstrapStatus::takeover_progress(notice_code));
        return;
    }

    let Some(window) = instance_client::active_webview(app).filter(pet::is_workbench) else {
        return;
    };
    let script = format!(
        "window.dispatchEvent(new CustomEvent({}, {{ detail: {} }}));",
        serde_json::to_string(PROGRESS_EVENT).expect("event name JSON"),
        serde_json::json!({ "step": step }),
    );
    let _ = window.eval(script);
}

#[tauri::command]
pub(crate) async fn desktop_migration_status(window: Webview, app: AppHandle) -> Result<TakeoverOfferStatus, String> {
    ensure_workbench(&window)?;
    if !is_takeover_supported_platform() {
        return Ok(TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress: false,
            managed_by_desktop: false,
            app_version: None,
            runtime_version: None,
            refusal_code: Some("unsupported_platform".to_owned()),
            last_outcome: None,
        });
    }
    let (host, store, external, in_progress, last_outcome, origin_ok, has_active_origin) = {
        let shell = app.state::<Shell>();
        let controller = app.state::<MigrationController>();
        let external = shell.host.external_adoption_snapshot();
        let origin_ok = external
            .as_ref()
            .is_some_and(|snapshot| active_origin_matches(&shell, &snapshot.origin) && snapshot.has_launcher);
        let has_active_origin = shell
            .active_origin
            .lock()
            .ok()
            .is_some_and(|guard| guard.is_some());
        (
            shell.host.clone(),
            controller.store.clone(),
            external,
            controller.is_in_progress(),
            controller.last_outcome(),
            origin_ok,
            has_active_origin,
        )
    };

    let Some(snapshot) = external else {
        let managed_by_desktop = has_active_origin && host.has_bundled_runtime() && host.has_owned_runtime();
        return Ok(TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress,
            managed_by_desktop,
            app_version: host.bundled_runtime_version(),
            runtime_version: None,
            refusal_code: None,
            last_outcome,
        });
    };

    if !origin_ok {
        return Ok(TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress,
            managed_by_desktop: false,
            app_version: host.bundled_runtime_version(),
            runtime_version: None,
            refusal_code: Some("target_changed".to_owned()),
            last_outcome,
        });
    }

    let ops =
        HostTakeoverOps::new(host, snapshot.origin, snapshot.home).map_err(|_| "http_client_unavailable".to_owned())?;
    Ok(inspect_offer_status(&ops, &store, true, in_progress, last_outcome).await)
}

#[tauri::command]
pub(crate) fn desktop_migration_dismiss(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    if !is_takeover_supported_platform() {
        return Err("unsupported_platform".to_owned());
    }
    let shell = app.state::<Shell>();
    let controller = app.state::<MigrationController>();
    let home = shell
        .host
        .external_adoption_snapshot()
        .and_then(|s| s.home)
        .or_else(current_avibe_home)
        .ok_or_else(|| "home_unavailable".to_owned())?;
    if controller.store.dismiss_offer(&home) {
        Ok(())
    } else {
        Err("store_write_failed".to_owned())
    }
}

/// Clears the in-memory `last_outcome` after the Workbench has displayed the
/// one-time completion toast or restored-failure dialog. Takes no arguments and
/// has no filesystem or lifecycle side effects.
#[tauri::command]
pub(crate) fn desktop_migration_ack_outcome(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    app.state::<MigrationController>().clear_last_outcome();
    Ok(())
}

#[tauri::command]
pub(crate) async fn desktop_migration_start(window: Webview, app: AppHandle) -> Result<TakeoverOutcome, String> {
    ensure_workbench(&window)?;
    if !is_takeover_supported_platform() {
        return Ok(TakeoverOutcome::RefusedUnsupportedPlatform);
    }
    let (host, store, diagnostics, activity, in_progress, finished, origin, bound_home) = {
        let shell = app.state::<Shell>();
        let controller = app.state::<MigrationController>();

        if !shell.host.has_bundled_runtime() {
            return Ok(TakeoverOutcome::RefusedBundledUnavailable);
        }

        let Some(snapshot) = shell.host.external_adoption_snapshot() else {
            return Err("not_eligible".to_owned());
        };
        if !active_origin_matches(&shell, &snapshot.origin) || !snapshot.has_launcher || snapshot.home.is_none() {
            return Err("not_eligible".to_owned());
        }

        if controller
            .in_progress
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return Err("already_in_progress".to_owned());
        }

        // Pause the monitor cleanly so the expected stop/start of the local
        // Runtime never triggers a concurrent #5882 Recovery cycle.
        let activity = shell.activity.clone();
        if activity
            .compare_exchange(ACTIVITY_MONITOR, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            controller.in_progress.store(false, Ordering::SeqCst);
            controller.finished.notify_waiters();
            return Err("shell_busy".to_owned());
        }

        // Bump monitor_generation so any in-flight monitor sleep/probe exits before
        // acting.
        shell.monitor_generation.fetch_add(1, Ordering::SeqCst);
        (
            shell.host.clone(),
            controller.store.clone(),
            shell.diagnostics.clone(),
            activity,
            controller.in_progress.clone(),
            controller.finished.clone(),
            snapshot.origin,
            snapshot.home,
        )
    };

    refresh_runtime_tray(&app, TrayRuntimeState::Starting);

    let ops = match HostTakeoverOps::new(host, origin.clone(), bound_home) {
        Ok(ops) => ops,
        Err(_) => {
            restore_monitor_after_precheck(&app, origin, activity);
            in_progress.store(false, Ordering::SeqCst);
            finished.notify_waiters();
            return Err("http_client_unavailable".to_owned());
        }
    };

    let navigated = Arc::new(AtomicBool::new(false));
    let progress_app = app.clone();
    let progress_navigated = navigated.clone();
    let (outcome, ready_status) = run_takeover(&ops, &store, &diagnostics, TakeoverTimeouts::default(), move |step| {
        dispatch_progress(&progress_app, step, &progress_navigated)
    })
    .await;

    app.state::<MigrationController>().set_last_outcome(outcome.clone());

    let was_navigated = navigated.load(Ordering::SeqCst);

    match (&outcome, ready_status) {
        (TakeoverOutcome::Succeeded { .. }, Some(ready))
        | (TakeoverOutcome::FailedRestoreIncomplete { .. }, Some(ready)) => {
            // Re-enter normal Workbench monitoring on the healthy built-in Runtime
            // (including N1: when rollback preserved the healthy bundled Runtime
            // because restoring the original launcher failed, leaving the fence off).
            open_workbench(&app, &ready, activity);
        }
        // Refusals or restored failures before we navigated to the bootstrap card
        // leave the Workbench open and the original adoption untouched.
        (
            TakeoverOutcome::RefusedUnsupportedPlatform
            | TakeoverOutcome::RefusedBundledUnavailable
            | TakeoverOutcome::RefusedTargetChanged
            | TakeoverOutcome::RefusedPendingRecovery
            | TakeoverOutcome::RefusedNewerRuntime { .. }
            | TakeoverOutcome::RefusedVersionCheckUnavailable
            | TakeoverOutcome::RefusedDatabaseAhead
            | TakeoverOutcome::RefusedDatabaseCheckUnavailable
            | TakeoverOutcome::RefusedUnverifiedLauncher { .. }
            | TakeoverOutcome::FailedRestored { .. },
            _,
        ) if !was_navigated => {
            restore_monitor_after_precheck(&app, origin, activity);
        }
        // Post-navigation FailedRestored (or step-7b RefusedTargetChanged) already
        // restored the script service and re-adopted Presence::Unmanaged; navigate
        // back to the Workbench so it displays the one-time dialog from `last_outcome`.
        (TakeoverOutcome::FailedRestored { .. } | TakeoverOutcome::RefusedTargetChanged, _) => {
            let restored = BootstrapStatus::ready(&origin, 0, BootstrapNoticeCode::Adopted);
            open_workbench(&app, &restored, activity);
        }
        // FailedRestoreIncomplete (or unexpected Ready absence): NEVER label the
        // tray Serving. Keep the window on the shell's bootstrap card showing
        // `takeover_unrecovered` and release activity so Retry can recover.
        _ => {
            if !was_navigated {
                let _ = return_to_bootstrap(&app);
            }
            publish_bootstrap_status(&app, BootstrapStatus::takeover_unrecovered());
            refresh_runtime_tray(&app, TrayRuntimeState::Unreachable);
            let _ = activity.compare_exchange(
                ACTIVITY_BOOTSTRAP,
                ACTIVITY_IDLE,
                Ordering::SeqCst,
                Ordering::SeqCst,
            );
        }
    }

    // Signal session-end waiters ONLY AFTER activity has moved off
    // ACTIVITY_BOOTSTRAP (so stop_for_session_end's claim_runtime_stop succeeds
    // when take-over just adopted Desktop's new Runtime).
    in_progress.store(false, Ordering::SeqCst);
    finished.notify_waiters();

    Ok(outcome)
}

fn restore_monitor_after_precheck(app: &AppHandle, origin: LoopbackOrigin, activity: Arc<std::sync::atomic::AtomicU8>) {
    if activity
        .compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR, Ordering::SeqCst, Ordering::SeqCst)
        .is_ok()
    {
        refresh_runtime_tray(app, TrayRuntimeState::Serving(origin.clone()));
        start_runtime_monitor(app.clone(), origin, activity);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use avibe_runtime_host::migration::TakeoverStep;

    #[test]
    fn ack_outcome_clears_last_outcome_without_touching_disk() {
        let dir = tempfile::tempdir().expect("tempdir");
        let record_path = dir.path().join("desktop-migration.json");
        let controller = MigrationController::new(record_path.clone());
        assert_eq!(controller.last_outcome(), None);
        controller.set_last_outcome(TakeoverOutcome::FailedRestored {
            failed_step: TakeoverStep::StartBundled,
            reason: None,
        });
        assert!(matches!(
            controller.last_outcome(),
            Some(TakeoverOutcome::FailedRestored { .. })
        ));
        controller.clear_last_outcome();
        assert_eq!(controller.last_outcome(), None);
        assert!(
            !record_path.exists(),
            "acking last_outcome must never write or create desktop-migration.json"
        );
    }

    #[test]
    fn has_pending_journals_is_false_and_read_only_when_no_journal_exists() {
        let dir = tempfile::tempdir().expect("tempdir");
        let record_path = dir.path().join("desktop-migration.json");
        let controller = MigrationController::new(record_path.clone());
        assert!(!controller.has_pending_journals());
        assert!(
            !record_path.exists(),
            "checking for pending journals must not create desktop-migration.json"
        );
    }

    #[test]
    fn progress_notice_code_keeps_checking_in_workbench_and_maps_live_steps_to_bootstrap_card() {
        assert_eq!(progress_notice_code(TakeoverProgressStep::Checking), None);
        assert_eq!(
            progress_notice_code(TakeoverProgressStep::Stopping),
            Some(BootstrapNoticeCode::TakeoverStopping)
        );
        assert_eq!(
            progress_notice_code(TakeoverProgressStep::Starting),
            Some(BootstrapNoticeCode::TakeoverStarting)
        );
        assert_eq!(
            progress_notice_code(TakeoverProgressStep::UpdatingCli),
            Some(BootstrapNoticeCode::TakeoverUpdatingCli)
        );
        assert_eq!(
            progress_notice_code(TakeoverProgressStep::RollingBack),
            Some(BootstrapNoticeCode::TakeoverRollingBack)
        );
    }
}
