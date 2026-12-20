//! Workbench IPC commands and startup crash-journal recovery for one-time
//! opt-in take-over of a script-installed Avibe Runtime into Desktop's built-in
//! Runtime.
//!
//! All three commands are restricted to the main Workbench WebView on the
//! active loopback origin (`capabilities/main-desktop-migration.json` +
//! `pet::is_workbench`), and return only structured codes/versions — never raw
//! filesystem paths, stderr text, or localized display prose.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use avibe_runtime_host::migration::{
    current_avibe_home, inspect_offer_status, is_takeover_supported_platform, recover_pending_journal, run_takeover,
    HostTakeoverOps, JournalRecoveryOutcome, MigrationStore, TakeoverOfferStatus, TakeoverOutcome,
    TakeoverProgressStep, TakeoverStep, TakeoverTimeouts,
};
use avibe_runtime_host::{BootstrapTrigger, LoopbackOrigin};
use tauri::{AppHandle, Manager, Webview};
use tokio::sync::Notify;

use crate::{
    instance_client, notifications, open_workbench, pet, refresh_runtime_tray, spawn_owned_bootstrap,
    start_runtime_monitor, Shell, TrayRuntimeState, ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR,
};

/// Custom DOM event dispatched to the active Workbench WebView during take-over.
/// Carries only `{ step: "<code_string>" }` — never localized prose.
pub(crate) const PROGRESS_EVENT: &str = "avibe:desktop-migration-progress";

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
}

/// Runs startup crash-recovery for any persisted `in_progress` take-over
/// journal entries BEFORE initial bootstrap starts.
///
/// Startup recovery NEVER stops anything and NEVER hands over. If the current
/// home has a pending journal whose recovery is `RollbackIncomplete` (or could
/// not be probed), arms a `#5882` external fence on `Shell.host` and returns
/// [`BootstrapTrigger::Recovery`] so Desktop stays on the external-recovery-only
/// route and never falls into `Launch` (which would spawn Desktop's built-in
/// Runtime or hand over an intervening service).
/// Returns `true` iff the current home has an unrecovered journal and the
/// `#5882` external fence was armed so initial startup must use
/// [`BootstrapTrigger::Recovery`] instead of `Launch`.
pub(crate) async fn recover_pending_journals_on_startup(app: &AppHandle) -> bool {
    if !is_takeover_supported_platform() {
        return false;
    }
    let (store, host, diagnostics) = {
        let Some(controller) = app.try_state::<MigrationController>() else {
            return false;
        };
        let Some(shell) = app.try_state::<Shell>() else {
            return false;
        };
        (controller.store.clone(), shell.host.clone(), shell.diagnostics.clone())
    };
    let pending = store.load_pending_journals();
    if pending.is_empty() {
        return false;
    }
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
    fence_current_home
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

fn dispatch_progress(app: &AppHandle, step: TakeoverProgressStep) {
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
            app_version: None,
            runtime_version: None,
            refusal_code: Some("unsupported_platform".to_owned()),
            last_outcome: None,
        });
    }
    let (host, store, external, in_progress, last_outcome, origin_ok) = {
        let shell = app.state::<Shell>();
        let controller = app.state::<MigrationController>();
        let external = shell.host.external_adoption_snapshot();
        let origin_ok = external
            .as_ref()
            .is_some_and(|snapshot| active_origin_matches(&shell, &snapshot.origin) && snapshot.has_launcher);
        (
            shell.host.clone(),
            controller.store.clone(),
            external,
            controller.is_in_progress(),
            controller.last_outcome(),
            origin_ok,
        )
    };

    let Some(snapshot) = external else {
        return Ok(TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress,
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

    notifications::stop(&app);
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

    let progress_app = app.clone();
    let (outcome, ready_status) = run_takeover(&ops, &store, &diagnostics, TakeoverTimeouts::default(), move |step| {
        dispatch_progress(&progress_app, step)
    })
    .await;

    app.state::<MigrationController>().set_last_outcome(outcome.clone());

    match (&outcome, ready_status) {
        (TakeoverOutcome::Succeeded { .. }, Some(ready))
        | (TakeoverOutcome::FailedRestoreIncomplete { .. }, Some(ready)) => {
            // Re-enter normal Workbench monitoring on the healthy built-in Runtime
            // (including N1: when rollback preserved the healthy bundled Runtime
            // because restoring the original launcher failed, leaving the fence off).
            open_workbench(&app, &ready, activity);
        }
        // Pre-check refusals or pre-stop failures left the original adoption
        // untouched: resume monitoring the existing external service directly.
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
            | TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::Precheck | TakeoverStep::JournalWrite | TakeoverStep::AutostartOff,
                ..
            },
            _,
        ) => {
            restore_monitor_after_precheck(&app, origin, activity);
        }
        // Post-stop FailedRestored already re-adopted Presence::Unmanaged into
        // RuntimeHost during rollback; resume monitoring directly without a reload flash.
        (TakeoverOutcome::FailedRestored { .. }, _) => {
            restore_monitor_after_precheck(&app, origin, activity);
        }
        // FailedRestoreIncomplete (or unexpected Ready absence): NEVER label the
        // tray Serving. Activity is already ACTIVITY_BOOTSTRAP, so hand directly
        // to spawn_owned_bootstrap(..., Recovery) to reflect real service state
        // under the restored #5882 external fence.
        _ => {
            refresh_runtime_tray(&app, TrayRuntimeState::Unreachable);
            spawn_owned_bootstrap(app.clone(), BootstrapTrigger::Recovery);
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
