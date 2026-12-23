//! Workbench IPC commands and startup crash-journal recovery for one-time
//! opt-in take-over of a script-installed Avibe Runtime into Desktop's built-in
//! Runtime.
//!
//! All four commands are restricted to the main Workbench WebView on the
//! active loopback origin (`capabilities/main-desktop-migration.json` +
//! `pet::is_workbench`), and return only structured codes/versions — never raw
//! filesystem paths, stderr text, or localized display prose.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use avibe_runtime_host::migration::{
    classify_unrecovered_state, current_avibe_home, inspect_offer_status_cached, inspect_unrecovered_state,
    is_takeover_supported_platform, recover_pending_journal, run_takeover, CachedHeavyPrecheck, HostTakeoverOps,
    JournalRecoveryOutcome, MigrationStore, TakeoverOfferStatus, TakeoverOps, TakeoverOutcome, TakeoverProgressStep,
    TakeoverStep, TakeoverTimeouts, UnrecoveredStateKind,
};
use avibe_runtime_host::{
    is_desktop_trampoline, BootstrapNoticeCode, BootstrapStatus, BootstrapTrigger, LoopbackOrigin, Presence,
};
use tauri::{AppHandle, Manager, Webview};
use tokio::sync::Notify;

use crate::{
    instance_client, open_workbench, pet, publish_bootstrap_status, refresh_runtime_tray, return_to_bootstrap_page,
    spawn_owned_bootstrap, start_runtime_monitor, Shell, TrayRuntimeState, ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE,
    ACTIVITY_MONITOR,
};

/// Custom DOM event dispatched to the active Workbench WebView during take-over.
/// Carries only `{ step: "<code_string>" }` — never localized prose.
pub(crate) const PROGRESS_EVENT: &str = "avibe:desktop-migration-progress";

/// Outcome of running startup or retry crash-journal recovery for the current home.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum StartupRecoveryResult {
    /// No pending `in_progress` journal existed for the current home.
    NonePending,
    /// Current home's pending journal was positively reconciled (completed or rolled back).
    Recovered,
    /// Current home still has an unrecovered journal; `#5882` external fence is
    /// armed and the shell must show the matching `takeover_unrecovered_*` card.
    Unrecovered(BootstrapNoticeCode),
}

pub(crate) struct MigrationController {
    store: MigrationStore,
    in_progress: Arc<AtomicBool>,
    finished: Arc<Notify>,
    next_outcome_id: AtomicU64,
    last_outcome: Mutex<Option<(u64, TakeoverOutcome)>>,
    precheck_cache: Mutex<Option<CachedHeavyPrecheck>>,
}

impl MigrationController {
    pub(crate) fn new(record_path: PathBuf) -> Self {
        Self {
            store: MigrationStore::new(record_path),
            in_progress: Arc::new(AtomicBool::new(false)),
            finished: Arc::new(Notify::new()),
            next_outcome_id: AtomicU64::new(1),
            last_outcome: Mutex::new(None),
            precheck_cache: Mutex::new(None),
        }
    }

    fn cached_precheck(&self) -> Option<CachedHeavyPrecheck> {
        self.precheck_cache.lock().ok().and_then(|g| g.clone())
    }

    fn set_cached_precheck(&self, entry: CachedHeavyPrecheck) {
        if let Ok(mut guard) = self.precheck_cache.lock() {
            *guard = Some(entry);
        }
    }

    fn invalidate_precheck_cache(&self) {
        if let Ok(mut guard) = self.precheck_cache.lock() {
            *guard = None;
        }
    }

    pub(crate) fn is_in_progress(&self) -> bool {
        self.in_progress.load(Ordering::SeqCst)
    }

    /// Read-only check for an `in_progress` crash-recovery journal belonging
    /// specifically to `home`. Never creates or mutates `desktop-migration.json`.
    pub(crate) fn has_pending_journal_for_home(&self, home: &Path) -> bool {
        self.store.has_pending_journal(home)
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

    fn last_outcome(&self) -> Option<(u64, TakeoverOutcome)> {
        self.last_outcome.lock().ok().and_then(|g| g.clone())
    }

    fn set_last_outcome(&self, outcome: TakeoverOutcome) -> u64 {
        let id = self.next_outcome_id.fetch_add(1, Ordering::SeqCst);
        if let Ok(mut guard) = self.last_outcome.lock() {
            *guard = Some((id, outcome));
        }
        id
    }

    /// Clears `last_outcome` iff `outcome_id` is `Some(expected_id)` matching
    /// the currently stored outcome generation. An untagged (`None`) ack is a
    /// strict no-op so a delayed untagged call can never clear a newer outcome.
    fn ack_last_outcome(&self, outcome_id: Option<u64>) -> bool {
        let Some(expected_id) = outcome_id else {
            return false;
        };
        let Ok(mut guard) = self.last_outcome.lock() else {
            return false;
        };
        let matches = matches!(&*guard, Some((stored_id, _)) if *stored_id == expected_id);
        if matches {
            *guard = None;
        }
        matches
    }
}

/// Pure read-only check scoped strictly to the CURRENT `AVIBE_HOME`, used by
/// `bootstrap_retry` so Desktops with no pending journal for this home (even if
/// another home has a stale journal) execute the exact existing
/// `BootstrapTrigger::Retry` path without touching `desktop-migration.json`.
pub(crate) fn has_pending_journal_for_current_home(app: &AppHandle) -> bool {
    if !is_takeover_supported_platform() {
        return false;
    }
    let Some(current_home) = current_avibe_home() else {
        return false;
    };
    app.try_state::<MigrationController>()
        .is_some_and(|controller| controller.has_pending_journal_for_home(&current_home))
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

/// Maps the engine-derived [`UnrecoveredStateKind`] (from presence, launcher
/// kind, and runtime pointer validity) 1-to-1 to its closed bootstrap notice code.
pub(crate) const fn notice_for_unrecovered_kind(kind: UnrecoveredStateKind) -> BootstrapNoticeCode {
    match kind {
        UnrecoveredStateKind::CliLauncherIntact => BootstrapNoticeCode::TakeoverUnrecoveredCli,
        UnrecoveredStateKind::DesktopReopen => BootstrapNoticeCode::TakeoverUnrecoveredDesktop,
        UnrecoveredStateKind::ReinstallCli => BootstrapNoticeCode::TakeoverUnrecoveredReinstall,
    }
}

/// Runs startup crash-recovery for any persisted `in_progress` take-over
/// journal entries BEFORE initial bootstrap starts.
///
/// Startup recovery NEVER stops anything and NEVER hands over. When the current
/// home has a pending journal, publishes `takeover_recovering` to the shell's
/// bootstrap card first. Only positive reconciliation of THAT current home
/// clears a startup-recovery external fence and returns `Recovered`; stale
/// journals belonging only to other homes never alter the current home's
/// external fence or bootstrap trigger.
pub(crate) async fn recover_pending_journals_on_startup(app: &AppHandle) -> StartupRecoveryResult {
    run_pending_journal_recovery(app, false).await
}

/// Runs retry crash-recovery scoped strictly to the CURRENT `AVIBE_HOME`.
/// Ignores journals for unrelated homes and never clears an external fence
/// unless THIS home's pending journal was positively reconciled.
pub(crate) async fn recover_pending_journal_for_current_home(app: &AppHandle) -> StartupRecoveryResult {
    run_pending_journal_recovery(app, true).await
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StartAtLoginHandoffOutcome {
    Enabled,
    Refused,
    ClearFailed,
    SkippedEphemeralPath,
}

impl StartAtLoginHandoffOutcome {
    const fn as_code(self) -> &'static str {
        match self {
            Self::Enabled => "enabled",
            Self::Refused => "refused",
            Self::ClearFailed => "clear_failed",
            Self::SkippedEphemeralPath => "skipped_ephemeral_path",
        }
    }
}

#[cfg(any(target_os = "macos", test))]
fn is_ephemeral_macos_app_path(path: &Path, read_only_mount: Option<bool>) -> bool {
    read_only_mount != Some(false)
        || path
            .components()
            .any(|component| component == std::path::Component::Normal(std::ffi::OsStr::new("AppTranslocation")))
}

#[cfg(target_os = "macos")]
fn path_mount_is_read_only(path: &Path) -> Option<bool> {
    use std::os::unix::ffi::OsStrExt;
    let c_path = std::ffi::CString::new(path.as_os_str().as_bytes()).ok()?;
    let mut buf = std::mem::MaybeUninit::<libc::statfs>::zeroed();
    if unsafe { libc::statfs(c_path.as_ptr(), buf.as_mut_ptr()) } != 0 {
        return None;
    }
    let buf = unsafe { buf.assume_init() };
    Some((buf.f_flags & (libc::MNT_RDONLY as u32)) != 0)
}

fn running_from_ephemeral_macos_path() -> bool {
    #[cfg(target_os = "macos")]
    {
        let Ok(exe) = std::env::current_exe() else {
            return true;
        };
        let resolved = std::fs::canonicalize(&exe).unwrap_or_else(|_| exe.clone());
        let read_only = path_mount_is_read_only(&resolved);
        is_ephemeral_macos_app_path(&exe, read_only) || is_ephemeral_macos_app_path(&resolved, read_only)
    }
    #[cfg(not(target_os = "macos"))]
    {
        false
    }
}

/// Completes the one-shot Desktop Start at Login handoff for `home` iff `home`
/// finished take-over with script autostart on and has not yet settled this step.
/// Clears the mark first and enables Start at Login only if the clear succeeded,
/// failing closed rather than risking an unclearable mark overruling later manual Off.
fn reconcile_pending_desktop_autostart(
    store: &MigrationStore,
    home: &Path,
    diagnostics: &avibe_runtime_host::BootstrapLog,
    ephemeral_path: bool,
    enable_login: impl FnOnce() -> bool,
) -> Option<StartAtLoginHandoffOutcome> {
    if !store.has_pending_desktop_autostart(home) {
        return None;
    }
    let (outcome, cleared) = if ephemeral_path {
        (StartAtLoginHandoffOutcome::SkippedEphemeralPath, false)
    } else if !store.clear_desktop_autostart_pending(home) {
        (StartAtLoginHandoffOutcome::ClearFailed, false)
    } else if enable_login() {
        (StartAtLoginHandoffOutcome::Enabled, true)
    } else {
        (StartAtLoginHandoffOutcome::Refused, true)
    };
    diagnostics.record(
        "migration.start_at_login",
        &[("outcome", outcome.as_code().into()), ("cleared", cleared.to_string())],
    );
    Some(outcome)
}

fn clear_pending_desktop_autostart_if_waiting(store: &MigrationStore, home: &Path) -> Result<(), String> {
    if !store.has_pending_desktop_autostart(home) {
        return Ok(());
    }
    if store.clear_desktop_autostart_pending(home) {
        Ok(())
    } else {
        Err("desktop_autostart_clear_failed".to_owned())
    }
}

/// Settles any waiting take-over Start at Login mark when the user clicks the
/// tray toggle, so a later launch from an installed path never overrules their
/// manual choice. Read-only (`Ok(())`) when no mark is waiting; fails closed if
/// a waiting mark cannot be cleared.
pub(crate) fn clear_pending_desktop_autostart_for_current_home(app: &AppHandle) -> Result<(), String> {
    let Some(home) = current_avibe_home() else {
        return Ok(());
    };
    let Some(controller) = app.try_state::<MigrationController>() else {
        return Ok(());
    };
    clear_pending_desktop_autostart_if_waiting(&controller.store, &home)
}

/// Clears any prior "Not now" / rollback re-offer dismissal once Desktop is
/// actively serving its own managed Runtime on the current home again, so a
/// future script-service occurrence prompts once. Read-only when not set.
pub(crate) fn note_managed_runtime_active(app: &AppHandle) {
    let Some(shell) = app.try_state::<Shell>() else {
        return;
    };
    if !shell.host.has_owned_runtime() || shell.host.has_external_adoption() {
        return;
    }
    let Some(home) = current_avibe_home() else {
        return;
    };
    if let Some(controller) = app.try_state::<MigrationController>() {
        let _ = controller.store.clear_reoffer_dismissed_if_set(&home);
    }
}

fn complete_pending_desktop_autostart(app: &AppHandle, home: &Path) {
    let Some(controller) = app.try_state::<MigrationController>() else {
        return;
    };
    let Some(shell) = app.try_state::<Shell>() else {
        return;
    };
    reconcile_pending_desktop_autostart(
        &controller.store,
        home,
        &shell.diagnostics,
        running_from_ephemeral_macos_path(),
        || crate::enable_start_at_login_for_takeover(app),
    );
}

async fn run_pending_journal_recovery(app: &AppHandle, current_home_only: bool) -> StartupRecoveryResult {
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
    let current_home = current_avibe_home();
    let pending: Vec<_> = store
        .load_pending_journals()
        .into_iter()
        .filter(|(home, _)| !current_home_only || current_home.as_deref() == Some(home.as_path()))
        .collect();
    if pending.is_empty() {
        if let Some(ref home) = current_home {
            complete_pending_desktop_autostart(app, home);
        }
        return StartupRecoveryResult::NonePending;
    }
    let current_home_has_pending = current_home
        .as_deref()
        .is_some_and(|cur| pending.iter().any(|(home, _)| home.as_path() == cur));
    if current_home_has_pending {
        publish_bootstrap_status(
            app,
            BootstrapStatus::takeover_progress(BootstrapNoticeCode::TakeoverRecovering),
        );
    }
    let timeouts = TakeoverTimeouts::default();
    let mut unrecovered_code: Option<BootstrapNoticeCode> = None;
    let mut current_home_recovered = false;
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
                let launcher_is_trampoline = is_desktop_trampoline(
                    journal
                        .preserved_trampoline_path
                        .as_deref()
                        .unwrap_or(&journal.launcher),
                );
                let kind = classify_unrecovered_state(&Presence::Absent, launcher_is_trampoline, false);
                unrecovered_code = Some(notice_for_unrecovered_kind(kind));
            }
            continue;
        };
        let outcome = recover_pending_journal(&ops, &store, &home, &journal, &diagnostics, timeouts).await;
        if is_current_home {
            match outcome {
                JournalRecoveryOutcome::RollbackIncomplete => {
                    let origin = journal
                        .origin
                        .as_deref()
                        .and_then(|raw| LoopbackOrigin::parse(raw).ok())
                        .unwrap_or_else(|| TakeoverOps::origin(&ops));
                    host.arm_external_fence_for_startup_recovery(origin, home.clone());
                    let kind = inspect_unrecovered_state(
                        &ops,
                        journal
                            .preserved_trampoline_path
                            .as_deref()
                            .unwrap_or(&journal.launcher),
                    )
                    .await;
                    unrecovered_code = Some(notice_for_unrecovered_kind(kind));
                }
                JournalRecoveryOutcome::CompletedAlreadyRunning | JournalRecoveryOutcome::RolledBack => {
                    current_home_recovered = true;
                }
                JournalRecoveryOutcome::NonePending => {}
            }
        }
    }
    if let Some(code) = unrecovered_code {
        StartupRecoveryResult::Unrecovered(code)
    } else if current_home_recovered {
        // Recovery positively reconciled the current home's journal and proved
        // a live service is running. Release any temporary startup-recovery
        // external fence so bootstrap adopts the live service cleanly.
        let _ = host.take_external_fence_for_takeover();
        if let Some(ref home) = current_home {
            complete_pending_desktop_autostart(app, home);
        }
        StartupRecoveryResult::Recovered
    } else {
        if let Some(ref home) = current_home {
            complete_pending_desktop_autostart(app, home);
        }
        StartupRecoveryResult::NonePending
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
        // Only record `navigated = true` when the window actually navigated to
        // the bootstrap page; if navigation failed (or instance_client held the
        // window), later steps and terminal arms will retry it.
        if !navigated.load(Ordering::SeqCst) && return_to_bootstrap_page(app) {
            navigated.store(true, Ordering::SeqCst);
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
            last_outcome_id: None,
            last_outcome: None,
        });
    }
    let (host, store, external, in_progress, last_outcome_pair, origin_ok, has_active_origin) = {
        let shell = app.state::<Shell>();
        let controller = app.state::<MigrationController>();
        let external = shell.host.external_adoption_snapshot();
        let origin_ok = external
            .as_ref()
            .is_some_and(|snapshot| active_origin_matches(&shell, &snapshot.origin) && snapshot.has_launcher);
        let has_active_origin = shell.active_origin.lock().ok().is_some_and(|guard| guard.is_some());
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
    let (last_outcome_id, last_outcome) = match last_outcome_pair {
        Some((id, outcome)) => (Some(id), Some(outcome)),
        None => (None, None),
    };

    let Some(snapshot) = external else {
        // L7b: `managed_by_desktop` is true ONLY for homes that were actually
        // taken over from a CLI install (`migrated_at.is_some()`); a pure
        // Desktop-only install sees no take-over row in Settings.
        let was_taken_over = current_avibe_home()
            .and_then(|home| store.load_for_home(&home))
            .is_some_and(|record| record.migrated_at.is_some());
        let managed_by_desktop =
            has_active_origin && host.has_bundled_runtime() && host.has_owned_runtime() && was_taken_over;
        return Ok(TakeoverOfferStatus {
            eligible: false,
            should_prompt: false,
            in_progress,
            managed_by_desktop,
            app_version: host.bundled_runtime_version(),
            runtime_version: None,
            refusal_code: None,
            last_outcome_id,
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
            last_outcome_id,
            last_outcome,
        });
    }

    let ops =
        HostTakeoverOps::new(host, snapshot.origin, snapshot.home).map_err(|_| "http_client_unavailable".to_owned())?;
    let cached = app.state::<MigrationController>().cached_precheck();
    let (mut status, fresh_cache) =
        inspect_offer_status_cached(&ops, &store, true, in_progress, last_outcome, cached.as_ref()).await;
    if let Some(entry) = fresh_cache {
        app.state::<MigrationController>().set_cached_precheck(entry);
    }
    status.last_outcome_id = last_outcome_id;
    Ok(status)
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
/// one-time completion toast or restored-failure dialog. Accepts only an
/// optional opaque monotonic `outcome_id` so a delayed ack cannot clear a newer
/// outcome; has no filesystem or lifecycle side effects.
#[tauri::command]
pub(crate) fn desktop_migration_ack_outcome(
    window: Webview,
    app: AppHandle,
    outcome_id: Option<u64>,
) -> Result<(), String> {
    ensure_workbench(&window)?;
    app.state::<MigrationController>().ack_last_outcome(outcome_id);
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

    let ops = match HostTakeoverOps::new(host, origin.clone(), bound_home.clone()) {
        Ok(ops) => ops,
        Err(_) => {
            restore_monitor_after_precheck(&app, origin, activity);
            in_progress.store(false, Ordering::SeqCst);
            finished.notify_waiters();
            return Err("http_client_unavailable".to_owned());
        }
    };

    let navigated = Arc::new(AtomicBool::new(false));
    app.state::<MigrationController>().invalidate_precheck_cache();
    let progress_app = app.clone();
    let progress_navigated = navigated.clone();
    let (mut outcome, ready_status) =
        run_takeover(&ops, &store, &diagnostics, TakeoverTimeouts::default(), move |step| {
            dispatch_progress(&progress_app, step, &progress_navigated)
        })
        .await;

    let was_navigated = navigated.load(Ordering::SeqCst);
    if matches!(outcome, TakeoverOutcome::Succeeded { .. }) {
        if let Some(ref home) = bound_home {
            complete_pending_desktop_autostart(&app, home);
        }
    }
    // L3: `failed_restored` counts as answered (its copy points to Settings ›
    // General), so mark the first-open offer dismissed and never auto-prompt again.
    if matches!(outcome, TakeoverOutcome::FailedRestored { .. }) {
        if let Some(ref home) = bound_home {
            let _ = store.dismiss_offer(home);
        }
    }
    // Persist `last_outcome` in memory only when a reloaded Workbench needs to
    // display a one-time completion toast or restored-failure/target-changed dialog
    // (pre-navigation refusals return directly to the open Workbench dialog;
    // N1 keep-bundle stays on the healthy Runtime without showing a failure dialog).
    if matches!(outcome, TakeoverOutcome::Succeeded { .. })
        || (was_navigated
            && matches!(
                outcome,
                TakeoverOutcome::FailedRestored { .. } | TakeoverOutcome::RefusedTargetChanged
            ))
    {
        app.state::<MigrationController>().set_last_outcome(outcome.clone());
    }

    match (&outcome, ready_status) {
        (TakeoverOutcome::Succeeded { .. }, Some(ready))
        | (TakeoverOutcome::FailedRestoreIncomplete { .. }, Some(ready)) => {
            // Re-enter normal Workbench monitoring on the healthy built-in Runtime
            // (including Stage 3a / N1 when rollback preserved the healthy bundled
            // Runtime because restoring the original launcher failed).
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
        // Post-navigation FailedRestored after a real post-stop rollback already
        // proved `Presence::Unmanaged` and re-adopted the external service;
        // navigate back to the Workbench so it displays the one-time dialog.
        (
            TakeoverOutcome::FailedRestored {
                failed_step:
                    TakeoverStep::StopScript
                    | TakeoverStep::WaitRelease
                    | TakeoverStep::StartBundled
                    | TakeoverStep::BundledReady
                    | TakeoverStep::InstallTrampoline
                    | TakeoverStep::RecordCompleted,
                ..
            },
            _,
        ) => {
            let restored = BootstrapStatus::ready(&origin, 0, BootstrapNoticeCode::Adopted);
            open_workbench(&app, &restored, activity);
        }
        // Post-navigation pre-stop FailedRestored (AutostartOff / JournalWrite)
        // or step-7b RefusedTargetChanged restored autostart and cleared the
        // journal without proving service readiness on `origin`. Hand off to
        // readiness-checked Recovery under the `#5882` external fence instead of
        // manufacturing a Ready status.
        (TakeoverOutcome::FailedRestored { .. } | TakeoverOutcome::RefusedTargetChanged, _) => {
            spawn_owned_bootstrap(app.clone(), BootstrapTrigger::Recovery);
        }
        // FailedRestoreIncomplete without a healthy Ready bundle (or unexpected
        // Ready absence): NEVER label the tray Serving. Retry bootstrap-page
        // navigation whenever it has not succeeded yet, publish the state-matched
        // `takeover_unrecovered_*` card, and release activity so Retry can recover.
        _ => {
            if !navigated.load(Ordering::SeqCst) && return_to_bootstrap_page(&app) {
                navigated.store(true, Ordering::SeqCst);
            }
            let unrecovered_kind = match bound_home
                .as_deref()
                .and_then(|home| store.load_for_home(home))
                .and_then(|record| record.in_progress)
            {
                Some(journal) => {
                    inspect_unrecovered_state(
                        &ops,
                        journal
                            .preserved_trampoline_path
                            .as_deref()
                            .unwrap_or(&journal.launcher),
                    )
                    .await
                }
                None => classify_unrecovered_state(&ops.probe_bundled_presence().await, false, false),
            };
            if let TakeoverOutcome::FailedRestoreIncomplete {
                unrecovered_kind: ref mut slot,
                ..
            } = outcome
            {
                *slot = Some(unrecovered_kind);
            }
            let unrecovered_code = notice_for_unrecovered_kind(unrecovered_kind);
            publish_bootstrap_status(&app, BootstrapStatus::takeover_unrecovered(unrecovered_code));
            refresh_runtime_tray(&app, TrayRuntimeState::Unreachable);
            let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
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
    use avibe_runtime_host::{
        BootstrapPhase, DiscardStatus, HealthProbe, LaunchError, LaunchWatch, LaunchedRuntime, ResolvedRuntimeLauncher,
        RuntimeHost, RuntimeHostSettings, RuntimeLauncher,
    };
    use std::sync::atomic::AtomicUsize;

    struct AlwaysAbsentProbe;

    #[async_trait::async_trait]
    impl HealthProbe for AlwaysAbsentProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected_runtime_id: Option<&str>) -> Presence {
            Presence::Absent
        }
    }

    struct CountingStubLauncher {
        origin: LoopbackOrigin,
        launches: Arc<AtomicUsize>,
    }

    impl ResolvedRuntimeLauncher for CountingStubLauncher {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(self.origin.clone())
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            self.launches.fetch_add(1, Ordering::SeqCst);
            Ok(LaunchedRuntime {
                pid: 4242,
                watch: LaunchWatch::default(),
            })
        }
    }

    impl RuntimeLauncher for CountingStubLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(Self {
                origin: self.origin.clone(),
                launches: self.launches.clone(),
            }))
        }
    }

    #[test]
    fn ack_outcome_requires_matching_generation_and_never_touches_disk() {
        let dir = tempfile::tempdir().expect("tempdir");
        let record_path = dir.path().join("desktop-migration.json");
        let controller = MigrationController::new(record_path.clone());
        assert_eq!(controller.last_outcome(), None);

        let first_id = controller.set_last_outcome(TakeoverOutcome::FailedRestored {
            failed_step: TakeoverStep::StartBundled,
            reason: None,
        });
        let second_id = controller.set_last_outcome(TakeoverOutcome::Succeeded {
            origin: "http://127.0.0.1:5123".to_owned(),
        });
        assert!(second_id > first_id);

        // Untagged (None) ack is a strict no-op and must not clear any outcome.
        assert!(!controller.ack_last_outcome(None));
        assert!(matches!(
            controller.last_outcome(),
            Some((id, TakeoverOutcome::Succeeded { .. })) if id == second_id
        ));

        // A delayed ack for the older outcome must not clear the newer one.
        assert!(!controller.ack_last_outcome(Some(first_id)));
        assert!(matches!(
            controller.last_outcome(),
            Some((id, TakeoverOutcome::Succeeded { .. })) if id == second_id
        ));

        // Acking the matching generation clears it without creating or mutating disk state.
        assert!(controller.ack_last_outcome(Some(second_id)));
        assert_eq!(controller.last_outcome(), None);
        assert!(
            !record_path.exists(),
            "acking last_outcome must never write or create desktop-migration.json"
        );
    }

    #[test]
    fn current_home_journal_check_is_read_only_and_ignores_other_homes_stale_journals() {
        let dir = tempfile::tempdir().expect("tempdir");
        let home_a = dir.path().join("home-a");
        let home_b = dir.path().join("home-b");
        std::fs::create_dir_all(&home_a).expect("home_a");
        std::fs::create_dir_all(&home_b).expect("home_b");
        let record_path = dir.path().join("desktop-migration.json");

        // Fresh install / no store file: false and zero disk writes.
        let fresh = MigrationController::new(record_path.clone());
        assert!(!fresh.has_pending_journal_for_home(&home_b));
        assert!(
            !record_path.exists(),
            "checking for pending journals must not create desktop-migration.json"
        );

        // Stale unresolvable journal on home A while current home B has adopted
        // an external service and has NO journal of its own:
        assert!(fresh.store.begin_in_progress(
            &home_a,
            dir.path().join("missing-vibe-a"),
            false,
            Some("http://127.0.0.1:5123".to_owned()),
            None,
        ));
        assert!(fresh.has_pending_journal_for_home(&home_a));
        assert!(
            !fresh.has_pending_journal_for_home(&home_b),
            "stale journal on home A must not trigger retry recovery on home B"
        );

        // Verify adopted-then-absent home B with ONLY stale A pending:
        // 1. Retry routes straight to BootstrapTrigger::Retry (no recovery of A).
        // 2. Real RuntimeHost::bootstrap(..., Retry) honors B's external fence,
        //    makes ZERO launcher calls, and returns ExternalServiceUnavailable.
        // 3. desktop-migration.json is byte-for-byte unchanged (zero writes after seed).
        let before_bytes = std::fs::read(&record_path).expect("seeded store bytes");
        let origin_b = LoopbackOrigin::parse("http://127.0.0.1:5124").expect("origin_b");
        let launches = Arc::new(AtomicUsize::new(0));
        let host = RuntimeHost::new(
            Arc::new(AlwaysAbsentProbe),
            Arc::new(CountingStubLauncher {
                origin: origin_b.clone(),
                launches: launches.clone(),
            }),
            RuntimeHostSettings {
                ready_timeout: std::time::Duration::from_millis(20),
                poll_interval: std::time::Duration::from_millis(5),
                ..RuntimeHostSettings::default()
            },
        );
        host.arm_external_fence_for_startup_recovery(origin_b.clone(), home_b.clone());
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");
        let status = rt.block_on(host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry));
        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
        assert_eq!(
            launches.load(Ordering::SeqCst),
            0,
            "Retry on adopted-then-absent B must never launch a bundled runtime"
        );
        assert_eq!(
            std::fs::read(&record_path).expect("after store bytes"),
            before_bytes,
            "Retry on B must perform zero writes to desktop-migration.json"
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

    #[test]
    fn unrecovered_notice_maps_engine_state_table_facts_directly() {
        // Stages 1–2: script launcher intact, not serving Mine -> CLI vibe start + Retry.
        assert_eq!(
            notice_for_unrecovered_kind(classify_unrecovered_state(&Presence::Absent, false, false)),
            BootstrapNoticeCode::TakeoverUnrecoveredCli
        );
        assert_eq!(
            notice_for_unrecovered_kind(classify_unrecovered_state(&Presence::Unmanaged, false, false)),
            BootstrapNoticeCode::TakeoverUnrecoveredCli
        );
        // Stage 3b: Mine { ready: true } serving under fence (script launcher) -> Quit & reopen, no Retry.
        assert_eq!(
            notice_for_unrecovered_kind(classify_unrecovered_state(
                &Presence::Mine { ready: true },
                false,
                false
            )),
            BootstrapNoticeCode::TakeoverUnrecoveredDesktop
        );
        // Mine { ready: false } with script launcher cannot complete case (a) -> CLI Retry.
        assert_eq!(
            notice_for_unrecovered_kind(classify_unrecovered_state(
                &Presence::Mine { ready: false },
                false,
                false
            )),
            BootstrapNoticeCode::TakeoverUnrecoveredCli
        );
        // Stage 4a-i/ii: Mine { ready: true } serving under fence with trampoline + usable pointer -> Quit & reopen.
        assert_eq!(
            notice_for_unrecovered_kind(classify_unrecovered_state(&Presence::Mine { ready: true }, true, true)),
            BootstrapNoticeCode::TakeoverUnrecoveredDesktop
        );
        // Every non-serving or unusable-pointer trampoline state (4a-iii, 4b, Unknown, Mine{ready:false}) -> Reinstall CLI.
        for (presence, pointer_valid) in [
            (Presence::Absent, true),
            (Presence::Absent, false),
            (Presence::Unknown, true),
            (Presence::Mine { ready: false }, true),
            (Presence::Mine { ready: true }, false),
        ] {
            assert_eq!(
                notice_for_unrecovered_kind(classify_unrecovered_state(&presence, true, pointer_valid)),
                BootstrapNoticeCode::TakeoverUnrecoveredReinstall,
                "presence={presence:?} pointer_valid={pointer_valid}"
            );
        }
    }

    #[test]
    fn desktop_autostart_handoff_runs_once_for_completed_autostart_on_and_never_overrules_manual_off() {
        let dir = tempfile::tempdir().expect("tempdir");
        let home_on = dir.path().join("home-on");
        let home_off = dir.path().join("home-off");
        let home_rb = dir.path().join("home-rb");
        let home_none = dir.path().join("home-none");
        for h in [&home_on, &home_off, &home_rb, &home_none] {
            std::fs::create_dir_all(h).expect("home dir");
        }
        let store_path = dir.path().join("desktop-migration.json");
        let log_path = dir.path().join("bootstrap.log");
        let store = MigrationStore::new(store_path.clone());
        let log = avibe_runtime_host::BootstrapLog::at(log_path.clone());
        let launcher = dir.path().join("vibe");

        // Fresh home with no state file: no-op and never creates desktop-migration.json.
        let calls = AtomicUsize::new(0);
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_none, &log, false, || {
                calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            None
        );
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(!store_path.exists());

        // Rolled-back take-over: untouched.
        assert!(store.begin_in_progress(&home_rb, launcher.clone(), true, None, None));
        assert!(store.record_rolled_back(&home_rb));
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_rb, &log, false, || {
                calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            None
        );
        assert_eq!(calls.load(Ordering::SeqCst), 0);

        // Completed take-over with script autostart OFF: stays off.
        assert!(store.record_completed(&home_off, launcher.clone(), None, false));
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_off, &log, false, || {
                calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            None
        );
        assert_eq!(calls.load(Ordering::SeqCst), 0);

        // Completed take-over with script autostart ON (including crash before this step):
        // enabled ONCE, flag cleared, diagnostics recorded.
        assert!(store.record_completed(&home_on, launcher.clone(), None, true));
        assert!(store.has_pending_desktop_autostart(&home_on));
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_on, &log, false, || {
                calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            Some(StartAtLoginHandoffOutcome::Enabled)
        );
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert!(!store.has_pending_desktop_autostart(&home_on));

        // User switches Start at Login off by hand later and relaunches: never overruled.
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_on, &log, false, || {
                calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            None
        );
        assert_eq!(calls.load(Ordering::SeqCst), 1);

        let log_text = std::fs::read_to_string(&log_path).expect("bootstrap log");
        assert!(log_text.contains("migration.start_at_login"));
        assert!(log_text.contains("outcome=\"enabled\""));
    }

    #[test]
    fn desktop_autostart_handoff_records_os_refusal_defers_ephemeral_paths_and_fails_closed() {
        let dir = tempfile::tempdir().expect("tempdir");
        let home_refused = dir.path().join("home-refused");
        let home_dmg = dir.path().join("home-dmg");
        let home_manual = dir.path().join("home-manual");
        let home_fresh = dir.path().join("home-fresh");
        for h in [&home_refused, &home_dmg, &home_manual, &home_fresh] {
            std::fs::create_dir_all(h).expect("home dir");
        }
        let store = MigrationStore::new(dir.path().join("desktop-migration.json"));
        let log_path = dir.path().join("bootstrap.log");
        let log = avibe_runtime_host::BootstrapLog::at(log_path.clone());
        let launcher = dir.path().join("vibe");

        // F4: read-only DMG mount, failed statfs, and AppTranslocation are ephemeral;
        // writable /Applications and writable external /Volumes/<disk>/Applications are installed.
        assert!(is_ephemeral_macos_app_path(
            Path::new("/Volumes/Avibe/Avibe.app/Contents/MacOS/avibe-desktop"),
            Some(true),
        ));
        assert!(is_ephemeral_macos_app_path(
            Path::new("/Applications/Avibe.app/Contents/MacOS/avibe-desktop"),
            None,
        ));
        assert!(is_ephemeral_macos_app_path(
            Path::new("/private/var/folders/ab/cd/T/AppTranslocation/1234/d/Avibe.app/Contents/MacOS/avibe-desktop"),
            Some(false),
        ));
        assert!(!is_ephemeral_macos_app_path(
            Path::new("/Applications/Avibe.app/Contents/MacOS/avibe-desktop"),
            Some(false),
        ));
        assert!(!is_ephemeral_macos_app_path(
            Path::new("/Volumes/SSD/Applications/Avibe.app/Contents/MacOS/avibe-desktop"),
            Some(false),
        ));
        #[cfg(target_os = "macos")]
        {
            assert_eq!(path_mount_is_read_only(dir.path()), Some(false));
            assert_eq!(path_mount_is_read_only(&dir.path().join("missing-path")), None);
        }

        // Running from a DMG/translocated path skips without writing a dead plist and
        // preserves pending so launching from /Applications enables it once.
        assert!(store.record_completed(&home_dmg, launcher.clone(), None, true));
        let dmg_calls = AtomicUsize::new(0);
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_dmg, &log, true, || {
                dmg_calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            Some(StartAtLoginHandoffOutcome::SkippedEphemeralPath)
        );
        assert_eq!(dmg_calls.load(Ordering::SeqCst), 0);
        assert!(store.has_pending_desktop_autostart(&home_dmg));
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_dmg, &log, false, || {
                dmg_calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            Some(StartAtLoginHandoffOutcome::Enabled)
        );
        assert_eq!(dmg_calls.load(Ordering::SeqCst), 1);
        assert!(!store.has_pending_desktop_autostart(&home_dmg));

        // F3: a manual tray toggle while a mark is waiting settles the mark so a later
        // launch from /Applications does not overrule the user's choice.
        assert!(store.record_completed(&home_manual, launcher.clone(), None, true));
        assert_eq!(clear_pending_desktop_autostart_if_waiting(&store, &home_manual), Ok(()));
        assert!(!store.has_pending_desktop_autostart(&home_manual));
        let manual_calls = AtomicUsize::new(0);
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_manual, &log, false, || {
                manual_calls.fetch_add(1, Ordering::SeqCst);
                true
            }),
            None
        );
        assert_eq!(manual_calls.load(Ordering::SeqCst), 0);
        let fresh_store_path = dir.path().join("fresh-store.json");
        let fresh_store = MigrationStore::new(fresh_store_path.clone());
        assert_eq!(
            clear_pending_desktop_autostart_if_waiting(&fresh_store, &home_fresh),
            Ok(())
        );
        assert!(!fresh_store_path.exists());

        // OS refusal keeps take-over completed, clears pending so it never loops, and logs refusal.
        assert!(store.record_completed(&home_refused, launcher.clone(), None, true));
        assert_eq!(
            reconcile_pending_desktop_autostart(&store, &home_refused, &log, false, || false),
            Some(StartAtLoginHandoffOutcome::Refused)
        );
        assert!(!store.has_pending_desktop_autostart(&home_refused));
        assert!(store.load_for_home(&home_refused).unwrap().migrated_at.is_some());

        // F2: if clearing the mark fails, Start at Login is NOT written (fails closed).
        let locked_dir = dir.path().join("locked");
        std::fs::create_dir_all(&locked_dir).expect("locked dir");
        let locked_store_path = locked_dir.join("desktop-migration.json");
        let locked_store = MigrationStore::new(locked_store_path.clone());
        assert!(locked_store.record_completed(&home_refused, launcher, None, true));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&locked_dir, std::fs::Permissions::from_mode(0o555)).expect("ro dir");
        }
        #[cfg(windows)]
        {
            let mut perms = std::fs::metadata(&locked_store_path).expect("meta").permissions();
            perms.set_readonly(true);
            std::fs::set_permissions(&locked_store_path, perms).expect("ro file");
        }
        let fail_clear_calls = AtomicUsize::new(0);
        let clear_failed = reconcile_pending_desktop_autostart(&locked_store, &home_refused, &log, false, || {
            fail_clear_calls.fetch_add(1, Ordering::SeqCst);
            true
        });
        let manual_clear_failed = clear_pending_desktop_autostart_if_waiting(&locked_store, &home_refused);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&locked_dir, std::fs::Permissions::from_mode(0o755)).expect("rw dir");
        }
        #[cfg(windows)]
        #[allow(clippy::permissions_set_readonly_false)]
        {
            let mut perms = std::fs::metadata(&locked_store_path).expect("meta").permissions();
            perms.set_readonly(false);
            std::fs::set_permissions(&locked_store_path, perms).expect("rw file");
        }
        assert_eq!(clear_failed, Some(StartAtLoginHandoffOutcome::ClearFailed));
        assert_eq!(fail_clear_calls.load(Ordering::SeqCst), 0);
        assert!(manual_clear_failed.is_err());

        let log_text = std::fs::read_to_string(&log_path).expect("bootstrap log");
        assert!(log_text.contains("outcome=\"skipped_ephemeral_path\""));
        assert!(log_text.contains("outcome=\"refused\""));
        assert!(log_text.contains("outcome=\"clear_failed\""));
    }
}
