//! Workbench IPC commands for one-time opt-in take-over of a script-installed
//! Avibe Runtime into Desktop's built-in Runtime.
//!
//! All three commands are restricted to the main Workbench WebView on the
//! active loopback origin (`capabilities/main-desktop-migration.json` +
//! `pet::is_workbench`), and return only structured codes/versions so no
//! user-facing prose is generated in Rust.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;

use avibe_runtime_host::migration::{
    current_avibe_home, inspect_offer_status, run_takeover, HostTakeoverOps, MigrationStore, TakeoverOfferStatus,
    TakeoverOutcome, TakeoverProgressStep, TakeoverTimeouts,
};
use avibe_runtime_host::LoopbackOrigin;
use tauri::{AppHandle, Manager, Webview};

use crate::{
    instance_client, notifications, open_workbench, pet, refresh_runtime_tray, start_runtime_monitor, Shell,
    TrayRuntimeState, ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR,
};

/// Custom DOM event dispatched to the active Workbench WebView during take-over.
/// Carries only `{ step: "<code_string>" }` — never localized prose.
pub(crate) const PROGRESS_EVENT: &str = "avibe:desktop-migration-progress";

pub(crate) struct MigrationController {
    store: MigrationStore,
    in_progress: AtomicBool,
    last_outcome: Mutex<Option<TakeoverOutcome>>,
}

impl MigrationController {
    pub(crate) fn new(record_path: PathBuf) -> Self {
        Self {
            store: MigrationStore::new(record_path),
            in_progress: AtomicBool::new(false),
            last_outcome: Mutex::new(None),
        }
    }

    fn is_in_progress(&self) -> bool {
        self.in_progress.load(Ordering::SeqCst)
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

fn ensure_workbench(window: &Webview) -> Result<(), String> {
    if pet::is_workbench(window) {
        Ok(())
    } else {
        Err("not_workbench".to_owned())
    }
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
    let shell = app.state::<Shell>();
    let controller = app.state::<MigrationController>();
    let external = shell.host.external_adoption_snapshot();
    let in_progress = controller.is_in_progress();
    let last_outcome = controller.last_outcome();

    let Some(snapshot) = external else {
        return Ok(TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress,
            app_version: shell.host.bundled_runtime_version(),
            runtime_version: None,
            refusal_code: None,
            last_outcome,
        });
    };

    let ops = HostTakeoverOps::new(shell.host.clone(), snapshot.origin, snapshot.avibe_home)
        .map_err(|_| "http_client_unavailable".to_owned())?;
    Ok(inspect_offer_status(&ops, Some(&controller.store), true, in_progress, last_outcome).await)
}

#[tauri::command]
pub(crate) fn desktop_migration_dismiss(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    let shell = app.state::<Shell>();
    let controller = app.state::<MigrationController>();
    let home = shell
        .host
        .external_adoption_snapshot()
        .and_then(|s| s.avibe_home)
        .or_else(current_avibe_home)
        .ok_or_else(|| "home_unavailable".to_owned())?;
    controller
        .store
        .record_dismissed(&home)
        .map_err(|_| "store_write_failed".to_owned())
}

#[tauri::command]
pub(crate) async fn desktop_migration_start(window: Webview, app: AppHandle) -> Result<TakeoverOutcome, String> {
    ensure_workbench(&window)?;
    let shell = app.state::<Shell>();
    let controller = app.state::<MigrationController>();

    let Some(snapshot) = shell.host.external_adoption_snapshot() else {
        return Err("not_eligible".to_owned());
    };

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
        return Err("shell_busy".to_owned());
    }

    // Bump monitor_generation so any in-flight monitor sleep/probe exits before
    // acting, and suspend notification transport across the restart.
    shell.monitor_generation.fetch_add(1, Ordering::SeqCst);
    notifications::stop(&app);
    refresh_runtime_tray(&app, TrayRuntimeState::Starting);

    let origin = snapshot.origin.clone();
    let ops = match HostTakeoverOps::new(shell.host.clone(), origin.clone(), snapshot.avibe_home) {
        Ok(ops) => ops,
        Err(_) => {
            restore_monitor_after_abort(&app, origin, activity);
            controller.in_progress.store(false, Ordering::SeqCst);
            return Err("http_client_unavailable".to_owned());
        }
    };

    let progress_app = app.clone();
    let (outcome, ready_status) = run_takeover(
        &ops,
        Some(&controller.store),
        &shell.diagnostics,
        TakeoverTimeouts::default(),
        move |step| dispatch_progress(&progress_app, step),
    )
    .await;

    controller.set_last_outcome(outcome.clone());
    controller.in_progress.store(false, Ordering::SeqCst);

    match (&outcome, ready_status) {
        (TakeoverOutcome::Succeeded { .. }, Some(ready)) => {
            // Re-enter normal Workbench monitoring on the newly owned built-in Runtime.
            open_workbench(&app, &ready, activity);
        }
        (
            TakeoverOutcome::RefusedNewerRuntime { .. }
            | TakeoverOutcome::RefusedDatabaseAhead
            | TakeoverOutcome::RefusedUnverifiedLauncher { .. }
            | TakeoverOutcome::FailedRestored { .. },
            _,
        ) => {
            // Original external service is still serving (or restored): resume monitoring it.
            restore_monitor_after_abort(&app, origin, activity);
        }
        _ => {
            // FailedRestoreIncomplete (or unexpected Ready absence): hand back to
            // the monitor so normal #5882 recovery/reconnect UI reflects reality.
            restore_monitor_after_abort(&app, origin, activity);
        }
    }

    Ok(outcome)
}

fn restore_monitor_after_abort(
    app: &AppHandle,
    origin: LoopbackOrigin,
    activity: std::sync::Arc<std::sync::atomic::AtomicU8>,
) {
    if activity
        .compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR, Ordering::SeqCst, Ordering::SeqCst)
        .is_ok()
    {
        refresh_runtime_tray(app, TrayRuntimeState::Serving(origin.clone()));
        start_runtime_monitor(app.clone(), origin, activity);
    }
}
