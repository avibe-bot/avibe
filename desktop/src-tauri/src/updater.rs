//! Desktop updater owned by the native shell and controlled by its Workbench popover.
mod activity;
mod control;

#[cfg(any(target_os = "macos", target_os = "windows"))]
use avibe_runtime_host::bootstrap::{BootstrapTrigger, RuntimeHost};
use avibe_runtime_host::update_control::ControlStatus;
use avibe_runtime_host::{
    download::{self, Length},
    trampoline::atomic_write_bytes,
    update::{self, Channel, Manifest, Release, REPOSITORY},
    update_status::{
        read_desktop_update_request, DesktopUpdateRequest, DesktopUpdateRequestError, LocalInstall, RemoteRequestPhase,
        RemoteRequestStatus, UpdateStatusPhase, UpdateStatusRecord, UpdateStatusStore, DESKTOP_UPDATE_REQUEST_FILE,
        UPDATE_STATUS_FILE,
    },
};
use serde::{Deserialize, Serialize};
use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Mutex,
    },
    time::{Duration, Instant, SystemTime},
};
use tauri::{
    menu::{CheckMenuItem, MenuItem},
    AppHandle, Emitter, Manager, Webview,
};
use tauri_plugin_dialog::{DialogExt, MessageDialogKind};

pub const MENU_ID: &str = "desktop-update";
pub const CHANNEL_ID: &str = "desktop-update-test";
pub const OPEN_URL: &str = "avibe://updates";
pub const STATE_EVENT: &str = "avibe:desktop-update-state";
pub const AUTO_UPDATE_DEFAULT: bool = false;
const AUTO_UPDATE_PREFERENCE_FILE: &str = "update-auto.json";
const AUTO_UPDATE_CHECK_INTERVAL: Duration = Duration::from_secs(60 * 60);
const AUTO_UPDATE_IDLE_WINDOW: Duration = Duration::from_secs(30 * 60);

#[derive(Clone, Deserialize, Serialize)]
struct AutoUpdatePreference {
    enabled: bool,
}

fn read_auto_update_preference(path: &Path) -> io::Result<bool> {
    match fs::read(path) {
        Ok(bytes) => serde_json::from_slice::<AutoUpdatePreference>(&bytes)
            .map(|preference| preference.enabled)
            .map_err(io::Error::other),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(AUTO_UPDATE_DEFAULT),
        Err(error) => Err(error),
    }
}

fn persist_auto_update_preference(path: &Path, enabled: bool) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::other("missing config directory"))?;
    fs::create_dir_all(parent)?;
    let mut temporary = tempfile::NamedTempFile::new_in(parent)?;
    serde_json::to_writer(temporary.as_file_mut(), &AutoUpdatePreference { enabled }).map_err(io::Error::other)?;
    temporary.as_file_mut().sync_all()?;
    temporary.persist(path).map_err(|error| error.error)?;
    Ok(())
}
const KEY: &str = match option_env!("AVIBE_DESKTOP_UPDATER_PUBLIC_KEY") {
    Some(key) => key,
    None => "",
};
const TARGET: &str = if cfg!(all(target_os = "macos", target_arch = "aarch64")) {
    "aarch64-apple-darwin"
} else if cfg!(all(target_os = "macos", target_arch = "x86_64")) {
    "x86_64-apple-darwin"
} else if cfg!(all(target_os = "windows", target_arch = "x86_64")) {
    "x86_64-pc-windows-msvc"
} else {
    "unsupported"
};

#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Catalog {
    menu: String,
    test_channel: String,
    pub(super) title: String,
    current: String,
    latest: String,
    checking: String,
    up_to_date: String,
    available: String,
    downloading: String,
    installing: String,
    installed: String,
    disabled: String,
    disabled_detail: String,
    error: String,
    check_failed: String,
    pub(super) install_failed: String,
}
fn catalog() -> Catalog {
    super::native_catalog_for_locales(sys_locale::get_locales()).updater
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
enum Phase {
    Idle,
    Checking,
    Current,
    Available,
    Downloading,
    Installing,
    Installed,
    Disabled,
    Error,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CheckPresentation {
    Native,
    Workbench,
    TrustedPanel(u64),
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopRemoteRequestState {
    request_id: String,
    target: String,
    phase: RemoteRequestPhase,
    progress: Option<u8>,
    error_code: Option<String>,
    updated_at: String,
}

impl From<&RemoteRequestStatus> for DesktopRemoteRequestState {
    fn from(status: &RemoteRequestStatus) -> Self {
        Self {
            request_id: status.request_id.clone(),
            target: status.target.clone(),
            phase: status.phase,
            progress: status.progress,
            error_code: status.error_code.clone(),
            updated_at: status.updated_at.clone(),
        }
    }
}

struct State {
    phase: Phase,
    latest: Option<String>,
    channel: Channel,
    manifest: Option<Manifest>,
    availability_interactive: bool,
    auto_update: bool,
    install: Option<LocalInstall>,
    remote_request: Option<RemoteRequestStatus>,
    /// The accepted request owns its deadline even if the mailbox is replaced.
    active_request: Option<DesktopUpdateRequest>,
    control_request: Option<ControlStatus>,
    /// Display-only mirror of the local Runtime's cutover hold; never blocks a later install.
    update_hold: Option<activity::UpdateHold>,
    /// Version that failed to start and was rolled back from; kept until the user dismisses it.
    rolled_back_from: Option<String>,
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopUpdateState {
    phase: Phase,
    latest: Option<String>,
    channel: Channel,
    /// Pre-releases are offered too (the Test channel). Also tells the
    /// Workbench that this shell has `desktop_update_prereleases_set`.
    prereleases: bool,
    /// Whether this native shell may install discovered updates unattended.
    auto_update: bool,
    host_actions: Vec<String>,
    checked_at: Option<String>,
    skipped_version: Option<String>,
    interactive: bool,
    remote_request: Option<DesktopRemoteRequestState>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    update_hold: Option<activity::UpdateHold>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    rolled_back_from: Option<String>,
}
pub struct Updater {
    state: Mutex<State>,
    busy: AtomicBool,
    bootstrap_verified: AtomicBool,
    pending_check: Mutex<Option<UpdateStatusRecord>>,
    /// Index into `update::sources` of the source that last completed a
    /// download; the next download tries it first.
    source: AtomicUsize,
    channel_path: PathBuf,
    skipped_path: PathBuf,
    remote_request_path: PathBuf,
    /// The last completed check, published for the Runtime to relay to browsers.
    auto_update_path: PathBuf,
    status: UpdateStatusStore,
    pub menu: MenuItem<tauri::Wry>,
    pub channel_menu: CheckMenuItem<tauri::Wry>,
}

const REMOTE_REQUEST_EXPIRY_CODE: &str = "expired";
/// The record a finished check publishes, or None while no check result is in
/// memory. `Error` here means the check failed: only `check()` publishes.
fn check_record(state: &State, current: &str, checked_at: SystemTime) -> Option<UpdateStatusRecord> {
    let phase = match state.phase {
        Phase::Current => UpdateStatusPhase::Current,
        Phase::Available => UpdateStatusPhase::Available,
        Phase::Disabled => UpdateStatusPhase::Disabled,
        Phase::Error => UpdateStatusPhase::Error,
        Phase::Idle | Phase::Checking | Phase::Downloading | Phase::Installing | Phase::Installed => return None,
    };
    Some(UpdateStatusRecord::new(
        phase,
        current,
        state.latest.clone(),
        state.channel,
        checked_at,
    ))
}

/// Whether reconciling `update-status.json`'s `current` to the running app must
/// wait until this launch proves `Ready`. A newly installed app that has not yet
/// reached `Ready` may still roll back to a pre-fix app whose own startup does
/// not rewrite `current`, so `update-status.json` keeps the previous app's
/// `current` until `on_bootstrap_ready` runs.
fn defer_current_reconciliation_until_ready(
    state: &State,
    current: &str,
    rollback: Option<&avibe_runtime_host::update_rollback::UpdateRollbackRecord>,
) -> bool {
    if state
        .remote_request
        .as_ref()
        .is_some_and(|req| req.phase == RemoteRequestPhase::Restarting && req.target == current)
    {
        return true;
    }
    if rollback.is_some_and(|rec| rec.to_version == current) {
        return true;
    }
    false
}

fn should_defer_reconcile(app: &AppHandle, updater: &Updater, state: &State, current: &str) -> bool {
    if updater.bootstrap_verified.load(Ordering::SeqCst) {
        return false;
    }
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    let rollback = read_rollback_record(app);
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    let rollback = {
        let _ = app;
        None
    };
    defer_current_reconciliation_until_ready(state, current, rollback.as_ref())
}

fn status_for_publish_reconciled(
    state: &State,
    current: &str,
    previous: Option<UpdateStatusRecord>,
    checked_at: SystemTime,
    defer_reconcile: bool,
) -> Option<UpdateStatusRecord> {
    // A local install or an unverified pre-Ready update launch is an overlay on
    // the last check; neither may overwrite `current` before `Ready` is proved.
    if state.install.is_some() || defer_reconcile {
        return previous;
    }
    check_record(state, current, checked_at)
        .or_else(|| previous.map(|record| record.reconcile_running_version(current)))
}

#[cfg(test)]
fn status_for_publish(
    state: &State,
    current: &str,
    previous: Option<UpdateStatusRecord>,
    checked_at: SystemTime,
) -> Option<UpdateStatusRecord> {
    status_for_publish_reconciled(state, current, previous, checked_at, false)
}

fn reconcile_persisted_record_on_ready(
    state: &State,
    current: &str,
    previous: Option<UpdateStatusRecord>,
    pending_check: Option<UpdateStatusRecord>,
) -> Option<UpdateStatusRecord> {
    if state.install.is_some() {
        return None;
    }
    let base = match (pending_check, &previous) {
        (Some(check), _) => check,
        (None, Some(prev)) => prev.clone().reconcile_running_version(current),
        (None, None) => return None,
    };
    let remote_request = state
        .remote_request
        .clone()
        .or_else(|| previous.as_ref().and_then(|p| p.remote_request.clone()));
    let control_request = state
        .control_request
        .clone()
        .or_else(|| previous.as_ref().and_then(|p| p.control_request.clone()));
    let mut reconciled = base
        .with_remote(true, remote_request)
        .with_auto_update(Some(state.auto_update))
        .with_control(control_request);
    reconciled.install = state.install.clone();
    (previous.as_ref() != Some(&reconciled)).then_some(reconciled)
}

fn reconcile_persisted_status_on_ready(app: &AppHandle) {
    let Some(updater) = app.try_state::<Updater>() else {
        return;
    };
    let state = updater.state.lock().expect("updater state");
    let pending_check = updater.pending_check.lock().expect("pending check").take();
    let current = app.package_info().version.to_string();
    let Some(reconciled) =
        reconcile_persisted_record_on_ready(&state, &current, updater.status.read().ok().flatten(), pending_check)
    else {
        return;
    };
    if let Err(error) = updater.status.write(&reconciled) {
        eprintln!("desktop update status: {error}");
    }
}

fn base_status(app: &AppHandle, state: &State) -> Option<UpdateStatusRecord> {
    let updater = app.state::<Updater>();
    let current = app.package_info().version.to_string();
    let defer_reconcile = should_defer_reconcile(app, &updater, state, &current);
    status_for_publish_reconciled(
        state,
        &current,
        updater.status.read().ok().flatten(),
        SystemTime::now(),
        defer_reconcile,
    )
}

fn overlay_status(mut record: UpdateStatusRecord, state: &State) -> UpdateStatusRecord {
    record.install = state.install.clone();
    record
        .with_remote(true, state.remote_request.clone())
        .with_auto_update(Some(state.auto_update))
        .with_control(state.control_request.clone())
}

fn publish_status(app: &AppHandle) {
    let updater = app.state::<Updater>();
    let state = updater.state.lock().expect("updater state");
    let Some(record) = base_status(app, &state) else {
        // Policy/control changes before the first completed check must not
        // invent a current result or checked_at timestamp.
        return;
    };
    let record = overlay_status(record, &state);
    if let Err(error) = updater.status.write(&record) {
        eprintln!("desktop update status: {error}");
    }
}

fn publish_check(app: &AppHandle) {
    let updater = app.state::<Updater>();
    let state = updater.state.lock().expect("updater state");
    let current = app.package_info().version.to_string();
    let Some(record) = check_record(&state, &current, SystemTime::now()) else {
        return;
    };
    if should_defer_reconcile(app, &updater, &state, &current) {
        *updater.pending_check.lock().expect("pending check") = Some(record);
        return;
    }
    *updater.pending_check.lock().expect("pending check") = None;
    let record = overlay_status(record, &state);
    if let Err(error) = updater.status.write(&record) {
        eprintln!("desktop update status: {error}");
    }
}

fn settle_discovered_update(app: &AppHandle, manifest: Manifest) {
    set_available(app, manifest);
    publish_check(app);
    // Discovery has no native presentation side effect. The unified panel reads
    // the published offer, while this check releases only its own busy gate.
    settle_update(app, None, Settlement::Completed);
}

/// All terminal receipt writes and gate releases happen together under the state
/// mutex. Local checks share the gate but never own a remote receipt.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Settlement {
    Completed,
    Failed(&'static str),
    Declined,
    Expired,
    ShellInterrupted,
    RestartVersionMismatch,
}

impl Settlement {
    fn receipt(self) -> (RemoteRequestPhase, Option<&'static str>) {
        match self {
            Self::Completed => (RemoteRequestPhase::Completed, None),
            Self::Failed(code) => (RemoteRequestPhase::Failed, Some(code)),
            Self::Declined => (RemoteRequestPhase::Declined, None),
            Self::Expired => (RemoteRequestPhase::Expired, Some(REMOTE_REQUEST_EXPIRY_CODE)),
            Self::ShellInterrupted => (RemoteRequestPhase::Failed, Some("shell_interrupted")),
            Self::RestartVersionMismatch => (RemoteRequestPhase::Failed, Some("restart_version_mismatch")),
        }
    }
}

fn settle(
    state: &mut State,
    busy: &AtomicBool,
    context: Option<&RemoteInstallContext>,
    outcome: Settlement,
    now: SystemTime,
) -> bool {
    // A committed local replacement keeps the gate until the new process.
    if state
        .install
        .as_ref()
        .is_some_and(|install| install.restarting_at.is_some())
    {
        return false;
    }
    if let Some(context) = context {
        if !remote_request_can_transition(state.remote_request.as_ref(), &context.request_id, &context.target) {
            return false;
        }
        if outcome == Settlement::Declined
            && state.remote_request.as_ref().unwrap().phase != RemoteRequestPhase::AwaitingHost
        {
            return false;
        }
        let (phase, code) = outcome.receipt();
        state.remote_request = Some(RemoteRequestStatus::new(
            &context.request_id,
            &context.target,
            phase,
            None,
            code.map(str::to_owned),
            now,
        ));
        state.active_request = None;
        if phase != RemoteRequestPhase::Completed && native_update_needs_remote_failure(state.phase) {
            state.phase = Phase::Error;
            state.manifest = None;
            state.availability_interactive = false;
        }
    } else if state
        .remote_request
        .as_ref()
        .is_some_and(|request| !request.phase.is_terminal())
        || state
            .control_request
            .as_ref()
            .is_some_and(|request| request.phase == avibe_runtime_host::update_control::ControlPhase::Checking)
    {
        return false;
    }
    state.install = None;
    finish(busy);
    true
}

fn finish(busy: &AtomicBool) {
    busy.store(false, Ordering::SeqCst);
}

fn settle_update(app: &AppHandle, context: Option<&RemoteInstallContext>, outcome: Settlement) -> bool {
    let updater = app.state::<Updater>();
    let settled = {
        let mut state = updater.state.lock().expect("updater state");
        // Install failure changes native progress, not the last check result.
        let record = base_status(app, &state);
        let settled = settle(&mut state, &updater.busy, context, outcome, SystemTime::now());
        if settled {
            if let Some(record) = record {
                let record = overlay_status(record, &state);
                if let Err(error) = updater.status.write(&record) {
                    eprintln!("desktop update status: {error}");
                }
            }
        }
        settled
    };
    if settled {
        let phase = updater.state.lock().expect("updater state").phase;
        let _ = updater
            .menu
            .set_text(format!("{} — {}", label(phase, &catalog()), app.package_info().version));
        let _ = updater.channel_menu.set_enabled(!updater.busy.load(Ordering::SeqCst));
        emit_state(app);
    }
    settled
}

fn set_remote_phase_if(
    app: &AppHandle,
    request_id: &str,
    target: &str,
    phase: RemoteRequestPhase,
    progress: Option<u8>,
    error_code: Option<&str>,
    should_replace: impl FnOnce(Option<&RemoteRequestStatus>) -> bool,
) -> bool {
    assert!(!phase.is_terminal(), "terminal receipts must use settle");
    let replaced = {
        let updater = app.state::<Updater>();
        let mut state = updater.state.lock().expect("updater state");
        if !remote_request_can_transition(state.remote_request.as_ref(), request_id, target)
            || !should_replace(state.remote_request.as_ref())
        {
            false
        } else {
            state.remote_request = Some(RemoteRequestStatus::new(
                request_id,
                target,
                phase,
                progress,
                error_code.map(str::to_owned),
                SystemTime::now(),
            ));
            true
        }
    };
    if replaced {
        publish_status(app);
        emit_state(app);
    }
    replaced
}

fn set_remote_phase(
    app: &AppHandle,
    request_id: &str,
    target: &str,
    phase: RemoteRequestPhase,
    progress: Option<u8>,
    error_code: Option<&str>,
) -> bool {
    set_remote_phase_if(app, request_id, target, phase, progress, error_code, |_| true)
}

fn remote_request_can_transition(current: Option<&RemoteRequestStatus>, request_id: &str, target: &str) -> bool {
    current.is_some_and(|request| {
        request.request_id == request_id && request.target == target && !request.phase.is_terminal()
    })
}

fn expire_awaiting_remote_request(
    state: &mut State,
    busy: &AtomicBool,
    request_id: &str,
    target: &str,
    now: SystemTime,
) -> bool {
    if state
        .remote_request
        .as_ref()
        .is_none_or(|current| current.phase != RemoteRequestPhase::AwaitingHost)
    {
        return false;
    }
    settle(
        state,
        busy,
        Some(&RemoteInstallContext {
            request_id: request_id.to_owned(),
            target: target.to_owned(),
        }),
        Settlement::Expired,
        now,
    )
}

fn expire_remote_request(app: &AppHandle, request_id: &str, target: &str) -> bool {
    let expired = {
        let updater = app.state::<Updater>();
        let mut state = updater.state.lock().expect("updater state");
        expire_awaiting_remote_request(&mut state, &updater.busy, request_id, target, SystemTime::now())
    };
    if expired {
        let updater = app.state::<Updater>();
        let _ = updater.channel_menu.set_enabled(!updater.busy.load(Ordering::SeqCst));
        publish_status(app);
        emit_state(app);
    }
    expired
}

fn native_update_needs_remote_failure(phase: Phase) -> bool {
    matches!(phase, Phase::Downloading | Phase::Installing)
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum RemoteRequestStart {
    Started,
    AlreadyHandled,
    Busy,
}

fn claim_remote_request(
    state: &mut State,
    busy: &AtomicBool,
    request: &DesktopUpdateRequest,
    now: SystemTime,
) -> RemoteRequestStart {
    if state
        .remote_request
        .as_ref()
        .is_some_and(|previous| previous.request_id == request.request_id)
    {
        return RemoteRequestStart::AlreadyHandled;
    }
    // Sleep/wake may deliver the competing nudge before the original timer.
    // Settle the original owner before attempting to acquire the gate again.
    if let Some(previous) = state
        .active_request
        .clone()
        .filter(|previous| previous.expires_in(now).is_zero())
    {
        expire_awaiting_remote_request(state, busy, &previous.request_id, &previous.target, now);
    }
    if busy
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return RemoteRequestStart::Busy;
    }
    state.active_request = Some(request.clone());
    state.remote_request = Some(RemoteRequestStatus::new(
        &request.request_id,
        &request.target,
        RemoteRequestPhase::Requested,
        None,
        None,
        now,
    ));
    RemoteRequestStart::Started
}

fn startup_remote_request_outcome(request: &RemoteRequestStatus, current: &str) -> Option<Settlement> {
    match request.phase {
        // Requirement 4: "Completed" is written only after bootstrap reaches Ready.
        RemoteRequestPhase::Restarting if request.target == current => None,
        RemoteRequestPhase::Restarting => Some(Settlement::RestartVersionMismatch),
        RemoteRequestPhase::Completed
        | RemoteRequestPhase::Failed
        | RemoteRequestPhase::Declined
        | RemoteRequestPhase::Expired => None,
        _ => Some(Settlement::ShellInterrupted),
    }
}

#[cfg(any(target_os = "macos", target_os = "windows", test))]
fn rollback_matches_restored_version(
    rec: &avibe_runtime_host::update_rollback::UpdateRollbackRecord,
    current: &str,
    target: &str,
) -> bool {
    use avibe_runtime_host::update_rollback::UpdateRollbackState as S;
    matches!(rec.state, S::Swapping | S::RolledBack) && rec.from_version == current && rec.to_version == target
}

#[cfg(any(target_os = "macos", target_os = "windows", test))]
fn startup_remote_request_outcome_with_rollback(
    request: &RemoteRequestStatus,
    current: &str,
    rollback: Option<&avibe_runtime_host::update_rollback::UpdateRollbackRecord>,
) -> Option<Settlement> {
    if request.phase == RemoteRequestPhase::Restarting
        && rollback.is_some_and(|rec| rollback_matches_restored_version(rec, current, &request.target))
    {
        // Defer settling "rolled_back" until the restored old version proves Ready.
        return None;
    }
    startup_remote_request_outcome(request, current)
}

#[cfg(any(target_os = "macos", target_os = "windows"))]
fn read_rollback_record(app: &AppHandle) -> Option<avibe_runtime_host::update_rollback::UpdateRollbackRecord> {
    use avibe_runtime_host::update_rollback::{UpdateRollbackStore, UPDATE_ROLLBACK_FILE};
    let dir = app.path().app_local_data_dir().ok()?;
    UpdateRollbackStore::new(dir.join(UPDATE_ROLLBACK_FILE))
        .read()
        .ok()
        .flatten()
}

fn promote_startup_failed_remote(
    state: &mut State,
    target: &str,
    phase: RemoteRequestPhase,
    error_code: Option<&str>,
    now: SystemTime,
) -> bool {
    let Some(req) = state.remote_request.as_ref().filter(|r| {
        r.phase == RemoteRequestPhase::Failed && r.error_code.as_deref() == Some("startup_failed") && r.target == target
    }) else {
        return false;
    };
    state.remote_request = Some(RemoteRequestStatus::new(
        &req.request_id,
        &req.target,
        phase,
        None,
        error_code.map(str::to_owned),
        now,
    ));
    true
}

fn promote_startup_failed_remote_for_target(
    app: &AppHandle,
    target: &str,
    phase: RemoteRequestPhase,
    error_code: Option<&str>,
) {
    if app.try_state::<Updater>().is_some_and(|u| {
        promote_startup_failed_remote(
            &mut u.state.lock().expect("updater state"),
            target,
            phase,
            error_code,
            SystemTime::now(),
        )
    }) {
        publish_status(app);
        emit_state(app);
    }
}

fn settle_restarting_remote_for_target(app: &AppHandle, target: &str, outcome: Settlement) {
    let Some(req) = app
        .try_state::<Updater>()
        .and_then(|u| u.state.lock().expect("updater state").remote_request.clone())
        .filter(|r| r.phase == RemoteRequestPhase::Restarting && r.target == target)
    else {
        return;
    };
    settle_update(
        app,
        Some(&RemoteInstallContext {
            request_id: req.request_id,
            target: req.target,
        }),
        outcome,
    );
}

fn settle_restarting_remote(app: &AppHandle, outcome: Settlement) {
    let current = app.package_info().version.to_string();
    settle_restarting_remote_for_target(app, &current, outcome);
}

#[cfg(any(target_os = "macos", target_os = "windows", test))]
fn is_installing_update(state: &State) -> bool {
    matches!(state.phase, Phase::Downloading | Phase::Installing | Phase::Installed) || state.install.is_some()
}

#[cfg(any(target_os = "macos", target_os = "windows"))]
fn surface_unnotified_rollback(
    app: &AppHandle,
    store: &avibe_runtime_host::update_rollback::UpdateRollbackStore,
    current: &str,
) {
    let Some(failed_version) = store.read_unnotified_rollback(current) else {
        return;
    };
    if let Some(updater) = app.try_state::<Updater>() {
        updater.state.lock().expect("updater state").rolled_back_from = Some(failed_version);
        emit_state(app);
    }
}

pub(crate) fn on_bootstrap_ready(app: &AppHandle) {
    let current = app.package_info().version.to_string();
    if let Some(updater) = app.try_state::<Updater>() {
        updater.bootstrap_verified.store(true, Ordering::SeqCst);
    }
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    let rollback = read_rollback_record(app);
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    let restored_failed_target = rollback
        .as_ref()
        .filter(|rec| rollback_matches_restored_version(rec, &current, &rec.to_version))
        .map(|rec| rec.to_version.clone());
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    let restored_failed_target: Option<String> = None;

    if let Some(failed_target) = restored_failed_target {
        settle_restarting_remote_for_target(app, &failed_target, Settlement::Failed("rolled_back"));
        promote_startup_failed_remote_for_target(app, &failed_target, RemoteRequestPhase::Failed, Some("rolled_back"));
    } else {
        settle_restarting_remote_for_target(app, &current, Settlement::Completed);
        promote_startup_failed_remote_for_target(app, &current, RemoteRequestPhase::Completed, None);
    }
    // Reconcile persisted update-status.json synchronously before rollback
    // cleanup runs, without re-dating `checked_at` on later recovery Ready.
    reconcile_persisted_status_on_ready(app);
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    if let Ok(data_dir) = app.path().app_local_data_dir() {
        use avibe_runtime_host::update_rollback::{cleanup_on_ready, UpdateRollbackStore, UPDATE_ROLLBACK_FILE};
        let (app_clone, store) = (
            app.clone(),
            UpdateRollbackStore::new(data_dir.join(UPDATE_ROLLBACK_FILE)),
        );
        drop(tokio::task::spawn_blocking(move || {
            let Ok(_fs_lock) = super::update_install::install_fs_lock().try_lock() else {
                return;
            };
            if !app_clone
                .try_state::<Updater>()
                .is_some_and(|u| is_installing_update(&u.state.lock().expect("updater state")))
            {
                let app_parent = super::update_install::current_rollback_app_parent();
                cleanup_on_ready(&store, &current, app_parent.as_deref());
                surface_unnotified_rollback(&app_clone, &store, &current);
            }
        }));
    }
}

pub(crate) fn on_bootstrap_failed(app: &AppHandle) {
    if !super::is_exiting(app) {
        settle_restarting_remote(app, Settlement::Failed("startup_failed"));
        #[cfg(any(target_os = "macos", target_os = "windows"))]
        if let Some(rec) = read_rollback_record(app) {
            let current = app.package_info().version.to_string();
            if rollback_matches_restored_version(&rec, &current, &rec.to_version) {
                settle_restarting_remote_for_target(app, &rec.to_version, Settlement::Failed("startup_failed"));
            }
        }
    }
}

#[cfg(any(target_os = "macos", target_os = "windows"))]
pub(crate) async fn handle_launch_failure(
    app: &AppHandle,
    host: &std::sync::Arc<RuntimeHost>,
    trigger: BootstrapTrigger,
    status: &avibe_runtime_host::status::BootstrapStatus,
) -> avibe_runtime_host::update_rollback::RollbackDecision {
    use avibe_runtime_host::update_rollback::*;
    use avibe_runtime_host::{
        bootstrap::RollbackStopOutcome, check_bundle_database_compatibility_for_rollback, current_avibe_home,
        migration::DatabaseRevisionCheck, origin::LoopbackOrigin, stop_runtime_with_bundle,
    };
    struct DesktopRollbackOps {
        app: AppHandle,
        host: std::sync::Arc<RuntimeHost>,
        origin: Option<LoopbackOrigin>,
        data_dir: PathBuf,
        #[cfg(target_os = "macos")]
        swapped_bundle: Mutex<Option<PathBuf>>,
    }
    impl RollbackOps for DesktopRollbackOps {
        fn is_exiting(&self) -> bool {
            super::is_exiting(&self.app)
        }
        fn has_uncollected_launch(&self) -> bool {
            (0..10).all(|_| {
                let pending = self.host.has_uncollected_launch();
                if pending {
                    std::thread::sleep(Duration::from_millis(50));
                }
                pending
            })
        }
        fn check_old_bundle_and_db(
            &self,
            backup: &Path,
            version: &str,
            expected_bundle_runtime_id: Option<&str>,
        ) -> BackupCheckOutcome {
            match super::update_install::verify_rollback_backup(backup, version, expected_bundle_runtime_id) {
                super::update_install::BackupVerification::Valid => {
                    let db = current_avibe_home().map_or(DatabaseRevisionCheck::Unavailable, |home| {
                        check_bundle_database_compatibility_for_rollback(
                            &super::update_install::rollback_runtime_dir(backup),
                            &self.data_dir.join("runtime"),
                            &self.data_dir.join("backends"),
                            &home,
                        )
                    });
                    BackupCheckOutcome::Valid(db)
                }
                super::update_install::BackupVerification::Invalid => BackupCheckOutcome::Invalid,
                super::update_install::BackupVerification::CouldNotCheck(reason) => {
                    if let Some(shell) = self.app.try_state::<super::Shell>() {
                        shell.diagnostics.record(
                            "update.rollback.backup_check",
                            &[("result", "could_not_check".to_owned()), ("reason", reason.to_owned())],
                        );
                    }
                    BackupCheckOutcome::CouldNotCheck
                }
            }
        }
        fn stop_new_runtime(&self, allowed: Option<&str>, backup: &Path) -> RollbackStopOutcome {
            let (old_rt, data) = (
                super::update_install::rollback_runtime_dir(backup),
                self.data_dir.clone(),
            );
            let stop_old =
                move |id: &str| stop_runtime_with_bundle(&old_rt, &data.join("runtime"), &data.join("backends"), id);
            tokio::runtime::Handle::current().block_on(self.host.stop_new_runtime_for_rollback(
                self.origin.as_ref(),
                allowed,
                stop_old,
            ))
        }
        fn persist_skipped_version(&self, bad_version: &str) -> io::Result<()> {
            let path = self
                .app
                .try_state::<Updater>()
                .map_or_else(|| self.data_dir.join("update-skipped.json"), |u| u.skipped_path.clone());
            persist_skipped_version(&path, bad_version)
        }
        fn swap_and_launch_old(
            &self,
            backup: &Path,
            version: &str,
            expected_bundle_runtime_id: Option<&str>,
        ) -> Result<SwapOutcome, String> {
            #[cfg(target_os = "macos")]
            {
                let _ = expected_bundle_runtime_id;
                let current = super::update_install::swap_macos_rollback_bundle(backup, version, || {
                    let current = self.app.package_info().version.to_string();
                    settle_restarting_remote_for_target(&self.app, &current, Settlement::Failed("rolled_back"));
                    promote_startup_failed_remote_for_target(
                        &self.app,
                        &current,
                        RemoteRequestPhase::Failed,
                        Some("rolled_back"),
                    );
                })?;
                *self.swapped_bundle.lock().unwrap_or_else(|e| e.into_inner()) = Some(current);
                Ok(SwapOutcome::Swapped)
            }
            #[cfg(target_os = "windows")]
            {
                // On Windows the detached helper has not swapped yet, so Windows
                // settles "rolled_back" only when the restored previous app reaches Ready.
                super::update_install::rollback_and_restart(
                    &self.app,
                    backup,
                    version,
                    expected_bundle_runtime_id,
                    || {},
                )
            }
        }
        fn with_swap_lock(&self, f: &mut dyn FnMut() -> RollbackDecision) -> RollbackDecision {
            let _fs_lock = super::update_install::install_fs_lock()
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            f()
        }
    }
    let Ok(data_dir) = app.path().app_local_data_dir() else {
        return RollbackDecision::NotPending;
    };
    let (current, backup_path, status_owned) = (
        app.package_info().version.to_string(),
        super::update_install::find_rollback_backup(),
        status.clone(),
    );
    let store = UpdateRollbackStore::new(data_dir.join(UPDATE_ROLLBACK_FILE));
    let ops = DesktopRollbackOps {
        app: app.clone(),
        host: host.clone(),
        origin: LoopbackOrigin::parse(&status.origin).ok(),
        data_dir,
        #[cfg(target_os = "macos")]
        swapped_bundle: Mutex::new(None),
    };
    #[cfg(target_os = "macos")]
    let (decision, swapped_bundle) = tokio::task::spawn_blocking(move || {
        let decision = run_rollback_if_eligible(&store, &current, trigger, &status_owned, backup_path.as_deref(), &ops);
        let bundle = ops.swapped_bundle.lock().unwrap_or_else(|e| e.into_inner()).take();
        (decision, bundle)
    })
    .await
    .unwrap_or((RollbackDecision::NotPending, None));
    #[cfg(target_os = "windows")]
    let decision = tokio::task::spawn_blocking(move || {
        run_rollback_if_eligible(&store, &current, trigger, &status_owned, backup_path.as_deref(), &ops)
    })
    .await
    .unwrap_or(RollbackDecision::NotPending);
    if !matches!(decision, RollbackDecision::NotPending | RollbackDecision::Exiting) {
        if let Some(shell) = app.try_state::<super::Shell>() {
            shell
                .diagnostics
                .record("update.rollback", &[("decision", format!("{decision:?}"))]);
        }
    }
    #[cfg(target_os = "macos")]
    if decision == RollbackDecision::RolledBack {
        if let Some(bundle) = swapped_bundle {
            super::restart_after_rollback(app.clone(), bundle);
        }
    }
    decision
}

fn reconcile_remote_request_on_startup(app: &AppHandle) {
    let request = app
        .state::<Updater>()
        .state
        .lock()
        .expect("updater state")
        .remote_request
        .clone();
    let Some(request) = request else {
        return;
    };
    let current = app.package_info().version.to_string();
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    let outcome = startup_remote_request_outcome_with_rollback(&request, &current, read_rollback_record(app).as_ref());
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    let outcome = startup_remote_request_outcome(&request, &current);
    let Some(outcome) = outcome else {
        return;
    };
    settle_update(
        app,
        Some(&RemoteInstallContext {
            request_id: request.request_id,
            target: request.target,
        }),
        outcome,
    );
}
fn label(phase: Phase, c: &Catalog) -> &str {
    match phase {
        Phase::Idle => &c.menu,
        Phase::Checking => &c.checking,
        Phase::Current => &c.up_to_date,
        Phase::Available => &c.available,
        Phase::Downloading => &c.downloading,
        Phase::Installing => &c.installing,
        Phase::Installed => &c.installed,
        Phase::Disabled => &c.disabled,
        Phase::Error => &c.error,
    }
}
pub fn init(app: &AppHandle) -> tauri::Result<()> {
    let c = catalog();
    let channel_path = app.path().app_local_data_dir()?.join("update-channel.json");
    // Beside `computer-use.json`, where the Runtime already finds desktop state.
    #[cfg(target_os = "macos")]
    let status_dir = super::computer_use::state_dir(app)?;
    #[cfg(not(target_os = "macos"))]
    let status_dir = app.path().app_data_dir()?;
    let status = UpdateStatusStore::new(status_dir.join(UPDATE_STATUS_FILE));
    let previous = status.read().ok().flatten();
    let channel = starting_channel(
        &channel_path,
        Channel::for_version(&app.package_info().version),
        previous.as_ref(),
    );
    let remote_request = previous.as_ref().and_then(|record| record.remote_request.clone());
    let control_request = previous
        .as_ref()
        .and_then(|record| record.control_request.clone())
        .map(|receipt| receipt.interrupted(SystemTime::now()));
    let remote_busy = remote_request
        .as_ref()
        .is_some_and(|request| !request.phase.is_terminal());
    let auto_update_path = app.path().app_local_data_dir()?.join(AUTO_UPDATE_PREFERENCE_FILE);
    let auto_update = read_auto_update_preference(&auto_update_path).unwrap_or_else(|error| {
        eprintln!("desktop auto-update preference: {error}");
        AUTO_UPDATE_DEFAULT
    });
    app.manage(Updater {
        state: Mutex::new(State {
            phase: Phase::Idle,
            latest: None,
            channel,
            manifest: None,
            availability_interactive: false,
            auto_update,
            install: None,
            remote_request,
            active_request: None,
            control_request,
            update_hold: None,
            rolled_back_from: None,
        }),
        busy: AtomicBool::new(remote_busy),
        bootstrap_verified: AtomicBool::new(false),
        pending_check: Mutex::new(None),
        source: AtomicUsize::new(0),
        channel_path,
        skipped_path: app.path().app_local_data_dir()?.join("update-skipped.json"),
        auto_update_path,
        remote_request_path: status_dir.join(DESKTOP_UPDATE_REQUEST_FILE),
        status,
        menu: MenuItem::with_id(app, MENU_ID, &c.menu, true, None::<&str>)?,
        channel_menu: CheckMenuItem::with_id(
            app,
            CHANNEL_ID,
            &c.test_channel,
            true,
            channel == Channel::Test,
            None::<&str>,
        )?,
    });
    reconcile_remote_request_on_startup(app);
    if previous.is_some() {
        // Advertise new actions on an existing conclusion, never invent a
        // successful check or checked_at before the first startup check.
        publish_status(app);
    }
    tauri::async_runtime::spawn(auto_update_loop(app.clone()));
    Ok(())
}

fn automatic_check_due(now: Instant, idle_since: Instant, next_check: Instant) -> bool {
    now >= idle_since + AUTO_UPDATE_IDLE_WINDOW && now >= next_check
}

fn automatic_install_due(offered: Option<&str>, version: &str, skipped: Option<&str>) -> bool {
    offered == Some(version) && skipped != Some(version)
}

async fn auto_update_loop(app: AppHandle) {
    let mut idle_since = Instant::now();
    let mut next_check = Instant::now() + AUTO_UPDATE_IDLE_WINDOW;
    let mut next_look = Instant::now() + AUTO_UPDATE_CHECK_INTERVAL;
    let mut offered = None::<String>;
    loop {
        tokio::time::sleep(Duration::from_secs(60)).await;
        let now = Instant::now();
        let enabled = app.state::<Updater>().state.lock().expect("updater state").auto_update;
        if !enabled {
            idle_since = now;
            next_check = now + AUTO_UPDATE_CHECK_INTERVAL;
            offered = None;
            if now >= next_look {
                hourly_look(&app).await;
                next_look = Instant::now() + AUTO_UPDATE_CHECK_INTERVAL;
            }
            continue;
        }
        if crate::instance_client::presentation_busy(&app) {
            idle_since = now;
            continue;
        }
        if !automatic_check_due(now, idle_since, next_check) {
            continue;
        }
        if activity::ready(&app).await.is_err() {
            idle_since = Instant::now();
            continue;
        }
        auto_update_tick(&app, &mut offered).await;
        next_check = Instant::now() + AUTO_UPDATE_CHECK_INTERVAL;
    }
}

/// With automatic updates off the App still looks once an hour, so that the button is there when there is
/// something to install; it installs nothing. Nobody asked for this look, so it stays out of the way: it does not
/// show as a check, holds no gate while it reads, and when it fails it changes nothing.
async fn hourly_look(app: &AppHandle) {
    if KEY.trim().is_empty() || TARGET == "unsupported" {
        return;
    }
    let updater = app.state::<Updater>();
    let channel = updater.state.lock().expect("updater state").channel;
    let found = match find_update(app, channel, Discovery::Hourly).await {
        Ok(found) => found,
        Err(error) => {
            eprintln!("desktop hourly update check: {error}");
            return;
        }
    };
    let concluded = conclude_hourly_look(
        &mut updater.state.lock().expect("updater state"),
        &updater.busy,
        channel,
        found,
    );
    if concluded {
        publish_check(app);
        settle_update(app, None, Settlement::Completed);
    }
}

/// Puts what the look found into the state, and takes the gate for whoever publishes it. An answer to a question
/// that no longer stands, or that comes while something else is at work, is dropped, and the gate left alone.
/// An offer already shown gives way only to a newer one, since the person may have found it with a check of
/// their own, which sees releases this look does not (`Discovery`).
fn conclude_hourly_look(state: &mut State, busy: &AtomicBool, channel: Channel, found: Option<Manifest>) -> bool {
    if state.auto_update || state.channel != channel || busy.swap(true, Ordering::SeqCst) {
        return false;
    }
    let shown = state.manifest.as_ref().filter(|_| state.phase == Phase::Available);
    match (found, shown) {
        (Some(manifest), Some(shown)) if !manifest.is_newer_than(shown) => {}
        (Some(manifest), _) => {
            state.availability_interactive = false;
            apply_available(state, manifest);
        }
        (None, Some(_)) => {}
        (None, None) => {
            state.phase = Phase::Current;
            state.latest = None;
            state.manifest = None;
        }
    }
    true
}

async fn auto_update_tick(app: &AppHandle, offered: &mut Option<String>) {
    let updater = app.state::<Updater>();
    if updater.busy.swap(true, Ordering::SeqCst) {
        return;
    }
    let channel = updater.state.lock().expect("updater state").channel;
    set_state(app, Phase::Checking, None);
    match find_update(app, channel, Discovery::Automatic).await {
        Ok(Some(manifest)) => {
            let version = manifest.version.clone();
            set_available(app, manifest.clone());
            publish_status(app);
            let skipped = skipped_version(&updater);
            if !automatic_install_due(offered.as_deref(), &version, skipped.as_deref()) {
                *offered = (skipped.as_deref() != Some(version.as_str())).then_some(version);
                settle_update(app, None, Settlement::Completed);
                return;
            }
            let generation = crate::instance_client::epoch(app);
            install_in_generation(app.clone(), manifest, None, generation, true);
        }
        Ok(None) => {
            *offered = None;
            set_state(app, Phase::Current, None);
            publish_status(app);
            settle_update(app, None, Settlement::Completed);
        }
        Err(error) => {
            eprintln!("desktop automatic update check: {error}");
            set_state(app, Phase::Error, None);
            publish_status(app);
            settle_update(app, None, Settlement::Failed("check_failed"));
        }
    }
}

fn set_state(app: &AppHandle, phase: Phase, latest: Option<String>) {
    let updater = app.state::<Updater>();
    {
        let mut state = updater.state.lock().expect("updater state");
        state.phase = phase;
        if matches!(phase, Phase::Checking | Phase::Current | Phase::Disabled | Phase::Error) {
            state.manifest = None;
        }
        if !matches!(
            phase,
            Phase::Available | Phase::Checking | Phase::Downloading | Phase::Installing
        ) {
            state.availability_interactive = false;
        }
        if latest.is_some() || phase == Phase::Checking {
            state.latest = latest;
        }
    }
    let _ = updater
        .menu
        .set_text(format!("{} — {}", label(phase, &catalog()), app.package_info().version));
    let _ = updater.channel_menu.set_enabled(!updater.busy.load(Ordering::SeqCst));
    emit_state(app);
}

fn set_update_hold(app: &AppHandle, hold: Option<activity::UpdateHold>) -> bool {
    let updater = app.state::<Updater>();
    let mut state = updater.state.lock().expect("updater state");
    if state.update_hold == hold {
        return false;
    }
    state.update_hold = hold;
    true
}

fn state_snapshot(app: &AppHandle) -> DesktopUpdateState {
    let updater = app.state::<Updater>();
    let state = updater.state.lock().expect("updater state");
    DesktopUpdateState {
        phase: state.phase,
        latest: state.latest.clone(),
        channel: state.channel,
        prereleases: state.channel == Channel::Test,
        auto_update: state.auto_update,
        // These are local IPC methods, usable before the first check. Runtime
        // HTTP capabilities are separately gated by the persisted status record.
        host_actions: vec![
            "check".into(),
            "prereleases".into(),
            "auto_update".into(),
            "install".into(),
        ],
        checked_at: updater.status.read().ok().flatten().map(|record| record.checked_at),
        skipped_version: skipped_version(&updater),
        interactive: state.availability_interactive,
        remote_request: state.remote_request.as_ref().map(DesktopRemoteRequestState::from),
        update_hold: state.update_hold.clone(),
        rolled_back_from: state.rolled_back_from.clone(),
    }
}

pub(crate) fn client_snapshot(app: &AppHandle) -> serde_json::Value {
    serde_json::to_value(state_snapshot(app)).expect("updater state")
}

fn emit_state(app: &AppHandle) {
    crate::instance_client::updated(app, client_snapshot(app));
    let _ = app.emit_to(super::MAIN_WINDOW, STATE_EVENT, state_snapshot(app));
}

fn ensure_workbench(window: &Webview) -> Result<(), String> {
    if super::pet::is_workbench(window) {
        Ok(())
    } else if super::pet::is_detached_reconnecting_workbench(window) {
        Err(super::DESKTOP_SHELL_RECONNECTING_ERROR.to_owned())
    } else {
        Err("This command is only available to the Avibe Workbench.".to_owned())
    }
}

fn workbench_ready(app: &AppHandle) -> bool {
    crate::instance_client::active_webview(app).is_some_and(|window| super::pet::is_workbench(&window))
}

fn apply_available(state: &mut State, manifest: Manifest) {
    state.latest = Some(manifest.version.clone());
    state.phase = Phase::Available;
    state.manifest = Some(manifest);
}

fn set_available(app: &AppHandle, manifest: Manifest) {
    {
        let updater = app.state::<Updater>();
        let mut state = updater.state.lock().expect("updater state");
        apply_available(&mut state, manifest);
    }
    let latest = app
        .state::<Updater>()
        .state
        .lock()
        .expect("updater state")
        .latest
        .clone();
    set_state(app, Phase::Available, latest);
    emit_state(app);
}
/// The channel the App starts on: the one the person has set, else previews for whoever runs one or comes from one
/// (`previous`, the last check of the App that ran before), else stable. Previews found that way are written down,
/// so that taking a stable release does not end them. Stable is not: whoever then installs a preview by hand goes
/// on getting previews.
fn starting_channel(path: &Path, own: Channel, previous: Option<&UpdateStatusRecord>) -> Channel {
    if let Some(chosen) = fs::read(path)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
    {
        return chosen;
    }
    if own == Channel::Stable && previous.is_none_or(|record| record.channel == Channel::Stable) {
        return Channel::Stable;
    }
    if let Err(error) = persist_channel(path, Channel::Test) {
        eprintln!("desktop update channel: {error}");
    }
    Channel::Test
}

fn persist_channel(path: &Path, channel: Channel) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::other("missing config directory"))?;
    fs::create_dir_all(parent)?;
    let mut temporary = tempfile::NamedTempFile::new_in(parent)?;
    serde_json::to_writer(temporary.as_file_mut(), &channel).map_err(io::Error::other)?;
    temporary.as_file_mut().sync_all()?;
    temporary.persist(path).map_err(|error| error.error)?;
    Ok(())
}

/// Persist the update channel the menu item and the Workbench switch share.
fn set_channel(app: &AppHandle, channel: Channel) -> Result<(), String> {
    let updater = app.state::<Updater>();
    let result = (|| -> Result<(), Box<dyn std::error::Error>> {
        let mut state = updater.state.lock().expect("updater state");
        if updater.busy.load(Ordering::SeqCst) {
            return Err("The update channel cannot change while an update is in progress.".into());
        }
        persist_channel(&updater.channel_path, channel)?;
        state.channel = channel;
        state.latest = None;
        updater.channel_menu.set_checked(channel == Channel::Test)?;
        Ok(())
    })();
    result.map_err(|error| format!("The update channel could not be saved: {error}"))?;
    emit_state(app);
    Ok(())
}
pub(crate) fn refresh_channel_menu(app: &AppHandle) {
    if let Some(updater) = app.try_state::<Updater>() {
        let checked = updater.state.lock().expect("updater state").channel == Channel::Test;
        let _ = updater.channel_menu.set_checked(checked);
    }
}

#[cfg(all(target_os = "macos", feature = "app-lock-e2e"))]
pub(crate) fn e2e_menu(app: &AppHandle, path: &Path) -> bool {
    if app.try_state::<Updater>().is_none() {
        app.manage(Updater {
            state: Mutex::new(State {
                phase: Phase::Idle,
                latest: None,
                channel: Channel::Stable,
                manifest: None,
                availability_interactive: false,
                auto_update: false,
                remote_request: None,
                active_request: None,
                install: None,
                control_request: None,
                update_hold: None,
                rolled_back_from: None,
            }),
            busy: AtomicBool::new(false),
            bootstrap_verified: AtomicBool::new(false),
            pending_check: Mutex::new(None),
            source: AtomicUsize::new(0),
            channel_path: path.join("channel.json"),
            skipped_path: path.join("skipped.json"),
            remote_request_path: path.join("request.json"),
            auto_update_path: path.join("auto.json"),
            status: UpdateStatusStore::new(path.join("update-status.json")),
            menu: MenuItem::with_id(app, MENU_ID, "update fixture", true, None::<&str>).unwrap(),
            channel_menu: CheckMenuItem::with_id(app, CHANNEL_ID, "channel fixture", true, false, None::<&str>)
                .unwrap(),
        });
    }
    app.state::<Updater>().state.lock().unwrap().channel == Channel::Test
}

pub fn toggle_channel(app: &AppHandle) {
    let updater = app.state::<Updater>();
    if updater.busy.load(Ordering::SeqCst) {
        return;
    }
    let channel = if updater.state.lock().expect("updater state").channel == Channel::Test {
        Channel::Stable
    } else {
        Channel::Test
    };
    if set_channel(app, channel).is_err() {
        show(app, &catalog().check_failed, None);
        return;
    }
    check(app.clone(), true);
}
fn show(app: &AppHandle, message: &str, latest: Option<&str>) {
    let c = catalog();
    let mut text = format!("{}: {}\n{}", c.current, app.package_info().version, message);
    if let Some(version) = latest {
        text.push_str(&format!("\n{}: {version}", c.latest));
    }
    app.dialog().message(text).title(c.title).show(|_| {});
}

fn skipped_version(updater: &Updater) -> Option<String> {
    std::fs::read(&updater.skipped_path)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
}
fn skip_version(app: &AppHandle, version: &str) {
    let path = &app.state::<Updater>().skipped_path;
    let result = persist_skipped_version(path, version);
    if let Err(error) = result {
        eprintln!("desktop update skip: {error}");
    }
}

fn persist_skipped_version(path: &Path, version: &str) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    atomic_write_bytes(path, &serde_json::to_vec(version).expect("version JSON"), false, None)
}

#[derive(Deserialize)]
struct GithubRelease {
    tag_name: String,
    draft: bool,
    prerelease: bool,
    assets: Vec<GithubAsset>,
    #[serde(default)]
    body: Option<String>,
}
#[derive(Deserialize)]
struct GithubAsset {
    name: String,
    browser_download_url: String,
}

/// Connects fail fast; a download that stops moving hands over to the next
/// source, while a slow one that keeps moving is left to finish.
fn client() -> Result<reqwest::Client, String> {
    reqwest::Client::builder()
        .https_only(true)
        .connect_timeout(Duration::from_secs(10))
        .read_timeout(Duration::from_secs(30))
        .user_agent("Avibe-desktop-updater")
        .build()
        .map_err(|_| "HTTP client failed".into())
}
async fn fetch(client: &reqwest::Client, url: String, max: u64) -> Result<Vec<u8>, String> {
    Ok(download::fetch(client, &[url], 0, Length::AtMost(max)).await?.0)
}
/// A release asset from the mirror or GitHub, starting with the last source
/// that worked. Callers authenticate the bytes.
async fn asset(app: &AppHandle, client: &reqwest::Client, url: &str, length: Length) -> Result<Vec<u8>, String> {
    let source = &app.state::<Updater>().source;
    let (data, used) = download::fetch(client, &update::sources(url), source.load(Ordering::SeqCst), length).await?;
    source.store(used, Ordering::SeqCst);
    Ok(data)
}

async fn asset_with_progress(
    app: &AppHandle,
    client: &reqwest::Client,
    url: &str,
    length: Length,
    progress: impl FnMut(u64, u64) + Send,
) -> Result<Vec<u8>, String> {
    let source = &app.state::<Updater>().source;
    let (data, used) = download::fetch_with_progress(
        client,
        &update::sources(url),
        source.load(Ordering::SeqCst),
        length,
        progress,
    )
    .await?;
    source.store(used, Ordering::SeqCst);
    Ok(data)
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct RemoteInstallContext {
    request_id: String,
    target: String,
}

fn should_publish_download_progress(current: Option<&RemoteRequestStatus>, request_id: &str, progress: u8) -> bool {
    current.is_some_and(|current| {
        current.request_id == request_id
            && current.phase == RemoteRequestPhase::Downloading
            && current.progress.is_none_or(|published| progress > published)
    })
}

fn validate_remote_target(latest: &str, requested: &str) -> Result<(), &'static str> {
    if latest == requested {
        Ok(())
    } else {
        Err("target_mismatch")
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum RemoteRequestGateError {
    Unavailable,
    Expired,
    Mismatch,
}

fn validate_remote_request_gate(
    request: &DesktopUpdateRequest,
    context: &RemoteInstallContext,
    now: SystemTime,
) -> Result<(), RemoteRequestGateError> {
    if request.request_id != context.request_id || request.target != context.target {
        return Err(RemoteRequestGateError::Mismatch);
    }
    if request.expires_in(now).is_zero() {
        return Err(RemoteRequestGateError::Expired);
    }
    if !request.is_pending() {
        return Err(RemoteRequestGateError::Expired);
    }
    Ok(())
}
/// The mirror's index lists releases and their commits in one request; the
/// paginated GitHub API is the fallback when the mirror is unreachable.
async fn releases(client: &reqwest::Client) -> Result<Vec<Release>, String> {
    match fetch(client, update::INDEX_URL.into(), 8 * 1024 * 1024)
        .await
        .and_then(|data| update::index_releases(&data))
    {
        Ok(releases) => return Ok(releases),
        Err(error) => eprintln!("desktop update index: {error}; falling back to GitHub"),
    }
    let mut releases = Vec::new();
    // GitHub orders by creation, not SemVer. Walk the complete bounded history;
    // reaching the bound fails instead of claiming an incomplete list is current.
    for page in 1..=10 {
        let data = fetch(
            client,
            format!("https://api.github.com/repos/{REPOSITORY}/releases?per_page=100&page={page}"),
            8 * 1024 * 1024,
        )
        .await?;
        let listed: Vec<GithubRelease> = serde_json::from_slice(&data).map_err(|_| "invalid releases response")?;
        let done = listed.len() < 100;
        for release in listed.into_iter().filter(|release| !release.draft) {
            let assets = release
                .assets
                .into_iter()
                .filter(|asset| asset.browser_download_url == update::asset_url(&release.tag_name, &asset.name))
                .map(|asset| asset.name)
                .collect();
            releases.push(Release {
                tag: release.tag_name,
                prerelease: release.prerelease,
                commit: None,
                assets,
                silent: release.body.as_deref().is_some_and(update::silent_release_notes),
            });
        }
        if done {
            return Ok(releases);
        }
    }
    Err("release history exceeds discovery bound".into())
}
/// Who started a check. A silent release (`update-notification=none`,
/// docs/release.md) is not announced: automatic checks (startup, the
/// auto-update tick and the hourly look while automatic updates are off) never
/// see it, so they neither offer nor install it, and still find the newest
/// announced release. An explicit check (the user's own
/// check or channel switch, or a manager's check) sees every release. A
/// manager's install request sees a silent release only when it names it, so
/// it resolves to whichever offer the manager was shown.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Discovery<'a> {
    Automatic,
    Hourly,
    Explicit,
    Requested(&'a str),
}

impl Discovery<'_> {
    fn of(interactive: bool) -> Discovery<'static> {
        if interactive {
            Discovery::Explicit
        } else {
            Discovery::Automatic
        }
    }
    /// The releases this check may select from.
    fn candidates(self, releases: Vec<Release>) -> Vec<Release> {
        releases
            .into_iter()
            .filter(|release| match self {
                Self::Automatic | Self::Hourly => !release.silent,
                Self::Explicit => true,
                Self::Requested(target) => {
                    !release.silent
                        || Channel::of(release.prerelease)
                            .version(&release.tag)
                            .is_ok_and(|version| version.to_string() == target)
                }
            })
            .collect()
    }
}

fn version_blocked_by_rollback(
    discovery: Discovery<'_>,
    candidate: &str,
    current: &str,
    rollback: Option<&avibe_runtime_host::update_rollback::UpdateRollbackRecord>,
) -> bool {
    use avibe_runtime_host::update_rollback::UpdateRollbackState as S;
    matches!(discovery, Discovery::Automatic | Discovery::Hourly)
        && rollback.is_some_and(|rec| {
            matches!(rec.state, S::RolledBack | S::Swapping)
                && rec.from_version == current
                && rec.to_version == candidate
        })
}

/// The newer release in `channel` that this check may see, verified.
async fn find_update(app: &AppHandle, channel: Channel, discovery: Discovery<'_>) -> Result<Option<Manifest>, String> {
    let client = client()?;
    let Some((version, release)) = channel.latest_for_target(discovery.candidates(releases(&client).await?), TARGET)
    else {
        // A release can be visible before this target's signed set is attached.
        // Treat that normal two-stage window as "no update", not a check error.
        return Ok(None);
    };
    if version <= app.package_info().version {
        return Ok(None);
    }
    if matches!(discovery, Discovery::Automatic | Discovery::Hourly) {
        use avibe_runtime_host::update_rollback::{UpdateRollbackStore, UPDATE_ROLLBACK_FILE};
        let rollback = app.path().app_local_data_dir().ok().and_then(|dir| {
            UpdateRollbackStore::new(dir.join(UPDATE_ROLLBACK_FILE))
                .read()
                .ok()
                .flatten()
        });
        if version_blocked_by_rollback(
            discovery,
            &version.to_string(),
            &app.package_info().version.to_string(),
            rollback.as_ref(),
        ) {
            return Ok(None);
        }
    }
    if discovery != Discovery::Hourly {
        set_state(app, Phase::Checking, Some(version.to_string()));
    }
    let name = update::manifest_name(TARGET);
    let signature = format!("{name}.sig");
    if !release.assets.contains(&name) || !release.assets.contains(&signature) {
        return Err("signed updater metadata unavailable; manual installation required".into());
    }
    let raw = asset(
        app,
        &client,
        &update::asset_url(&release.tag, &name),
        Length::AtMost(64 * 1024),
    )
    .await?;
    let sig = asset(
        app,
        &client,
        &update::asset_url(&release.tag, &signature),
        Length::AtMost(4096),
    )
    .await?;
    let manifest = Manifest::authenticated(&raw, std::str::from_utf8(&sig).map_err(|_| "invalid signature")?, KEY)?;
    let commit = match release.commit {
        Some(commit) => commit,
        None => serde_json::from_slice::<serde_json::Value>(
            &fetch(
                &client,
                format!("https://api.github.com/repos/{REPOSITORY}/commits/{}", release.tag),
                2 * 1024 * 1024,
            )
            .await?,
        )
        .map_err(|_| "invalid source response")?["sha"]
            .as_str()
            .ok_or("missing source")?
            .to_owned(),
    };
    // Each release is verified against its own channel; Test also offers stable releases.
    let artifact = manifest.validate(Channel::of(release.prerelease), &release.tag, &commit, TARGET)?;
    if !release
        .assets
        .iter()
        .any(|name| update::asset_url(&release.tag, name) == artifact.url)
    {
        return Err("updater artifact missing".into());
    }
    Ok(Some(manifest))
}

fn should_show_current_dialog(interactive: bool, presentation: CheckPresentation, workbench_ready: bool) -> bool {
    interactive
        && !matches!(presentation, CheckPresentation::TrustedPanel(_))
        && (presentation != CheckPresentation::Workbench || !workbench_ready)
}

pub fn check(app: AppHandle, interactive: bool) {
    let _ = check_with_presentation(app, interactive, CheckPresentation::Native);
}

/// Called only through the bundled account bridge after its caller/envelope
/// checks. All four actions use the same local updater as Workbench IPC.
pub(crate) fn client_action(
    app: &AppHandle,
    action: avibe_runtime_host::instance_client::protocol::ClientAction,
    generation: u64,
) -> Result<(), String> {
    use avibe_runtime_host::instance_client::protocol::ClientAction;
    install_generation_current(app, Some(generation))?;
    match action {
        ClientAction::UpdateCheck {} => {
            check_with_presentation(app.clone(), true, CheckPresentation::TrustedPanel(generation))
        }
        ClientAction::UpdateSetPrereleases { enabled } => {
            set_channel(app, Channel::of(enabled))?;
            check_with_presentation(app.clone(), true, CheckPresentation::TrustedPanel(generation))
        }
        ClientAction::UpdateSetAutoUpdate { enabled } => set_auto_update(app, enabled).map(|_| ()),
        ClientAction::UpdateInstall { target_version } => {
            explicit_install(app.clone(), &target_version, Some(generation))
        }
        _ => Err("invalid_action".into()),
    }
}
fn decision_current(app: &AppHandle, presentation: CheckPresentation) -> bool {
    match presentation {
        CheckPresentation::TrustedPanel(generation) => crate::instance_client::epoch_matches(app, generation),
        _ => true,
    }
}
fn run_check_with_background_hold<H, F>(hold_refresh: H, check: F)
where
    H: std::future::Future<Output = ()> + Send + 'static,
    F: std::future::Future<Output = ()> + Send + 'static,
{
    tauri::async_runtime::spawn(hold_refresh);
    tauri::async_runtime::spawn(check);
}

fn check_with_presentation(app: AppHandle, interactive: bool, presentation: CheckPresentation) -> Result<(), String> {
    let updater = app.state::<Updater>();
    if updater.busy.swap(true, Ordering::SeqCst) {
        if interactive && !matches!(presentation, CheckPresentation::TrustedPanel(_)) {
            let state = updater.state.lock().expect("updater state");
            show(&app, label(state.phase, &catalog()), state.latest.as_deref());
        }
        return Err("update_in_progress".into());
    }
    if KEY.trim().is_empty() || TARGET == "unsupported" {
        set_state(&app, Phase::Disabled, None);
        publish_check(&app);
        settle_update(&app, None, Settlement::Completed);
        if interactive && !matches!(presentation, CheckPresentation::TrustedPanel(_)) {
            show(&app, &catalog().disabled_detail, None);
        }
        return Ok(());
    }
    let channel = {
        let mut state = updater.state.lock().expect("updater state");
        state.availability_interactive = interactive;
        state.channel
    };
    set_state(&app, Phase::Checking, None);
    let hold_app = app.clone();
    run_check_with_background_hold(
        async move {
            let hold = activity::update_hold(&hold_app).await;
            if set_update_hold(&hold_app, hold) {
                emit_state(&hold_app);
            }
        },
        async move {
            match find_update(&app, channel, Discovery::of(interactive)).await {
                Ok(Some(manifest)) => settle_discovered_update(&app, manifest),
                Ok(None) => {
                    set_state(&app, Phase::Current, None);
                    publish_check(&app);
                    settle_update(&app, None, Settlement::Completed);
                    if decision_current(&app, presentation)
                        && should_show_current_dialog(interactive, presentation, workbench_ready(&app))
                    {
                        let latest = app
                            .state::<Updater>()
                            .state
                            .lock()
                            .expect("updater state")
                            .latest
                            .clone();
                        show(&app, &catalog().up_to_date, latest.as_deref());
                    }
                }
                Err(error) => {
                    eprintln!("desktop update check: {error}");
                    set_state(&app, Phase::Error, None);
                    publish_check(&app);
                    settle_update(&app, None, Settlement::Failed("check_failed"));
                    if interactive
                        && decision_current(&app, presentation)
                        && !matches!(presentation, CheckPresentation::TrustedPanel(_))
                    {
                        show(&app, &catalog().check_failed, None);
                    }
                }
            }
        },
    );
    Ok(())
}

#[tauri::command]
pub fn desktop_update_state(window: Webview, app: AppHandle) -> Result<DesktopUpdateState, String> {
    ensure_workbench(&window)?;
    let snapshot = state_snapshot(&app);
    if snapshot.update_hold.is_some() {
        let refresh_app = app.clone();
        tauri::async_runtime::spawn(async move {
            let hold = activity::update_hold(&refresh_app).await;
            if set_update_hold(&refresh_app, hold) {
                emit_state(&refresh_app);
            }
        });
    }
    Ok(snapshot)
}

#[tauri::command]
pub fn desktop_update_check(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    check_with_presentation(app, true, CheckPresentation::Workbench)
}

/// The Workbench's pre-release switch: the same channel as the menu item.
#[tauri::command]
pub fn desktop_update_prereleases_set(window: Webview, app: AppHandle, enabled: bool) -> Result<bool, String> {
    ensure_workbench(&window)?;
    set_channel(&app, Channel::of(enabled))?;
    check_with_presentation(app, true, CheckPresentation::Workbench)?;
    Ok(enabled)
}

#[tauri::command]
pub fn desktop_update_auto_update_set(window: Webview, app: AppHandle, enabled: bool) -> Result<bool, String> {
    ensure_workbench(&window)?;
    set_auto_update(&app, enabled)
}

fn set_auto_update(app: &AppHandle, enabled: bool) -> Result<bool, String> {
    let updater = app.state::<Updater>();
    {
        let mut state = updater.state.lock().expect("updater state");
        if updater.busy.load(Ordering::SeqCst) {
            return Err("Automatic updates cannot change while an update is in progress.".to_owned());
        }
        persist_auto_update_preference(&updater.auto_update_path, enabled)
            .map_err(|error| format!("The automatic-update preference could not be saved: {error}"))?;
        state.auto_update = enabled;
        // A policy save is not a check. Keep the offer and its original time;
        // before the first check there is still no conclusion to publish.
        if let Some(record) = updater.status.read().ok().flatten() {
            let current = app.package_info().version.to_string();
            let record = if should_defer_reconcile(app, &updater, &state, &current) {
                record
            } else {
                record.reconcile_running_version(&current)
            }
            .with_auto_update(Some(enabled));
            if let Err(error) = updater.status.write(&record) {
                eprintln!("desktop automatic-update policy status: {error}");
            }
        }
    }
    emit_state(app);
    Ok(enabled)
}

fn claim_explicit_install(
    state: &State,
    busy: &AtomicBool,
    target: &str,
) -> Result<(Manifest, Option<RemoteInstallContext>), String> {
    let remote = state.remote_request.as_ref().and_then(|request| {
        (request.phase == RemoteRequestPhase::AwaitingHost).then(|| RemoteInstallContext {
            request_id: request.request_id.clone(),
            target: request.target.clone(),
        })
    });
    if remote.is_none() && state.phase != Phase::Available {
        return Err("No desktop update is ready to install.".to_owned());
    }
    let manifest = state
        .manifest
        .clone()
        .ok_or_else(|| "No desktop update is ready to install.".to_owned())?;
    validate_remote_target(&manifest.version, target).map_err(str::to_owned)?;
    if let Some(remote) = &remote {
        validate_remote_target(&remote.target, target).map_err(str::to_owned)?;
    } else if busy.swap(true, Ordering::SeqCst) {
        return Err("A desktop update is already in progress.".to_owned());
    }
    Ok((manifest, remote))
}

#[tauri::command]
pub fn desktop_update_install(window: Webview, app: AppHandle, target_version: String) -> Result<(), String> {
    ensure_workbench(&window)?;
    let generation = crate::instance_client::epoch(&app);
    explicit_install(app, &target_version, generation)
}

fn explicit_install(app: AppHandle, target_version: &str, generation: Option<u64>) -> Result<(), String> {
    install_generation_current(&app, generation)?;
    let (manifest, remote) = {
        let updater = app.state::<Updater>();
        let state = updater
            .state
            .lock()
            .map_err(|_| "Desktop updater state is unavailable.".to_owned())?;
        claim_explicit_install(&state, &updater.busy, target_version)?
    };
    install_in_generation(app, manifest, remote, generation, false);
    Ok(())
}

#[tauri::command]
pub fn desktop_update_skip(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    let version = {
        let updater = app.state::<Updater>();
        let state = updater
            .state
            .lock()
            .map_err(|_| "Desktop updater state is unavailable.".to_owned())?;
        if state
            .remote_request
            .as_ref()
            .is_some_and(|request| request.phase == RemoteRequestPhase::AwaitingHost)
        {
            return Err("A remote desktop update is waiting for host action; use Ignore.".to_owned());
        }
        if state.phase != Phase::Available {
            return Err("No desktop update is available to skip.".to_owned());
        }
        state
            .latest
            .clone()
            .ok_or_else(|| "The available desktop update has no version.".to_owned())?
    };
    skip_version(&app, &version);
    emit_state(&app);
    Ok(())
}

#[cfg(any(target_os = "macos", target_os = "windows"))]
fn mark_rollback_notified_if_unlocked(
    store: &avibe_runtime_host::update_rollback::UpdateRollbackStore,
    current: &str,
) -> bool {
    let Ok(_fs_lock) = super::update_install::install_fs_lock().try_lock() else {
        return false;
    };
    store.mark_notified(current).unwrap_or(false)
}

#[tauri::command]
pub fn desktop_update_rollback_dismiss(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    let current = app.package_info().version.to_string();
    #[cfg(any(target_os = "macos", target_os = "windows"))]
    if let Ok(data_dir) = app.path().app_local_data_dir() {
        use avibe_runtime_host::update_rollback::{UpdateRollbackStore, UPDATE_ROLLBACK_FILE};
        let store = UpdateRollbackStore::new(data_dir.join(UPDATE_ROLLBACK_FILE));
        let _ = mark_rollback_notified_if_unlocked(&store, &current);
    }
    #[cfg(not(any(target_os = "macos", target_os = "windows")))]
    let _ = current;
    if let Some(updater) = app.try_state::<Updater>() {
        let changed = updater
            .state
            .lock()
            .expect("updater state")
            .rolled_back_from
            .take()
            .is_some();
        if changed {
            emit_state(&app);
        }
    }
    Ok(())
}

#[tauri::command]
pub fn desktop_update_remote_decline(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    let request = {
        let updater = app.state::<Updater>();
        let request = updater
            .state
            .lock()
            .map_err(|_| "Desktop updater state is unavailable.".to_owned())?
            .remote_request
            .clone();
        request
    };
    let Some(request) = request.filter(|request| request.phase == RemoteRequestPhase::AwaitingHost) else {
        return Err("No remote desktop update is waiting for host action.".to_owned());
    };
    settle_update(
        &app,
        Some(&RemoteInstallContext {
            request_id: request.request_id,
            target: request.target,
        }),
        Settlement::Declined,
    );
    Ok(())
}

fn reread_remote_request(app: &AppHandle, context: &RemoteInstallContext) -> Result<(), RemoteRequestGateError> {
    let updater = app.state::<Updater>();
    let owned = updater
        .state
        .lock()
        .expect("updater state")
        .active_request
        .clone()
        .ok_or(RemoteRequestGateError::Mismatch)?;
    validate_owned_request_file(&updater.remote_request_path, &owned, context, SystemTime::now())
}

fn validate_owned_request_file(
    path: &Path,
    owned: &DesktopUpdateRequest,
    context: &RemoteInstallContext,
    now: SystemTime,
) -> Result<(), RemoteRequestGateError> {
    validate_remote_request_gate(owned, context, now)?;
    let request = match read_desktop_update_request(path, now) {
        Ok(request) | Err(DesktopUpdateRequestError::Expired(request)) => request,
        Err(_) => return Err(RemoteRequestGateError::Unavailable),
    };
    // The mailbox is not ownership. An unrelated pending OR expired file must
    // not cancel the accepted request, or change its original deadline.
    if request.request_id != context.request_id || request.target != context.target {
        return Ok(());
    }
    validate_remote_request_gate(&request, context, now)
}

fn record_remote_gate_failure(
    app: &AppHandle,
    context: &RemoteInstallContext,
    error: RemoteRequestGateError,
) -> String {
    let (outcome, code) = match error {
        RemoteRequestGateError::Expired => (Settlement::Expired, "expired"),
        RemoteRequestGateError::Unavailable => (Settlement::Failed("request_unavailable"), "request_unavailable"),
        RemoteRequestGateError::Mismatch => return "request_mismatch".to_owned(),
    };
    settle_update(app, Some(context), outcome);
    code.to_owned()
}

fn fail_remote_request(app: &AppHandle, request: &DesktopUpdateRequest, error_code: &'static str) {
    settle_update(
        app,
        Some(&RemoteInstallContext {
            request_id: request.request_id.clone(),
            target: request.target.clone(),
        }),
        Settlement::Failed(error_code),
    );
}

pub fn handle_control_request(app: &AppHandle) {
    control::poll(app);
}

pub fn handle_remote_update_request(app: &AppHandle) {
    let request_path = app.state::<Updater>().remote_request_path.clone();
    let request = match read_desktop_update_request(&request_path, SystemTime::now()) {
        Ok(request) => request,
        Err(DesktopUpdateRequestError::Expired(request)) => {
            expire_remote_request(app, &request.request_id, &request.target);
            return;
        }
        Err(_) => return,
    };
    let updater = app.state::<Updater>();
    let start = {
        let mut state = updater.state.lock().expect("updater state");
        claim_remote_request(&mut state, &updater.busy, &request, SystemTime::now())
    };
    if start == RemoteRequestStart::AlreadyHandled {
        return;
    }
    publish_status(app);
    emit_state(app);
    if start == RemoteRequestStart::Busy {
        return;
    }
    let handle = app.clone();
    tauri::async_runtime::spawn(async move {
        process_remote_update_request(handle, request).await;
    });
}

async fn process_remote_update_request(app: AppHandle, request: DesktopUpdateRequest) {
    set_remote_phase(
        &app,
        &request.request_id,
        &request.target,
        RemoteRequestPhase::Acknowledged,
        None,
        None,
    );
    set_remote_phase(
        &app,
        &request.request_id,
        &request.target,
        RemoteRequestPhase::Checking,
        None,
        None,
    );
    let channel = app.state::<Updater>().state.lock().expect("updater state").channel;
    // A remote request names its target, so a silent release it names is found too.
    match find_update(&app, channel, Discovery::Requested(&request.target)).await {
        Ok(Some(manifest)) => {
            app.state::<Updater>()
                .state
                .lock()
                .expect("updater state")
                .availability_interactive = true;
            set_available(&app, manifest.clone());
            if let Err(error_code) = validate_remote_target(&manifest.version, &request.target) {
                fail_remote_request(&app, &request, error_code);
                return;
            }
            publish_status(&app);
            let remote = RemoteInstallContext {
                request_id: request.request_id.clone(),
                target: request.target.clone(),
            };
            if let Err(error) = reread_remote_request(&app, &remote) {
                let code = record_remote_gate_failure(&app, &remote, error);
                eprintln!("remote desktop update request gate: {code}");
                return;
            }
            // The authenticated manager's exact-target request is the install
            // authorization. Discovery, request lifetime and the installer
            // gates still run; there is no second host prompt or preference.
            install_with_context(app, manifest, Some(remote));
        }
        Ok(None) => {
            set_state(&app, Phase::Current, None);
            publish_status(&app);
            fail_remote_request(&app, &request, "target_mismatch");
        }
        Err(error) => {
            eprintln!("remote desktop update check: {error}");
            set_state(&app, Phase::Error, None);
            publish_status(&app);
            fail_remote_request(&app, &request, "check_failed");
        }
    }
}

fn begin_remote_download(state: &mut State, remote: &RemoteInstallContext, now: SystemTime) -> bool {
    if !state.remote_request.as_ref().is_some_and(|request| {
        request.request_id == remote.request_id
            && request.target == remote.target
            && matches!(
                request.phase,
                RemoteRequestPhase::Checking | RemoteRequestPhase::AwaitingHost
            )
    }) {
        return false;
    }
    state.remote_request = Some(RemoteRequestStatus::new(
        &remote.request_id,
        &remote.target,
        RemoteRequestPhase::Downloading,
        Some(0),
        None,
        now,
    ));
    true
}

fn install_with_context(app: AppHandle, manifest: Manifest, remote: Option<RemoteInstallContext>) {
    install_in_generation(app, manifest, remote, None, false);
}

fn install_generation_current(app: &AppHandle, generation: Option<u64>) -> Result<(), String> {
    if generation.is_some_and(|generation| !crate::instance_client::epoch_matches(app, generation)) {
        Err("stale_desktop_generation".into())
    } else {
        Ok(())
    }
}

fn auto_update_enabled(app: &AppHandle) -> bool {
    app.state::<Updater>().state.lock().expect("updater state").auto_update
}

fn automatic_target_current(app: &AppHandle, version: &str) -> Result<(), String> {
    if !auto_update_enabled(app) {
        return Err("auto_update_disabled".into());
    }
    if skipped_version(&app.state::<Updater>()).as_deref() == Some(version) {
        return Err("auto_update_skipped".into());
    }
    Ok(())
}

/// Called only by the blocking installer, both after payload verification and
/// after platform preparation immediately before replacement or shell exit.
fn install_edge_current(
    app: &AppHandle,
    generation: Option<u64>,
    remote: Option<&RemoteInstallContext>,
    automatic: bool,
    version: &str,
) -> Result<(), String> {
    if automatic {
        tauri::async_runtime::block_on(activity::ready(app))?;
    } else {
        let hold = tauri::async_runtime::block_on(activity::update_hold(app));
        set_update_hold(app, hold.clone());
        if hold.is_some() {
            return Err("update_held_by_cutover".into());
        }
    }
    install_intent_current(app, generation, remote, automatic, version)
}

/// Revalidate withdrawal during the bounded drain, without asking whether new
/// messages arrived behind its admission fence.
fn install_intent_current(
    app: &AppHandle,
    generation: Option<u64>,
    remote: Option<&RemoteInstallContext>,
    automatic: bool,
    version: &str,
) -> Result<(), String> {
    if super::is_exiting(app) {
        return Err("desktop_exiting".into());
    }
    if automatic {
        automatic_target_current(app, version)?;
    }
    install_generation_current(app, generation)?;
    if let Some(remote) = remote {
        if let Err(error) = reread_remote_request(app, remote) {
            let code = record_remote_gate_failure(app, remote, error);
            return Err(format!("remote_request_gate:{code}"));
        }
    }
    Ok(())
}

fn install_in_generation(
    app: AppHandle,
    manifest: Manifest,
    remote: Option<RemoteInstallContext>,
    generation: Option<u64>,
    automatic: bool,
) {
    if let Some(remote) = &remote {
        let updater = app.state::<Updater>();
        // Claim the worker before rereading the mailbox: a second host action
        // must not settle a download that the first action already started.
        if !begin_remote_download(
            &mut updater.state.lock().expect("updater state"),
            remote,
            SystemTime::now(),
        ) {
            return;
        }
    }
    if install_generation_current(&app, generation).is_err() {
        // This invocation now owns the worker. A stale presentation must not
        // strand its busy gate, nor settle a duplicate worker it never claimed.
        if let Some(remote) = remote.as_ref() {
            settle_update(&app, Some(remote), Settlement::Failed("stale_desktop_generation"));
        } else {
            finish(&app.state::<Updater>().busy);
        }
        return;
    }
    if automatic && automatic_target_current(&app, &manifest.version).is_err() {
        set_state(&app, Phase::Available, None);
        finish(&app.state::<Updater>().busy);
        return;
    }
    if let Some(remote) = &remote {
        if let Err(error) = reread_remote_request(&app, remote) {
            let code = record_remote_gate_failure(&app, remote, error);
            eprintln!("remote desktop update request gate: {code}");
            return;
        }
        publish_status(&app);
    } else {
        let updater = app.state::<Updater>();
        updater.state.lock().expect("updater state").install =
            Some(LocalInstall::start(manifest.version.clone(), SystemTime::now()));
        publish_status(&app);
    }
    set_state(&app, Phase::Downloading, None);
    tauri::async_runtime::spawn(async move {
        let result = async {
            install_generation_current(&app, generation)?;
            if automatic {
                activity::ready(&app).await?;
                automatic_target_current(&app, &manifest.version)?;
            } else {
                let hold = activity::update_hold(&app).await;
                set_update_hold(&app, hold.clone());
                if hold.is_some() {
                    return Err("update_held_by_cutover".into());
                }
            }
            let artifact = manifest
                .validate(manifest.channel, &manifest.tag, &manifest.source_sha, TARGET)?
                .clone();
            let download = match client() {
                Ok(client) => {
                    let progress_app = app.clone();
                    let progress_remote = remote.clone();
                    asset_with_progress(
                        &app,
                        &client,
                        &artifact.url,
                        Length::Exact(artifact.size),
                        move |received, total| {
                            let Some(remote) = &progress_remote else {
                                return;
                            };
                            let progress = if total == 0 {
                                0
                            } else {
                                received.saturating_mul(100).checked_div(total).unwrap_or(0).min(100) as u8
                            };
                            set_remote_phase_if(
                                &progress_app,
                                &remote.request_id,
                                &remote.target,
                                RemoteRequestPhase::Downloading,
                                Some(progress),
                                None,
                                |current| should_publish_download_progress(current, &remote.request_id, progress),
                            );
                        },
                    )
                    .await
                }
                Err(error) => Err(error),
            };
            let handle = app.clone();
            install_generation_current(&app, generation)?;
            let install_remote = remote.clone();
            let install_version = manifest.version.clone();
            tauri::async_runtime::spawn_blocking(move || {
                update::install_verified(download, &artifact, KEY, |data| {
                    // Verification/download may finish after the user leaves
                    // this account or instance. Recheck at the installer edge.
                    install_edge_current(
                        &handle,
                        generation,
                        install_remote.as_ref(),
                        automatic,
                        &install_version,
                    )?;
                    set_state(&handle, Phase::Installing, None);
                    if let Some(remote) = &install_remote {
                        set_remote_phase(
                            &handle,
                            &remote.request_id,
                            &remote.target,
                            RemoteRequestPhase::Installing,
                            None,
                            None,
                        );
                    }
                    let before_exit_remote = install_remote.clone();
                    let before_exit_app = handle.clone();
                    let mut drain = super::update_install::optional_update_ticket(
                        &handle,
                        handle.state::<super::Shell>().host.update_drain(),
                    )
                    .flatten();
                    let target = super::update_install::install_with_before_exit(
                        &handle,
                        data,
                        &install_version,
                        &mut drain,
                        || {
                            install_edge_current(
                                &handle,
                                generation,
                                install_remote.as_ref(),
                                automatic,
                                &install_version,
                            )
                        },
                        || {
                            // A newly queued message must not undo an already-draining
                            // install. Recheck intent and generation, not readiness.
                            install_intent_current(
                                &handle,
                                generation,
                                install_remote.as_ref(),
                                automatic,
                                &install_version,
                            )
                        },
                        move || {
                            if let Some(remote) = before_exit_remote {
                                set_remote_phase(
                                    &before_exit_app,
                                    &remote.request_id,
                                    &remote.target,
                                    RemoteRequestPhase::Restarting,
                                    None,
                                    None,
                                );
                            } else {
                                let updater = before_exit_app.state::<Updater>();
                                if let Some(install) = &mut updater.state.lock().expect("updater state").install {
                                    install.handoff(SystemTime::now());
                                }
                                publish_status(&before_exit_app);
                            }
                        },
                    )?;
                    Ok((target, drain))
                })
            })
            .await
            .map_err(|_| "installer task failed")?
        }
        .await;
        match result {
            Ok((_target, _drain)) => {
                if let Some(remote) = &remote {
                    set_remote_phase(
                        &app,
                        &remote.request_id,
                        &remote.target,
                        RemoteRequestPhase::Restarting,
                        None,
                        None,
                    );
                } else {
                    // Replacement has committed. The next shell reconciles the
                    // handoff; never admit another worker before this one exits.
                    set_state(&app, Phase::Installed, None);
                }
                #[cfg(target_os = "macos")]
                {
                    super::restart_after_computer_use_shutdown(app, _target, _drain);
                }
            }
            Err(error) => {
                eprintln!("desktop update install: {error}");
                if error == "update_held_by_cutover" {
                    set_state(&app, Phase::Available, None);
                    if let Some(remote) = &remote {
                        settle_update(&app, Some(remote), Settlement::Failed("update_held_by_cutover"));
                    } else {
                        settle_update(&app, None, Settlement::Completed);
                    }
                    return;
                }
                if matches!(
                    error.as_str(),
                    "auto_update_disabled" | "auto_update_skipped" | "runtime_not_idle"
                ) {
                    set_state(&app, Phase::Available, None);
                    settle_update(&app, None, Settlement::Completed);
                    return;
                }
                if error == "stale_desktop_generation" {
                    set_state(&app, Phase::Available, None);
                    if let Some(remote) = &remote {
                        settle_update(&app, Some(remote), Settlement::Failed("install_failed"));
                    } else {
                        settle_update(&app, None, Settlement::Completed);
                    }
                    return;
                }
                if error.strip_prefix("remote_request_gate:").is_some() {
                    return;
                }
                if let Some(remote) = &remote {
                    let error_code = if error == "requires_host" {
                        "requires_host"
                    } else {
                        "install_failed"
                    };
                    settle_update(&app, Some(remote), Settlement::Failed(error_code));
                } else {
                    set_state(&app, Phase::Error, None);
                    settle_update(&app, None, Settlement::Failed("install_failed"));
                }
                if !automatic && !workbench_ready(&app) {
                    app.dialog()
                        .message(catalog().install_failed)
                        .title(catalog().title)
                        .kind(MessageDialogKind::Error)
                        .show(|_| {});
                }
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn state_with_manifest() -> State {
        State {
            install: None,
            control_request: None,
            active_request: None,
            update_hold: None,
            rolled_back_from: None,
            phase: Phase::Available,
            latest: Some("3.1.2".to_owned()),
            channel: Channel::Stable,
            manifest: Some(
                serde_json::from_str(include_str!(
                    "../../runtime-host/tests/fixtures/updater/stable-aarch64-apple-darwin.json"
                ))
                .unwrap(),
            ),
            availability_interactive: true,
            auto_update: false,
            remote_request: None,
        }
    }

    #[test]
    fn explicit_install_claim_binds_target_and_claims_local_busy_gate() {
        let state = state_with_manifest();
        let busy = AtomicBool::new(false);

        let (manifest, remote) = claim_explicit_install(&state, &busy, "3.1.2").unwrap();
        assert_eq!(manifest.version, "3.1.2");
        assert!(remote.is_none());
        assert!(busy.load(Ordering::SeqCst));
    }

    #[test]
    fn explicit_install_claim_rejects_target_mismatch_and_busy_local_install() {
        let state = state_with_manifest();
        let busy = AtomicBool::new(false);
        assert_eq!(
            claim_explicit_install(&state, &busy, "3.1.3").unwrap_err(),
            "target_mismatch"
        );
        assert!(!busy.load(Ordering::SeqCst));

        let busy = AtomicBool::new(true);
        assert_eq!(
            claim_explicit_install(&state, &busy, "3.1.2").unwrap_err(),
            "A desktop update is already in progress."
        );
        assert!(busy.load(Ordering::SeqCst));
    }

    #[test]
    fn explicit_install_claim_binds_a_remote_request_to_the_clicked_target() {
        let mut state = state_with_manifest();
        state.remote_request = Some(RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000000",
            "3.1.2",
            RemoteRequestPhase::AwaitingHost,
            None,
            None,
            SystemTime::UNIX_EPOCH,
        ));
        let busy = AtomicBool::new(false);

        assert_eq!(
            claim_explicit_install(&state, &busy, "3.1.3").unwrap_err(),
            "target_mismatch"
        );
        let (_, remote) = claim_explicit_install(&state, &busy, "3.1.2").unwrap();
        let remote = remote.unwrap();
        assert_eq!(remote.request_id, "00000000-0000-4000-8000-000000000000");
        assert_eq!(remote.target, "3.1.2");
        assert!(!busy.load(Ordering::SeqCst));
    }

    fn state_with_remote_request(request_id: &str, target: &str, phase: RemoteRequestPhase) -> State {
        State {
            install: None,
            control_request: None,
            active_request: None,
            update_hold: None,
            rolled_back_from: None,
            phase: Phase::Available,
            latest: Some(target.to_owned()),
            channel: Channel::Stable,
            manifest: None,
            availability_interactive: true,
            auto_update: false,
            remote_request: Some(RemoteRequestStatus::new(
                request_id,
                target,
                phase,
                None,
                None,
                SystemTime::UNIX_EPOCH,
            )),
        }
    }

    fn discovered_manifest(version: &str) -> Manifest {
        Manifest {
            schema_version: 1,
            repository: REPOSITORY.to_owned(),
            tag: format!("v{version}"),
            source_sha: "0".repeat(40),
            channel: Channel::Stable,
            version: version.to_owned(),
            target: TARGET.to_owned(),
            platforms: std::collections::BTreeMap::new(),
        }
    }

    #[test]
    fn discovery_marks_and_settles_the_signed_offer_without_native_prompt() {
        let skipped = "1.2.3";
        for auto_update in [false, true] {
            for availability_interactive in [false, true] {
                let mut state = State {
                    install: None,
                    control_request: None,
                    active_request: None,
                    update_hold: None,
                    rolled_back_from: None,
                    phase: Phase::Checking,
                    latest: None,
                    channel: Channel::Stable,
                    manifest: None,
                    availability_interactive,
                    auto_update,
                    remote_request: None,
                };
                let busy = AtomicBool::new(true);
                let manifest = discovered_manifest(skipped);
                apply_available(&mut state, manifest);
                assert_eq!(state.phase, Phase::Available);
                assert_eq!(state.latest.as_deref(), Some(skipped));
                assert!(state.manifest.is_some());
                assert!(settle(
                    &mut state,
                    &busy,
                    None,
                    Settlement::Completed,
                    SystemTime::UNIX_EPOCH
                ));
                assert!(!busy.load(Ordering::SeqCst));
            }
        }
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("update-skipped.json");
        persist_skipped_version(&path, skipped).unwrap();
        assert_eq!(
            serde_json::from_slice::<String>(&std::fs::read(path).unwrap()).unwrap(),
            skipped
        );
    }

    #[test]
    fn current_result_uses_native_feedback_only_without_a_usable_workbench_owner() {
        let mut state = State {
            install: None,
            control_request: None,
            active_request: None,
            update_hold: None,
            rolled_back_from: None,
            phase: Phase::Current,
            latest: None,
            channel: Channel::Stable,
            manifest: None,
            availability_interactive: false,
            auto_update: false,
            remote_request: None,
        };
        let busy = AtomicBool::new(true);

        assert_eq!(
            check_record(&state, "3.2.5", SystemTime::UNIX_EPOCH)
                .expect("Current must publish")
                .phase,
            UpdateStatusPhase::Current
        );
        assert!(settle(
            &mut state,
            &busy,
            None,
            Settlement::Completed,
            SystemTime::UNIX_EPOCH
        ));
        assert!(!busy.load(Ordering::SeqCst));
        assert!(!should_show_current_dialog(true, CheckPresentation::Workbench, true));
        assert!(should_show_current_dialog(true, CheckPresentation::Workbench, false));
        assert!(should_show_current_dialog(true, CheckPresentation::Native, true));
        assert!(!should_show_current_dialog(false, CheckPresentation::Native, false));
        // The bundled updates view owns feedback even without a local
        // Workbench. It must never fall back to a second native dialog.
        assert!(!should_show_current_dialog(
            true,
            CheckPresentation::TrustedPanel(7),
            false
        ));
    }

    #[test]
    fn automatic_checks_skip_a_silent_release_that_an_explicit_check_finds() {
        let target = "aarch64-apple-darwin";
        let signed = |tag: &str, prerelease: bool, version: &str, silent: bool| Release {
            tag: tag.into(),
            prerelease,
            commit: None,
            assets: vec![
                update::manifest_name(target),
                format!("{}.sig", update::manifest_name(target)),
                update::artifact_name(version, target).unwrap(),
            ],
            silent,
        };
        let silent_rc = signed("gh-v3.2.8rc1", true, "3.2.8-rc.1", true);
        let announced = signed("v3.2.7", false, "3.2.7", false);
        let latest = |discovery: Discovery<'_>, releases: &[Release]| {
            Channel::Test
                .latest_for_target(discovery.candidates(releases.to_vec()), target)
                .map(|(_, release)| release.tag)
        };
        // The startup check and the auto-update tick are automatic; every
        // user or manager request is explicit.
        assert_eq!(Discovery::of(false), Discovery::Automatic);
        assert_eq!(Discovery::of(true), Discovery::Explicit);
        // Automatic checks never see a silent release, so there is nothing to
        // offer or install, and an announced release below it is still found.
        assert_eq!(latest(Discovery::Automatic, std::slice::from_ref(&silent_rc)), None);
        assert_eq!(latest(Discovery::Hourly, std::slice::from_ref(&silent_rc)), None);
        assert_eq!(
            latest(Discovery::Automatic, &[silent_rc.clone(), announced.clone()]).as_deref(),
            Some("v3.2.7")
        );
        // An explicit check finds the silent release.
        assert_eq!(
            latest(Discovery::Explicit, &[silent_rc.clone(), announced.clone()]).as_deref(),
            Some("gh-v3.2.8rc1")
        );
        // A remote install request resolves to the offer the manager saw: the
        // announced release an automatic check published, or the silent one
        // an explicit check found. A newer announced release still wins, so a
        // stale target fails the exact-target check.
        let both = [silent_rc.clone(), announced.clone()];
        assert_eq!(latest(Discovery::Requested("3.2.7"), &both).as_deref(), Some("v3.2.7"));
        assert_eq!(
            latest(Discovery::Requested("3.2.8-rc.1"), &both).as_deref(),
            Some("gh-v3.2.8rc1")
        );
        let newer = signed("v3.2.9", false, "3.2.9", false);
        assert_eq!(
            latest(Discovery::Requested("3.2.7"), &[silent_rc, announced, newer]).as_deref(),
            Some("v3.2.9")
        );
    }

    #[test]
    fn skipped_version_is_persisted_as_the_release_string() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("update-skipped.json");
        persist_skipped_version(&path, "3.2.3").unwrap();
        assert_eq!(
            serde_json::from_slice::<String>(&std::fs::read(path).unwrap()).unwrap(),
            "3.2.3"
        );
    }

    #[test]
    fn automatic_update_preference_defaults_off_and_round_trips() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("update-auto.json");
        assert_eq!(read_auto_update_preference(&path).unwrap(), AUTO_UPDATE_DEFAULT);
        persist_auto_update_preference(&path, true).unwrap();
        assert!(read_auto_update_preference(&path).unwrap());
        persist_auto_update_preference(&path, false).unwrap();
        assert!(!read_auto_update_preference(&path).unwrap());
    }

    #[test]
    fn a_new_version_never_changes_which_releases_are_offered() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("update-channel.json");
        let checked = |current: &str, channel: Channel| {
            UpdateStatusRecord::new(
                UpdateStatusPhase::Current,
                current,
                None,
                channel,
                SystemTime::UNIX_EPOCH,
            )
        };
        let own = |tag: &str| Channel::of(tag.starts_with("gh-"));

        // A stable App nobody has touched stays on stable, over its updates, and nothing is written down.
        assert_eq!(starting_channel(&path, own("v3.3.0"), None), Channel::Stable);
        let stable = checked("3.3.0", Channel::Stable);
        assert_eq!(starting_channel(&path, own("v3.3.1"), Some(&stable)), Channel::Stable);
        assert!(!path.exists());

        // A preview from before this rule left no file, only its last check. The stable that follows goes on
        // offering previews, also once its own checks are the last ones.
        let preview = checked("3.3.0-rc.13", Channel::Test);
        assert_eq!(starting_channel(&path, own("v3.3.0"), Some(&preview)), Channel::Test);
        assert_eq!(starting_channel(&path, own("v3.3.0"), None), Channel::Test);
        assert_eq!(starting_channel(&path, own("v3.3.1"), Some(&stable)), Channel::Test);

        // What the person sets counts, whatever runs and whatever ran.
        persist_channel(&path, Channel::Stable).unwrap();
        assert_eq!(
            starting_channel(&path, own("gh-v3.3.2rc1"), Some(&preview)),
            Channel::Stable
        );

        // A preview writes itself down at its first start, as one that cannot read the file does.
        for unreadable in [None, Some("{")] {
            let _ = fs::remove_file(&path);
            if let Some(text) = unreadable {
                fs::write(&path, text).unwrap();
            }
            assert_eq!(starting_channel(&path, own("gh-v3.3.1rc2"), None), Channel::Test);
            assert_eq!(starting_channel(&path, own("v3.3.1"), None), Channel::Test);
        }
    }

    #[test]
    fn malformed_automatic_update_preference_fails_closed_to_the_default() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("update-auto.json");
        std::fs::write(&path, b"{\"enabled\":\"yes\"}").unwrap();
        assert!(read_auto_update_preference(&path).is_err());
    }

    #[test]
    fn automatic_scheduler_waits_for_idle_and_check_interval() {
        let start = Instant::now();
        assert!(!automatic_check_due(start + Duration::from_secs(29 * 60), start, start,));
        assert!(!automatic_check_due(
            start + Duration::from_secs(31 * 60),
            start,
            start + AUTO_UPDATE_CHECK_INTERVAL,
        ));
        assert!(automatic_check_due(
            start + AUTO_UPDATE_CHECK_INTERVAL,
            start,
            start + AUTO_UPDATE_CHECK_INTERVAL,
        ));
    }

    #[test]
    fn hourly_look_offers_what_is_new_and_never_takes_away_what_is_shown() {
        let busy = AtomicBool::new(false);
        // Whether it said something and holds the gate to publish it; the gate is given back for the next one.
        let look = |state: &mut State, found: Option<&str>| {
            let told = conclude_hourly_look(state, &busy, Channel::Stable, found.map(discovered_manifest));
            assert_eq!(busy.swap(false, Ordering::SeqCst), told);
            let shown = state.manifest.as_ref().map(|manifest| manifest.version.clone());
            (told, state.phase, shown)
        };
        let some = |version: &str| Some(version.to_owned());

        // Nothing was offered: a release puts the button there, and the next newer one takes its place.
        let mut state = state_with_manifest();
        state.auto_update = false;
        for phase in [Phase::Idle, Phase::Current, Phase::Error] {
            (state.phase, state.manifest, state.latest) = (phase, None, None);
            assert_eq!(look(&mut state, Some("3.2.7")), (true, Phase::Available, some("3.2.7")));
        }
        assert_eq!(state.latest.as_deref(), Some("3.2.7"));
        assert_eq!(look(&mut state, Some("3.2.8")), (true, Phase::Available, some("3.2.8")));
        assert_eq!(state.latest.as_deref(), Some("3.2.8"));
        assert!(!state.availability_interactive);

        // The person's own check found a release this look cannot see: it stays, and stays theirs.
        state.availability_interactive = true;
        for found in [None, Some("3.2.7"), Some("3.2.8")] {
            assert_eq!(look(&mut state, found), (true, Phase::Available, some("3.2.8")));
            assert!(state.availability_interactive);
        }

        // Nothing to offer and nothing shown: up to date, also after a check that had failed.
        (state.phase, state.manifest) = (Phase::Error, None);
        assert_eq!(look(&mut state, None), (true, Phase::Current, None));

        // The channel or the setting was changed while it read: it says nothing and takes no gate.
        state.channel = Channel::Test;
        assert_eq!(look(&mut state, Some("3.2.9")), (false, Phase::Current, None));
        (state.channel, state.auto_update) = (Channel::Stable, true);
        assert_eq!(look(&mut state, Some("3.2.9")), (false, Phase::Current, None));
        // Something else is at work, a check or an install: that keeps the gate and the state.
        state.auto_update = false;
        busy.store(true, Ordering::SeqCst);
        assert!(!conclude_hourly_look(
            &mut state,
            &busy,
            Channel::Stable,
            Some(discovered_manifest("3.2.9"))
        ));
        assert!(busy.load(Ordering::SeqCst));
        assert_eq!((state.phase, state.manifest.is_none()), (Phase::Current, true));
    }

    #[test]
    fn automatic_scheduler_offers_once_and_never_installs_the_exact_skipped_version() {
        assert!(!automatic_install_due(None, "3.2.7", None));
        assert!(!automatic_install_due(Some("3.2.6"), "3.2.7", None));
        assert!(automatic_install_due(Some("3.2.7"), "3.2.7", None));
        assert!(!automatic_install_due(Some("3.2.7"), "3.2.7", Some("3.2.7")));
        assert!(automatic_install_due(Some("3.2.7"), "3.2.7", Some("3.2.6")));
        assert!(!automatic_install_due(None, "3.2.8", Some("3.2.7")));
        assert!(automatic_install_due(Some("3.2.8"), "3.2.8", Some("3.2.7")));
    }

    #[test]
    fn desktop_update_state_serializes_the_interactive_check_contract() {
        let state = DesktopUpdateState {
            phase: Phase::Available,
            latest: Some("3.2.3".to_owned()),
            channel: Channel::Test,
            prereleases: true,
            auto_update: false,
            host_actions: vec![
                "check".into(),
                "prereleases".into(),
                "auto_update".into(),
                "install".into(),
            ],
            checked_at: None,
            skipped_version: Some("3.2.3".to_owned()),
            interactive: true,
            remote_request: None,
            update_hold: None,
            rolled_back_from: None,
        };
        assert_eq!(
            serde_json::to_value(state).unwrap(),
            serde_json::json!({
                "phase": "available",
                "latest": "3.2.3",
                "channel": "test",
                "prereleases": true,
                "autoUpdate": false,
                "hostActions": ["check", "prereleases", "auto_update", "install"],
                "checkedAt": null,
                "skippedVersion": "3.2.3",
                "interactive": true,
                "remoteRequest": null,
            })
        );
    }

    #[test]
    fn local_handoff_owns_gate_until_relaunch_and_only_the_target_consumes_the_offer() {
        let now = SystemTime::now();
        let mut state = state_with_manifest();
        let offer = check_record(&state, "3.1.1", now).unwrap();
        state.install = Some(LocalInstall::start("3.1.2".into(), now));
        state.phase = Phase::Error;
        let busy = AtomicBool::new(true);
        // Aborting a local attempt keeps the completed check verbatim.
        let before = status_for_publish(&state, "3.1.1", Some(offer.clone()), now).unwrap();
        assert!(settle(
            &mut state,
            &busy,
            None,
            Settlement::Failed("install_failed"),
            now
        ));
        assert_eq!(overlay_status(before, &state).phase, UpdateStatusPhase::Available);
        assert!(state.install.is_none());
        let mut install = LocalInstall::start("3.1.2".into(), now);
        install.handoff(now);
        state.install = Some(install);
        busy.store(true, Ordering::SeqCst);
        assert!(!settle(&mut state, &busy, None, Settlement::Completed, now));
        assert!(busy.load(Ordering::SeqCst));
        let handoff = overlay_status(offer, &state);
        state.install = None;
        state.phase = Phase::Idle;
        for (version, still_offered) in [("3.1.2", false), ("3.1.1", true)] {
            let record = overlay_status(
                status_for_publish(&state, version, Some(handoff.clone()), now).unwrap(),
                &state,
            );
            assert_eq!(record.current, version);
            assert_eq!(record.has_update, still_offered);
            assert_eq!(record.checked_at, handoff.checked_at);
            assert!(record.install.is_none());
        }
    }

    #[test]
    fn check_results_produce_their_record_and_other_phases_publish_nothing() {
        for phase in [
            Phase::Idle,
            Phase::Checking,
            Phase::Current,
            Phase::Available,
            Phase::Downloading,
            Phase::Installing,
            Phase::Installed,
            Phase::Disabled,
            Phase::Error,
        ] {
            let state = State {
                install: None,
                control_request: None,
                active_request: None,
                update_hold: None,
                rolled_back_from: None,
                phase,
                latest: Some("3.2.3".to_owned()),
                channel: Channel::Test,
                manifest: None,
                availability_interactive: false,
                auto_update: false,
                remote_request: None,
            };
            let expected = match phase {
                Phase::Current => Some(UpdateStatusPhase::Current),
                Phase::Available => Some(UpdateStatusPhase::Available),
                Phase::Disabled => Some(UpdateStatusPhase::Disabled),
                Phase::Error => Some(UpdateStatusPhase::Error),
                Phase::Idle | Phase::Checking | Phase::Downloading | Phase::Installing | Phase::Installed => None,
            };
            assert_eq!(
                check_record(&state, "3.2.2", SystemTime::now()).map(|record| record.phase),
                expected,
                "{phase:?}"
            );
        }
    }

    #[test]
    fn policy_changes_without_a_completed_check_do_not_fabricate_status() {
        let state = State {
            install: None,
            control_request: None,
            active_request: None,
            update_hold: None,
            rolled_back_from: None,
            phase: Phase::Idle,
            latest: None,
            channel: Channel::Stable,
            manifest: None,
            availability_interactive: false,
            auto_update: false,
            remote_request: None,
        };
        assert!(status_for_publish(&state, "3.2.2", None, SystemTime::UNIX_EPOCH).is_none());
    }

    #[test]
    fn completed_remote_check_replaces_the_ordinary_result_and_preserves_remote_state() {
        let previous = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.2",
            Some("3.2.3".to_owned()),
            Channel::Test,
            SystemTime::UNIX_EPOCH,
        );
        let remote = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000000",
            "3.2.4",
            RemoteRequestPhase::Failed,
            None,
            Some("target_mismatch".to_owned()),
            SystemTime::UNIX_EPOCH,
        );
        let mut state = State {
            install: None,
            control_request: None,
            active_request: None,
            update_hold: None,
            rolled_back_from: None,
            phase: Phase::Error,
            latest: Some("3.2.4".to_owned()),
            channel: Channel::Stable,
            manifest: None,
            availability_interactive: true,
            auto_update: false,
            remote_request: Some(remote.clone()),
        };

        let published = status_for_publish(&state, "3.2.2", Some(previous.clone()), SystemTime::UNIX_EPOCH)
            .unwrap()
            .with_remote(true, state.remote_request.clone())
            .with_auto_update(Some(state.auto_update))
            .with_control(state.control_request.clone());
        assert_eq!(published.phase, UpdateStatusPhase::Error);
        assert_eq!(published.channel, Channel::Stable);
        assert_eq!(published.latest, None);
        assert_eq!(published.remote_request, Some(remote));

        state.phase = Phase::Checking;
        assert_eq!(
            status_for_publish(&state, "3.2.2", Some(previous.clone()), SystemTime::UNIX_EPOCH,),
            Some(previous),
            "in-flight phases keep the last completed ordinary result"
        );
    }

    #[test]
    fn remote_explicit_check_preserves_a_saved_skip_without_rewriting_it() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("update-skipped.json");
        persist_skipped_version(&path, "3.2.3").unwrap();

        assert_eq!(
            serde_json::from_slice::<String>(&std::fs::read(path).unwrap()).unwrap(),
            "3.2.3",
            "an explicit panel check must not mutate the global skip preference"
        );
    }

    #[test]
    fn remote_download_progress_never_regresses_across_source_retries() {
        let current = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000000",
            "3.2.4",
            RemoteRequestPhase::Downloading,
            Some(42),
            None,
            SystemTime::UNIX_EPOCH,
        );

        assert!(!should_publish_download_progress(
            Some(&current),
            &current.request_id,
            0
        ));
        assert!(!should_publish_download_progress(
            Some(&current),
            &current.request_id,
            42
        ));
        assert!(should_publish_download_progress(
            Some(&current),
            &current.request_id,
            43
        ));
    }

    #[test]
    fn duplicate_nudges_cannot_turn_the_active_request_into_a_busy_failure() {
        let request = DesktopUpdateRequest::parse(
            serde_json::to_string(&serde_json::json!({
                "schema_version": 1,
                "request_id": "00000000-0000-4000-8000-000000000000",
                "target": "3.2.4",
                "state": "pending",
                "created_at": "1970-01-01T00:01:40Z",
                "expires_at": "1970-01-01T00:02:40Z",
            }))
            .unwrap()
            .as_bytes(),
            SystemTime::UNIX_EPOCH + Duration::from_secs(100),
        )
        .unwrap();
        let mut state = State {
            install: None,
            control_request: None,
            active_request: None,
            update_hold: None,
            rolled_back_from: None,
            phase: Phase::Idle,
            latest: None,
            channel: Channel::Stable,
            manifest: None,
            availability_interactive: false,
            auto_update: false,
            remote_request: None,
        };
        let busy = AtomicBool::new(false);

        assert_eq!(
            claim_remote_request(
                &mut state,
                &busy,
                &request,
                SystemTime::UNIX_EPOCH + Duration::from_secs(101),
            ),
            RemoteRequestStart::Started
        );
        assert!(busy.load(Ordering::SeqCst));
        assert_eq!(
            claim_remote_request(
                &mut state,
                &busy,
                &request,
                SystemTime::UNIX_EPOCH + Duration::from_secs(102),
            ),
            RemoteRequestStart::AlreadyHandled
        );
        assert_eq!(
            state.remote_request.as_ref().map(|status| status.phase),
            Some(RemoteRequestPhase::Requested)
        );
    }

    #[test]
    fn remote_transitions_preserve_terminal_and_newer_receipts() {
        let request_id = "00000000-0000-4000-8000-000000000000";
        let receipt = |id, phase| RemoteRequestStatus::new(id, "3.2.4", phase, None, None, SystemTime::UNIX_EPOCH);

        for phase in [
            RemoteRequestPhase::Requested,
            RemoteRequestPhase::Acknowledged,
            RemoteRequestPhase::Checking,
            RemoteRequestPhase::AwaitingHost,
            RemoteRequestPhase::Downloading,
            RemoteRequestPhase::Installing,
            RemoteRequestPhase::Restarting,
        ] {
            let current = receipt(request_id, phase);
            assert!(remote_request_can_transition(Some(&current), request_id, "3.2.4"));
        }
        for phase in [
            RemoteRequestPhase::Completed,
            RemoteRequestPhase::Failed,
            RemoteRequestPhase::Declined,
            RemoteRequestPhase::Expired,
        ] {
            let current = receipt(request_id, phase);
            assert!(!remote_request_can_transition(Some(&current), request_id, "3.2.4"));
        }
        assert!(!remote_request_can_transition(None, request_id, "3.2.4"));
        assert!(!remote_request_can_transition(
            Some(&receipt(
                "11111111-1111-4111-8111-111111111111",
                RemoteRequestPhase::Requested,
            )),
            request_id,
            "3.2.4",
        ));
    }

    #[test]
    fn remote_expiry_is_order_independent_for_poll_and_timer() {
        let request_id = "00000000-0000-4000-8000-000000000000";
        let target = "3.2.4";

        for (first, second) in [("poll", "timer"), ("timer", "poll")] {
            let mut state = state_with_remote_request(request_id, target, RemoteRequestPhase::AwaitingHost);
            let busy = AtomicBool::new(true);

            assert!(
                expire_awaiting_remote_request(
                    &mut state,
                    &busy,
                    request_id,
                    target,
                    SystemTime::UNIX_EPOCH + Duration::from_secs(1),
                ),
                "{first} wins the expiry race",
            );
            let expired = state.remote_request.clone();
            assert!(!busy.load(Ordering::SeqCst));
            assert!(
                !expire_awaiting_remote_request(
                    &mut state,
                    &busy,
                    request_id,
                    target,
                    SystemTime::UNIX_EPOCH + Duration::from_secs(2),
                ),
                "{second} observes the terminal receipt",
            );
            assert_eq!(state.remote_request, expired);
            assert!(!busy.load(Ordering::SeqCst));
        }
    }

    #[test]
    fn remote_expiry_preserves_every_terminal_receipt_and_its_gate() {
        let request_id = "00000000-0000-4000-8000-000000000000";
        let target = "3.2.4";

        for phase in [
            RemoteRequestPhase::Completed,
            RemoteRequestPhase::Failed,
            RemoteRequestPhase::Declined,
            RemoteRequestPhase::Expired,
        ] {
            let mut state = state_with_remote_request(request_id, target, phase);
            let before = state.remote_request.clone();
            let busy = AtomicBool::new(true);

            assert!(!expire_awaiting_remote_request(
                &mut state,
                &busy,
                request_id,
                target,
                SystemTime::UNIX_EPOCH + Duration::from_secs(1),
            ));
            assert_eq!(state.remote_request, before, "{phase:?}");
            assert!(busy.load(Ordering::SeqCst), "{phase:?}");
        }
    }

    #[test]
    fn remote_expiry_does_not_release_an_active_update_gate() {
        let request_id = "00000000-0000-4000-8000-000000000000";
        let target = "3.2.4";

        for phase in [
            RemoteRequestPhase::Requested,
            RemoteRequestPhase::Acknowledged,
            RemoteRequestPhase::Checking,
            RemoteRequestPhase::Downloading,
            RemoteRequestPhase::Installing,
            RemoteRequestPhase::Restarting,
        ] {
            let mut state = state_with_remote_request(request_id, target, phase);
            let before = state.remote_request.clone();
            let busy = AtomicBool::new(true);

            assert!(!expire_awaiting_remote_request(
                &mut state,
                &busy,
                request_id,
                target,
                SystemTime::UNIX_EPOCH + Duration::from_secs(1),
            ));
            assert_eq!(state.remote_request, before, "{phase:?}");
            assert!(busy.load(Ordering::SeqCst), "{phase:?}");
        }
    }

    #[test]
    fn stale_remote_expiry_cannot_mutate_a_newer_request_or_gate() {
        let current_request_id = "11111111-1111-4111-8111-111111111111";
        let current_target = "3.2.5";
        let mut state = state_with_remote_request(current_request_id, current_target, RemoteRequestPhase::AwaitingHost);
        let before = state.remote_request.clone();
        let busy = AtomicBool::new(true);

        for (request_id, target) in [
            ("00000000-0000-4000-8000-000000000000", "3.2.4"),
            (current_request_id, "3.2.4"),
        ] {
            assert!(!expire_awaiting_remote_request(
                &mut state,
                &busy,
                request_id,
                target,
                SystemTime::UNIX_EPOCH + Duration::from_secs(1),
            ));
            assert_eq!(state.remote_request, before);
            assert!(busy.load(Ordering::SeqCst));
        }
    }

    #[test]
    fn remote_install_failures_end_every_native_progress_phase() {
        for phase in [
            Phase::Idle,
            Phase::Checking,
            Phase::Current,
            Phase::Available,
            Phase::Downloading,
            Phase::Installing,
            Phase::Installed,
            Phase::Disabled,
            Phase::Error,
        ] {
            assert_eq!(
                native_update_needs_remote_failure(phase),
                matches!(phase, Phase::Downloading | Phase::Installing),
                "{phase:?}",
            );
        }
    }

    #[test]
    fn remote_target_must_equal_the_fresh_current_channel_result() {
        assert_eq!(validate_remote_target("3.2.4", "3.2.4"), Ok(()));
        assert_eq!(validate_remote_target("3.2.5", "3.2.4"), Err("target_mismatch"));
    }

    #[test]
    fn remote_request_gate_rejects_replacement_and_expiry() {
        let created = SystemTime::UNIX_EPOCH + Duration::from_secs(100);
        let expires = created + Duration::from_secs(60);
        let request = DesktopUpdateRequest::parse(
            serde_json::to_string(&serde_json::json!({
                "schema_version": 1,
                "request_id": "00000000-0000-4000-8000-000000000000",
                "target": "3.2.4",
                "state": "pending",
                "created_at": "1970-01-01T00:01:40Z",
                "expires_at": "1970-01-01T00:02:40Z",
            }))
            .unwrap()
            .as_bytes(),
            created,
        )
        .unwrap();
        let context = RemoteInstallContext {
            request_id: request.request_id.clone(),
            target: request.target.clone(),
        };

        assert_eq!(validate_remote_request_gate(&request, &context, created), Ok(()));
        assert_eq!(
            validate_remote_request_gate(
                &request,
                &RemoteInstallContext {
                    request_id: "11111111-1111-4111-8111-111111111111".to_owned(),
                    target: context.target.clone(),
                },
                created,
            ),
            Err(RemoteRequestGateError::Mismatch)
        );
        assert_eq!(
            validate_remote_request_gate(&request, &context, expires),
            Err(RemoteRequestGateError::Expired)
        );
    }

    #[test]
    fn startup_reconciliation_settles_every_persisted_remote_phase() {
        let request = |phase| {
            RemoteRequestStatus::new(
                "00000000-0000-4000-8000-000000000000",
                "3.2.4",
                phase,
                None,
                None,
                SystemTime::UNIX_EPOCH,
            )
        };
        for (phase, expected) in [
            (RemoteRequestPhase::Requested, Some(Settlement::ShellInterrupted)),
            (RemoteRequestPhase::Acknowledged, Some(Settlement::ShellInterrupted)),
            (RemoteRequestPhase::Checking, Some(Settlement::ShellInterrupted)),
            (RemoteRequestPhase::AwaitingHost, Some(Settlement::ShellInterrupted)),
            (RemoteRequestPhase::Downloading, Some(Settlement::ShellInterrupted)),
            (RemoteRequestPhase::Installing, Some(Settlement::ShellInterrupted)),
            // Requirement 4: Restarting matching current version stays Restarting until Ready.
            (RemoteRequestPhase::Restarting, None),
            (RemoteRequestPhase::Completed, None),
            (RemoteRequestPhase::Failed, None),
            (RemoteRequestPhase::Declined, None),
            (RemoteRequestPhase::Expired, None),
        ] {
            assert_eq!(
                startup_remote_request_outcome(&request(phase), "3.2.4"),
                expected,
                "{phase:?}",
            );
            let receipt = request(phase);
            let mut state = state_with_remote_request(&receipt.request_id, &receipt.target, phase);
            let busy = AtomicBool::new(true);
            if let Some(outcome) = startup_remote_request_outcome(&receipt, "3.2.4") {
                assert!(settle(
                    &mut state,
                    &busy,
                    Some(&RemoteInstallContext {
                        request_id: receipt.request_id,
                        target: receipt.target,
                    }),
                    outcome,
                    SystemTime::now()
                ));
                assert!(!busy.load(Ordering::SeqCst));
                assert_eq!(state.remote_request.as_ref().unwrap().phase, outcome.receipt().0);
            } else {
                assert_eq!(state.remote_request, Some(receipt));
                assert!(busy.load(Ordering::SeqCst));
            }
        }
    }

    #[test]
    fn restart_receipt_fails_when_the_new_shell_version_does_not_match() {
        let request = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000000",
            "3.2.4",
            RemoteRequestPhase::Restarting,
            None,
            None,
            SystemTime::UNIX_EPOCH,
        );
        assert_eq!(
            startup_remote_request_outcome(&request, "3.2.3"),
            Some(Settlement::RestartVersionMismatch)
        );
    }

    #[test]
    fn req4_remote_request_completes_only_after_bootstrap_ready() {
        let restarting = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000000",
            "3.2.4",
            RemoteRequestPhase::Restarting,
            None,
            None,
            SystemTime::UNIX_EPOCH,
        );
        assert_eq!(startup_remote_request_outcome(&restarting, "3.2.4"), None);
        let mut state = state_with_remote_request(
            &restarting.request_id,
            &restarting.target,
            RemoteRequestPhase::Restarting,
        );
        let busy = AtomicBool::new(true);
        assert!(settle(
            &mut state,
            &busy,
            Some(&RemoteInstallContext {
                request_id: restarting.request_id.clone(),
                target: restarting.target.clone(),
            }),
            Settlement::Completed,
            SystemTime::now(),
        ));
        assert!(!busy.load(Ordering::SeqCst));
        assert_eq!(
            state.remote_request.as_ref().unwrap().phase,
            RemoteRequestPhase::Completed
        );
    }

    #[test]
    fn finding_b_and_finding6_ready_promotes_startup_failed_to_completed_and_cleanup_skips_active_install() {
        // Finding B: after a failed start settled startup_failed, a later Ready on the target version becomes Completed.
        let mut state = state_with_remote_request("req-1", "3.2.4", RemoteRequestPhase::Restarting);
        let busy = AtomicBool::new(true);
        assert!(settle(
            &mut state,
            &busy,
            Some(&RemoteInstallContext {
                request_id: "req-1".into(),
                target: "3.2.4".into(),
            }),
            Settlement::Failed("startup_failed"),
            SystemTime::now(),
        ));
        assert!(!busy.load(Ordering::SeqCst));
        assert_eq!(state.remote_request.as_ref().unwrap().phase, RemoteRequestPhase::Failed);
        // Earlier startup_failed receipt can be updated to rolled_back when a later manual retry rolls back.
        let mut rolled_state = State {
            remote_request: state.remote_request.clone(),
            ..state_with_remote_request("req-1", "3.2.4", RemoteRequestPhase::Failed)
        };
        assert!(promote_startup_failed_remote(
            &mut rolled_state,
            "3.2.4",
            RemoteRequestPhase::Failed,
            Some("rolled_back"),
            SystemTime::now(),
        ));
        let rolled = rolled_state.remote_request.as_ref().unwrap();
        assert_eq!(rolled.phase, RemoteRequestPhase::Failed);
        assert_eq!(rolled.error_code.as_deref(), Some("rolled_back"));

        assert!(promote_startup_failed_remote(
            &mut state,
            "3.2.4",
            RemoteRequestPhase::Completed,
            None,
            SystemTime::now(),
        ));
        let completed = state.remote_request.as_ref().unwrap();
        assert_eq!(completed.phase, RemoteRequestPhase::Completed);
        assert_eq!(completed.error_code, None);

        // Other error codes or non-matching targets are NEVER promoted.
        for (target, code) in [
            ("3.2.4", "rolled_back"),
            ("3.2.4", "install_failed"),
            ("3.2.5", "startup_failed"),
        ] {
            let mut s = state_with_remote_request("req-2", target, RemoteRequestPhase::Failed);
            s.remote_request.as_mut().unwrap().error_code = Some(code.into());
            assert!(
                !promote_startup_failed_remote(&mut s, "3.2.4", RemoteRequestPhase::Completed, None, SystemTime::now()),
                "must not promote {target}/{code}"
            );
            assert!(
                !promote_startup_failed_remote(
                    &mut s,
                    "3.2.4",
                    RemoteRequestPhase::Failed,
                    Some("rolled_back"),
                    SystemTime::now(),
                ),
                "must not promote {target}/{code} to rolled_back"
            );
            assert_eq!(s.remote_request.as_ref().unwrap().phase, RemoteRequestPhase::Failed);
        }

        // Finding 6: active install phases block ready-time cleanup of `.avibe-update-*` / backup.
        for active_phase in [Phase::Downloading, Phase::Installing, Phase::Installed] {
            state.phase = active_phase;
            assert!(is_installing_update(&state), "{active_phase:?}");
        }
        state.phase = Phase::Idle;
        state.install = None;
        assert!(!is_installing_update(&state));
        state.install = Some(LocalInstall::start("3.2.5".into(), SystemTime::now()));
        assert!(is_installing_update(&state));
    }

    #[test]
    fn restored_old_version_defers_rolled_back_receipt_until_ready() {
        use avibe_runtime_host::update_rollback::{UpdateRollbackRecord, UpdateRollbackState};

        let restarting = RemoteRequestStatus::new(
            "req-rb",
            "3.2.5",
            RemoteRequestPhase::Restarting,
            None,
            None,
            SystemTime::UNIX_EPOCH,
        );
        let swapping = UpdateRollbackRecord::pending("3.2.4", "3.2.5", None).transition(UpdateRollbackState::Swapping);
        // Without a matching rollback record, starting 3.2.4 while Restarting 3.2.5 is a version mismatch.
        assert_eq!(
            startup_remote_request_outcome_with_rollback(&restarting, "3.2.4", None),
            Some(Settlement::RestartVersionMismatch)
        );
        // With Swapping(3.2.4 -> 3.2.5), starting 3.2.4 leaves Restarting pending until Ready.
        assert_eq!(
            startup_remote_request_outcome_with_rollback(&restarting, "3.2.4", Some(&swapping)),
            None
        );
        // Starting 3.2.5 (e.g. R4/R5 failed and helper relaunched B) leaves Restarting pending too.
        assert_eq!(
            startup_remote_request_outcome_with_rollback(&restarting, "3.2.5", Some(&swapping)),
            None
        );
        // A different target or pending_verification record does not suppress RestartVersionMismatch.
        let pending = UpdateRollbackRecord::pending("3.2.4", "3.2.5", None);
        assert_eq!(
            startup_remote_request_outcome_with_rollback(&restarting, "3.2.4", Some(&pending)),
            Some(Settlement::RestartVersionMismatch)
        );
        // Only the restored version's matching target settles rolled_back; unrelated target does not.
        assert!(rollback_matches_restored_version(&swapping, "3.2.4", "3.2.5"));
        assert!(!rollback_matches_restored_version(&swapping, "3.2.5", "3.2.5"));
        assert!(!rollback_matches_restored_version(&swapping, "3.2.4", "3.2.6"));
    }

    fn pending_request(id: &str, target: &str, created: u64, ttl: u64) -> DesktopUpdateRequest {
        let timestamp = |seconds| format!("1970-01-01T00:{:02}:{:02}Z", seconds / 60, seconds % 60);
        DesktopUpdateRequest::parse(
            &serde_json::to_vec(&serde_json::json!({
                "schema_version": 1, "request_id": id, "target": target, "state": "pending",
                "created_at": timestamp(created), "expires_at": timestamp(created + ttl),
            }))
            .unwrap(),
            SystemTime::UNIX_EPOCH + Duration::from_secs(created),
        )
        .unwrap()
    }

    #[test]
    fn competing_request_settles_expired_owner_before_claiming_with_delayed_timer() {
        let old = pending_request("00000000-0000-4000-8000-000000000000", "3.2.4", 100, 60);
        let new = pending_request("11111111-1111-4111-8111-111111111111", "3.2.5", 150, 60);
        let mut state = state_with_remote_request(&old.request_id, &old.target, RemoteRequestPhase::AwaitingHost);
        state.active_request = Some(old.clone());
        let busy = AtomicBool::new(true);
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(161);

        assert_eq!(
            claim_remote_request(&mut state, &busy, &new, now),
            RemoteRequestStart::Started
        );
        assert!(busy.load(Ordering::SeqCst));
        assert_eq!(state.active_request.as_ref(), Some(&new));
        let receipt = state.remote_request.clone();
        assert_eq!(receipt.as_ref().unwrap().request_id, new.request_id);
        assert_eq!(receipt.as_ref().unwrap().phase, RemoteRequestPhase::Requested);
        // The old timer fires only after the new request owns both resources.
        assert!(!expire_awaiting_remote_request(
            &mut state,
            &busy,
            &old.request_id,
            &old.target,
            now
        ));
        assert_eq!(state.remote_request, receipt);
        assert!(busy.load(Ordering::SeqCst));
    }

    #[test]
    fn busy_rejection_preserves_receipt_and_gate_in_every_inflight_phase() {
        let old = pending_request("00000000-0000-4000-8000-000000000000", "3.2.4", 100, 60);
        let new = pending_request("11111111-1111-4111-8111-111111111111", "3.2.5", 150, 60);
        for phase in [
            RemoteRequestPhase::Requested,
            RemoteRequestPhase::Acknowledged,
            RemoteRequestPhase::Checking,
            RemoteRequestPhase::AwaitingHost,
            RemoteRequestPhase::Downloading,
            RemoteRequestPhase::Installing,
            RemoteRequestPhase::Restarting,
        ] {
            let mut state = state_with_remote_request(&old.request_id, &old.target, phase);
            state.active_request = Some(old.clone());
            let busy = AtomicBool::new(true);
            // Prompt expiry is replaceable; a running worker remains the owner
            // even when the mailbox deadline passes.
            let now = SystemTime::UNIX_EPOCH
                + Duration::from_secs(if phase == RemoteRequestPhase::AwaitingHost {
                    159
                } else {
                    161
                });
            let before = state.remote_request.clone();
            assert_eq!(
                claim_remote_request(&mut state, &busy, &new, now),
                RemoteRequestStart::Busy,
                "{phase:?}"
            );
            assert_eq!(state.remote_request, before, "{phase:?}");
            assert_eq!(state.active_request.as_ref(), Some(&old));
            assert!(busy.load(Ordering::SeqCst));
        }
    }

    #[test]
    fn settlement_releases_only_its_own_gate_exactly_once() {
        let id = "00000000-0000-4000-8000-000000000000";
        let target = "3.2.4";
        let context = RemoteInstallContext {
            request_id: id.to_owned(),
            target: target.to_owned(),
        };
        for outcome in [
            Settlement::Completed,
            Settlement::Failed("install_failed"),
            Settlement::Declined,
            Settlement::Expired,
            Settlement::ShellInterrupted,
            Settlement::RestartVersionMismatch,
        ] {
            let mut state = state_with_remote_request(id, target, RemoteRequestPhase::AwaitingHost);
            state.active_request = Some(pending_request(id, target, 100, 60));
            let busy = AtomicBool::new(true);
            let now = SystemTime::UNIX_EPOCH + Duration::from_secs(101);
            assert!(settle(&mut state, &busy, Some(&context), outcome, now));
            let receipt = state.remote_request.clone();
            assert_eq!(receipt.as_ref().unwrap().phase, outcome.receipt().0);
            assert_eq!(receipt.as_ref().unwrap().error_code.as_deref(), outcome.receipt().1);
            assert!(state.active_request.is_none());
            assert!(!busy.load(Ordering::SeqCst));
            // A later local check owns the gate; a duplicate settlement cannot release it.
            busy.store(true, Ordering::SeqCst);
            assert!(!settle(&mut state, &busy, Some(&context), outcome, now));
            assert!(busy.load(Ordering::SeqCst));
            assert_eq!(state.remote_request, receipt);
        }
    }

    #[test]
    fn stale_settlement_and_local_completion_cannot_release_remote_owner() {
        let id = "11111111-1111-4111-8111-111111111111";
        let target = "3.2.5";
        let mut state = state_with_remote_request(id, target, RemoteRequestPhase::AwaitingHost);
        let before = state.remote_request.clone();
        let busy = AtomicBool::new(true);
        for context in [
            None,
            Some(RemoteInstallContext {
                request_id: "00000000-0000-4000-8000-000000000000".into(),
                target: target.into(),
            }),
            Some(RemoteInstallContext {
                request_id: id.into(),
                target: "3.2.4".into(),
            }),
        ] {
            assert!(!settle(
                &mut state,
                &busy,
                context.as_ref(),
                Settlement::Failed("install_failed"),
                SystemTime::now()
            ));
            assert_eq!(state.remote_request, before);
            assert!(busy.load(Ordering::SeqCst));
        }
    }

    #[test]
    fn install_transition_and_prompt_settlement_are_mutually_exclusive() {
        let id = "00000000-0000-4000-8000-000000000000";
        let target = "3.2.4";
        let context = RemoteInstallContext {
            request_id: id.into(),
            target: target.into(),
        };
        let now = SystemTime::UNIX_EPOCH;
        for install_first in [true, false] {
            for outcome in [Settlement::Declined, Settlement::Expired] {
                let mut state = state_with_remote_request(id, target, RemoteRequestPhase::AwaitingHost);
                let busy = AtomicBool::new(true);
                let end_prompt = |state: &mut State| match outcome {
                    Settlement::Expired => expire_awaiting_remote_request(state, &busy, id, target, now),
                    _ => settle(state, &busy, Some(&context), outcome, now),
                };
                if install_first {
                    assert!(begin_remote_download(&mut state, &context, now));
                    assert!(!begin_remote_download(&mut state, &context, now));
                    assert!(!end_prompt(&mut state));
                    assert_eq!(
                        state.remote_request.as_ref().unwrap().phase,
                        RemoteRequestPhase::Downloading
                    );
                    assert!(busy.load(Ordering::SeqCst));
                } else {
                    assert!(end_prompt(&mut state));
                    assert!(!begin_remote_download(&mut state, &context, now));
                    assert!(!busy.load(Ordering::SeqCst));
                }
            }
        }
    }

    #[test]
    fn request_file_revalidation_ignores_unrelated_pending_and_expired_files() {
        let owned = pending_request("00000000-0000-4000-8000-000000000000", "3.2.4", 100, 60);
        let context = RemoteInstallContext {
            request_id: owned.request_id.clone(),
            target: owned.target.clone(),
        };
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("request.json");
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(101);
        for (id, target) in [
            ("11111111-1111-4111-8111-111111111111", "3.2.4"),
            (owned.request_id.as_str(), "3.2.5"),
        ] {
            for phase in ["pending", "expired"] {
                fs::write(
                    &path,
                    serde_json::to_vec(&serde_json::json!({
                        "schema_version": 1, "request_id": id, "target": target, "state": phase,
                        "created_at": owned.created_at, "expires_at": owned.expires_at,
                    }))
                    .unwrap(),
                )
                .unwrap();
                assert_eq!(validate_owned_request_file(&path, &owned, &context, now), Ok(()));
                assert_eq!(
                    validate_owned_request_file(&path, &owned, &context, now + Duration::from_secs(60)),
                    Err(RemoteRequestGateError::Expired)
                );
            }
        }
        fs::write(
            &path,
            serde_json::to_vec(&serde_json::json!({
                "schema_version": 1, "request_id": owned.request_id, "target": owned.target, "state": "expired",
                "created_at": owned.created_at, "expires_at": owned.expires_at,
            }))
            .unwrap(),
        )
        .unwrap();
        assert_eq!(
            validate_owned_request_file(&path, &owned, &context, now),
            Err(RemoteRequestGateError::Expired)
        );
    }

    #[test]
    fn every_native_update_state_has_localized_copy() {
        for locale in ["en", "zh"] {
            let c = super::super::native_catalog_for_locales([locale.to_owned()]).updater;
            for phase in [
                Phase::Idle,
                Phase::Checking,
                Phase::Current,
                Phase::Available,
                Phase::Downloading,
                Phase::Installing,
                Phase::Installed,
                Phase::Disabled,
                Phase::Error,
            ] {
                assert!(!label(phase, &c).is_empty());
            }
        }
    }

    #[tokio::test]
    async fn check_discovery_completes_while_hold_probe_stays_pending() {
        let (done_tx, done_rx) = tokio::sync::oneshot::channel();
        run_check_with_background_hold(std::future::pending::<()>(), async move {
            let _ = done_tx.send(());
        });
        tokio::time::timeout(Duration::from_millis(500), done_rx)
            .await
            .expect("discovery must not wait on a pending hold probe")
            .expect("discovery task dropped");
    }

    #[test]
    fn rolled_back_version_is_blocked_only_for_automatic_discovery() {
        use avibe_runtime_host::update_rollback::{UpdateRollbackRecord, UpdateRollbackState};

        let rolled_back = UpdateRollbackRecord::pending("3.2.15-rc.17", "3.2.15-rc.18", None)
            .transition(UpdateRollbackState::RolledBack);
        // Automatic discovery suppresses the exact failed version so it is never offered unasked.
        assert!(version_blocked_by_rollback(
            Discovery::Automatic,
            "3.2.15-rc.18",
            "3.2.15-rc.17",
            Some(&rolled_back)
        ));
        // An explicit check by the user (and a named remote request) still offers the failed version.
        assert!(!version_blocked_by_rollback(
            Discovery::Explicit,
            "3.2.15-rc.18",
            "3.2.15-rc.17",
            Some(&rolled_back)
        ));
        assert!(!version_blocked_by_rollback(
            Discovery::Requested("3.2.15-rc.18"),
            "3.2.15-rc.18",
            "3.2.15-rc.17",
            Some(&rolled_back)
        ));
        // Newer releases, unrelated running versions, and missing records are never blocked.
        assert!(!version_blocked_by_rollback(
            Discovery::Automatic,
            "3.2.15-rc.19",
            "3.2.15-rc.17",
            Some(&rolled_back)
        ));
        assert!(!version_blocked_by_rollback(
            Discovery::Automatic,
            "3.2.15-rc.18",
            "3.2.15-rc.16",
            Some(&rolled_back)
        ));
        assert!(!version_blocked_by_rollback(
            Discovery::Automatic,
            "3.2.15-rc.18",
            "3.2.15-rc.17",
            None
        ));

        // Rolled-back notice serializes only when set so non-rollback payloads stay unchanged.
        let state = DesktopUpdateState {
            phase: Phase::Current,
            latest: None,
            channel: Channel::Test,
            prereleases: true,
            auto_update: false,
            host_actions: vec!["check".into()],
            checked_at: None,
            skipped_version: Some("3.2.15-rc.18".into()),
            interactive: false,
            remote_request: None,
            update_hold: None,
            rolled_back_from: Some("3.2.15-rc.18".into()),
        };
        assert_eq!(serde_json::to_value(state).unwrap()["rolledBackFrom"], "3.2.15-rc.18");
    }

    #[cfg(any(target_os = "macos", target_os = "windows"))]
    #[test]
    fn install_fs_lock_serializes_ready_cleanup_and_rollback_dismiss() {
        use avibe_runtime_host::update_rollback::{
            UpdateRollbackRecord, UpdateRollbackState, UpdateRollbackStore, UPDATE_ROLLBACK_FILE,
        };

        let root = tempfile::tempdir().unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        let rec = UpdateRollbackRecord::pending("3.2.15-rc.17", "3.2.15-rc.18", None)
            .transition(UpdateRollbackState::RolledBack);
        store.write(&rec).unwrap();

        let guard = crate::update_install::install_fs_lock()
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        assert!(crate::update_install::install_fs_lock().try_lock().is_err());
        assert!(!mark_rollback_notified_if_unlocked(&store, "3.2.15-rc.17"));
        assert_eq!(store.read().unwrap().unwrap().notified_at, None);
        drop(guard);

        assert!(crate::update_install::install_fs_lock().try_lock().is_ok());
        assert!(mark_rollback_notified_if_unlocked(&store, "3.2.15-rc.17"));
        assert!(store.read().unwrap().unwrap().notified_at.is_some());
    }

    #[test]
    fn startup_publish_reconciles_remote_update_newer_offer_and_way_back() {
        let checked_at = SystemTime::UNIX_EPOCH + Duration::from_secs(1_798_232_913);
        let completed_at = SystemTime::UNIX_EPOCH + Duration::from_secs(1_798_232_974);
        let idle_state = |remote_request| State {
            phase: Phase::Idle,
            latest: None,
            channel: Channel::Test,
            manifest: None,
            availability_interactive: false,
            auto_update: false,
            install: None,
            remote_request,
            active_request: None,
            control_request: None,
            update_hold: None,
            rolled_back_from: None,
        };

        // 1. Page-driven update (no LocalInstall) from rc.24 to rc.25: new rc.25 App updates
        //    `current`, clears the consumed rc.25 offer, and keeps the completed remote receipt.
        let completed = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000025",
            "3.2.15-rc.25",
            RemoteRequestPhase::Completed,
            None,
            None,
            completed_at,
        );
        let stale_rc24 = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.15-rc.24",
            Some("3.2.15-rc.25".to_owned()),
            Channel::Test,
            checked_at,
        )
        .with_remote(true, Some(completed.clone()));
        let state = idle_state(Some(completed.clone()));
        let published = overlay_status(
            status_for_publish(&state, "3.2.15-rc.25", Some(stale_rc24.clone()), completed_at).unwrap(),
            &state,
        );
        assert_eq!(published.current, "3.2.15-rc.25");
        assert_eq!(published.phase, UpdateStatusPhase::Current);
        assert!(!published.has_update);
        assert_eq!(published.checked_at, stale_rc24.checked_at);
        assert_eq!(published.remote_request, Some(completed));

        // 2. A newer offer (rc.26) stays Available when the running App is rc.25.
        let newer = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.15-rc.24",
            Some("3.2.15-rc.26".to_owned()),
            Channel::Test,
            checked_at,
        );
        let state_none = idle_state(None);
        let published_newer = overlay_status(
            status_for_publish(&state_none, "3.2.15-rc.25", Some(newer), completed_at).unwrap(),
            &state_none,
        );
        assert_eq!(published_newer.current, "3.2.15-rc.25");
        assert_eq!(published_newer.phase, UpdateStatusPhase::Available);
        assert!(published_newer.has_update);
        assert_eq!(published_newer.latest.as_deref(), Some("3.2.15-rc.26"));

        // 3. Way back: restored rc.24 replaces rc.25 in `current` and preserves rolled_back receipt.
        let rolled_back = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000025",
            "3.2.15-rc.25",
            RemoteRequestPhase::Failed,
            None,
            Some("rolled_back".to_owned()),
            completed_at,
        );
        let state_rolled_back = idle_state(Some(rolled_back.clone()));
        let published_way_back = overlay_status(
            status_for_publish(&state_rolled_back, "3.2.15-rc.24", Some(published), completed_at).unwrap(),
            &state_rolled_back,
        );
        assert_eq!(published_way_back.current, "3.2.15-rc.24");
        assert_eq!(published_way_back.phase, UpdateStatusPhase::Current);
        assert!(!published_way_back.has_update);
        assert_eq!(published_way_back.latest, None);
        assert_eq!(published_way_back.remote_request, Some(rolled_back));

        // 4. Unverified newly installed release (PendingVerification / Restarting) must NOT
        //    overwrite `current` before Ready, so rolling back to a pre-fix App leaves the
        //    pre-fix version in `update-status.json` even without a follow-up check.
        let pending_rb =
            avibe_runtime_host::update_rollback::UpdateRollbackRecord::pending("3.2.15-rc.26", "3.2.15-rc.27", None);
        let pre_fix_record = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.15-rc.26",
            Some("3.2.15-rc.27".to_owned()),
            Channel::Test,
            checked_at,
        );
        let restarting = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000027",
            "3.2.15-rc.27",
            RemoteRequestPhase::Restarting,
            None,
            None,
            completed_at,
        );
        let state_restarting = idle_state(Some(restarting));
        assert!(defer_current_reconciliation_until_ready(
            &state_restarting,
            "3.2.15-rc.27",
            Some(&pending_rb),
        ));
        assert!(defer_current_reconciliation_until_ready(
            &idle_state(None),
            "3.2.15-rc.27",
            Some(&pending_rb),
        ));
        let pre_ready = status_for_publish_reconciled(
            &state_restarting,
            "3.2.15-rc.27",
            Some(pre_fix_record.clone()),
            completed_at,
            true,
        )
        .unwrap();
        assert_eq!(
            pre_ready.current, "3.2.15-rc.26",
            "pre-Ready must keep previous current"
        );
        assert_eq!(pre_ready.phase, UpdateStatusPhase::Available);
        assert!(pre_ready.has_update);

        // Even when a startup check finishes (Phase::Current) before Ready, or when
        // macOS rollback transitions to Swapping, pre-Ready must still protect `current=A`.
        let mut checked_pre_ready_state = idle_state(None);
        checked_pre_ready_state.phase = Phase::Current;
        let swapping_rb = pending_rb
            .clone()
            .transition(avibe_runtime_host::update_rollback::UpdateRollbackState::Swapping);
        assert!(defer_current_reconciliation_until_ready(
            &checked_pre_ready_state,
            "3.2.15-rc.27",
            Some(&swapping_rb),
        ));
        let pre_ready_after_check = status_for_publish_reconciled(
            &checked_pre_ready_state,
            "3.2.15-rc.27",
            Some(pre_fix_record.clone()),
            completed_at,
            true,
        )
        .unwrap();
        assert_eq!(pre_ready_after_check.current, "3.2.15-rc.26");

        // Once bootstrap proves Ready, reconcile_persisted_record_on_ready updates `current`
        // while keeping the original `checked_at` (never re-dating to Ready time).
        let post_ready = reconcile_persisted_record_on_ready(
            &checked_pre_ready_state,
            "3.2.15-rc.27",
            Some(pre_fix_record.clone()),
            None,
        )
        .expect("stale current must reconcile on Ready");
        assert_eq!(post_ready.current, "3.2.15-rc.27");
        assert_eq!(post_ready.phase, UpdateStatusPhase::Current);
        assert!(!post_ready.has_update);
        assert_eq!(post_ready.checked_at, pre_ready.checked_at);

        // A later recovery Ready hours after a check must neither re-date nor rewrite.
        assert!(
            reconcile_persisted_record_on_ready(&checked_pre_ready_state, "3.2.15-rc.27", Some(post_ready), None)
                .is_none(),
            "already-reconciled status must not be re-dated or rewritten on later Ready"
        );

        // A real check (e.g. discovering a newer rc.28 offer) that finished before Ready is
        // preserved in memory with its own check time and published when Ready arrives.
        let pre_ready_offer_at = checked_at + Duration::from_secs(45);
        let pending_newer = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.15-rc.27",
            Some("3.2.15-rc.28".to_owned()),
            Channel::Test,
            pre_ready_offer_at,
        );
        let published_pending = reconcile_persisted_record_on_ready(
            &idle_state(None),
            "3.2.15-rc.27",
            Some(pre_fix_record.clone()),
            Some(pending_newer.clone()),
        )
        .expect("pending pre-Ready check must publish on Ready");
        assert_eq!(published_pending.current, "3.2.15-rc.27");
        assert_eq!(published_pending.phase, UpdateStatusPhase::Available);
        assert!(published_pending.has_update);
        assert_eq!(published_pending.latest.as_deref(), Some("3.2.15-rc.28"));
        assert_eq!(published_pending.checked_at, pending_newer.checked_at);

        // If init transiently missed reading update-status.json (state.remote_request == None),
        // Ready must preserve any persisted terminal receipt instead of wiping it with None.
        let completed_rc27 = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000027",
            "3.2.15-rc.27",
            RemoteRequestPhase::Completed,
            None,
            None,
            completed_at,
        );
        let persisted_completed = pre_fix_record.with_remote(true, Some(completed_rc27.clone()));
        let preserved =
            reconcile_persisted_record_on_ready(&idle_state(None), "3.2.15-rc.27", Some(persisted_completed), None)
                .expect("reconcile with recovered receipt");
        assert_eq!(preserved.current, "3.2.15-rc.27");
        assert_eq!(preserved.remote_request, Some(completed_rc27));

        // Restored old version (from_version == current, RolledBack) does NOT defer reconciliation.
        let rolled_back_rb =
            pending_rb.transition(avibe_runtime_host::update_rollback::UpdateRollbackState::RolledBack);
        assert!(!defer_current_reconciliation_until_ready(
            &idle_state(None),
            "3.2.15-rc.26",
            Some(&rolled_back_rb),
        ));
    }
}
