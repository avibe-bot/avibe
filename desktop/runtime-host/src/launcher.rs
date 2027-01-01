//! Starting the installed Avibe Runtime.
//!
//! Two rules shape this module:
//!
//! 1. The Runtime outlives normal shell lifecycle. Launched processes are
//!    detached and reaped; only a handover, an explicit Stop or Quit, or
//!    uninstall asks the Runtime's own CLI to stop it, and always scoped to one
//!    Runtime identity.
//! 2. No shell interpreter is involved. The executable is resolved to a real
//!    path and spawned directly, so no user-controlled string is ever parsed as
//!    a command line.

use std::env;
use std::ffi::{OsStr, OsString};
use std::fmt;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use serde::Deserialize;

use crate::bootstrap_log::BootstrapLog;
use crate::login_path::{login_shell_path, LoginPath};
use crate::origin::LoopbackOrigin;
use crate::private_runtime::{InstalledPrivateRuntime, PrivateRuntimeBundle, PrivateRuntimeError, PruneOutcome};
use crate::receipt::{ReceiptEvent, StartupReceiptStream};
use crate::status::BootstrapNoticeCode;
/// Environment variable that points the shell at a specific `vibe` executable.
///
/// Desktop applications inherit a minimal `PATH` when launched from Finder or
/// the Windows shell, which usually does not contain `~/.local/bin`; this is the
/// documented escape hatch when the search below cannot find an install.
pub const VIBE_PATH_ENV: &str = "AVIBE_DESKTOP_VIBE_PATH";

/// uv's supported override for the directory containing tool executables.
pub const UV_TOOL_BIN_DIR_ENV: &str = "UV_TOOL_BIN_DIR";

/// Marks the spawned Runtime as started by the desktop shell.
pub const DESKTOP_SHELL_ENV: &str = "AVIBE_DESKTOP_SHELL";

/// Opts a single automatic recovery `vibe start` into keeping a live
/// unresponsive UI server instead of killing and replacing it during a brief
/// outage. Omitted on Launch, Retry, terminal starts, and escalated recoveries.
pub const DESKTOP_KEEP_UNRESPONSIVE_UI_ENV: &str = "AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI";

/// Prevents the embedded Python environment from trying to update itself.
pub const DESKTOP_MANAGED_RUNTIME_ENV: &str = "AVIBE_DESKTOP_MANAGED_RUNTIME";

/// Identifies the app-private Runtime root to the Python process.
pub const DESKTOP_RUNTIME_ROOT_ENV: &str = "AVIBE_DESKTOP_RUNTIME_ROOT";

/// Identifies the bundled npm CLI that must be invoked through private Node.js.
pub const DESKTOP_NPM_CLI_ENV: &str = "AVIBE_DESKTOP_NPM_CLI";

/// Identifies the mutable root for app-private agent backends.
pub const DESKTOP_BACKENDS_ROOT_ENV: &str = "AVIBE_DESKTOP_BACKENDS_ROOT";

/// Identifies the installed Desktop app's bundled runtime resource directory
/// (inside `Avibe.app/Contents/Resources/runtime` on macOS or the Desktop
/// install directory on Windows) so plain `vibe stop` can verify whether the
/// managing Desktop app is still installed.
pub const DESKTOP_APP_BUNDLE_DIR_ENV: &str = "AVIBE_DESKTOP_APP_BUNDLE_DIR";

/// How the shell starts a Runtime.
///
/// `start` is idempotent: it brings up what is missing without stopping what is
/// running. `--no-open-browser` is what keeps a desktop launch from *also*
/// opening a system browser at the Workbench — plain `vibe start` honours
/// `config.ui.open_browser` and would leave the user with two windows onto the
/// same Runtime. The shell owns a WebView for exactly this purpose, so it always
/// opts out.
const START_ARGS: [&str; 2] = ["start", "--no-open-browser"];
const DESKTOP_START_ARGS: [&str; 3] = ["start", "--no-open-browser", "--desktop-receipt"];

/// Only the bundled CLI shares this interface. The shell has already validated
/// its environment override; Python consumes this attempt's explicit budget and
/// negotiated startup receipt version.
pub(crate) fn desktop_start_arguments(ready_timeout: Duration) -> Vec<String> {
    DESKTOP_START_ARGS
        .iter()
        .map(|arg| (*arg).to_owned())
        .chain([
            "--desktop-receipt-version".to_owned(),
            crate::receipt::MAX_RECEIPT_SCHEMA_VERSION.to_string(),
            "--desktop-ready-timeout".to_owned(),
            ready_timeout.as_secs_f64().to_string(),
        ])
        .collect()
}
/// Lets this start stop another desktop Runtime that serves this home. `vibe
/// start` refuses that handover without it.
const HAND_OVER_ARG: &str = "--hand-over";
const ENDPOINT_ARGS: [&str; 3] = ["desktop", "endpoint", "--json"];
const REMOVE_BACKENDS_ARGS: [&str; 2] = ["desktop", "remove-backends"];
/// How long one run of the endpoint helper may take before it is killed.
///
/// Sized for a *cold* first launch, not a warm one. The bundle has just been
/// extracted, so nothing in the runtime tree has been paged in or evaluated by
/// the system yet, and the interpreter pays for all of it on this first call.
/// Measured on an M-series Mac with the exact environment `RuntimeCommand::private`
/// builds: 15.8s and 18.4s on two independent cold extractions, 20.0s for the
/// x86_64 build under Rosetta, against 2.3-4.1s once the binaries are warm. A 10s
/// budget was therefore sized for the second launch and cut off the first one,
/// which reached the user as `runtime_discovery_failed` on every fresh install.
///
/// This is the last step on the cold path that still held a warm number --
/// readiness already allows 120s (`DEFAULT_READY_TIMEOUT`). Staying under that
/// keeps discovery from dominating the launch, while 3x the worst measurement
/// leaves room for slower hardware. Slower storage than that is what
/// `ENDPOINT_ATTEMPTS` is for.
const ENDPOINT_TIMEOUT: Duration = Duration::from_secs(60);

/// How many runs of the endpoint helper may time out before discovery fails.
///
/// No fixed budget fits every disk: an update on an IO-starved machine (#2316)
/// spent 50.7s on this call in one run and was killed at 60s in another, and
/// the window then showed a failure page while the previous Runtime kept
/// serving. A timeout alone cannot tell a cold tree from a hung helper, but a
/// second run can: what made the first one slow -- first reads, and the
/// system's first scan of each new executable -- is paid once and survives the
/// kill, while a hang repeats. So a timed-out run is run once more, and only a
/// second timeout counts as a failure. A helper that exits or answers badly
/// failed for a reason a repeat would not change, so it is never repeated.
///
/// `run_isolated_probe` in `core/install_integrity.py` applies the same rule
/// to the CLI's probes of a freshly installed tree.
const ENDPOINT_ATTEMPTS: u32 = 2;

/// How much of a helper's stderr the shell keeps: the bootstrap log's
/// diagnostic, and a lifecycle verb's closing JSON verdict.
const MAX_STDERR_TAIL_BYTES: usize = 4 * 1024;

/// How long the stderr reader is given to reach EOF once the helper is over.
///
/// A grandchild that inherited the pipe can hold it open after the child is
/// gone, and a diagnostic is worth waiting a moment for and nothing more.
const STDERR_DRAIN: Duration = Duration::from_secs(2);
const MAX_ENDPOINT_BYTES: u64 = 4096;
const MAX_CONFIG_HINT_BYTES: u64 = 2 * 1024 * 1024;
pub(crate) const AVIBE_HOME_ENV: &str = "AVIBE_HOME";
const AVIBE_HOME_DIRNAME: &str = ".avibe";
const LEGACY_HOME_DIRNAME: &str = ".vibe_remote";
const DEFAULT_UI_SETUP_PORT: u16 = 5123;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, thiserror::Error)]
pub enum LaunchError {
    #[error("installed Avibe Runtime not found")]
    ExecutableNotFound,
    #[error("failed to prepare the app-private Avibe Runtime")]
    RuntimeInstall,
    #[error("failed to remove the app-private Avibe Runtime")]
    RuntimeRemoval,
    #[error("failed to execute the Avibe desktop endpoint command")]
    EndpointSpawn(#[source] std::io::Error),
    #[error("Avibe desktop endpoint command timed out")]
    EndpointTimeout,
    #[error("Avibe desktop endpoint command failed")]
    EndpointExit,
    #[error("Avibe desktop endpoint descriptor is invalid")]
    EndpointOutput,
    #[error("Avibe desktop endpoint origin is invalid")]
    InvalidOrigin,
    #[error("failed to start the installed Avibe Runtime")]
    Spawn(#[source] std::io::Error),
    #[error("the Runtime is being stopped")]
    RuntimeStop,
}

/// How one run of a Runtime lifecycle verb ended: `vibe stop
/// --expect-runtime-id` or `vibe desktop remove-backends`.
///
/// Read from the exit code and the last JSON line the verb wrote to stderr.
/// The reason and part are stable codes for the log; none of them reaches the
/// WebView.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CliOutcome {
    /// Exit 0.
    Completed,
    /// Exit 3: the verb refused and changed nothing.
    Refused { reason: String },
    /// Exit 2, any other exit, or a signal: part of the work may not have
    /// happened, and something may still be running.
    Failed { part: String },
    /// The verb could not be run at all, so it proved nothing either way.
    Unrunnable,
}

impl LaunchError {
    /// Machine/install failures may be retried; an invalid origin must be fixed
    /// before the shell is allowed to contact it.
    pub fn is_retryable(&self) -> bool {
        !matches!(self, Self::InvalidOrigin)
    }

    /// Stable localized notice code; raw errors never cross into the WebView.
    pub fn notice_code(&self) -> BootstrapNoticeCode {
        match self {
            Self::ExecutableNotFound => BootstrapNoticeCode::RuntimeNotFound,
            Self::RuntimeInstall | Self::RuntimeRemoval => BootstrapNoticeCode::RuntimeInstallFailed,
            Self::EndpointSpawn(_) | Self::EndpointTimeout | Self::EndpointExit | Self::EndpointOutput => {
                BootstrapNoticeCode::RuntimeDiscoveryFailed
            }
            Self::InvalidOrigin => BootstrapNoticeCode::InvalidOrigin,
            Self::Spawn(_) | Self::RuntimeStop => BootstrapNoticeCode::RuntimeSpawnFailed,
        }
    }
}

/// Resolves one installed Avibe Runtime for a single bootstrap attempt.
///
/// Resolution is deliberately attempt-scoped. A retry after installation or
/// repair must observe the current filesystem instead of a shell-lifetime cache.
pub trait RuntimeLauncher: Send + Sync {
    fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError>;

    /// Whether uninstall has app-private files to remove. Installed and
    /// user-managed launchers own nothing and are never modified.
    fn owns_private_files(&self) -> bool {
        false
    }

    /// Deletes the private Runtime tree.
    ///
    /// Runs only after the Runtime was stopped and `remove-backends` deleted
    /// the backend root under every install claim. The backend root is left
    /// alone on purpose: an install that starts afterwards owns it.
    fn remove_private_files(&self) -> Result<(), LaunchError> {
        Ok(())
    }

    /// Deletes the private Runtime tree and the backend root without the
    /// Runtime's confirmation that its installs have stopped. Only a user who
    /// chose "Delete anyway" reaches this.
    fn remove_unverified_private_files(&self) -> Result<(), LaunchError> {
        Ok(())
    }

    /// Bundled Runtime version declared in the private bundle manifest, if any.
    fn bundled_runtime_version(&self) -> Option<String> {
        None
    }

    /// Private Runtime install root (`bot.avibe.desktop/runtime`), if any.
    fn private_install_root(&self) -> Option<PathBuf> {
        None
    }
}

/// One executable frozen for a single bootstrap attempt.
///
/// Every method uses this exact executable. `launch` returns as soon as it is
/// spawned; readiness is decided by the presence probe.
pub trait ResolvedRuntimeLauncher: Send + Sync {
    fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError>;

    /// Best-effort loopback origin read directly from local Avibe config,
    /// without spawning the Python `vibe desktop endpoint --json` helper.
    ///
    /// Used only to probe `/ready` for an already-running, immediately
    /// adoptable Runtime. Any missing/unreadable config or non-adoptable
    /// presence falls through to the authoritative [`endpoint`](Self::endpoint)
    /// helper.
    fn fast_origin_hint(&self) -> Option<LoopbackOrigin> {
        None
    }

    /// The Avibe home directory (`AVIBE_HOME` / `~/.avibe`) this launcher
    /// targets, when known. Used to scope the external-service launch fence
    /// to the home directory rather than the loopback port alone.
    fn runtime_home(&self) -> Option<PathBuf> {
        None
    }

    /// Fixed private Desktop protocol, not a general command builder. An origin-only
    /// launcher or an older implementation supplies no machine channel.
    fn claim_helper(&self) -> Option<ClaimHelperCommand> {
        None
    }
    /// Work that must happen before `launch` and that must not hold the
    /// launch-state mutex: the login-shell `PATH` lookup, which can wait 10 s
    /// on a hanging startup file. The default is a no-op so a test launcher
    /// that never starts a Runtime does not wait on the user's shell.
    fn prepare_launch(&self) {}
    /// `hand_over` lets the start replace another desktop Runtime serving this
    /// home. The start owns that act and reports it in its exit.
    fn launch(&self, hand_over: bool) -> Result<LaunchedRuntime, LaunchError>;
    /// Legacy/external launchers retain their CLI; bundled launchers pass the
    /// shell-owned readiness budget to the producer.
    fn launch_with_ready_timeout(
        &self,
        hand_over: bool,
        _ready_timeout: Duration,
    ) -> Result<LaunchedRuntime, LaunchError> {
        self.launch(hand_over)
    }

    /// Launches this Runtime with an optional first-recovery hint asking
    /// `vibe start` not to kill a live unresponsive UI server on probe timeout.
    fn launch_with_options(
        &self,
        hand_over: bool,
        ready_timeout: Duration,
        _keep_unresponsive_ui: bool,
    ) -> Result<LaunchedRuntime, LaunchError> {
        self.launch_with_ready_timeout(hand_over, ready_timeout)
    }

    /// Launches this Runtime explicitly bound to `avibe_home` (`AVIBE_HOME`)
    /// without relying on the ambient process environment.
    fn launch_with_ready_timeout_for_home(
        &self,
        hand_over: bool,
        ready_timeout: Duration,
        _avibe_home: &Path,
    ) -> Result<LaunchedRuntime, LaunchError> {
        self.launch_with_ready_timeout(hand_over, ready_timeout)
    }

    /// The provenance id of the Runtime this launcher starts, if it has one.
    /// Only a Runtime serving this id is this launcher's own.
    fn expected_runtime_id(&self) -> Option<&str> {
        None
    }

    /// Whether the last `endpoint` answer asked for this launcher's own running
    /// Runtime to be replaced rather than adopted: its CLI found it in a login
    /// session other than the one this shell runs in. The CLI decides, and the
    /// same CLI's start does the replacing; an installed CLI, and one that
    /// predates the cue, never asks.
    fn wants_runtime_replaced(&self) -> bool {
        false
    }

    /// Private forward-update preflight. Older launchers do not implement it.
    fn managed_restart_drain(
        &self,
        _args: &[&str],
        _home: &Path,
    ) -> (
        crate::update_drain::DrainOutcome,
        Option<crate::update_drain::ControllerReceipt>,
    ) {
        (crate::update_drain::DrainOutcome::Unsupported, None)
    }

    fn update_drain_runtime_paths(&self) -> Option<(&Path, &Path)> {
        None
    }

    /// Stops the Runtime whose identity is `runtime_id`, and nothing else.
    fn stop(&self, _runtime_id: &str) -> CliOutcome {
        CliOutcome::Unrunnable
    }

    /// Stops ONLY the Runtime of `avibe_home` whose processes match this
    /// bundle's `runtime_id` (home-scoped `vibe stop`, never bundle-wide
    /// `--expect-runtime-id`), used during take-over rollback reconciliation.
    fn stop_for_home(&self, runtime_id: &str, _avibe_home: &Path) -> CliOutcome {
        self.stop(runtime_id)
    }

    /// Proves that the live listener at `origin` belongs to the service
    /// holding `avibe_home/runtime/service.lock` (binding the lock holder PID
    /// and the port listener PID / recorded UI PID of `avibe_home` together).
    fn verify_origin_owned_by_home(&self, _avibe_home: &Path, _origin: &LoopbackOrigin) -> bool {
        true
    }

    /// Deletes the app-private backend root under every install claim.
    fn remove_backends(&self) -> CliOutcome {
        CliOutcome::Unrunnable
    }

    /// Records a bounded bootstrap milestone without affecting the outcome.
    fn record_bootstrap_event(&self, _event: &str) {}

    fn prune_superseded(&self) {}

    /// Atomically publishes `<app_local_data_dir>/current-runtime.json` for
    /// this bundled Runtime slot so terminal `vibe` trampolines follow updates.
    fn publish_current_runtime_pointer(&self) -> bool {
        false
    }

    /// Read-only database revision pre-check using this launcher's Runtime
    /// against `avibe_home/state/vibe.sqlite` before stopping a live external
    /// service.
    fn database_revision_check(&self, _avibe_home: &Path) -> crate::migration::DatabaseRevisionCheck {
        crate::migration::DatabaseRevisionCheck::Compatible
    }
}

/// What the launcher's exit says about one start.
///
/// `vibe start` is short-lived by design: it brings the Runtime up and exits, so
/// the shell cannot treat "it is gone" as failure. Its exit code distinguishes
/// startup failure from completion, and for a start of this shell's own Runtime
/// the handover's verdict: stop authority comes from the Runtime's identity,
/// never from this helper.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LaunchExit {
    /// 0: the start completed.
    Started,
    /// 3 from a start of this shell's Runtime: another desktop Runtime serves
    /// this home, and the start did not replace it.
    HandoverRefused,
    /// 2 from a start asked to hand over: the Runtime it replaced may be left
    /// partly running.
    HandoverFailed,
    /// Any other exit, or a signal.
    Failed,
}

impl LaunchExit {
    fn of(code: Option<i32>, identified: bool, hand_over: bool) -> Self {
        match code {
            Some(0) => Self::Started,
            Some(3) if identified => Self::HandoverRefused,
            Some(2) if hand_over => Self::HandoverFailed,
            _ => Self::Failed,
        }
    }
}

/// Whether the launcher process itself survived long enough to do its job.
/// Empty means "still running, or not observable".
#[derive(Clone)]
pub struct LaunchWatch(Arc<LaunchWatchState>);

struct LaunchWatchState {
    exit: OnceLock<LaunchExit>,
    receipt: Mutex<Option<StartupReceiptStream>>,
    presented_receipt_failure: OnceLock<()>,
}

impl Default for LaunchWatch {
    fn default() -> Self {
        Self(Arc::new(LaunchWatchState {
            exit: OnceLock::new(),
            receipt: Mutex::new(None),
            presented_receipt_failure: OnceLock::new(),
        }))
    }
}

impl LaunchWatch {
    /// A watch that has already seen the launcher exit. For launchers that learn
    /// the outcome synchronously, and for tests.
    pub fn exited(exit: LaunchExit) -> Self {
        let watch = Self::default();
        watch.record(exit);
        watch
    }

    /// The exit seen, if the launcher has exited.
    pub fn exit(&self) -> Option<LaunchExit> {
        self.0.exit.get().copied()
    }

    /// True only once the launcher has been *seen* to exit non-zero.
    pub fn failed(&self) -> bool {
        self.exit().is_some_and(|exit| exit != LaunchExit::Started)
    }

    /// True only once the launcher has been *seen* to exit successfully.
    pub fn succeeded(&self) -> bool {
        self.exit() == Some(LaunchExit::Started)
    }

    /// Neither outcome has been seen: the launcher may still be starting pieces.
    pub fn pending(&self) -> bool {
        self.0.exit.get().is_none()
    }

    pub fn receipt_capable(&self) -> bool {
        self.0.receipt.lock().map(|receipt| receipt.is_some()).unwrap_or(false)
    }

    pub fn receipt_event(&self) -> Option<ReceiptEvent> {
        self.0
            .receipt
            .lock()
            .ok()?
            .as_ref()
            .and_then(StartupReceiptStream::try_next)
    }

    pub async fn receipt_changed(&self, remaining: Duration) {
        let receipt = self.0.receipt.lock().ok().and_then(|receipt| receipt.clone());
        if let Some(receipt) = receipt {
            receipt.changed(remaining).await;
        }
    }

    pub(crate) fn acknowledge_receipt_failure(&self) {
        let _ = self.0.presented_receipt_failure.set(());
    }

    pub(crate) fn receipt_failure_presented(&self) -> bool {
        self.0.presented_receipt_failure.get().is_some()
    }

    pub(crate) fn with_receipt(receipt: StartupReceiptStream) -> Self {
        let watch = Self::default();
        *watch.0.receipt.lock().expect("launch receipt lock") = Some(receipt);
        watch
    }

    #[cfg(test)]
    pub(crate) fn with_receipt_and_exit(receipt: StartupReceiptStream, exit: LaunchExit) -> Self {
        let watch = Self::with_receipt(receipt);
        watch.record(exit);
        watch
    }

    #[cfg(test)]
    pub(crate) fn record_exit_for_test(&self, exit: LaunchExit) {
        self.record(exit);
    }

    fn record(&self, exit: LaunchExit) {
        let _ = self.0.exit.set(exit);
        if let Some(receipt) = self.0.receipt.lock().ok().and_then(|receipt| receipt.clone()) {
            receipt.finish();
        }
    }
}

impl fmt::Debug for LaunchWatch {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("LaunchWatch")
            .field("exit", &self.exit())
            .field("receipt_capable", &self.receipt_capable())
            .finish()
    }
}

/// A Runtime the shell started. Held for diagnostics only — never for control.
#[derive(Debug, Clone, Default)]
pub struct LaunchedRuntime {
    pub pid: u32,
    /// Observes the launcher, not the Runtime: the Runtime's own daemons are
    /// grandchildren and are unaffected by anything reported here.
    pub watch: LaunchWatch,
}

/// Launches the `vibe` executable that is already installed on this machine.
#[derive(Debug, Default)]
pub struct InstalledVibeLauncher {
    candidates: Vec<PathBuf>,
}

impl InstalledVibeLauncher {
    /// Builds the search list from the current process environment.
    pub fn from_env() -> Self {
        Self {
            candidates: vibe_executable_candidates(
                env::var_os(VIBE_PATH_ENV).as_deref(),
                env::var_os("PATH").as_deref(),
                env::var_os(UV_TOOL_BIN_DIR_ENV).as_deref(),
                home_dir().as_deref(),
                env::var_os("APPDATA").as_deref().map(Path::new),
            ),
        }
    }

    /// The ordered locations this launcher will try.
    pub fn candidates(&self) -> &[PathBuf] {
        &self.candidates
    }

    fn resolve_executable(&self) -> Result<PathBuf, LaunchError> {
        self.candidates
            .iter()
            .find(|candidate| is_executable_file(candidate))
            .cloned()
            .ok_or(LaunchError::ExecutableNotFound)
    }
}

impl RuntimeLauncher for InstalledVibeLauncher {
    fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
        Ok(Arc::new(ResolvedVibeExecutable {
            command: RuntimeCommand::installed(self.resolve_executable()?),
            expected_runtime_id: None,
            cleanup: None,
            pointer: None,
            // A development shell drives an install it does not own and has no
            // application data directory to write diagnostics into.
            log: BootstrapLog::disabled(),
            login_path: OnceLock::new(),
            wants_runtime_replaced: AtomicBool::new(false),
        }))
    }
}

/// Installs and launches the Runtime embedded in a product desktop package.
#[derive(Debug, Clone)]
pub struct BundledVibeLauncher {
    bundle: PrivateRuntimeBundle,
    backend_root: PathBuf,
    log: BootstrapLog,
}

impl BundledVibeLauncher {
    pub fn new(bundle_dir: PathBuf, install_root: PathBuf, backend_root: PathBuf, log: BootstrapLog) -> Self {
        Self {
            bundle: PrivateRuntimeBundle::new(bundle_dir, install_root),
            backend_root,
            log,
        }
    }
}

impl RuntimeLauncher for BundledVibeLauncher {
    fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
        let started = Instant::now();
        let prepared = self.bundle.prepare();
        record_runtime_prepare(&self.log, &prepared, started.elapsed());
        let runtime = prepared.map_err(|_| LaunchError::RuntimeInstall)?;
        if runtime.reused && claim_audit(&runtime.root) {
            let (bundle, root, log) = (self.bundle.clone(), runtime.root.clone(), self.log.clone());
            std::thread::spawn(move || {
                let started = Instant::now();
                let audited = bundle.audit(&root);
                record_runtime_audit(&log, &audited, started.elapsed());
            });
        }
        let runtime_id = runtime.runtime_id.clone();
        let app_bundle_dir = self.bundle.bundle_dir().to_path_buf();
        let pointer = self.bundle.manifest_runtime_version().ok().map(|version| {
            crate::trampoline::CurrentRuntimePointer::new(
                version,
                runtime_id.clone(),
                runtime.root.clone(),
                runtime.python.clone(),
                runtime.node.clone(),
                runtime.npm_cli.clone(),
                self.backend_root.clone(),
            )
            .with_app_bundle_dir(app_bundle_dir.clone())
        });
        Ok(Arc::new(ResolvedVibeExecutable {
            command: RuntimeCommand::private(
                runtime.root.clone(),
                runtime.python,
                runtime.node,
                runtime.npm_cli,
                self.backend_root.clone(),
                &runtime_id,
                Some(app_bundle_dir),
            ),
            expected_runtime_id: Some(runtime_id),
            cleanup: Some((self.bundle.clone(), runtime.root)),
            pointer,
            log: self.log.clone(),
            login_path: OnceLock::new(),
            wants_runtime_replaced: AtomicBool::new(false),
        }))
    }

    fn owns_private_files(&self) -> bool {
        true
    }

    fn remove_private_files(&self) -> Result<(), LaunchError> {
        self.bundle.remove_all().map_err(|_| LaunchError::RuntimeRemoval)
    }

    fn remove_unverified_private_files(&self) -> Result<(), LaunchError> {
        // Checked before anything is deleted, so an unsafe backend root keeps
        // the Runtime tree too.
        validate_private_directory_root(&self.backend_root)?;
        self.bundle.remove_all().map_err(|_| LaunchError::RuntimeRemoval)?;
        remove_private_directory_root(&self.backend_root)
    }

    fn bundled_runtime_version(&self) -> Option<String> {
        self.bundle.manifest_runtime_version().ok()
    }

    fn private_install_root(&self) -> Option<PathBuf> {
        Some(self.bundle.install_root().to_path_buf())
    }
}

fn validate_private_directory_root(path: &Path) -> Result<bool, LaunchError> {
    let metadata = match std::fs::symlink_metadata(path) {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err(LaunchError::RuntimeRemoval),
    };
    if metadata.file_type().is_dir() && !metadata.file_type().is_symlink() {
        Ok(true)
    } else {
        Err(LaunchError::RuntimeRemoval)
    }
}

fn remove_private_directory_root(path: &Path) -> Result<(), LaunchError> {
    if validate_private_directory_root(path)? {
        std::fs::remove_dir_all(path).map_err(|_| LaunchError::RuntimeRemoval)?;
    }
    Ok(())
}

#[derive(Debug)]
struct ResolvedVibeExecutable {
    command: RuntimeCommand,
    expected_runtime_id: Option<String>,
    cleanup: Option<(PrivateRuntimeBundle, PathBuf)>,
    pointer: Option<crate::trampoline::CurrentRuntimePointer>,
    log: BootstrapLog,
    /// The `PATH` this attempt's Runtime start inherits. See `login_path`.
    login_path: OnceLock<LoginPath>,
    /// What this attempt's endpoint answer said about adopting the Runtime.
    wants_runtime_replaced: AtomicBool,
}

impl ResolvedVibeExecutable {
    /// The `PATH` the Runtime about to be started inherits, looked up once per
    /// start attempt.
    ///
    /// Only the start needs it: it is the one command whose process outlives
    /// this call and runs the user's agents. Discovery and the lifecycle verbs
    /// keep the shell's own `PATH`, so adopting a running Runtime never waits on
    /// the user's shell startup files. Held for one attempt so `prepare_launch`
    /// can run the lookup off the launch-state mutex and `launch` can reuse the
    /// result. Every bootstrap run resolves a new attempt, so a lookup that
    /// timed out, or a version manager installed while the app stays open, is
    /// looked up again on the next start rather than kept until the app exits.
    fn login_path(&self) -> &LoginPath {
        self.login_path.get_or_init(|| {
            let started = Instant::now();
            let login_path = login_shell_path();
            self.log.record(
                "runtime.login_path",
                &[
                    ("outcome", login_path.outcome().to_owned()),
                    ("ms", started.elapsed().as_millis().to_string()),
                ],
            );
            login_path
        })
    }
}

impl ResolvedVibeExecutable {
    fn launch_inner(
        &self,
        hand_over: bool,
        ready_timeout: Duration,
        avibe_home_override: Option<&Path>,
        keep_unresponsive_ui: bool,
    ) -> Result<LaunchedRuntime, LaunchError> {
        // Only this shell's own Runtime is started by a CLI of its version,
        // which knows the flag and exits by the handover contract.
        let identified = self.expected_runtime_id.is_some();
        let hand_over = hand_over && identified;
        let login_path = self.login_path();
        let started = Instant::now();
        let mut child = if identified {
            spawn_detached_with_receipt(
                &self.command,
                hand_over,
                login_path,
                Some(ready_timeout),
                avibe_home_override,
                keep_unresponsive_ui,
            )
        } else {
            spawn_detached(
                &self.command,
                hand_over,
                login_path,
                avibe_home_override,
                keep_unresponsive_ui,
            )
        }
        .map_err(LaunchError::Spawn)?;
        let pid = child.id();
        let watch = if identified {
            let stdout = child.stdout.take().ok_or_else(|| {
                let _ = child.kill();
                let _ = child.wait();
                LaunchError::Spawn(std::io::Error::other("desktop startup receipt pipe was not created"))
            })?;
            LaunchWatch::with_receipt(StartupReceiptStream::spawn(stdout, self.log.clone()))
        } else {
            LaunchWatch::default()
        };

        // Reap the launcher process so it cannot linger as a zombie. `vibe start`
        // returns once the Runtime daemons are up; those daemons are grandchildren
        // and are entirely unaffected by this wait. `std::process::Child` never
        // kills on drop, so the Runtime survives the shell exiting.
        //
        // The wait was already happening; recording its verdict costs nothing and
        // is the only place the shell can learn that the launcher died.
        let reaped = watch.clone();
        let log = self.log.clone();
        std::thread::spawn(move || {
            let mut child = child;
            if let Ok(status) = child.wait() {
                let exit = LaunchExit::of(status.code(), identified, hand_over);
                log.record(
                    "runtime.start",
                    &[
                        ("outcome", format!("{exit:?}")),
                        ("exit", status.to_string()),
                        ("hand_over", hand_over.to_string()),
                        ("ms", started.elapsed().as_millis().to_string()),
                    ],
                );
                reaped.record(exit);
            }
        });

        Ok(LaunchedRuntime { pid, watch })
    }
}

impl ResolvedRuntimeLauncher for ResolvedVibeExecutable {
    fn claim_helper(&self) -> Option<ClaimHelperCommand> {
        let runtime = &self.command;
        if !runtime.executable.is_absolute() {
            return None; // Command::new must never perform another PATH lookup.
        }
        let mut command = Command::new(&runtime.executable);
        #[cfg(windows)]
        if !runtime
            .executable
            .extension()
            .is_some_and(|ext| ext.eq_ignore_ascii_case("exe"))
        {
            return None; // never a batch file or shell-mediated launcher
        }
        let inherited_path = match self.login_path.get() {
            Some(LoginPath::Resolved(path)) => Some(path.as_os_str()),
            _ => None,
        };
        runtime.apply(&mut command, inherited_path);
        command
            .arg("__desktop-claim-pipe")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(CREATE_NO_WINDOW);
        }
        Some(ClaimHelperCommand(command))
    }

    fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
        let endpoint = query_endpoint(&self.command, &self.log)?;
        self.wants_runtime_replaced
            .store(endpoint.replace_runtime, Ordering::SeqCst);
        Ok(endpoint.origin)
    }

    fn fast_origin_hint(&self) -> Option<LoopbackOrigin> {
        let avibe_home = avibe_home_dir(env::var_os(AVIBE_HOME_ENV).as_deref(), home_dir().as_deref())?;
        read_fast_origin_hint(&avibe_home.join("config").join("config.json"))
    }

    fn runtime_home(&self) -> Option<PathBuf> {
        let avibe_home = avibe_home_dir(env::var_os(AVIBE_HOME_ENV).as_deref(), home_dir().as_deref())?;
        normalize_home_path(&avibe_home)
    }

    fn prepare_launch(&self) {
        let _ = self.login_path();
    }

    fn launch(&self, hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
        self.launch_with_ready_timeout(hand_over, crate::bootstrap::DEFAULT_READY_TIMEOUT)
    }

    fn launch_with_ready_timeout(
        &self,
        hand_over: bool,
        ready_timeout: Duration,
    ) -> Result<LaunchedRuntime, LaunchError> {
        self.launch_inner(hand_over, ready_timeout, None, false)
    }

    fn launch_with_options(
        &self,
        hand_over: bool,
        ready_timeout: Duration,
        keep_unresponsive_ui: bool,
    ) -> Result<LaunchedRuntime, LaunchError> {
        self.launch_inner(hand_over, ready_timeout, None, keep_unresponsive_ui)
    }

    fn launch_with_ready_timeout_for_home(
        &self,
        hand_over: bool,
        ready_timeout: Duration,
        avibe_home: &Path,
    ) -> Result<LaunchedRuntime, LaunchError> {
        self.launch_inner(hand_over, ready_timeout, Some(avibe_home), false)
    }

    fn expected_runtime_id(&self) -> Option<&str> {
        self.expected_runtime_id.as_deref()
    }

    fn wants_runtime_replaced(&self) -> bool {
        self.wants_runtime_replaced.load(Ordering::SeqCst)
    }

    fn managed_restart_drain(
        &self,
        args: &[&str],
        home: &Path,
    ) -> (
        crate::update_drain::DrainOutcome,
        Option<crate::update_drain::ControllerReceipt>,
    ) {
        let mut command = lifecycle_command(&self.command, &["__desktop-update-drain"], None);
        command.args(args);
        command.env(AVIBE_HOME_ENV, home);
        let operation = args[0];
        // The Controller caps grace at 30 seconds. Leave enough time for cold
        // Python and the private HTTP timeout to finish; never stop here.
        let result = crate::update_drain::run_receipt_helper(
            &mut command,
            if operation == "prepare" {
                Duration::from_secs(38)
            } else {
                Duration::from_secs(4)
            },
        );
        self.log.record(
            "update.drain",
            &[
                ("operation", operation.into()),
                (
                    "outcome",
                    if result.0 == crate::update_drain::DrainOutcome::Prepared {
                        "confirmed".into()
                    } else {
                        format!("not confirmed ({:?})", result.0)
                    },
                ),
            ],
        );
        result
    }

    fn update_drain_runtime_paths(&self) -> Option<(&Path, &Path)> {
        let pointer = self.pointer.as_ref()?;
        Some((&pointer.python, &pointer.runtime_root))
    }

    fn stop(&self, runtime_id: &str) -> CliOutcome {
        run_lifecycle_verb(
            &self.command,
            &stop_arguments(runtime_id),
            None,
            true,
            &self.log,
            "runtime.stop",
        )
    }

    fn stop_for_home(&self, runtime_id: &str, avibe_home: &Path) -> CliOutcome {
        // Dedicated Desktop-only home-scoped rollback stop (`vibe desktop
        // stop-home --expect-runtime-id <id>`, stamped with `AVIBE_DESKTOP_SHELL=1`
        // by `lifecycle_command`), keeping Desktop rollback dispatch strictly
        // separate from user-facing `vibe stop`.
        run_lifecycle_verb(
            &self.command,
            &home_scoped_stop_arguments(runtime_id),
            Some(avibe_home),
            false,
            &self.log,
            "runtime.stop_for_home",
        )
    }

    fn verify_origin_owned_by_home(&self, avibe_home: &Path, origin: &LoopbackOrigin) -> bool {
        run_verify_origin_owned_by_home(&self.command, avibe_home, origin)
    }

    fn remove_backends(&self) -> CliOutcome {
        run_lifecycle_verb(
            &self.command,
            &REMOVE_BACKENDS_ARGS,
            None,
            true,
            &self.log,
            "runtime.remove_backends",
        )
    }

    fn record_bootstrap_event(&self, event: &str) {
        self.log.record(event, &[]);
    }

    fn publish_current_runtime_pointer(&self) -> bool {
        let (Some((bundle, _)), Some(pointer)) = (&self.cleanup, &self.pointer) else {
            return false;
        };
        let Some(pointer_path) = crate::trampoline::pointer_path_for_install_root(bundle.install_root()) else {
            return false;
        };
        let ok = crate::trampoline::write_current_runtime_pointer(&pointer_path, pointer).is_ok();
        self.log.record(
            "runtime.pointer",
            &[("outcome", if ok { "ok" } else { "failed" }.to_owned())],
        );
        ok
    }

    fn prune_superseded(&self) {
        self.prune_superseded_with_check(|active_root, candidates| {
            run_live_runtime_tree_check(&self.command, active_root, candidates, LIVE_RUNTIME_TREES_TIMEOUT)
        });
    }

    fn database_revision_check(&self, avibe_home: &Path) -> crate::migration::DatabaseRevisionCheck {
        if self.expected_runtime_id.is_none() {
            return crate::migration::DatabaseRevisionCheck::Compatible;
        }
        run_readonly_database_revision_check(&self.command, avibe_home)
    }
}

impl ResolvedVibeExecutable {
    fn prune_superseded_with_check<F>(&self, live_check: F)
    where
        F: FnOnce(&Path, &[PathBuf]) -> Result<std::collections::HashSet<PathBuf>, &'static str>,
    {
        let Some((bundle, active_root)) = &self.cleanup else {
            return;
        };
        let extra_keep = if self.publish_current_runtime_pointer() {
            #[cfg(target_os = "macos")]
            crate::terminal::install(bundle.install_root(), || self.login_path());
            #[cfg(windows)]
            crate::terminal::install(bundle.install_root());
            None
        } else {
            // Pointer publish failed (e.g. future schema_version 2 after downgrade,
            // disk full, or unreadable pointer). Prune everything EXCEPT the active
            // tree and any tree the existing pointer names; skip pruning entirely
            // only when an existing pointer cannot be read (N5).
            let Some(pointer_path) = crate::trampoline::pointer_path_for_install_root(bundle.install_root()) else {
                return;
            };
            match std::fs::symlink_metadata(&pointer_path) {
                Err(err) if err.kind() == std::io::ErrorKind::NotFound => None,
                Err(_) => return,
                Ok(_) => match crate::trampoline::read_pointer_runtime_root_any_schema(&pointer_path) {
                    Some(pointed_root) => Some(pointed_root),
                    None => return,
                },
            }
        };
        match bundle.prune_superseded_checked(active_root, extra_keep.as_deref(), |candidates| {
            live_check(active_root, candidates)
        }) {
            Ok(PruneOutcome::Deferred(reason)) => {
                self.log.record(
                    "runtime.prune",
                    &[("outcome", "deferred".to_owned()), ("reason", reason.to_owned())],
                );
            }
            Ok(PruneOutcome::Completed { .. }) | Ok(PruneOutcome::NoCandidates) => {}
            Err(_) => {
                self.log.record("runtime.prune", &[("outcome", "failed".to_owned())]);
            }
        }
    }
}

/// Opaque even to the shell UI layer: only the private transport can spawn it.
/// In particular this command must not go through BootstrapLog or receipt readers.
pub struct ClaimHelperCommand(pub(crate) Command);

#[derive(Debug)]
struct RuntimeCommand {
    executable: PathBuf,
    prefix_args: Vec<OsString>,
    environment: Vec<(OsString, OsString)>,
    /// Directories that lead `PATH`, ahead of whatever `PATH` the command
    /// inherits. Empty for an installed Runtime.
    path_prefix: Vec<PathBuf>,
    /// Whether the shell's own `PYTHON*` variables are withheld from the child.
    ///
    /// Only the private Runtime sets this. `-I` protects just the interpreter
    /// that receives the flag: `os.environ` still carries the inherited values,
    /// and the Controller and UI interpreters that Runtime starts copy it and
    /// run without `-I`. An inherited `PYTHONHOME` then aborts both before they
    /// are ready, and a `PYTHONPATH` imports code from outside the verified
    /// tree. A development shell drives an install it does not own, which runs
    /// with the user's environment exactly as their terminal would.
    withholds_inherited_python: bool,
}

impl RuntimeCommand {
    fn installed(executable: PathBuf) -> Self {
        Self {
            executable,
            prefix_args: Vec::new(),
            environment: Vec::new(),
            path_prefix: Vec::new(),
            withholds_inherited_python: false,
        }
    }

    fn private(
        runtime_root: PathBuf,
        python: PathBuf,
        node: PathBuf,
        npm_cli: PathBuf,
        backends_root: PathBuf,
        runtime_id: &str,
        app_bundle_dir: Option<PathBuf>,
    ) -> Self {
        // Only the relocatable vibe entry point belongs on the shared PATH.
        // In particular, exposing bundled Node pairs an external npm shebang
        // with our interpreter: npm's default global prefix then points inside
        // this immutable tree, and a global install forces a startup repair.
        // Private Node/npm consumers receive explicit handles below instead.
        // Never expose python/bin either (it would shadow the user's tools).
        let cli_dir = runtime_root.join("bin");
        Self {
            executable: python,
            // Isolated mode excludes the user site and PYTHONPATH. The Avibe
            // wheel lives in this interpreter's own site-packages.
            //
            // `-B` is not redundant with the PYTHONDONTWRITEBYTECODE below, and
            // removing it reintroduces a bug that cost two days: `-I` implies
            // `-E`, so this interpreter ignores every PYTHON* variable — including
            // that one. Without the flag the Runtime writes `.pyc` files into its
            // own install tree, `verify_installed_tree` then finds a tree the
            // manifest no longer describes, and `prepare()` re-extracts 358MB on
            // every single launch until both install slots are invalid.
            prefix_args: vec![
                OsString::from("-I"),
                OsString::from("-B"),
                OsString::from("-m"),
                OsString::from("vibe"),
            ],
            environment: {
                let mut env = vec![
                    (OsString::from("VIBE_SHOW_RUNTIME_NODE_BIN"), node.into_os_string()),
                    (OsString::from(DESKTOP_NPM_CLI_ENV), npm_cli.into_os_string()),
                    (
                        OsString::from(DESKTOP_BACKENDS_ROOT_ENV),
                        backends_root.into_os_string(),
                    ),
                    (OsString::from(DESKTOP_MANAGED_RUNTIME_ENV), OsString::from("1")),
                    (OsString::from(DESKTOP_RUNTIME_ROOT_ENV), runtime_root.into_os_string()),
                    (OsString::from("AVIBE_DESKTOP_RUNTIME_ID"), OsString::from(runtime_id)),
                    // For descendants: child interpreters the Runtime starts do not
                    // all run under `-I`, and those do honour this. The `-B` above is
                    // what covers this process itself.
                    (OsString::from("PYTHONDONTWRITEBYTECODE"), OsString::from("1")),
                ];
                if let Some(bundle_dir) = app_bundle_dir {
                    env.push((OsString::from(DESKTOP_APP_BUNDLE_DIR_ENV), bundle_dir.into_os_string()));
                }
                env
            },
            path_prefix: vec![cli_dir],
            withholds_inherited_python: true,
        }
    }

    /// Applies this command's arguments and environment. `inherited_path` is
    /// the `PATH` the command would otherwise inherit; `None` means this
    /// process's own.
    fn apply(&self, command: &mut Command, inherited_path: Option<&OsStr>) {
        command.args(&self.prefix_args);
        self.apply_environment(command, env::vars_os());
        if self.path_prefix.is_empty() {
            // Nothing to put in front: the command gets the PATH it was given,
            // or keeps this process's own, byte for byte.
            if let Some(path) = inherited_path {
                command.env("PATH", path);
            }
            return;
        }
        let inherited_path = inherited_path.map(OsStr::to_owned).or_else(|| env::var_os("PATH"));
        if let Some(path) = self.path(inherited_path.as_deref()) {
            command.env("PATH", path);
        }
    }

    /// `path_prefix` ahead of `inherited`, or `None` when there is neither.
    ///
    /// Only a private Runtime has a prefix. Empty entries, which name the
    /// current directory, are dropped as they always were for it.
    fn path(&self, inherited: Option<&OsStr>) -> Option<OsString> {
        let mut entries = self.path_prefix.clone();
        if let Some(inherited) = inherited {
            entries.extend(env::split_paths(inherited).filter(|entry| !entry.as_os_str().is_empty()));
        }
        if entries.is_empty() {
            return None;
        }
        // An entry that cannot be joined (one containing the separator) is a
        // PATH the user cannot have been running with; keep only the prefix.
        env::join_paths(&entries)
            .or_else(|_| env::join_paths(&self.path_prefix))
            .ok()
    }

    /// The environment half of `apply`, over an explicit inherited set.
    ///
    /// Production passes this process's own environment. A test passes one it
    /// built, so that it never has to mutate a variable every other test thread
    /// reads while it spawns.
    fn apply_environment(&self, command: &mut Command, inherited: impl IntoIterator<Item = (OsString, OsString)>) {
        if self.withholds_inherited_python {
            for (name, _) in inherited {
                if is_python_startup_variable(&name) {
                    command.env_remove(name);
                }
            }
        }
        // After the removal, so the one Python variable the Runtime does want
        // is ours rather than whatever the shell was started with.
        for (name, value) in &self.environment {
            command.env(name, value);
        }
    }
}

/// Every variable CPython reads at startup is named `PYTHON*`. Windows looks
/// environment names up without regard to case, so `PythonPath` counts there.
fn is_python_startup_variable(name: &OsStr) -> bool {
    let name = name.to_string_lossy();
    if cfg!(windows) {
        name.to_ascii_uppercase().starts_with("PYTHON")
    } else {
        name.starts_with("PYTHON")
    }
}

/// Environment variables that stamp Desktop-managed provenance or inject
/// Desktop's private Node/npm/backend roots into a child process.
pub(crate) fn is_desktop_provenance_variable(name: &OsStr) -> bool {
    let name = name.to_string_lossy();
    if cfg!(windows) {
        let upper = name.to_ascii_uppercase();
        upper.starts_with("AVIBE_DESKTOP_") || upper == "VIBE_SHOW_RUNTIME_NODE_BIN"
    } else {
        name.starts_with("AVIBE_DESKTOP_") || name == "VIBE_SHOW_RUNTIME_NODE_BIN"
    }
}

/// Strips every `AVIBE_DESKTOP_*`, `VIBE_SHOW_RUNTIME_NODE_BIN`, and `PYTHON*`
/// variable so a script CLI verb runs with clean terminal-equivalent provenance
/// and never marks the external service as Desktop-managed.
pub(crate) fn apply_clean_external_env(
    command: &mut Command,
    inherited: impl IntoIterator<Item = (OsString, OsString)>,
) {
    for (name, _) in inherited {
        if is_desktop_provenance_variable(&name) || is_python_startup_variable(&name) {
            command.env_remove(name);
        }
    }
}

/// Canonicalized Avibe home directory from the current process environment.
pub fn current_avibe_home() -> Option<PathBuf> {
    let avibe_home = avibe_home_dir(env::var_os(AVIBE_HOME_ENV).as_deref(), home_dir().as_deref())?;
    normalize_home_path(&avibe_home)
}

/// Read-only Alembic/SQLite preflight using the bundled Python interpreter
/// (`mode=ro`, zero writes) so an ahead-of-app database is refused before
/// stopping the running script service.
/// Inspects `preflight_database(..., read_only=True)` and rejects BOTH
/// `IncompatibleDatabaseRevisionError` AND any future unknown stamp where
/// `compatible_open` is `True` (exit code 3 -> `Ahead`). Any missing import,
/// lock error, crash, or timeout maps to `Unavailable` and fails closed.
pub(crate) const READONLY_DB_PREFLIGHT_SCRIPT: &str = concat!(
    "import sys\n",
    "from config import paths\n",
    "from storage.migrations import preflight_database, IncompatibleDatabaseRevisionError\n",
    "try:\n",
    "    result = preflight_database(paths.get_sqlite_state_path(), read_only=True)\n",
    "except IncompatibleDatabaseRevisionError:\n",
    "    sys.exit(3)\n",
    "if getattr(result, 'compatible_open', False):\n",
    "    sys.exit(3)\n",
);

/// Read-only Alembic/SQLite preflight for Desktop update rollback using the
/// previous bundle's own Python interpreter (`mode=ro`, zero writes).
/// Allows same-epoch additive migrations (`compatible_open=True`); only
/// `IncompatibleDatabaseRevisionError` exits 3 (`Ahead`), and any error maps
/// to `Unavailable` (fail closed).
pub const ROLLBACK_DB_PREFLIGHT_SCRIPT: &str = concat!(
    "import sys\nfrom config import paths\n",
    "from storage.migrations import preflight_database, IncompatibleDatabaseRevisionError\n",
    "try:\n    preflight_database(paths.get_sqlite_state_path(), read_only=True)\n",
    "except IncompatibleDatabaseRevisionError:\n    sys.exit(3)\n",
);

fn prepare_bundle_cmd(bundle_dir: &Path, install_root: &Path, backend_root: &Path) -> Option<RuntimeCommand> {
    let rt = PrivateRuntimeBundle::new(bundle_dir.to_path_buf(), install_root.to_path_buf())
        .prepare()
        .ok()?;
    Some(RuntimeCommand::private(
        rt.root,
        rt.python,
        rt.node,
        rt.npm_cli,
        backend_root.to_path_buf(),
        &rt.runtime_id,
        Some(bundle_dir.to_path_buf()),
    ))
}

pub fn check_bundle_database_compatibility_for_rollback(
    bundle_dir: &Path,
    install_root: &Path,
    backend_root: &Path,
    home: &Path,
) -> crate::migration::DatabaseRevisionCheck {
    let Some(cmd) = prepare_bundle_cmd(bundle_dir, install_root, backend_root) else {
        return crate::migration::DatabaseRevisionCheck::Unavailable;
    };
    run_readonly_database_revision_check_with_script(&cmd, home, ROLLBACK_DB_PREFLIGHT_SCRIPT, Duration::from_secs(60))
}

pub fn stop_runtime_with_bundle(
    bundle_dir: &Path,
    install_root: &Path,
    backend_root: &Path,
    target_id: &str,
) -> CliOutcome {
    let Some(cmd) = prepare_bundle_cmd(bundle_dir, install_root, backend_root) else {
        return CliOutcome::Unrunnable;
    };
    let (args, log) = (stop_arguments(target_id), BootstrapLog::disabled());
    run_lifecycle_verb(&cmd, &args, None, true, &log, "runtime.rollback_stop")
}

const LIVE_RUNTIME_TREES_TIMEOUT: Duration = if cfg!(windows) {
    Duration::from_secs(15)
} else {
    Duration::from_secs(10)
};

const MAX_LIVE_RUNTIME_TREES_OUTPUT_BYTES: u64 = 1024 * 1024;

const LIVE_RUNTIME_TREES_SCRIPT: &str = concat!(
    "import json, sys\n",
    "from vibe.install_generations import live_runtime_trees\n",
    "candidates = json.loads(sys.stdin.buffer.read().decode('utf-8'))\n",
    "if not isinstance(candidates, list) or not all(isinstance(p, str) for p in candidates):\n",
    "    sys.exit(2)\n",
    "sys.stdout.buffer.write(json.dumps(live_runtime_trees(candidates), ensure_ascii=False).encode('utf-8'))\n",
    "sys.stdout.buffer.flush()\n",
);

fn executable_physically_inside_root(executable: &Path, root: &Path) -> bool {
    match (std::fs::canonicalize(executable), std::fs::canonicalize(root)) {
        (Ok(exe), Ok(canon_root)) => exe.starts_with(&canon_root),
        _ => false,
    }
}

fn executable_touches_candidate(executable: &Path, candidate: &Path) -> bool {
    executable.starts_with(candidate) || executable_physically_inside_root(executable, candidate)
}

/// Runs `vibe.install_generations.live_runtime_trees` with the ACTIVE bundle's
/// Python interpreter (never a candidate tree's) and returns the subset of
/// `candidates` referenced by any living process. Any error, timeout, missing
/// helper, or malformed output fails closed (`Err(reason)`).
fn run_live_runtime_tree_check(
    runtime: &RuntimeCommand,
    active_root: &Path,
    candidates: &[PathBuf],
    timeout: Duration,
) -> Result<std::collections::HashSet<PathBuf>, &'static str> {
    use std::io::Write;

    if !executable_physically_inside_root(&runtime.executable, active_root)
        || candidates
            .iter()
            .any(|candidate| executable_touches_candidate(&runtime.executable, candidate))
    {
        return Err("inactive_helper");
    }
    let resolved_home =
        avibe_home_dir(env::var_os(AVIBE_HOME_ENV).as_deref(), home_dir().as_deref()).ok_or("home_unresolved")?;
    let abs_home = std::path::absolute(&resolved_home).map_err(|_| "home_unresolved")?;
    let candidate_strings: Vec<String> = candidates
        .iter()
        .map(|p| p.to_str().map(str::to_owned))
        .collect::<Option<Vec<_>>>()
        .ok_or("non_utf8_candidate")?;
    let by_str: std::collections::HashMap<&str, &PathBuf> = candidate_strings
        .iter()
        .map(String::as_str)
        .zip(candidates.iter())
        .collect();
    let payload = serde_json::to_vec(&candidate_strings).map_err(|_| "encode_failed")?;

    let mut command = Command::new(&runtime.executable);
    let mut iter = runtime.prefix_args.iter();
    while let Some(arg) = iter.next() {
        if arg == "-m" {
            let _ = iter.next();
            continue;
        }
        command.arg(arg);
    }
    runtime.apply_environment(&mut command, env::vars_os());
    command
        .env(AVIBE_HOME_ENV, &abs_home)
        .current_dir(active_root)
        .args(["-c", LIVE_RUNTIME_TREES_SCRIPT])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let deadline = Instant::now() + timeout;
    let mut child = command.spawn().map_err(|_| "spawn_failed")?;
    let mut stdin = child.stdin.take().ok_or("stdin_unavailable")?;
    let stdout = child.stdout.take().ok_or("stdout_unavailable")?;
    let (stdin_tx, stdin_rx) = mpsc::channel();
    std::thread::spawn(move || {
        let res = stdin.write_all(&payload);
        drop(stdin);
        let _ = stdin_tx.send(res);
    });
    let (stdout_tx, stdout_rx) = mpsc::channel();
    std::thread::spawn(move || {
        let mut out = Vec::new();
        let res = stdout
            .take(MAX_LIVE_RUNTIME_TREES_OUTPUT_BYTES + 1)
            .read_to_end(&mut out)
            .map(|_| out);
        let _ = stdout_tx.send(res);
    });
    let out = match stdout_rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(Ok(bytes)) if bytes.len() <= MAX_LIVE_RUNTIME_TREES_OUTPUT_BYTES as usize => bytes,
        Ok(Ok(_)) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("invalid_output");
        }
        Ok(Err(_)) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("read_failed");
        }
        Err(_) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err("timeout");
        }
    };
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(10)),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("timeout");
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err("wait_failed");
            }
        }
    };
    if !status.success() {
        return Err("scan_failed");
    }
    match stdin_rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(Ok(())) => {}
        _ => return Err("stdin_failed"),
    }
    let returned: Vec<String> = serde_json::from_slice(&out).map_err(|_| "invalid_output")?;
    let mut kept = std::collections::HashSet::with_capacity(returned.len());
    for entry in returned {
        let path = by_str.get(entry.as_str()).ok_or("invalid_output")?;
        kept.insert((*path).clone());
    }
    Ok(kept)
}

fn run_readonly_database_revision_check(
    runtime: &RuntimeCommand,
    avibe_home: &Path,
) -> crate::migration::DatabaseRevisionCheck {
    run_readonly_database_revision_check_with_script(
        runtime,
        avibe_home,
        READONLY_DB_PREFLIGHT_SCRIPT,
        Duration::from_secs(15),
    )
}

fn run_readonly_database_revision_check_with_script(
    runtime: &RuntimeCommand,
    avibe_home: &Path,
    script: &str,
    timeout: Duration,
) -> crate::migration::DatabaseRevisionCheck {
    let mut command = Command::new(&runtime.executable);
    // Run `-I -B -c <script>` directly on the bundled Python interpreter
    // (dropping `-m vibe` from prefix_args).
    let mut iter = runtime.prefix_args.iter();
    while let Some(arg) = iter.next() {
        if arg == "-m" {
            let _ = iter.next();
            continue;
        }
        command.arg(arg);
    }
    runtime.apply_environment(&mut command, env::vars_os());
    command
        .env(AVIBE_HOME_ENV, avibe_home)
        .args(["-c", script])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let Ok(mut child) = command.spawn() else {
        return crate::migration::DatabaseRevisionCheck::Unavailable;
    };
    let deadline = Instant::now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return match status.code() {
                    Some(0) => crate::migration::DatabaseRevisionCheck::Compatible,
                    Some(3) => crate::migration::DatabaseRevisionCheck::Ahead,
                    _ => crate::migration::DatabaseRevisionCheck::Unavailable,
                };
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return crate::migration::DatabaseRevisionCheck::Unavailable;
                }
                std::thread::sleep(Duration::from_millis(25));
            }
            Err(_) => return crate::migration::DatabaseRevisionCheck::Unavailable,
        }
    }
}

/// Proves that the live TCP listener serving `(AVIBE_VERIFY_HOST, AVIBE_VERIFY_PORT)`
/// belongs to the service holding `<AVIBE_HOME>/runtime/service.lock`:
/// 1. Validates `AVIBE_VERIFY_HOST` as a literal loopback IP (`127.0.0.1` or
///    `::1`) and `AVIBE_VERIFY_PORT` as a positive port.
/// 2. Reads the authoritative lock-holder PID from `service.lock` (only when
///    the lock is genuinely held) and requires affirmative
///    `_process_home_matches_current(...) is True` on every checked process.
/// 3. Matches listening TCP sockets on BOTH address and port (exact IP match or
///    IPv4-mapped `::ffff:127.0.0.1` takes precedence over wildcard `0.0.0.0` /
///    `::`; `0.0.0.0` never matches `::1`; an unparseable or unattributed
///    socket on the port fails closed). Requires EVERY effective listener PID
///    to belong to this home's lock holder / recorded UI PID lineage.
///
/// Exits 0 iff proved; exits non-zero on any mismatch, missing proof, or error.
pub(crate) const VERIFY_ORIGIN_OWNER_SCRIPT: &str = concat!(
    "import ipaddress, os, sys\n",
    "import psutil\n",
    "from config import paths\n",
    "from vibe import runtime\n",
    "try:\n",
    "    port = int(os.environ['AVIBE_VERIFY_PORT'])\n",
    "    target_ip = ipaddress.ip_address(os.environ['AVIBE_VERIFY_HOST'].strip().strip('[]'))\n",
    "except (KeyError, ValueError):\n",
    "    sys.exit(2)\n",
    "if port <= 0 or not target_ip.is_loopback:\n",
    "    sys.exit(2)\n",
    "available, lock_pid = runtime.service_instance_lock_available()\n",
    "if available or not lock_pid or not runtime.pid_alive(lock_pid):\n",
    "    sys.exit(2)\n",
    "try:\n",
    "    lock_proc = psutil.Process(lock_pid)\n",
    "except (psutil.Error, OSError):\n",
    "    sys.exit(2)\n",
    "if runtime._process_home_matches_current(lock_proc, require_marker=False) is not True:\n",
    "    sys.exit(2)\n",
    "allowed_pids = {lock_pid}\n",
    "ui_pid = runtime._read_pid_file(paths.get_runtime_ui_pid_path())\n",
    "if ui_pid and runtime.pid_alive(ui_pid):\n",
    "    try:\n",
    "        ui_proc = psutil.Process(ui_pid)\n",
    "        if runtime._process_home_matches_current(ui_proc, require_marker=False) is True:\n",
    "            allowed_pids.add(ui_pid)\n",
    "    except (psutil.Error, OSError):\n",
    "        pass\n",
    "try:\n",
    "    lock_pgid = os.getpgid(lock_pid) if hasattr(os, 'getpgid') else None\n",
    "except OSError:\n",
    "    lock_pgid = None\n",
    "try:\n",
    "    lock_ppid = lock_proc.ppid()\n",
    "except (psutil.Error, OSError):\n",
    "    lock_ppid = None\n",
    "def related(pid):\n",
    "    if not runtime.pid_alive(pid):\n",
    "        return False\n",
    "    try:\n",
    "        p = psutil.Process(pid)\n",
    "        if runtime._process_home_matches_current(p, require_marker=False) is not True:\n",
    "            return False\n",
    "        if pid in allowed_pids:\n",
    "            return True\n",
    "        if p.ppid() == lock_pid or (lock_ppid and lock_ppid > 1 and p.ppid() == lock_ppid):\n",
    "            return True\n",
    "        if lock_pgid and hasattr(os, 'getpgid') and os.getpgid(pid) == lock_pgid:\n",
    "            return True\n",
    "    except (psutil.Error, OSError):\n",
    "        return False\n",
    "    return False\n",
    "def classify_laddr(raw_ip):\n",
    "    if not isinstance(raw_ip, str) or not raw_ip.strip():\n",
    "        return 'unparseable'\n",
    "    try:\n",
    "        sock_ip = ipaddress.ip_address(raw_ip.strip().split('%', 1)[0])\n",
    "    except ValueError:\n",
    "        return 'unparseable'\n",
    "    if sock_ip == target_ip:\n",
    "        return 'exact'\n",
    "    if target_ip.version == 4 and sock_ip.version == 6 and sock_ip.ipv4_mapped == target_ip:\n",
    "        return 'exact'\n",
    "    if target_ip.version == 4 and sock_ip in (ipaddress.IPv4Address('0.0.0.0'), ipaddress.IPv6Address('::')):\n",
    "        return 'wildcard'\n",
    "    if target_ip.version == 6 and sock_ip == ipaddress.IPv6Address('::'):\n",
    "        return 'wildcard'\n",
    "    return 'other'\n",
    "exact_pids = set()\n",
    "wildcard_pids = set()\n",
    "unattributed = {'exact': False, 'wildcard': False}\n",
    "def record_conn(conn, pid):\n",
    "    if conn.status != psutil.CONN_LISTEN or not conn.laddr or conn.laddr.port != port:\n",
    "        return\n",
    "    kind = classify_laddr(getattr(conn.laddr, 'ip', None))\n",
    "    if kind == 'other':\n",
    "        return\n",
    "    if kind == 'unparseable':\n",
    "        unattributed['exact'] = True\n",
    "        return\n",
    "    if not pid:\n",
    "        unattributed[kind] = True\n",
    "        return\n",
    "    if kind == 'exact':\n",
    "        exact_pids.add(pid)\n",
    "    else:\n",
    "        wildcard_pids.add(pid)\n",
    "scan_complete = True\n",
    "try:\n",
    "    for conn in psutil.net_connections(kind='tcp'):\n",
    "        record_conn(conn, getattr(conn, 'pid', None))\n",
    "except (psutil.Error, OSError):\n",
    "    seen_any = False\n",
    "    try:\n",
    "        procs = list(psutil.process_iter())\n",
    "    except (psutil.Error, OSError):\n",
    "        scan_complete = False\n",
    "        procs = []\n",
    "    for proc in procs:\n",
    "        try:\n",
    "            for conn in proc.net_connections(kind='tcp'):\n",
    "                seen_any = True\n",
    "                record_conn(conn, proc.pid)\n",
    "        except psutil.NoSuchProcess:\n",
    "            continue\n",
    "        except (psutil.Error, OSError):\n",
    "            scan_complete = False\n",
    "            continue\n",
    "    if not seen_any:\n",
    "        scan_complete = False\n",
    "        for pid in list(allowed_pids):\n",
    "            try:\n",
    "                for conn in psutil.Process(pid).net_connections(kind='tcp'):\n",
    "                    record_conn(conn, pid)\n",
    "            except (psutil.Error, OSError):\n",
    "                continue\n",
    "if unattributed['exact']:\n",
    "    sys.exit(4)\n",
    "if exact_pids:\n",
    "    effective_pids = exact_pids\n",
    "elif unattributed['wildcard'] or not scan_complete:\n",
    "    if (sys.platform == 'darwin' and not exact_pids and not unattributed['exact'] and not unattributed['wildcard']\n",
    "            and not scan_complete and wildcard_pids and all(related(pid) for pid in wildcard_pids)\n",
    "            and len(wildcard_pids) == 1 and wildcard_pids <= allowed_pids):\n",
    "        owner = lock_proc if lock_pid in wildcard_pids else ui_proc\n",
    "        try:\n",
    "            sys.exit(0 if runtime._macos_origin_owned(lock_proc, owner, target_ip, port) else 4)\n",
    "        except Exception:\n",
    "            pass\n",
    "    sys.exit(4)\n",
    "elif wildcard_pids:\n",
    "    effective_pids = wildcard_pids\n",
    "else:\n",
    "    sys.exit(3)\n",
    "if not all(related(pid) for pid in effective_pids):\n",
    "    sys.exit(4)\n",
    "available2, lock_pid2 = runtime.service_instance_lock_available()\n",
    "if available2 or lock_pid2 != lock_pid or not runtime.pid_alive(lock_pid):\n",
    "    sys.exit(5)\n",
    "sys.exit(0)\n",
);

fn run_verify_origin_owned_by_home(runtime: &RuntimeCommand, avibe_home: &Path, origin: &LoopbackOrigin) -> bool {
    let Ok(parsed_url) = url::Url::parse(origin.as_str()) else {
        return false;
    };
    let Some(port) = parsed_url.port_or_known_default() else {
        return false;
    };
    let host = match parsed_url.host() {
        Some(url::Host::Ipv4(addr)) if addr.is_loopback() => addr.to_string(),
        Some(url::Host::Ipv6(addr)) if addr.is_loopback() => addr.to_string(),
        _ => return false,
    };
    let mut command = Command::new(&runtime.executable);
    let mut iter = runtime.prefix_args.iter();
    while let Some(arg) = iter.next() {
        if arg == "-m" {
            let _ = iter.next();
            continue;
        }
        command.arg(arg);
    }
    runtime.apply_environment(&mut command, env::vars_os());
    command
        .env(AVIBE_HOME_ENV, avibe_home)
        .env("AVIBE_VERIFY_HOST", host)
        .env("AVIBE_VERIFY_PORT", port.to_string())
        .args(["-c", VERIFY_ORIGIN_OWNER_SCRIPT])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let Ok(mut child) = command.spawn() else {
        return false;
    };
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success(),
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(20)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return false;
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EndpointDescriptor {
    schema_version: u32,
    origin: String,
    /// Sent, as `true`, only by a desktop-managed CLI that found its own
    /// Runtime in another login session. A shell older than the field rejects
    /// a descriptor carrying it, so Python sends it to no other caller.
    #[serde(default)]
    replace_runtime: bool,
}

/// What the Runtime's CLI answered: where it serves, and whether the Runtime
/// serving there is to be replaced rather than adopted.
#[derive(Debug, Clone, PartialEq, Eq)]
struct DescribedEndpoint {
    origin: LoopbackOrigin,
    replace_runtime: bool,
}

/// One run of the endpoint helper, including everything a `LaunchError` cannot
/// carry: how long it took, what it printed on stderr, and the exit status it
/// actually had rather than the fact that it was not zero.
struct EndpointAttempt {
    /// 1 for the first run of this discovery, 2 for its one repeat.
    number: u32,
    result: Result<DescribedEndpoint, LaunchError>,
    status: Option<std::process::ExitStatus>,
    stderr: Option<Vec<u8>>,
    elapsed: Duration,
}

fn query_endpoint(runtime: &RuntimeCommand, log: &BootstrapLog) -> Result<DescribedEndpoint, LaunchError> {
    query_endpoint_within(runtime, log, ENDPOINT_TIMEOUT)
}

/// The timeout is a parameter so a test can drive the kill path in milliseconds
/// instead of a minute. Production has exactly one caller and it passes
/// `ENDPOINT_TIMEOUT`.
fn query_endpoint_within(
    runtime: &RuntimeCommand,
    log: &BootstrapLog,
    timeout: Duration,
) -> Result<DescribedEndpoint, LaunchError> {
    let mut attempt = 1;
    loop {
        match query_endpoint_once(runtime, log, timeout, attempt) {
            Err(LaunchError::EndpointTimeout) if attempt < ENDPOINT_ATTEMPTS => attempt += 1,
            result => return result,
        }
    }
}

fn query_endpoint_once(
    runtime: &RuntimeCommand,
    log: &BootstrapLog,
    timeout: Duration,
    attempt: u32,
) -> Result<DescribedEndpoint, LaunchError> {
    let started = Instant::now();
    let mut status = None;
    let mut stderr_reader = None;
    let result = endpoint_descriptor(runtime, timeout, &mut status, &mut stderr_reader);
    // Collected after the query returns, so a timeout that had to kill the child
    // still reports what that child said before it was killed.
    let stderr = stderr_reader.and_then(|reader| reader.recv_timeout(STDERR_DRAIN).ok());
    let run = EndpointAttempt {
        number: attempt,
        result,
        status,
        stderr,
        elapsed: started.elapsed(),
    };
    record_endpoint_attempt(log, &run);
    run.result
}

fn endpoint_descriptor(
    runtime: &RuntimeCommand,
    timeout: Duration,
    status_slot: &mut Option<std::process::ExitStatus>,
    stderr_slot: &mut Option<mpsc::Receiver<Vec<u8>>>,
) -> Result<DescribedEndpoint, LaunchError> {
    let mut command = Command::new(&runtime.executable);
    runtime.apply(&mut command, None);
    command
        .args(ENDPOINT_ARGS)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        // Discarding this is what left us with a notice code and nothing else
        // when discovery failed on a machine we could not reach.
        .stderr(Stdio::piped())
        .env(DESKTOP_SHELL_ENV, "1");
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // The endpoint helper is a short-lived console executable. A GUI parent
        // does not suppress its console automatically, so keep discovery silent.
        command.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = command.spawn().map_err(LaunchError::EndpointSpawn)?;
    if let Some(stderr) = child.stderr.take() {
        *stderr_slot = Some(spawn_stderr_tail(stderr));
    }
    let stdout = child.stdout.take().ok_or(LaunchError::EndpointOutput)?;
    let (sender, receiver) = mpsc::sync_channel(1);
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let result = stdout
            .take(MAX_ENDPOINT_BYTES + 1)
            .read_to_end(&mut bytes)
            .map(|_| bytes);
        let _ = sender.send(result);
    });

    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(LaunchError::EndpointTimeout);
            }
            Err(error) => return Err(LaunchError::EndpointSpawn(error)),
        }
    };
    *status_slot = Some(status);
    if !status.success() {
        return Err(LaunchError::EndpointExit);
    }

    let remaining = deadline.saturating_duration_since(Instant::now());
    let bytes = receiver
        .recv_timeout(remaining)
        .map_err(|_| LaunchError::EndpointTimeout)?
        .map_err(|_| LaunchError::EndpointOutput)?;
    parse_endpoint_descriptor(&bytes)
}

/// Drains the child's stderr on its own thread, keeping only the tail.
///
/// The pipe must be read while the child is running. A child that fills it and
/// is never drained blocks on writing its own diagnostics, which would make
/// this log the cause of the timeout it exists to explain. Keeping the tail
/// rather than the head is deliberate: a Python traceback puts the cause last.
fn spawn_stderr_tail(mut stderr: std::process::ChildStderr) -> mpsc::Receiver<Vec<u8>> {
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || {
        let mut tail: Vec<u8> = Vec::new();
        let mut chunk = [0_u8; 4096];
        loop {
            match stderr.read(&mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(read) => {
                    tail.extend_from_slice(&chunk[..read]);
                    if tail.len() > MAX_STDERR_TAIL_BYTES {
                        tail.drain(..tail.len() - MAX_STDERR_TAIL_BYTES);
                    }
                }
            }
        }
        let _ = sender.send(tail);
    });
    receiver
}

/// The one place a failed discovery becomes something a person can read.
fn record_endpoint_attempt(log: &BootstrapLog, attempt: &EndpointAttempt) {
    let mut fields = vec![
        ("outcome", endpoint_outcome(&attempt.result).to_owned()),
        ("ms", attempt.elapsed.as_millis().to_string()),
        ("attempt", attempt.number.to_string()),
    ];
    if let Some(status) = attempt.status {
        fields.push((
            "exit",
            match status.code() {
                Some(code) => code.to_string(),
                // A signalled child has no code, and on Unix the signal is the
                // whole story.
                None => status.to_string(),
            },
        ));
    }
    if let Err(LaunchError::EndpointSpawn(error)) = &attempt.result {
        fields.push(("error", error.to_string()));
    }
    if attempt.result.as_ref().is_ok_and(|endpoint| endpoint.replace_runtime) {
        // The one record of why a launch restarted a Runtime that was ready.
        fields.push(("replace_runtime", "true".to_owned()));
    }
    if let Some(stderr) = attempt.stderr.as_ref().filter(|bytes| !bytes.is_empty()) {
        fields.push(("stderr", String::from_utf8_lossy(stderr).into_owned()));
    }
    log.record("endpoint.query", &fields);
}

fn endpoint_outcome(result: &Result<DescribedEndpoint, LaunchError>) -> &'static str {
    match result {
        Ok(_) => "ok",
        Err(LaunchError::EndpointSpawn(_)) => "spawn_failed",
        Err(LaunchError::EndpointTimeout) => "timeout",
        Err(LaunchError::EndpointExit) => "exit_failed",
        Err(LaunchError::EndpointOutput) => "unreadable_output",
        Err(LaunchError::InvalidOrigin) => "invalid_origin",
        Err(_) => "failed",
    }
}

/// Records what `prepare()` did, which is the fact that separates a slow first
/// launch from an install that silently re-extracts on every launch.
fn record_runtime_prepare(
    log: &BootstrapLog,
    prepared: &Result<InstalledPrivateRuntime, PrivateRuntimeError>,
    elapsed: Duration,
) {
    let (outcome, detail) = match prepared {
        Ok(runtime) => (
            if runtime.reused { "reused" } else { "extracted" },
            ("root", runtime.root.display().to_string()),
        ),
        // The variant, with its inner I/O error: "could not be installed" alone
        // does not distinguish a full disk from a permission denial.
        Err(error) => ("failed", ("error", format!("{error:?}"))),
    };
    log.record(
        "runtime.prepare",
        &[
            ("outcome", outcome.to_owned()),
            ("ms", elapsed.as_millis().to_string()),
            detail,
        ],
    );
}

/// Whether this process has yet to audit `root`.
///
/// Every bootstrap attempt resolves the Runtime again, and one full hash per
/// reused slot per process is enough: a slot it withdraws is not reused again,
/// and one it passes is not rehashed on each retry.
fn claim_audit(root: &Path) -> bool {
    static AUDITED: OnceLock<std::sync::Mutex<std::collections::HashSet<PathBuf>>> = OnceLock::new();
    AUDITED
        .get_or_init(Default::default)
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .insert(root.to_owned())
}

/// A withdrawn slot is the only trace that the next launch will reinstall, so
/// the verdict is recorded next to the prepare that reused it.
fn record_runtime_audit(log: &BootstrapLog, audited: &Result<(), PrivateRuntimeError>, elapsed: Duration) {
    let mut fields = vec![
        ("outcome", if audited.is_ok() { "intact" } else { "failed" }.to_owned()),
        ("ms", elapsed.as_millis().to_string()),
    ];
    if let Err(error) = audited {
        fields.push(("error", format!("{error:?}")));
    }
    log.record("runtime.audit", &fields);
}

fn parse_endpoint_descriptor(bytes: &[u8]) -> Result<DescribedEndpoint, LaunchError> {
    if bytes.len() > MAX_ENDPOINT_BYTES as usize {
        return Err(LaunchError::EndpointOutput);
    }
    let descriptor: EndpointDescriptor = serde_json::from_slice(bytes).map_err(|_| LaunchError::EndpointOutput)?;
    if descriptor.schema_version != 1 {
        return Err(LaunchError::EndpointOutput);
    }
    Ok(DescribedEndpoint {
        origin: LoopbackOrigin::parse(&descriptor.origin).map_err(|_| LaunchError::InvalidOrigin)?,
        replace_runtime: descriptor.replace_runtime,
    })
}

/// Every location the shell is willing to look for an installed `vibe`, in order.
///
/// Kept pure and separate from the filesystem so the ordering is testable.
/// The well-known directories mirror where `install.sh` and `install.ps1` place
/// the executable.
pub fn vibe_executable_candidates(
    override_path: Option<&std::ffi::OsStr>,
    path_var: Option<&std::ffi::OsStr>,
    uv_tool_bin_dir: Option<&std::ffi::OsStr>,
    home: Option<&Path>,
    app_data: Option<&Path>,
) -> Vec<PathBuf> {
    let executable_name = OsString::from(format!("vibe{}", env::consts::EXE_SUFFIX));
    let mut candidates: Vec<PathBuf> = Vec::new();

    let mut push = |candidate: PathBuf| {
        if !candidates.contains(&candidate) {
            candidates.push(candidate);
        }
    };

    // 1. An explicit override wins outright.
    if let Some(raw) = override_path {
        if !raw.is_empty() {
            push(PathBuf::from(raw));
        }
    }

    // 2. Whatever the inherited PATH can offer.
    if let Some(raw) = path_var {
        for directory in env::split_paths(raw) {
            if directory.as_os_str().is_empty() {
                continue;
            }
            push(directory.join(&executable_name));
        }
    }

    // 3. uv's supported custom tool-bin location.
    if let Some(raw) = uv_tool_bin_dir {
        if !raw.is_empty() {
            push(PathBuf::from(raw).join(&executable_name));
        }
    }

    // 4. Install locations a GUI process usually cannot see through PATH.
    for directory in well_known_bin_dirs(home, app_data) {
        push(directory.join(&executable_name));
    }

    candidates
}

fn well_known_bin_dirs(home: Option<&Path>, app_data: Option<&Path>) -> Vec<PathBuf> {
    let mut directories: Vec<PathBuf> = Vec::new();
    if let Some(home) = home {
        directories.push(home.join(".local").join("bin"));
        if !cfg!(windows) {
            directories.push(home.join("bin"));
            directories.push(home.join(".cargo").join("bin"));
        }
    }
    if !cfg!(windows) {
        directories.push(PathBuf::from("/opt/homebrew/bin"));
        directories.push(PathBuf::from("/usr/local/bin"));
    } else if let Some(app_data) = app_data {
        directories.push(app_data.join("Python").join("Scripts"));
    }
    directories
}

fn home_dir() -> Option<PathBuf> {
    let key = if cfg!(windows) { "USERPROFILE" } else { "HOME" };
    env::var_os(key)
        .map(PathBuf::from)
        .filter(|path| !path.as_os_str().is_empty())
}

/// Resolves the Avibe home directory using the same precedence as
/// `config/paths.py:get_vibe_remote_dir`.
fn avibe_home_dir(avibe_home_env: Option<&OsStr>, home: Option<&Path>) -> Option<PathBuf> {
    if let Some(custom) = avibe_home_env.filter(|value| !value.is_empty()) {
        return expand_tilde_path(custom, home);
    }
    let home = home?;
    let avibe_dir = home.join(AVIBE_HOME_DIRNAME);
    if std::fs::symlink_metadata(&avibe_dir).is_ok() {
        return Some(avibe_dir);
    }
    let legacy_dir = home.join(LEGACY_HOME_DIRNAME);
    if std::fs::symlink_metadata(&legacy_dir).is_ok() {
        return Some(legacy_dir);
    }
    Some(avibe_dir)
}

fn expand_tilde_path(raw: &OsStr, home: Option<&Path>) -> Option<PathBuf> {
    if let Some(text) = raw.to_str() {
        if text == "~" {
            return home.map(Path::to_path_buf);
        }
        if let Some(rest) = text.strip_prefix("~/") {
            let trimmed = rest.trim_start_matches('/');
            #[cfg(windows)]
            let trimmed = trimmed.trim_start_matches(['/', '\\']);
            if trimmed.is_empty() {
                return home.map(Path::to_path_buf);
            }
            if Path::new(trimmed).has_root() {
                return None;
            }
            return home.map(|dir| dir.join(trimmed));
        }
        #[cfg(windows)]
        if let Some(rest) = text.strip_prefix("~\\") {
            let trimmed = rest.trim_start_matches(['/', '\\']);
            if trimmed.is_empty() {
                return home.map(Path::to_path_buf);
            }
            if Path::new(trimmed).has_root() {
                return None;
            }
            return home.map(|dir| dir.join(trimmed));
        }
        if text.starts_with('~') {
            // `~otheruser/...` requires passwd lookup; defer to Python.
            return None;
        }
        return Some(PathBuf::from(raw));
    }
    if raw.as_encoded_bytes().starts_with(b"~") {
        return None;
    }
    Some(PathBuf::from(raw))
}

#[cfg(windows)]
fn strip_windows_verbatim_prefix(path: PathBuf) -> PathBuf {
    if let Some(raw) = path.to_str() {
        if let Some(rest) = raw.strip_prefix(r"\\?\UNC\") {
            return PathBuf::from(format!(r"\\{rest}"));
        }
        if let Some(rest) = raw.strip_prefix(r"\\?\") {
            let bytes = rest.as_bytes();
            if bytes.len() >= 3
                && bytes[0].is_ascii_alphabetic()
                && bytes[1] == b':'
                && (bytes[2] == b'\\' || bytes[2] == b'/')
            {
                return PathBuf::from(rest);
            }
        }
    }
    path
}

#[cfg(not(windows))]
fn strip_windows_verbatim_prefix(path: PathBuf) -> PathBuf {
    path
}

pub(crate) fn normalize_home_path(path: &Path) -> Option<PathBuf> {
    if let Ok(canonical) = std::fs::canonicalize(path) {
        return Some(strip_windows_verbatim_prefix(canonical));
    }
    if let (Some(parent), Some(name)) = (path.parent(), path.file_name()) {
        if let Ok(canonical_parent) = std::fs::canonicalize(parent) {
            return Some(strip_windows_verbatim_prefix(canonical_parent).join(name));
        }
    }
    None
}

pub(crate) fn origin_hint_for_home(avibe_home: &Path) -> Option<LoopbackOrigin> {
    read_fast_origin_hint(&avibe_home.join("config").join("config.json"))
        .or_else(|| LoopbackOrigin::parse(&format!("http://127.0.0.1:{DEFAULT_UI_SETUP_PORT}")).ok())
}

fn read_fast_origin_hint(config_path: &Path) -> Option<LoopbackOrigin> {
    let file = std::fs::File::open(config_path).ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let mut bytes = Vec::new();
    file.take(MAX_CONFIG_HINT_BYTES + 1).read_to_end(&mut bytes).ok()?;
    if bytes.len() as u64 > MAX_CONFIG_HINT_BYTES {
        return None;
    }
    fast_origin_hint_from_config_bytes(&bytes)
}

/// Parses `ui.setup_host` and `ui.setup_port` from `config.json` into the
/// exact literal loopback origin `vibe/desktop_runtime.py:desktop_origin`
/// builds, returning `None` for any invalid or ambiguous configuration so the
/// caller falls back to `vibe desktop endpoint --json`.
fn fast_origin_hint_from_config_bytes(bytes: &[u8]) -> Option<LoopbackOrigin> {
    let payload: serde_json::Value = serde_json::from_slice(bytes).ok()?;
    let root = payload.as_object()?;
    let ui = match root.get("ui") {
        None | Some(serde_json::Value::Null) => None,
        Some(serde_json::Value::Object(map)) => Some(map),
        Some(_) => return None,
    };

    let setup_host = match ui.and_then(|map| map.get("setup_host")) {
        None => "127.0.0.1",
        Some(serde_json::Value::String(host)) => host.as_str(),
        Some(_) => return None,
    };

    let setup_port = match ui.and_then(|map| map.get("setup_port")) {
        None => DEFAULT_UI_SETUP_PORT,
        Some(value) => {
            let port = value.as_u64()?;
            u16::try_from(port).ok().filter(|&port| port >= 1)?
        }
    };

    let trimmed = setup_host.trim();
    let normalized = if trimmed.is_empty() {
        "127.0.0.1"
    } else if let Some(inner) = trimmed.strip_prefix('[').and_then(|rest| rest.strip_suffix(']')) {
        if inner.is_empty() {
            return None;
        }
        inner
    } else {
        trimmed
    };

    let rendered_host = if normalized.eq_ignore_ascii_case("localhost") {
        // When Avibe Cloud is enabled, `effective_ui_bind_host` resolves
        // `localhost` via DNS to pick IPv4 vs IPv6; defer to Python unless
        // cloud remote access is unambiguously disabled.
        if !vibe_cloud_explicitly_disabled(root) {
            return None;
        }
        "127.0.0.1"
    } else if normalized == "*" {
        "127.0.0.1"
    } else if normalized.contains(':') {
        "[::1]"
    } else {
        "127.0.0.1"
    };

    LoopbackOrigin::parse(&format!("http://{rendered_host}:{setup_port}")).ok()
}

fn vibe_cloud_explicitly_disabled(root: &serde_json::Map<String, serde_json::Value>) -> bool {
    let remote_access = match root.get("remote_access") {
        None | Some(serde_json::Value::Null) => return true,
        Some(serde_json::Value::Object(map)) => map,
        Some(_) => return false,
    };
    let vibe_cloud = match remote_access.get("vibe_cloud") {
        None | Some(serde_json::Value::Null) => return true,
        Some(serde_json::Value::Object(map)) => map,
        Some(_) => return false,
    };
    matches!(vibe_cloud.get("enabled"), None | Some(serde_json::Value::Bool(false)))
}

fn is_executable_file(path: &Path) -> bool {
    let Ok(metadata) = std::fs::metadata(path) else {
        return false;
    };
    metadata.is_file() && is_executable(&metadata)
}

#[cfg(unix)]
fn is_executable(metadata: &std::fs::Metadata) -> bool {
    use std::os::unix::fs::PermissionsExt;
    metadata.permissions().mode() & 0o111 != 0
}

/// Windows derives executability from the extension, which every candidate
/// already carries through `EXE_SUFFIX`.
#[cfg(not(unix))]
fn is_executable(_metadata: &std::fs::Metadata) -> bool {
    true
}

fn spawn_detached(
    runtime: &RuntimeCommand,
    hand_over: bool,
    login_path: &LoginPath,
    avibe_home_override: Option<&Path>,
    keep_unresponsive_ui: bool,
) -> std::io::Result<std::process::Child> {
    spawn_detached_with_receipt(
        runtime,
        hand_over,
        login_path,
        None,
        avibe_home_override,
        keep_unresponsive_ui,
    )
}

fn spawn_detached_with_receipt(
    runtime: &RuntimeCommand,
    hand_over: bool,
    login_path: &LoginPath,
    receipt_timeout: Option<Duration>,
    avibe_home_override: Option<&Path>,
    keep_unresponsive_ui: bool,
) -> std::io::Result<std::process::Child> {
    let inherited_path = match login_path {
        LoginPath::Resolved(path) => Some(path.as_os_str()),
        LoginPath::Inherited(_) => None,
    };
    let receipt_args = receipt_timeout.map(desktop_start_arguments);
    let args: Vec<&str> = receipt_args
        .as_ref()
        .map_or_else(|| START_ARGS.to_vec(), |args| args.iter().map(String::as_str).collect());
    let mut command = lifecycle_command(runtime, &args, inherited_path);
    if let Some(home) = avibe_home_override {
        command.env(AVIBE_HOME_ENV, home);
    }
    if keep_unresponsive_ui {
        command.env(DESKTOP_KEEP_UNRESPONSIVE_UI_ENV, "1");
    } else {
        command.env_remove(DESKTOP_KEEP_UNRESPONSIVE_UI_ENV);
    }
    if receipt_timeout.is_some() {
        command.stdout(Stdio::piped());
    }
    if hand_over {
        command.arg(HAND_OVER_ARG);
        if let Some(cut_context) = crate::update_drain::successor_cut_context() {
            command.env(crate::update_drain::HANDOFF_ENV, cut_context);
        }
    }
    command.spawn()
}

/// `vibe stop`, scoped to one Runtime identity. There is no unscoped form: a
/// refusal is final, never a cue to stop whatever holds the service.
fn stop_arguments(runtime_id: &str) -> [&str; 3] {
    ["stop", "--expect-runtime-id", runtime_id]
}

fn home_scoped_stop_arguments(runtime_id: &str) -> [&str; 4] {
    ["desktop", "stop-home", "--expect-runtime-id", runtime_id]
}

/// Runs one lifecycle verb to completion and reads its verdict.
///
/// The verb owns its graceful and forced-stop budgets. An outer deadline would
/// kill this coordinator while the Runtime is still shutting down, and the
/// caller would then act against services that are still alive.
fn run_lifecycle_verb(
    runtime: &RuntimeCommand,
    args: &[&str],
    avibe_home_override: Option<&Path>,
    log_stderr: bool,
    log: &BootstrapLog,
    event: &str,
) -> CliOutcome {
    let started = Instant::now();
    let mut command = lifecycle_command(runtime, args, None);
    if let Some(home) = avibe_home_override {
        command.env(AVIBE_HOME_ENV, home);
    }
    // The verdict is on stderr. It stays in this process and the log.
    command.stderr(Stdio::piped());
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            log.record(
                event,
                &[("outcome", "unrunnable".to_owned()), ("error", error.to_string())],
            );
            return CliOutcome::Unrunnable;
        }
    };
    let stderr = child.stderr.take().map(spawn_stderr_tail);
    let status = child.wait();
    let stderr = stderr
        .and_then(|reader| reader.recv_timeout(STDERR_DRAIN).ok())
        .unwrap_or_default();
    let code = status.as_ref().ok().and_then(|status| status.code());
    let outcome = cli_outcome(code, &stderr);
    let mut fields = vec![
        ("outcome", format!("{outcome:?}")),
        ("ms", started.elapsed().as_millis().to_string()),
    ];
    match &status {
        Ok(status) => fields.push(("exit", status.to_string())),
        Err(error) => fields.push(("error", error.to_string())),
    }
    if log_stderr && !stderr.is_empty() {
        fields.push(("stderr", String::from_utf8_lossy(&stderr).into_owned()));
    }
    log.record(event, &fields);
    outcome
}

/// The frozen exit contract: 0 completed, 3 refused, 2 failed. Anything else,
/// including a signal, is a failure whose part is unknown.
fn cli_outcome(code: Option<i32>, stderr: &[u8]) -> CliOutcome {
    match code {
        Some(0) => CliOutcome::Completed,
        Some(3) => CliOutcome::Refused {
            reason: last_json_string(stderr, "reason"),
        },
        Some(2) => CliOutcome::Failed {
            part: last_json_string(stderr, "failed"),
        },
        _ => CliOutcome::Failed {
            part: "unknown".to_owned(),
        },
    }
}

/// A string field of the last JSON line on stderr. The verb writes a localized
/// line for people first, then this one for the shell.
fn last_json_string(stderr: &[u8], field: &str) -> String {
    String::from_utf8_lossy(stderr)
        .lines()
        .rev()
        .find_map(|line| serde_json::from_str::<serde_json::Value>(line.trim()).ok())
        .and_then(|verdict| verdict.get(field)?.as_str().map(str::to_owned))
        .unwrap_or_else(|| "unknown".to_owned())
}

fn lifecycle_command(runtime: &RuntimeCommand, args: &[&str], inherited_path: Option<&OsStr>) -> Command {
    let mut command = Command::new(&runtime.executable);
    runtime.apply(&mut command, inherited_path);
    command
        .args(args)
        // Nothing the Runtime prints may reach the shell, and therefore the WebView.
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .env_remove(crate::update_drain::HANDOFF_ENV)
        .env(DESKTOP_SHELL_ENV, "1");

    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        // Its own process group: closing the shell, or a terminal signal sent to
        // the shell's group, must not reach the Runtime.
        command.process_group(0);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const DETACHED_PROCESS: u32 = 0x0000_0008;
        const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
        command.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
    }

    command
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::ffi::OsStr;

    /// FAILED is already visible before reaping; transport loss/timeouts are
    /// not a substitute for that verdict. Only the former acknowledges failure.
    #[tokio::test]
    async fn retained_receipt_attempt_transitions_preserve_first_retry_and_live_deduplication() {
        use crate::bootstrap::{BootstrapTrigger, DiscardStatus, RuntimeHost, RuntimeHostSettings};
        use crate::health::{HealthProbe, Presence};
        use crate::receipt::{StartupReceipt, StartupReceiptOutcome, StartupReceiptReason};
        use crate::status::BootstrapPhase;
        use std::sync::atomic::{AtomicUsize, Ordering};

        #[derive(Clone)]
        struct Launcher {
            first: LaunchWatch,
            launches: Arc<AtomicUsize>,
        }
        impl RuntimeLauncher for Launcher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.clone()))
            }
        }
        impl ResolvedRuntimeLauncher for Launcher {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                Ok(LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap())
            }
            fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                let first = self.launches.fetch_add(1, Ordering::SeqCst) == 0;
                Ok(LaunchedRuntime {
                    pid: 42,
                    watch: if first {
                        self.first.clone()
                    } else {
                        LaunchWatch::exited(LaunchExit::Failed)
                    },
                })
            }
        }
        struct Probe {
            healthy: bool,
            calls: AtomicUsize,
        }
        #[async_trait::async_trait]
        impl HealthProbe for Probe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                if self.healthy && self.calls.fetch_add(1, Ordering::SeqCst) > 0 {
                    Presence::Unmanaged
                } else {
                    Presence::Absent
                }
            }
        }
        for scenario in [
            "failed",
            "wrong-origin",
            "eof",
            "timeout",
            "cancel",
            "healthy",
            "legacy",
        ] {
            for exit in [
                LaunchExit::Failed,
                LaunchExit::HandoverRefused,
                LaunchExit::HandoverFailed,
            ] {
                let events = match scenario {
                    "failed" | "wrong-origin" | "healthy" => vec![ReceiptEvent::Receipt(StartupReceipt {
                        schema_version: 1,
                        outcome: if scenario == "healthy" {
                            StartupReceiptOutcome::Ready
                        } else {
                            StartupReceiptOutcome::Failed
                        },
                        origin: if scenario == "wrong-origin" {
                            "http://127.0.0.1:5124"
                        } else {
                            "http://127.0.0.1:5123"
                        }
                        .to_owned(),
                        reason: (scenario != "healthy").then_some(match exit {
                            LaunchExit::HandoverRefused => StartupReceiptReason::HandoverRefused,
                            LaunchExit::HandoverFailed => StartupReceiptReason::HandoverFailed,
                            _ => StartupReceiptReason::RuntimeNotReady,
                        }),
                        pid: None,
                        label: None,
                        path: None,
                        need_bytes: None,
                        nothing_changed: None,
                    })],
                    "eof" => vec![ReceiptEvent::Eof],
                    // The reader lost its pipe before any verdict.
                    "cancel" => vec![ReceiptEvent::TransportError],
                    _ => vec![],
                };
                let watch = if scenario == "legacy" {
                    LaunchWatch::default()
                } else {
                    LaunchWatch::with_receipt(StartupReceiptStream::from_events(events))
                };
                let launcher = Launcher {
                    first: watch.clone(),
                    launches: Arc::new(AtomicUsize::new(0)),
                };
                let host = RuntimeHost::new(
                    Arc::new(Probe {
                        healthy: scenario == "healthy",
                        calls: AtomicUsize::new(0),
                    }),
                    Arc::new(launcher.clone()),
                    RuntimeHostSettings {
                        ready_timeout: Duration::from_millis(20),
                        poll_interval: Duration::from_millis(1),
                        ..RuntimeHostSettings::default()
                    },
                );
                let first = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
                assert_eq!(
                    first.phase,
                    if scenario == "healthy" {
                        BootstrapPhase::Ready
                    } else {
                        BootstrapPhase::Failed
                    },
                    "{scenario}"
                );
                if scenario == "failed" {
                    assert_eq!(
                        first.notice.code,
                        match exit {
                            LaunchExit::HandoverRefused => BootstrapNoticeCode::RuntimeOwnershipLost,
                            LaunchExit::HandoverFailed => BootstrapNoticeCode::RuntimeStopFailed,
                            _ => BootstrapNoticeCode::RuntimeDiscoveryFailed,
                        }
                    );
                }
                host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;
                assert_eq!(
                    launcher.launches.load(Ordering::SeqCst),
                    1,
                    "{scenario}: live helper is retained"
                );
                watch.record(exit); // the same observation the actual reaper records
                let retry = host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;
                let expected_launches = if scenario == "failed" { 2 } else { 1 };
                assert_eq!(
                    launcher.launches.load(Ordering::SeqCst),
                    expected_launches,
                    "{scenario}: {exit:?}"
                );
                if scenario == "healthy" {
                    assert_eq!(retry.phase, BootstrapPhase::Ready, "live Runtime is adopted");
                } else if scenario == "failed" {
                    assert_eq!(
                        retry.notice.code,
                        BootstrapNoticeCode::LauncherExited,
                        "a new attempt's failure is not acknowledged by the old attempt"
                    );
                } else {
                    let code = match exit {
                        LaunchExit::HandoverRefused => BootstrapNoticeCode::RuntimeOwnershipLost,
                        LaunchExit::HandoverFailed => BootstrapNoticeCode::RuntimeStopFailed,
                        _ => BootstrapNoticeCode::LauncherExited,
                    };
                    assert_eq!(retry.notice.code, code, "{scenario}: unreported exit is shown once");
                    host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;
                    assert_eq!(
                        launcher.launches.load(Ordering::SeqCst),
                        2,
                        "{scenario}: next retry launches"
                    );
                }
            }
        }
    }

    /// A helper still updating the database outlives the 120 s readiness wait.
    /// Retry must wait on that same helper with a fresh budget and report its
    /// real outcome: the disk-full cause, or the Runtime once it is ready.
    #[tokio::test(start_paused = true)]
    async fn retry_after_a_timeout_reports_the_retained_helpers_real_outcome() {
        use crate::bootstrap::{BootstrapTrigger, DiscardStatus, RuntimeHost, RuntimeHostSettings};
        use crate::health::{HealthProbe, Presence};
        use crate::receipt::{StartupReceipt, StartupReceiptOutcome, StartupReceiptReason, StartupReceiptStream};
        use crate::status::BootstrapPhase;
        use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

        #[derive(Clone)]
        struct Launcher {
            watch: LaunchWatch,
            launches: Arc<AtomicUsize>,
        }
        impl RuntimeLauncher for Launcher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.clone()))
            }
        }
        impl ResolvedRuntimeLauncher for Launcher {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                Ok(LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap())
            }
            fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                self.launches.fetch_add(1, Ordering::SeqCst);
                Ok(LaunchedRuntime {
                    pid: 42,
                    watch: self.watch.clone(),
                })
            }
        }
        struct Probe(Arc<AtomicBool>);
        #[async_trait::async_trait]
        impl HealthProbe for Probe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                if self.0.load(Ordering::SeqCst) {
                    Presence::Unmanaged
                } else {
                    Presence::Absent
                }
            }
        }

        // How the helper ends after the first timeout, and what Retry must show.
        #[derive(Clone, Copy, Debug)]
        enum End {
            /// Still running, then ready.
            Ready,
            /// Still running when it reports the disk-full verdict.
            DiskFullRunning,
            /// Reports the verdict, then exits non-zero, all before the Retry.
            DiskFullThenExit,
            /// Exits first; its final frame follows inside the exit drain.
            ExitThenFinalFrame,
            /// Exits first; a v2 path refusal follows inside the exit drain and must keep its path.
            ExitThenLinkTargetMissing,
        }
        let disk_full = |ready: bool| {
            ReceiptEvent::Receipt(StartupReceipt {
                schema_version: 1,
                outcome: if ready {
                    StartupReceiptOutcome::Ready
                } else {
                    StartupReceiptOutcome::Failed
                },
                origin: "http://127.0.0.1:5123".to_owned(),
                reason: (!ready).then_some(StartupReceiptReason::DatabaseDiskFull),
                pid: None,
                label: None,
                path: None,
                need_bytes: None,
                nothing_changed: None,
            })
        };
        let missing_link_path = "/Users/alex/.avibe/state/vibe.sqlite";
        let missing_link = || {
            ReceiptEvent::Receipt(StartupReceipt {
                schema_version: 2,
                outcome: StartupReceiptOutcome::Failed,
                origin: "http://127.0.0.1:5123".to_owned(),
                reason: Some(StartupReceiptReason::RegistryLinkTargetMissing),
                pid: None,
                label: None,
                path: Some(missing_link_path.to_owned()),
                need_bytes: None,
                nothing_changed: None,
            })
        };
        for end in [
            End::Ready,
            End::DiskFullRunning,
            End::DiskFullThenExit,
            End::ExitThenFinalFrame,
            End::ExitThenLinkTargetMissing,
        ] {
            let stream = StartupReceiptStream::from_events([]);
            let watch = LaunchWatch::with_receipt(stream.clone());
            let launcher = Launcher {
                watch: watch.clone(),
                launches: Arc::new(AtomicUsize::new(0)),
            };
            let serving = Arc::new(AtomicBool::new(false));
            let host = RuntimeHost::new(
                Arc::new(Probe(serving.clone())),
                Arc::new(launcher.clone()),
                RuntimeHostSettings {
                    ready_timeout: Duration::from_millis(20),
                    poll_interval: Duration::from_millis(1),
                    ..RuntimeHostSettings::default()
                },
            );
            let first = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
            assert_eq!(first.notice.code, BootstrapNoticeCode::ReadyTimeout, "{end:?}");
            // Retry during the update: the same helper, still no verdict, a fresh budget.
            let during = host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;
            assert_eq!(
                during.notice.code,
                BootstrapNoticeCode::ReadyTimeout,
                "{end:?}: not an address or install failure"
            );

            match end {
                End::Ready => {
                    serving.store(true, Ordering::SeqCst);
                    stream.deliver(disk_full(true));
                }
                End::DiskFullRunning => stream.deliver(disk_full(false)),
                End::DiskFullThenExit => {
                    stream.deliver(disk_full(false));
                    watch.record(LaunchExit::Failed);
                }
                End::ExitThenFinalFrame => {
                    // The exit is seen first; the final frame follows inside the drain.
                    watch.record(LaunchExit::Failed);
                    stream.deliver(disk_full(false));
                }
                End::ExitThenLinkTargetMissing => {
                    watch.record(LaunchExit::Failed);
                    stream.deliver(missing_link());
                }
            }
            let after = host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;
            match end {
                End::Ready => assert_eq!(after.phase, BootstrapPhase::Ready),
                End::ExitThenLinkTargetMissing => {
                    assert_eq!(after.phase, BootstrapPhase::Failed, "{end:?}");
                    assert_eq!(
                        after.notice.code,
                        BootstrapNoticeCode::RegistryLinkTargetMissing,
                        "{end:?}: retained exit must keep the v2 refusal code"
                    );
                    assert_eq!(
                        after.notice.path.as_deref(),
                        Some(missing_link_path),
                        "{end:?}: retained exit must keep the v2 refusal path"
                    );
                }
                _ => assert_eq!(
                    (after.phase, after.notice.code),
                    (BootstrapPhase::Failed, BootstrapNoticeCode::DatabaseDiskFull),
                    "{end:?}: the real cause, not the generic exit"
                ),
            }
            assert_eq!(
                launcher.launches.load(Ordering::SeqCst),
                1,
                "{end:?}: no second launch over the update"
            );
        }
    }

    /// The lifecycle verbs read the frozen CLI contract from a real process:
    /// the exit code decides, and the last JSON line on stderr names the reason
    /// or the failed part. Every verb runs the resolved executable as a desktop
    /// shell child, and a stop always names one Runtime identity.
    #[cfg(unix)]
    #[test]
    fn lifecycle_verbs_read_the_frozen_exit_contract_from_the_runtime_cli() {
        let runtime_id = "a".repeat(64);
        let failed = |part: &str| CliOutcome::Failed { part: part.to_owned() };
        for (body, expected) in [
            ("exit 0", CliOutcome::Completed),
            (
                r#"printf '%s\n' '{"reason":"service_runtime_id_mismatch"}' >&2; exit 3"#,
                CliOutcome::Refused {
                    reason: "service_runtime_id_mismatch".to_owned(),
                },
            ),
            (
                r#"printf '%s\n' '无法停止远程访问' '{"failed":"remote_access","remaining":[]}' >&2; exit 2"#,
                failed("remote_access"),
            ),
            ("echo 'no verdict' >&2; exit 2", failed("unknown")),
            ("exit 1", failed("unknown")),
            ("kill -9 $$", failed("unknown")),
        ] {
            let dir = scratch_dir("lifecycle-verb");
            let recording = dir.join("argv");
            let executable = write_fake_runtime(
                &dir,
                &format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$@\" \"shell=$AVIBE_DESKTOP_SHELL\" >> \"{}\"\n{body}\n",
                    recording.display()
                ),
            );
            let resolved = InstalledVibeLauncher {
                candidates: vec![executable],
            }
            .resolve()
            .expect("fake resolve");
            assert_eq!(resolved.stop(&runtime_id), expected, "{body}");
            assert_eq!(resolved.remove_backends(), expected, "{body}");
            assert_eq!(
                std::fs::read_to_string(&recording)
                    .expect("recorded argv")
                    .lines()
                    .collect::<Vec<_>>(),
                [
                    "stop",
                    "--expect-runtime-id",
                    &runtime_id,
                    "shell=1",
                    "desktop",
                    "remove-backends",
                    "shell=1",
                ],
                "{body}"
            );
            std::fs::remove_dir_all(dir).expect("remove test-owned state");
        }

        let dir = scratch_dir("lifecycle-unrunnable");
        let executable = write_fake_runtime(&dir, "#!/bin/sh\nexit 0\n");
        let resolved = InstalledVibeLauncher {
            candidates: vec![executable.clone()],
        }
        .resolve()
        .expect("fake resolve");
        std::fs::remove_file(executable).expect("the Runtime disappears after resolution");
        assert_eq!(resolved.stop(&runtime_id), CliOutcome::Unrunnable);
        assert_eq!(resolved.remove_backends(), CliOutcome::Unrunnable);
        std::fs::remove_dir_all(dir).expect("remove test-owned state");
    }

    #[test]
    fn stop_arguments_preserve_the_frozen_interpreter_and_private_environment() {
        let runtime = RuntimeCommand {
            executable: PathBuf::from("/test-owned/Runtime Root/python"),
            prefix_args: vec![OsString::from("-m"), OsString::from("vibe")],
            environment: vec![(OsString::from("AVIBE_DESKTOP_MANAGED_RUNTIME"), OsString::from("1"))],
            path_prefix: Vec::new(),
            withholds_inherited_python: true,
        };
        let runtime_id = "b".repeat(64);
        let command = lifecycle_command(&runtime, &stop_arguments(&runtime_id), None);
        assert_eq!(command.get_program(), runtime.executable.as_os_str());
        assert_eq!(
            command.get_args().collect::<Vec<_>>(),
            ["-m", "vibe", "stop", "--expect-runtime-id", runtime_id.as_str()]
        );
        let environment: Vec<_> = command.get_envs().collect();
        assert!(environment.contains(&(OsStr::new(DESKTOP_SHELL_ENV), Some(OsStr::new("1")))));
        assert!(environment.contains(&(OsStr::new("AVIBE_DESKTOP_MANAGED_RUNTIME"), Some(OsStr::new("1")))));
    }

    fn executable_name() -> String {
        format!("vibe{}", env::consts::EXE_SUFFIX)
    }

    #[test]
    fn an_explicit_override_is_tried_first() {
        let override_path = PathBuf::from("/opt/custom/vibe-dev");
        let candidates = vibe_executable_candidates(
            Some(override_path.as_os_str()),
            Some(OsStr::new("/usr/bin")),
            None,
            Some(Path::new("/home/tester")),
            None,
        );
        assert_eq!(candidates.first(), Some(&override_path));
    }

    #[test]
    fn an_empty_override_is_ignored() {
        assert_eq!(
            vibe_executable_candidates(Some(OsStr::new("")), None, None, Some(Path::new("/home/tester")), None,),
            vibe_executable_candidates(None, None, None, Some(Path::new("/home/tester")), None),
        );
    }

    #[test]
    fn path_entries_come_before_well_known_directories() {
        let path_var = env::join_paths([PathBuf::from("/custom/bin")]).expect("joins");
        let candidates = vibe_executable_candidates(None, Some(&path_var), None, Some(Path::new("/home/tester")), None);

        let from_path = PathBuf::from("/custom/bin").join(executable_name());
        let from_home = PathBuf::from("/home/tester")
            .join(".local")
            .join("bin")
            .join(executable_name());

        let path_index = candidates.iter().position(|c| *c == from_path).expect("PATH candidate");
        let home_index = candidates.iter().position(|c| *c == from_home).expect("home candidate");
        assert!(path_index < home_index, "got {candidates:?}");
    }

    #[test]
    fn the_gui_fallback_covers_the_documented_install_location() {
        let candidates = vibe_executable_candidates(None, None, None, Some(Path::new("/home/tester")), None);
        let expected = PathBuf::from("/home/tester")
            .join(".local")
            .join("bin")
            .join(executable_name());
        assert!(candidates.contains(&expected), "got {candidates:?}");
    }

    #[test]
    fn candidates_are_deduplicated() {
        let path_var = env::join_paths([PathBuf::from("/home/tester/.local/bin")]).expect("joins");
        let candidates = vibe_executable_candidates(None, Some(&path_var), None, Some(Path::new("/home/tester")), None);
        let duplicated = candidates
            .iter()
            .filter(|candidate| candidate.ends_with(executable_name()))
            .filter(|candidate| candidate.starts_with("/home/tester/.local/bin"))
            .count();
        assert_eq!(duplicated, 1, "got {candidates:?}");
    }

    #[test]
    fn every_candidate_targets_the_platform_executable_name() {
        let path_var = env::join_paths([PathBuf::from("/custom/bin")]).expect("joins");
        let candidates = vibe_executable_candidates(None, Some(&path_var), None, Some(Path::new("/home/tester")), None);
        assert!(!candidates.is_empty());
        for candidate in &candidates {
            assert_eq!(
                candidate.file_name().and_then(|name| name.to_str()),
                Some(executable_name().as_str()),
                "candidate {candidate:?}"
            );
        }
    }

    #[test]
    fn uv_tool_bin_dir_follows_path_and_precedes_default_locations() {
        let path_var = env::join_paths([PathBuf::from("/custom/bin")]).expect("joins");
        let uv_bin = PathBuf::from("/custom/uv-tools");
        let candidates = vibe_executable_candidates(
            None,
            Some(&path_var),
            Some(uv_bin.as_os_str()),
            Some(Path::new("/home/tester")),
            None,
        );

        let path_candidate = PathBuf::from("/custom/bin").join(executable_name());
        let uv_candidate = uv_bin.join(executable_name());
        let default_candidate = PathBuf::from("/home/tester")
            .join(".local")
            .join("bin")
            .join(executable_name());
        let path_index = candidates
            .iter()
            .position(|candidate| *candidate == path_candidate)
            .unwrap();
        let uv_index = candidates
            .iter()
            .position(|candidate| *candidate == uv_candidate)
            .unwrap();
        let default_index = candidates
            .iter()
            .position(|candidate| *candidate == default_candidate)
            .unwrap();

        assert!(path_index < uv_index && uv_index < default_index, "got {candidates:?}");
    }

    #[test]
    fn an_empty_uv_tool_bin_dir_is_ignored() {
        assert_eq!(
            vibe_executable_candidates(None, None, Some(OsStr::new("")), Some(Path::new("/home/tester")), None,),
            vibe_executable_candidates(None, None, None, Some(Path::new("/home/tester")), None),
        );
    }

    #[test]
    fn windows_app_data_scripts_are_platform_gated() {
        let app_data = Path::new("C:/Users/tester/AppData/Roaming");
        let candidates = vibe_executable_candidates(None, None, None, None, Some(app_data));
        let expected = app_data.join("Python").join("Scripts").join(executable_name());

        assert_eq!(candidates.contains(&expected), cfg!(windows), "got {candidates:?}");
    }

    #[cfg(not(windows))]
    #[test]
    fn native_homebrew_precedes_the_legacy_intel_prefix() {
        let directories = well_known_bin_dirs(None, None);
        let native = directories
            .iter()
            .position(|path| path == Path::new("/opt/homebrew/bin"))
            .expect("native Homebrew fallback");
        let legacy = directories
            .iter()
            .position(|path| path == Path::new("/usr/local/bin"))
            .expect("legacy Homebrew fallback");

        assert!(native < legacy, "got {directories:?}");
    }

    #[test]
    fn a_missing_executable_reports_not_found_instead_of_spawning() {
        let launcher = InstalledVibeLauncher {
            candidates: vec![PathBuf::from("/nonexistent/avibe-desktop-test/vibe")],
        };
        let error = match launcher.resolve() {
            Ok(_) => panic!("nothing should resolve"),
            Err(error) => error,
        };
        assert!(matches!(error, LaunchError::ExecutableNotFound));
        assert!(error.is_retryable());
    }

    #[test]
    fn a_directory_is_not_mistaken_for_an_executable() {
        assert!(!is_executable_file(Path::new(env!("CARGO_MANIFEST_DIR"))));
    }

    #[test]
    fn launch_failures_map_to_typed_notices_without_exposing_errors() {
        assert_eq!(
            LaunchError::ExecutableNotFound.notice_code(),
            BootstrapNoticeCode::RuntimeNotFound
        );
        assert_eq!(
            LaunchError::RuntimeInstall.notice_code(),
            BootstrapNoticeCode::RuntimeInstallFailed
        );
        assert_eq!(
            LaunchError::EndpointOutput.notice_code(),
            BootstrapNoticeCode::RuntimeDiscoveryFailed
        );
        assert_eq!(
            LaunchError::InvalidOrigin.notice_code(),
            BootstrapNoticeCode::InvalidOrigin
        );
        assert_eq!(
            LaunchError::Spawn(std::io::Error::other("secret path")).notice_code(),
            BootstrapNoticeCode::RuntimeSpawnFailed
        );
    }

    #[test]
    fn descriptor_parser_accepts_only_the_frozen_schema_and_literal_loopback() {
        let accepted = parse_endpoint_descriptor(br#"{"schema_version":1,"origin":"http://127.0.0.1:5123"}"#)
            .expect("valid descriptor");
        assert_eq!(accepted.origin.as_str(), "http://127.0.0.1:5123");
        assert!(
            !accepted.replace_runtime,
            "a CLI that predates the cue, or has nothing to replace, is adopted as before"
        );
        let replacing = parse_endpoint_descriptor(include_bytes!(
            "../../../tests/fixtures/desktop_endpoint_replace_runtime.json"
        ))
        .expect("the descriptor a desktop-managed CLI prints for a Runtime left in another login session");
        assert_eq!(replacing.origin.as_str(), "http://127.0.0.1:5123");
        assert!(replacing.replace_runtime);

        for rejected in [
            br#"{"schema_version":1,"origin":"http://127.0.0.1:5123","replace_runtime":"true"}"#.as_slice(),
            br#"{"schema_version":1,"origin":"http://127.0.0.1:5123","replace_runtime":null}"#.as_slice(),
            br#"{"schema_version":2,"origin":"http://127.0.0.1:5123"}"#.as_slice(),
            br#"{"schema_version":1,"origin":"http://localhost:5123"}"#.as_slice(),
            br#"{"schema_version":1,"origin":"http://192.168.1.2:5123"}"#.as_slice(),
            br#"{"schema_version":1,"origin":"http://127.0.0.1:5123","extra":true}"#.as_slice(),
            br#"{"schema_version":1}"#.as_slice(),
            b"not json".as_slice(),
        ] {
            assert!(parse_endpoint_descriptor(rejected).is_err(), "{rejected:?}");
        }
    }

    #[test]
    fn descriptor_parser_rejects_oversized_output() {
        let bytes = vec![b' '; MAX_ENDPOINT_BYTES as usize + 1];
        assert!(matches!(
            parse_endpoint_descriptor(&bytes),
            Err(LaunchError::EndpointOutput)
        ));
    }

    #[cfg(windows)]
    #[test]
    fn the_endpoint_helper_uses_the_no_console_creation_flag() {
        assert_eq!(CREATE_NO_WINDOW, 0x0800_0000);
    }

    /// A private scratch directory. Nothing here may touch a real Avibe install,
    /// so the "executable" launched below is a script this test wrote itself.
    fn scratch_dir(label: &str) -> PathBuf {
        use std::sync::atomic::{AtomicUsize, Ordering};
        static COUNTER: AtomicUsize = AtomicUsize::new(0);

        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir = env::temp_dir().join(format!("avibe-desktop-{label}-{}-{unique}", std::process::id()));
        std::fs::create_dir_all(&dir).expect("scratch directory is created");
        dir
    }

    /// A verified removal leaves the backend root alone: `remove-backends`
    /// already deleted it under every install claim, and an install that began
    /// afterwards owns what is there now. Only "Delete anyway" deletes it here,
    /// and neither path touches user state.
    #[test]
    fn only_an_unverified_removal_deletes_the_backend_root_itself() {
        let root = scratch_dir("remove-private-files");
        let install_root = root.join("application-data").join("runtime");
        let backend_root = root.join("application-data").join("backends");
        let user_state = root.join("user-state");
        std::fs::create_dir_all(&install_root).expect("broken private Runtime root");
        std::fs::create_dir_all(&backend_root).expect("private backend root");
        std::fs::create_dir_all(&user_state).expect("user state root");
        std::fs::write(install_root.join("corrupt"), b"not a valid Runtime").expect("broken private Runtime file");
        std::fs::write(backend_root.join("codex"), b"private backend").expect("private backend file");
        std::fs::write(user_state.join("config.json"), b"user state").expect("user state file");
        let launcher = BundledVibeLauncher::new(
            root.join("missing-bundle"),
            install_root.clone(),
            backend_root.clone(),
            BootstrapLog::disabled(),
        );
        assert!(launcher.owns_private_files());

        launcher
            .remove_private_files()
            .expect("the private Runtime tree is removed");
        assert!(!install_root.exists());
        assert!(backend_root.join("codex").is_file());

        std::fs::create_dir_all(&install_root).expect("broken private Runtime root");
        launcher
            .remove_unverified_private_files()
            .expect("an inactive broken Runtime is removable without preparing the bundle");
        assert!(!install_root.exists());
        assert!(!backend_root.exists());
        assert_eq!(
            std::fs::read(user_state.join("config.json")).expect("preserved user state"),
            b"user state"
        );

        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn a_non_directory_backend_root_blocks_all_private_removal() {
        let root = scratch_dir("remove-backend-file");
        let install_root = root.join("application-data").join("runtime");
        let backend_root = root.join("application-data").join("backends");
        std::fs::create_dir_all(&install_root).expect("private Runtime root");
        std::fs::write(install_root.join("runtime"), b"private Runtime").expect("private Runtime file");
        std::fs::write(&backend_root, b"not a directory").expect("unsafe backend root");
        let launcher = BundledVibeLauncher::new(
            root.join("missing-bundle"),
            install_root.clone(),
            backend_root.clone(),
            BootstrapLog::disabled(),
        );

        assert!(matches!(
            launcher.remove_unverified_private_files(),
            Err(LaunchError::RuntimeRemoval)
        ));
        assert!(install_root.is_dir());
        assert!(backend_root.is_file());

        std::fs::remove_dir_all(root).ok();
    }

    #[cfg(unix)]
    #[test]
    fn a_symlink_backend_root_blocks_all_private_removal() {
        use std::os::unix::fs::symlink;

        let root = scratch_dir("remove-backend-symlink");
        let install_root = root.join("application-data").join("runtime");
        let backend_root = root.join("application-data").join("backends");
        let external = root.join("external-backends");
        std::fs::create_dir_all(&install_root).expect("private Runtime root");
        std::fs::write(install_root.join("runtime"), b"private Runtime").expect("private Runtime file");
        std::fs::create_dir_all(&external).expect("external backend root");
        std::fs::write(external.join("preserve"), b"external backend").expect("external backend file");
        symlink(&external, &backend_root).expect("unsafe backend symlink");
        let launcher = BundledVibeLauncher::new(
            root.join("missing-bundle"),
            install_root.clone(),
            backend_root,
            BootstrapLog::disabled(),
        );

        assert!(matches!(
            launcher.remove_unverified_private_files(),
            Err(LaunchError::RuntimeRemoval)
        ));
        assert!(install_root.is_dir());
        assert_eq!(
            std::fs::read(external.join("preserve")).expect("external backend preserved"),
            b"external backend"
        );

        std::fs::remove_dir_all(root).ok();
    }

    /// Writes a runnable stand-in for `vibe` and returns its path.
    ///
    /// A child process writes it, so this test process never holds a writable
    /// descriptor on a file it is about to exec. Tests run on parallel threads,
    /// and a child that another thread forks between our open and close
    /// inherits that descriptor until its own exec; exec'ing the file then
    /// fails with ETXTBSY. Writing to a temporary name and renaming does not
    /// help, because the renamed file is the same inode.
    #[cfg(unix)]
    fn write_fake_runtime(dir: &Path, body: &str) -> PathBuf {
        let executable = dir.join("vibe");
        let status = Command::new("/bin/sh")
            .args(["-c", "printf '%s' \"$2\" > \"$1\" && chmod 755 \"$1\"", "sh"])
            .arg(&executable)
            .arg(body)
            .status()
            .expect("the fake runtime writer runs");
        assert!(status.success(), "the fake runtime is written");
        executable
    }

    #[cfg(unix)]
    #[test]
    fn a_retry_discovers_a_runtime_installed_after_the_first_attempt() {
        let dir = scratch_dir("installed-after-retry");
        let executable = dir.join("vibe");
        let launcher = InstalledVibeLauncher {
            candidates: vec![executable],
        };

        assert!(matches!(launcher.resolve(), Err(LaunchError::ExecutableNotFound)));
        write_fake_runtime(&dir, "#!/bin/sh\nexit 0\n");
        assert!(launcher.resolve().is_ok(), "the retry must see the new installation");

        std::fs::remove_dir_all(&dir).ok();
    }

    #[cfg(unix)]
    #[test]
    fn one_attempt_does_not_switch_executables_between_endpoint_and_launch() {
        let first_dir = scratch_dir("attempt-first");
        let second_dir = scratch_dir("attempt-second");
        let first = write_fake_runtime(&first_dir, "#!/bin/sh\nexit 0\n");
        let second = write_fake_runtime(&second_dir, "#!/bin/sh\nexit 0\n");
        let launcher = InstalledVibeLauncher {
            candidates: vec![first.clone(), second],
        };

        let resolved = launcher.resolve().expect("the first executable resolves");
        std::fs::remove_file(first).expect("the first executable is removed");
        assert!(
            matches!(resolved.launch(false), Err(LaunchError::Spawn(_))),
            "an in-flight attempt must not silently switch to the second candidate"
        );
        assert!(
            launcher.resolve().is_ok(),
            "the next attempt may resolve the remaining candidate"
        );

        std::fs::remove_dir_all(&first_dir).ok();
        std::fs::remove_dir_all(&second_dir).ok();
    }

    /// The launch is detached, so the recording appears asynchronously.
    #[cfg(unix)]
    fn wait_for_file(path: &Path) -> String {
        for _ in 0..200 {
            if let Ok(contents) = std::fs::read_to_string(path) {
                if !contents.is_empty() {
                    return contents;
                }
            }
            std::thread::sleep(std::time::Duration::from_millis(25));
        }
        panic!("{} was never written", path.display());
    }

    /// A launcher of this shell's own Runtime, whose CLI is of the shell's version.
    #[cfg(unix)]
    fn identified(executable: PathBuf) -> ResolvedVibeExecutable {
        ResolvedVibeExecutable {
            command: RuntimeCommand::installed(executable),
            expected_runtime_id: Some("a".repeat(64)),
            cleanup: None,
            pointer: None,
            log: BootstrapLog::disabled(),
            login_path: OnceLock::new(),
            wants_runtime_replaced: AtomicBool::new(false),
        }
    }

    /// A lookup that failed, or a version manager installed while the app
    /// stays open, must not outlive the start attempt it served: the next
    /// attempt asks the login shell again, while one attempt asks only once.
    #[cfg(unix)]
    #[test]
    fn each_start_attempt_looks_up_the_login_path_once() {
        let dir = scratch_dir("login-path-per-attempt");
        let executable = write_fake_runtime(&dir, "#!/bin/sh\nexit 0\n");
        let log_path = dir.join("bootstrap.log");
        let lookups = || {
            std::fs::read_to_string(&log_path)
                .unwrap_or_default()
                .lines()
                .filter(|line| line.contains(" runtime.login_path "))
                .count()
        };

        for attempt in 1..=2 {
            let resolved = ResolvedVibeExecutable {
                log: BootstrapLog::at(log_path.clone()),
                ..identified(executable.clone())
            };
            resolved.prepare_launch();
            resolved.launch(false).expect("the fake runtime starts");
            assert_eq!(lookups(), attempt, "attempt {attempt}");
        }
        std::fs::remove_dir_all(&dir).ok();
    }

    /// Asserts the launch contract against what the operating system actually
    /// receives, rather than against the constant the code was built from.
    #[cfg(unix)]
    #[test]
    fn the_runtime_is_started_headless_and_marked_as_shell_started() {
        // Only this shell's own Runtime is asked to hand over: an installed
        // CLI may predate the flag, and would refuse the start.
        for (identified_launcher, hand_over, expected) in [
            (false, true, &["start", "--no-open-browser", "shell=1"][..]),
            (
                true,
                false,
                &[
                    "start",
                    "--no-open-browser",
                    "--desktop-receipt",
                    "--desktop-receipt-version",
                    "4",
                    "--desktop-ready-timeout",
                    "37",
                    "shell=1",
                ][..],
            ),
            (
                true,
                true,
                &[
                    "start",
                    "--no-open-browser",
                    "--desktop-receipt",
                    "--desktop-receipt-version",
                    "4",
                    "--desktop-ready-timeout",
                    "37",
                    "--hand-over",
                    "shell=1",
                ][..],
            ),
        ] {
            let dir = scratch_dir("launch");
            let recording = dir.join("argv");
            let executable = write_fake_runtime(
                &dir,
                &format!(
                    "#!/bin/sh\nprintf '%s\\n' \"$@\" \"shell=$AVIBE_DESKTOP_SHELL\" > \"{}\"\n",
                    recording.display()
                ),
            );

            let resolved: Arc<dyn ResolvedRuntimeLauncher> = if identified_launcher {
                Arc::new(identified(executable))
            } else {
                InstalledVibeLauncher {
                    candidates: vec![executable],
                }
                .resolve()
                .expect("the fake runtime resolves")
            };
            let launched = resolved
                .launch_with_ready_timeout(hand_over, Duration::from_secs(37))
                .expect("the fake runtime starts");
            assert!(launched.pid > 0);

            let recorded = wait_for_file(&recording);
            // Without --no-open-browser the Runtime would open a second window
            // onto the Workbench, in the system browser.
            assert_eq!(recorded.lines().collect::<Vec<_>>(), expected);

            std::fs::remove_dir_all(&dir).ok();
        }
    }

    #[cfg(unix)]
    #[test]
    fn keep_unresponsive_ui_env_is_stamped_only_when_opted_in() {
        for (keep_ui, expected) in [(true, "keep=1"), (false, "keep=")] {
            let dir = scratch_dir("keep-ui");
            let recording = dir.join("env");
            let executable = write_fake_runtime(
                &dir,
                &format!(
                    "#!/bin/sh\nprintf 'keep=%s\\n' \"${{AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI:-}}\" > \"{}\"\n",
                    recording.display()
                ),
            );
            let resolved: Arc<dyn ResolvedRuntimeLauncher> = Arc::new(identified(executable));
            let launched = resolved
                .launch_with_options(false, Duration::from_secs(37), keep_ui)
                .expect("launch with options");
            assert!(launched.pid > 0);
            assert_eq!(wait_for_file(&recording).trim(), expected);
            std::fs::remove_dir_all(&dir).ok();
        }
    }

    #[cfg(unix)]
    #[test]
    fn update_drain_uses_the_frozen_launcher_and_explicit_owned_home() {
        let dir = scratch_dir("update-drain");
        let recording = dir.join("argv");
        let executable = write_fake_runtime(
            &dir,
            &format!(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" \"home=$AVIBE_HOME\" \"shell=$AVIBE_DESKTOP_SHELL\" > \"{}\"\nprintf '%s\\n' '{{\"instance\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"owner_pid\":101,\"owner_start_token\":\"30.0\"}}'\n",
                recording.display()
            ),
        );
        let resolved = identified(executable);
        assert_eq!(
            resolved.managed_restart_drain(&["prepare", "token", "owned", "holder"], &dir),
            (
                crate::update_drain::DrainOutcome::Prepared,
                Some(crate::update_drain::ControllerReceipt {
                    instance: "a".repeat(32),
                    owner_pid: 101,
                    owner_start_token: "30.0".to_owned(),
                })
            )
        );
        let recorded = std::fs::read_to_string(&recording).unwrap();
        assert_eq!(
            recorded.lines().collect::<Vec<_>>(),
            vec![
                "__desktop-update-drain",
                "prepare",
                "token",
                "owned",
                "holder",
                &format!("home={}", dir.display()),
                "shell=1"
            ]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn the_desktop_endpoint_uses_the_machine_readable_cli_contract() {
        let dir = scratch_dir("endpoint");
        let recording = dir.join("endpoint-argv");
        let executable = write_fake_runtime(
            &dir,
            &format!(
                "#!/bin/sh\nprintf '%s\\n' \"$@\" \"shell=$AVIBE_DESKTOP_SHELL\" > \"{}\"\nprintf '%s\\n' '{{\"schema_version\":1,\"origin\":\"http://127.0.0.1:6123\"}}'\n",
                recording.display()
            ),
        );
        let launcher = InstalledVibeLauncher {
            candidates: vec![executable],
        };

        let endpoint = launcher
            .resolve()
            .expect("the fake runtime resolves")
            .endpoint()
            .expect("descriptor is accepted");

        assert_eq!(endpoint.as_str(), "http://127.0.0.1:6123");
        assert_eq!(
            wait_for_file(&recording).lines().collect::<Vec<_>>(),
            ["desktop", "endpoint", "--json", "shell=1"],
        );
        std::fs::remove_dir_all(&dir).ok();
    }

    /// The cue reaches the bootstrap run through this launcher, and the log
    /// keeps the one record of why a launch restarted a Runtime that was ready.
    /// A CLI that does not send it, as every CLI before the cue, asks nothing.
    #[cfg(unix)]
    #[test]
    fn the_endpoint_answer_carries_the_clis_request_to_replace_its_runtime() {
        for (descriptor, replaced) in [
            (r#"{"schema_version":1,"origin":"http://127.0.0.1:5123"}"#, false),
            (
                include_str!("../../../tests/fixtures/desktop_endpoint_replace_runtime.json").trim_end(),
                true,
            ),
        ] {
            let dir = scratch_dir("endpoint-replace-cue");
            let executable = write_fake_runtime(&dir, &format!("#!/bin/sh\nprintf '%s\\n' '{descriptor}'\n"));
            let log_path = dir.join("bootstrap.log");
            let resolved = ResolvedVibeExecutable {
                log: BootstrapLog::at(log_path.clone()),
                ..identified(executable)
            };

            assert!(
                !resolved.wants_runtime_replaced(),
                "nothing is asked before the CLI answers"
            );
            let origin = resolved.endpoint().expect("descriptor is accepted");

            assert_eq!(origin.as_str(), "http://127.0.0.1:5123");
            assert_eq!(resolved.wants_runtime_replaced(), replaced, "{descriptor}");
            let written = std::fs::read_to_string(&log_path).expect("the query is recorded");
            assert_eq!(written.contains("replace_runtime=\"true\""), replaced, "{written}");
            std::fs::remove_dir_all(&dir).ok();
        }
    }

    /// Longer than the 10s budget that cut off cold first launches, short enough
    /// that the desktop-shell job barely notices. The number only has to sit
    /// between the old budget and the new one; the assertion is that a slow
    /// endpoint is waited for, not that it answers at any particular moment.
    #[cfg(unix)]
    const SLOW_ENDPOINT_SECONDS: u64 = 12;

    /// A first launch extracts the runtime tree and then immediately asks it for
    /// its address, so the interpreter pays for a whole cold tree on that one
    /// call -- measured at 15.8s to 20.0s, against 2.3s once warm. The old budget
    /// killed the child at 10s and the user met `runtime_discovery_failed` on
    /// every fresh install, while a second launch worked and hid it from us.
    ///
    /// This drives the real `query_endpoint` deadline with a command that genuinely
    /// outlives the old budget, so it fails on the constant rather than on a value
    /// read back from it.
    #[cfg(unix)]
    #[test]
    fn a_slow_cold_endpoint_is_waited_for_rather_than_killed() {
        let dir = scratch_dir("endpoint-cold-start");
        let executable = write_fake_runtime(
            &dir,
            &format!(
                "#!/bin/sh\nsleep {}\nprintf '%s\\n' '{{\"schema_version\":1,\"origin\":\"http://127.0.0.1:6123\"}}'\n",
                SLOW_ENDPOINT_SECONDS
            ),
        );
        let launcher = InstalledVibeLauncher {
            candidates: vec![executable],
        };

        let endpoint = launcher
            .resolve()
            .expect("the fake runtime resolves")
            .endpoint()
            .expect("an endpoint slower than the old budget still answers");

        assert_eq!(endpoint.as_str(), "http://127.0.0.1:6123");
        std::fs::remove_dir_all(&dir).ok();
    }

    /// Every `.pyc` file and `__pycache__` directory under a tree.
    #[cfg(unix)]
    fn tree_bytecode(root: &Path) -> Vec<PathBuf> {
        let mut found = Vec::new();
        let mut pending = vec![root.to_owned()];
        while let Some(directory) = pending.pop() {
            let Ok(entries) = std::fs::read_dir(&directory) else {
                continue;
            };
            for entry in entries.flatten() {
                let path = entry.path();
                if path.is_dir() {
                    if path.file_name() == Some(OsStr::new("__pycache__")) {
                        found.push(path);
                    } else {
                        pending.push(path);
                    }
                } else if path.extension() == Some(OsStr::new("pyc")) {
                    found.push(path);
                }
            }
        }
        found
    }

    /// The bug that invalidated an install on every launch, and the one test
    /// that could have caught it.
    ///
    /// `RuntimeCommand::private` asks for no bytecode twice: once by flag and
    /// once by environment variable. Only the flag works — `-I` implies `-E`,
    /// which makes the interpreter ignore every PYTHON* variable, including the
    /// one set right beside it. Nothing about that is visible in the code; it is
    /// only visible in what a real interpreter leaves on disk. So this runs the
    /// real interpreter with the real prefix arguments and the real environment,
    /// substituting only the module to import, and counts the files written.
    #[cfg(unix)]
    #[test]
    fn the_private_interpreter_writes_no_bytecode_into_its_own_install_tree() {
        let python = env::split_paths(&env::var_os("PATH").unwrap_or_default())
            .map(|entry| entry.join("python3"))
            .find(|candidate| is_executable_file(candidate))
            .expect("a python3 interpreter to run the private command against");
        let dir = scratch_dir("no-bytecode");
        let tree = dir.join("runtime");
        let package = tree.join("avibe_bytecode_probe");
        std::fs::create_dir_all(&package).expect("probe package directory");
        std::fs::write(package.join("__init__.py"), "VALUE = 1\n").expect("probe package");
        std::fs::write(package.join("module.py"), "from . import VALUE\n").expect("probe module");

        let command = RuntimeCommand::private(
            tree.clone(),
            python,
            tree.join("tools/bin/node"),
            tree.join("tools/npm/bin/npm-cli.js"),
            dir.join("backends"),
            &"a".repeat(64),
            None,
        );
        let mut process = Command::new(&command.executable);
        for (name, value) in &command.environment {
            process.env(name, value);
        }
        // Everything up to `-m vibe`, which is the part that cannot resolve here.
        for argument in command.prefix_args.iter().take_while(|argument| *argument != "-m") {
            process.arg(argument);
        }
        // `-I` also drops PYTHONPATH, so the probe package is put on the path
        // the only way an isolated interpreter still accepts.
        let status = process
            .arg("-c")
            .arg(format!(
                "import sys; sys.path.insert(0, {:?}); import avibe_bytecode_probe.module",
                tree.display().to_string()
            ))
            .status()
            .expect("the private interpreter runs");
        assert!(status.success(), "the probe import itself must succeed: {status}");

        let bytecode = tree_bytecode(&tree);
        assert!(
            bytecode.is_empty(),
            "the Runtime wrote bytecode into the tree `verify_installed_tree` checks: {bytecode:?}"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// `-I` shields the one interpreter it is passed to, not the ones that
    /// interpreter starts. The Controller and the UI copy `os.environ` and run
    /// without it, so a `PYTHONHOME` the shell happened to be launched with
    /// aborted both before readiness.
    ///
    /// The shell's own environment is modelled rather than mutated: the
    /// variables are set on the child the way inheritance would deliver them,
    /// and passed as the inherited set, so no other test thread sees a change to
    /// this process's environment while it spawns.
    #[cfg(unix)]
    #[test]
    fn the_private_runtime_does_not_hand_the_shells_python_variables_to_its_descendants() {
        let python = env::split_paths(&env::var_os("PATH").unwrap_or_default())
            .map(|entry| entry.join("python3"))
            .find(|candidate| is_executable_file(candidate))
            .expect("a python3 interpreter to run the private command against");
        let dir = scratch_dir("python-environment");
        let tree = dir.join("runtime");
        std::fs::create_dir_all(&tree).expect("runtime directory");
        let command = RuntimeCommand::private(
            tree.clone(),
            python,
            tree.join("tools/bin/node"),
            tree.join("tools/npm/bin/npm-cli.js"),
            dir.join("backends"),
            &"a".repeat(64),
            None,
        );
        let inherited = [
            (
                OsString::from("PYTHONHOME"),
                dir.join("no-such-python-home").into_os_string(),
            ),
            (
                OsString::from("PYTHONPATH"),
                dir.join("outside-the-verified-tree").into_os_string(),
            ),
            (OsString::from("AVIBE_UNRELATED_INHERITED"), OsString::from("kept")),
        ];

        let mut process = Command::new(&command.executable);
        for (name, value) in &inherited {
            process.env(name, value);
        }
        command.apply_environment(&mut process, env::vars_os().chain(inherited.iter().cloned()));
        for argument in command.prefix_args.iter().take_while(|argument| *argument != "-m") {
            process.arg(argument);
        }
        // What the Runtime would see, and whether a descendant started the way
        // `cmd_start` starts the Controller -- no `-I`, `os.environ` copied --
        // gets as far as running a statement.
        let output = process
            .arg("-c")
            .arg(concat!(
                "import json, os, subprocess, sys; ",
                "child = subprocess.run([sys.executable, '-c', 'pass'], env=dict(os.environ)); ",
                "print(json.dumps({'python': {k: v for k, v in os.environ.items() if k.startswith('PYTHON')}, ",
                "'unrelated': os.environ.get('AVIBE_UNRELATED_INHERITED'), 'descendant': child.returncode}))",
            ))
            .stderr(Stdio::null())
            .output()
            .expect("the private interpreter runs");
        assert!(
            output.status.success(),
            "the private interpreter itself must run: {output:?}"
        );
        let report: serde_json::Value =
            serde_json::from_slice(&output.stdout).expect("the child reports its environment");

        assert_eq!(
            report["python"],
            serde_json::json!({"PYTHONDONTWRITEBYTECODE": "1"}),
            "only the Runtime's own Python variable may reach it"
        );
        assert_eq!(
            report["unrelated"], "kept",
            "only Python startup variables are withheld"
        );
        assert_eq!(
            report["descendant"], 0,
            "a descendant interpreter without -I must start"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn python_startup_variables_are_recognised_by_prefix() {
        assert!(is_python_startup_variable(OsStr::new("PYTHONHOME")));
        assert!(is_python_startup_variable(OsStr::new("PYTHONSTARTUP")));
        assert!(!is_python_startup_variable(OsStr::new("PATH")));
        assert!(!is_python_startup_variable(OsStr::new("VIRTUAL_ENV")));
        assert_eq!(is_python_startup_variable(OsStr::new("PythonPath")), cfg!(windows));
    }

    /// The stderr this used to send to the null device is where the cause lives.
    #[cfg(unix)]
    #[test]
    fn a_failed_endpoint_query_records_its_stderr_and_exit_status() {
        let dir = scratch_dir("endpoint-stderr");
        let executable = write_fake_runtime(
            &dir,
            "#!/bin/sh\nprintf '%s\\n' 'Traceback (most recent call last):' 'ModuleNotFoundError: vibe' >&2\nexit 3\n",
        );
        let log = BootstrapLog::at(dir.join("bootstrap.log"));

        let failure = query_endpoint(&RuntimeCommand::installed(executable), &log);

        assert!(matches!(failure, Err(LaunchError::EndpointExit)));
        let written = std::fs::read_to_string(dir.join("bootstrap.log")).expect("the attempt is recorded");
        assert_eq!(written.lines().count(), 1, "one attempt is one record: {written}");
        assert!(written.contains("endpoint.query"), "{written}");
        assert!(written.contains("outcome=\"exit_failed\""), "{written}");
        assert!(written.contains("exit=\"3\""), "{written}");
        assert!(
            written.contains("ModuleNotFoundError: vibe"),
            "the discarded stderr is the whole point: {written}"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// A timeout is the failure we could least explain, so it must not be the
    /// one that records nothing: the child is killed, and what it said before
    /// that is still collected.
    #[cfg(unix)]
    #[test]
    fn an_endpoint_that_never_answers_records_the_timeout_rather_than_nothing() {
        let dir = scratch_dir("endpoint-timeout");
        // The fixture runs twice. The first run takes the `exit 0` branch and
        // only leaves the flag behind; the second finds it and blocks forever,
        // which is the child this test is about.
        //
        // The warm-up is not decoration. Measured under a full `cargo test`, the
        // FIRST execution of a just-written executable takes ~4.8s to reach its
        // own first line -- macOS evaluates a new binary before it runs -- while
        // every later one takes ~10-25ms. Inside a sub-second deadline that cost
        // lands on the wrong side of the kill, and the test then proves nothing
        // while looking like a timing flake. Paying it through a run that exits
        // on its own moves it outside the window by construction rather than by
        // choosing a budget large enough to hide it.
        //
        // `exec` so the sleep replaces the shell: one process to kill, and the
        // stderr pipe closes with it rather than being held open by a survivor.
        // The message goes through the external `echo` because `exec` replaces
        // the image without flushing whatever the shell still holds in its own
        // stdio buffers.
        let warmed = dir.join("warmed");
        let executable = write_fake_runtime(
            &dir,
            &format!(
                "#!/bin/sh\n/bin/echo 'still importing' >&2\nif [ -e {flag} ]; then exec sleep 30; fi\n: > {flag}\nexit 0\n",
                flag = warmed.display()
            ),
        );
        let warm_up = Command::new(&executable)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .expect("the fixture runs");
        assert!(
            warm_up.success() && warmed.exists(),
            "the warm-up run must complete: {warm_up}"
        );
        let log = BootstrapLog::at(dir.join("bootstrap.log"));

        let failure = query_endpoint_within(
            &RuntimeCommand::installed(executable),
            &log,
            Duration::from_millis(1_500),
        );

        assert!(matches!(failure, Err(LaunchError::EndpointTimeout)));
        let written = std::fs::read_to_string(dir.join("bootstrap.log")).expect("the attempt is recorded");
        let records: Vec<&str> = written.lines().collect();
        assert_eq!(
            records.len(),
            2,
            "a hang is repeated once, then reported, never retried without end: {written}"
        );
        for (record, attempt) in records.iter().zip(["1", "2"]) {
            assert!(record.contains("outcome=\"timeout\""), "{written}");
            assert!(record.contains(&format!("attempt=\"{attempt}\"")), "{written}");
        }
        assert!(
            !written.contains(" exit="),
            "a child that was killed has no exit status to report: {written}"
        );
        assert!(
            written.contains("still importing"),
            "output from before the kill is still worth having: {written}"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// #2316: on an IO-starved disk the first run of a freshly extracted tree
    /// outlived the whole budget, and the update stopped on a failure page. What
    /// made that run slow is paid once, so the run after the kill answers.
    ///
    /// The fixture's first query stands in for the cold run: it leaves the flag
    /// behind and then blocks past the deadline. Every later query finds the flag
    /// and answers. The warm-up run (no arguments) pays this executable's own
    /// first-exec cost outside the deadline, for the reason given in the test
    /// above.
    #[cfg(unix)]
    #[test]
    fn a_cold_endpoint_killed_at_its_deadline_answers_on_the_repeat() {
        let dir = scratch_dir("endpoint-cold-repeat");
        let paid = dir.join("paid");
        let executable = write_fake_runtime(
            &dir,
            &format!(
                "#!/bin/sh\n[ \"$1\" = desktop ] || exit 0\nif [ -e {flag} ]; then printf '%s\\n' '{{\"schema_version\":1,\"origin\":\"http://127.0.0.1:6123\"}}'; exit 0; fi\n: > {flag}\nexec sleep 30\n",
                flag = paid.display()
            ),
        );
        let warm_up = Command::new(&executable)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .expect("the fixture runs");
        assert!(
            warm_up.success() && !paid.exists(),
            "the warm-up run must not pay the cold run"
        );
        let log = BootstrapLog::at(dir.join("bootstrap.log"));

        let endpoint = query_endpoint_within(
            &RuntimeCommand::installed(executable),
            &log,
            Duration::from_millis(1_500),
        )
        .expect("the run after a timed-out cold run answers");

        assert_eq!(endpoint.origin.as_str(), "http://127.0.0.1:6123");
        let written = std::fs::read_to_string(dir.join("bootstrap.log")).expect("both runs are recorded");
        let records: Vec<&str> = written.lines().collect();
        assert_eq!(records.len(), 2, "{written}");
        assert!(
            records[0].contains("outcome=\"timeout\"") && records[0].contains("attempt=\"1\""),
            "{written}"
        );
        assert!(
            records[1].contains("outcome=\"ok\"") && records[1].contains("attempt=\"2\""),
            "{written}"
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// Reused against extracted is the line that settles whether an install is
    /// quietly reinstalling itself on every launch.
    #[test]
    fn a_prepare_records_whether_it_reused_an_install_or_extracted_one() {
        let dir = scratch_dir("prepare-record");
        let log = BootstrapLog::at(dir.join("bootstrap.log"));
        let installed = |reused: bool| InstalledPrivateRuntime {
            root: PathBuf::from("/installs/3.1.1/20aa5822aa3595e1"),
            python: PathBuf::from("/installs/3.1.1/20aa5822aa3595e1/python/bin/python3"),
            node: PathBuf::from("/installs/3.1.1/20aa5822aa3595e1/tools/bin/node"),
            npm_cli: PathBuf::from("/installs/3.1.1/20aa5822aa3595e1/tools/npm/bin/npm-cli.js"),
            runtime_id: "a".repeat(64),
            reused,
        };

        record_runtime_prepare(&log, &Ok(installed(true)), Duration::from_millis(5_123));
        record_runtime_prepare(&log, &Ok(installed(false)), Duration::from_millis(41_000));
        record_runtime_prepare(
            &log,
            &Err(PrivateRuntimeError::ArchiveVerification),
            Duration::from_millis(12),
        );

        let written = std::fs::read_to_string(dir.join("bootstrap.log")).expect("the attempts are recorded");
        let records: Vec<&str> = written.lines().collect();
        assert_eq!(records.len(), 3, "{written}");
        assert!(
            records[0].contains("outcome=\"reused\"")
                && records[0].contains("ms=\"5123\"")
                // The install directory is named for the payload digest, which is
                // what makes a user-sent log identify its own build.
                && records[0].contains("20aa5822aa3595e1"),
            "{}",
            records[0]
        );
        assert!(records[1].contains("outcome=\"extracted\""), "{}", records[1]);
        assert!(
            records[2].contains("outcome=\"failed\"") && records[2].contains("ArchiveVerification"),
            "{}",
            records[2]
        );

        std::fs::remove_dir_all(&dir).ok();
    }

    /// A slot withdrawn by the audit is the one reason a later launch
    /// reinstalls without a failure of its own, so the log has to say so.
    #[test]
    fn an_audit_records_whether_the_reused_slot_was_intact() {
        let dir = scratch_dir("audit-record");
        let log = BootstrapLog::at(dir.join("bootstrap.log"));

        record_runtime_audit(&log, &Ok(()), Duration::from_millis(2_400));
        record_runtime_audit(
            &log,
            &Err(PrivateRuntimeError::ArchiveVerification),
            Duration::from_millis(900),
        );

        let written = std::fs::read_to_string(dir.join("bootstrap.log")).expect("the audits are recorded");
        let records: Vec<&str> = written.lines().collect();
        assert_eq!(records.len(), 2, "{written}");
        assert!(
            records[0].contains("runtime.audit") && records[0].contains("outcome=\"intact\""),
            "{}",
            records[0]
        );
        assert!(
            records[1].contains("outcome=\"failed\"") && records[1].contains("ArchiveVerification"),
            "{}",
            records[1]
        );
        std::fs::remove_dir_all(&dir).ok();
    }

    /// Each bootstrap retry resolves the Runtime again; only the first reuse of
    /// a slot in this process pays for its full hash.
    #[test]
    fn a_slot_is_audited_once_per_process() {
        let root = scratch_dir("audit-claim").join("3.1.1/20aa5822aa3595e1");

        assert!(claim_audit(&root));
        assert!(!claim_audit(&root));
        assert!(claim_audit(&root.with_file_name("20aa5822aa3595e1-repair")));
    }

    /// The bootstrap loop aborts a doomed wait on this verdict, so it has to be
    /// right in every direction: a launcher that refused or failed must be
    /// visible, the ordinary `vibe start` — which exits 0 once the Runtime is
    /// up — must never be mistaken for one, and a handover verdict is read only
    /// from a CLI that speaks the handover contract.
    #[cfg(unix)]
    #[test]
    fn a_launcher_exit_is_read_by_the_start_contract_it_was_launched_under() {
        for (identified_launcher, hand_over, code, expected) in [
            (true, true, 0, LaunchExit::Started),
            (true, true, 3, LaunchExit::HandoverRefused),
            (true, false, 3, LaunchExit::HandoverRefused),
            (true, true, 2, LaunchExit::HandoverFailed),
            // Without a handover, a 2 is an ordinary failure, such as a usage error.
            (true, false, 2, LaunchExit::Failed),
            (true, true, 1, LaunchExit::Failed),
            // An installed CLI never hands over, so its 3 and 2 are failures.
            (false, true, 3, LaunchExit::Failed),
            (false, true, 2, LaunchExit::Failed),
            (false, false, 0, LaunchExit::Started),
        ] {
            let dir = scratch_dir("launch-exit");
            let executable = write_fake_runtime(&dir, &format!("#!/bin/sh\nexit {code}\n"));
            let resolved: Arc<dyn ResolvedRuntimeLauncher> = if identified_launcher {
                Arc::new(identified(executable))
            } else {
                InstalledVibeLauncher {
                    candidates: vec![executable],
                }
                .resolve()
                .expect("the fake runtime resolves")
            };
            let launched = resolved.launch(hand_over).expect("the fake runtime starts");
            // The wait runs on a detached thread, so the verdict arrives late.
            for _ in 0..200 {
                if !launched.watch.pending() {
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(25));
            }
            assert_eq!(
                launched.watch.exit(),
                Some(expected),
                "identified={identified_launcher} hand_over={hand_over} exit={code}"
            );
            std::fs::remove_dir_all(&dir).ok();
        }
    }

    #[test]
    fn private_runtime_commands_isolate_python_and_expose_only_the_vibe_shim() {
        let runtime_root = PathBuf::from("/private/runtime");
        let python = PathBuf::from("/private/runtime/python/bin/python3");
        let node = PathBuf::from("/private/runtime/tools/bin/node");
        let npm_cli = PathBuf::from("/private/runtime/tools/npm/bin/npm-cli.js");
        let backends_root = PathBuf::from("/private/backends");
        let inherited = env::join_paths([PathBuf::from("/usr/bin")]).expect("PATH");
        let expected_node = node.clone().into_os_string();
        let expected_npm_cli = npm_cli.clone().into_os_string();
        let expected_backends_root = backends_root.clone().into_os_string();

        let command = RuntimeCommand::private(
            runtime_root.clone(),
            python.clone(),
            node.clone(),
            npm_cli,
            backends_root,
            &"a".repeat(64),
            None,
        );
        let path_entries: Vec<_> = env::split_paths(&command.path(Some(&inherited)).expect("private PATH")).collect();
        assert_eq!(path_entries, [runtime_root.join("bin"), PathBuf::from("/usr/bin")]);

        assert_eq!(command.executable, python);
        assert_eq!(
            command.prefix_args,
            [
                OsString::from("-I"),
                OsString::from("-B"),
                OsString::from("-m"),
                OsString::from("vibe")
            ]
        );
        let environment: std::collections::HashMap<_, _> = command.environment.into_iter().collect();
        assert!(
            !environment.contains_key(OsStr::new("PATH")),
            "PATH is composed per command, from the PATH that command inherits"
        );
        assert_eq!(
            environment.get(OsStr::new("VIBE_SHOW_RUNTIME_NODE_BIN")),
            Some(&expected_node)
        );
        assert_eq!(
            environment.get(OsStr::new(DESKTOP_NPM_CLI_ENV)),
            Some(&expected_npm_cli)
        );
        assert_eq!(
            environment.get(OsStr::new(DESKTOP_BACKENDS_ROOT_ENV)),
            Some(&expected_backends_root)
        );
        assert_eq!(
            environment.get(OsStr::new(DESKTOP_MANAGED_RUNTIME_ENV)),
            Some(&OsString::from("1"))
        );
        assert_eq!(
            environment.get(OsStr::new(DESKTOP_RUNTIME_ROOT_ENV)),
            Some(&runtime_root.into_os_string())
        );
        assert_eq!(
            environment.get(OsStr::new("AVIBE_DESKTOP_RUNTIME_ID")),
            Some(&OsString::from("a".repeat(64)))
        );
        assert_eq!(
            environment.get(OsStr::new("PYTHONDONTWRITEBYTECODE")),
            Some(&OsString::from("1"))
        );
    }
    /// The Runtime a desktop launch starts must see the PATH the user's login
    /// shell has, not the one launchd gave the application: an npm-installed
    /// backend is a `#!/usr/bin/env node` script, and nvm's `node` is only on
    /// the former (#2378).
    #[cfg(unix)]
    #[test]
    fn the_runtime_start_inherits_the_login_shell_path() {
        let dir = scratch_dir("login-path");
        let recording = dir.join("path");
        let executable = write_fake_runtime(
            &dir,
            &format!("#!/bin/sh\nprintf '%s' \"$PATH\" > \"{}\"\n", recording.display()),
        );
        let runtime = RuntimeCommand::installed(executable);
        let login_path = env::join_paths(["/login/nvm/bin", "/usr/bin", "/bin"]).expect("PATH");

        let mut child =
            spawn_detached(&runtime, false, &LoginPath::Resolved(login_path.clone()), None, false).expect("start");
        child.wait().expect("fake start exits");

        assert_eq!(wait_for_file(&recording), login_path.to_string_lossy());
        std::fs::remove_dir_all(&dir).ok();
    }

    #[cfg(unix)]
    #[test]
    fn a_private_runtime_leaves_external_npm_on_the_users_node() {
        use std::os::unix::fs::PermissionsExt;

        let dir = scratch_dir("external-npm-node");
        let tree = dir.join("Runtime With Spaces");
        let tools = tree.join("tools/bin");
        let external = dir.join("user-node/bin");
        for path in [&tools, &external] {
            std::fs::create_dir_all(path).expect("test-owned tool directory");
        }
        // The fixtures identify which interpreter /usr/bin/env selects. They
        // do not simulate npm's prefix algorithm or run any package manager.
        for (path, body) in [
            (tools.join("node"), "#!/bin/sh\nprintf 'bundled-node'\n"),
            (external.join("node"), "#!/bin/sh\nprintf 'user-node'\n"),
            (external.join("npm"), "#!/usr/bin/env node\n"),
        ] {
            std::fs::write(&path, body).expect("test executable");
            std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).expect("executable mode");
        }
        let python = write_fake_runtime(&tree, "#!/bin/sh\nexec npm\n");
        let runtime = RuntimeCommand::private(
            tree.clone(),
            python,
            tools.join("node"),
            tree.join("tools/npm/bin/npm-cli.js"),
            dir.join("backends"),
            &"a".repeat(64),
            None,
        );
        let login_path = env::join_paths([&external]).expect("test-owned PATH");

        let mut command = Command::new(&runtime.executable);
        command.env_clear().env("HOME", &dir).current_dir(&dir);
        runtime.apply(&mut command, Some(&login_path));
        let output = command.output().expect("test Runtime launches external npm");
        assert!(output.status.success(), "{:?}", output.stderr);
        assert_eq!(String::from_utf8_lossy(&output.stdout), "user-node");
        std::fs::remove_dir_all(dir).expect("remove test-owned tools");
    }

    #[test]
    fn a_private_runtime_keeps_only_its_vibe_shim_ahead_of_the_login_shell_path() {
        let runtime = RuntimeCommand::private(
            PathBuf::from("/private/runtime"),
            PathBuf::from("/private/runtime/python/bin/python3"),
            PathBuf::from("/private/runtime/tools/bin/node"),
            PathBuf::from("/private/runtime/tools/npm/bin/npm-cli.js"),
            PathBuf::from("/private/backends"),
            &"a".repeat(64),
            None,
        );
        let login_path = env::join_paths(["/login/nvm/bin", "/usr/bin"]).expect("PATH");

        let command = lifecycle_command(&runtime, &START_ARGS, Some(&login_path));

        let path = command
            .get_envs()
            .find_map(|(name, value)| (name == "PATH").then_some(value))
            .flatten()
            .expect("the start sets PATH");
        assert_eq!(
            env::split_paths(path).collect::<Vec<_>>(),
            [
                PathBuf::from("/private/runtime/bin"),
                PathBuf::from("/login/nvm/bin"),
                PathBuf::from("/usr/bin"),
            ]
        );
    }

    #[test]
    fn an_installed_runtime_inherits_path_verbatim() {
        let runtime = RuntimeCommand::installed(PathBuf::from("/test-owned/vibe"));
        let path_override = |command: &Command| {
            command
                .get_envs()
                .find_map(|(name, value)| (name == "PATH").then(|| value.map(OsStr::to_owned)))
        };

        // Discovery, the lifecycle verbs, and a start whose login PATH could
        // not be read leave this process's PATH untouched.
        assert_eq!(path_override(&lifecycle_command(&runtime, &START_ARGS, None)), None);
        assert_eq!(
            path_override(&lifecycle_command(&runtime, &stop_arguments(&"b".repeat(64)), None)),
            None
        );

        // A login PATH is passed on as the shell printed it, empty entries
        // (the current directory) included.
        let login_path = OsString::from(":/login/bin::/usr/bin:");
        assert_eq!(
            path_override(&lifecycle_command(&runtime, &START_ARGS, Some(&login_path))),
            Some(Some(login_path))
        );
    }

    /// `--desktop-receipt-version` is passed only on the bundled path, and
    /// `BundledVibeLauncher` resolves strictly to its embedded manifest's
    /// pinned runtime identity (never an older extracted Runtime in
    /// `install_root`).
    #[test]
    fn bundled_launcher_pins_runtime_identity_and_installed_launcher_never_negotiates_receipt() {
        let root = scratch_dir("pinned-receipt-version");
        let manifest = crate::private_runtime::tests::write_bundle(&root, None);
        let bundle_dir = root.join("bundle");
        let install_root = root.join("application-data").join("runtime");
        let backend_root = root.join("application-data").join("backends");
        // Seed an older Runtime tree in install_root to prove BundledVibeLauncher
        // never resolves or launches a pre-existing older CLI.
        let older_tree = install_root.join("2.9.0-old").join("0000000000000000");
        std::fs::create_dir_all(&older_tree).expect("older runtime tree");
        std::fs::write(older_tree.join(".avibe-runtime.json"), b"{\"archive_sha256\":\"0\"}").expect("older marker");

        let bundled = BundledVibeLauncher::new(bundle_dir, install_root, backend_root, BootstrapLog::disabled());
        let resolved = bundled.resolve().expect("pinned bundled runtime resolves");
        assert_eq!(
            resolved.expected_runtime_id(),
            Some(manifest.archive_sha256.as_str()),
            "bundled launcher must pin its own manifest runtime_id"
        );
        let bundled_args = desktop_start_arguments(Duration::from_secs(60));
        assert!(
            bundled_args
                .windows(2)
                .any(|pair| pair == ["--desktop-receipt-version", "4"]),
            "bundled start arguments must negotiate receipt version 4: {bundled_args:?}"
        );
        assert!(
            !START_ARGS.iter().any(|arg| arg.starts_with("--desktop-receipt")),
            "installed/attached launcher must never pass --desktop-receipt* flags: {START_ARGS:?}"
        );

        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn avibe_home_dir_matches_python_precedence() {
        let root = scratch_dir("avibe-home-precedence");
        let home = root.join("home");
        std::fs::create_dir_all(&home).expect("home dir");

        // Explicit AVIBE_HOME wins outright.
        let custom = root.join("custom-home");
        assert_eq!(
            avibe_home_dir(Some(custom.as_os_str()), Some(&home)),
            Some(custom.clone())
        );
        // Leading `~` and `~/` expand against `home` (including redundant slashes);
        // `~otheruser` defers to Python.
        assert_eq!(avibe_home_dir(Some(OsStr::new("~")), Some(&home)), Some(home.clone()));
        assert_eq!(avibe_home_dir(Some(OsStr::new("~/")), Some(&home)), Some(home.clone()));
        assert_eq!(
            avibe_home_dir(Some(OsStr::new("~///")), Some(&home)),
            Some(home.clone())
        );
        assert_eq!(
            avibe_home_dir(Some(OsStr::new("~/alt-avibe")), Some(&home)),
            Some(home.join("alt-avibe"))
        );
        assert_eq!(
            avibe_home_dir(Some(OsStr::new("~//custom")), Some(&home)),
            Some(home.join("custom"))
        );
        assert_eq!(
            avibe_home_dir(Some(OsStr::new("~///nested/avibe")), Some(&home)),
            Some(home.join("nested/avibe"))
        );
        assert_eq!(avibe_home_dir(Some(OsStr::new("~otheruser/.avibe")), Some(&home)), None);

        // Neither `.avibe` nor `.vibe_remote` exists -> defaults to `.avibe`.
        assert_eq!(avibe_home_dir(None, Some(&home)), Some(home.join(AVIBE_HOME_DIRNAME)));

        // Legacy `.vibe_remote` is chosen when `.avibe` is absent.
        let legacy = home.join(LEGACY_HOME_DIRNAME);
        std::fs::create_dir_all(&legacy).expect("legacy dir");
        assert_eq!(avibe_home_dir(None, Some(&home)), Some(legacy));

        // `.avibe` takes precedence once present.
        let modern = home.join(AVIBE_HOME_DIRNAME);
        std::fs::create_dir_all(&modern).expect("modern dir");
        assert_eq!(avibe_home_dir(None, Some(&home)), Some(modern));

        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn fast_origin_hint_parses_config_and_rejects_ambiguous_or_invalid_inputs() {
        let accepted = [
            ("{}", "http://127.0.0.1:5123"),
            (r#"{"ui":null}"#, "http://127.0.0.1:5123"),
            (r#"{"ui":{}}"#, "http://127.0.0.1:5123"),
            (r#"{"ui":{"setup_host":"","setup_port":6123}}"#, "http://127.0.0.1:6123"),
            (
                r#"{"ui":{"setup_host":"127.0.0.1","setup_port":6123}}"#,
                "http://127.0.0.1:6123",
            ),
            (
                r#"{"ui":{"setup_host":"0.0.0.0","setup_port":6123}}"#,
                "http://127.0.0.1:6123",
            ),
            (
                r#"{"ui":{"setup_host":"*","setup_port":6123}}"#,
                "http://127.0.0.1:6123",
            ),
            (
                r#"{"ui":{"setup_host":"100.97.103.112","setup_port":6123}}"#,
                "http://127.0.0.1:6123",
            ),
            (r#"{"ui":{"setup_host":"::1","setup_port":6123}}"#, "http://[::1]:6123"),
            (
                r#"{"ui":{"setup_host":"[::1]","setup_port":6123}}"#,
                "http://[::1]:6123",
            ),
            (r#"{"ui":{"setup_host":"::","setup_port":6123}}"#, "http://[::1]:6123"),
            (
                r#"{"ui":{"setup_host":"fd7a:115c::1","setup_port":6123}}"#,
                "http://[::1]:6123",
            ),
            (
                r#"{"ui":{"setup_host":"localhost","setup_port":6123}}"#,
                "http://127.0.0.1:6123",
            ),
            (
                r#"{"ui":{"setup_host":"localhost","setup_port":6123},"remote_access":{"vibe_cloud":{"enabled":false}}}"#,
                "http://127.0.0.1:6123",
            ),
            (
                r#"{"ui":{"setup_host":"100.97.103.112","setup_port":6123},"remote_access":{"vibe_cloud":{"enabled":true}}}"#,
                "http://127.0.0.1:6123",
            ),
            (
                r#"{"ui":{"setup_host":"fd7a:115c::1","setup_port":6123},"remote_access":{"vibe_cloud":{"enabled":true}}}"#,
                "http://[::1]:6123",
            ),
        ];
        for (raw, expected) in accepted {
            let parsed = fast_origin_hint_from_config_bytes(raw.as_bytes())
                .unwrap_or_else(|| panic!("expected origin for {raw}"));
            assert_eq!(parsed.as_str(), expected, "config {raw}");
        }

        let rejected = [
            "",
            "not json",
            "[]",
            r#"{"ui":"bad"}"#,
            r#"{"ui":{"setup_host":null}}"#,
            r#"{"ui":{"setup_host":123}}"#,
            r#"{"ui":{"setup_host":"[]"}}"#,
            r#"{"ui":{"setup_port":0}}"#,
            r#"{"ui":{"setup_port":65536}}"#,
            r#"{"ui":{"setup_port":-1}}"#,
            r#"{"ui":{"setup_port":"5123"}}"#,
            r#"{"ui":{"setup_port":true}}"#,
            r#"{"ui":{"setup_port":null}}"#,
            r#"{"ui":{"setup_port":5123.5}}"#,
            // Shell UI dev port must never be adopted via fast path.
            r#"{"ui":{"setup_host":"127.0.0.1","setup_port":1420}}"#,
            // Ambiguous `localhost` under Avibe Cloud defers to Python DNS resolution.
            r#"{"ui":{"setup_host":"localhost","setup_port":6123},"remote_access":{"vibe_cloud":{"enabled":true}}}"#,
            r#"{"ui":{"setup_host":"localhost","setup_port":6123},"remote_access":{"vibe_cloud":{"enabled":"yes"}}}"#,
            r#"{"ui":{"setup_host":"localhost","setup_port":6123},"remote_access":"bad"}"#,
        ];
        for raw in rejected {
            assert!(
                fast_origin_hint_from_config_bytes(raw.as_bytes()).is_none(),
                "config {raw:?} must fall back to endpoint()"
            );
        }
    }

    #[test]
    fn read_fast_origin_hint_handles_missing_valid_and_oversized_files() {
        let root = scratch_dir("fast-origin-file");
        let missing = root.join("missing.json");
        assert!(read_fast_origin_hint(&missing).is_none());

        let valid = root.join("config.json");
        std::fs::write(&valid, r#"{"ui":{"setup_host":"[::1]","setup_port":5432}}"#).expect("write config");
        assert_eq!(
            read_fast_origin_hint(&valid).as_ref().map(LoopbackOrigin::as_str),
            Some("http://[::1]:5432")
        );

        let oversized = root.join("oversized.json");
        std::fs::write(&oversized, vec![b' '; MAX_CONFIG_HINT_BYTES as usize + 1]).expect("write oversized");
        assert!(read_fast_origin_hint(&oversized).is_none());

        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn normalize_home_path_unifies_symlinked_legacy_home_and_rejects_uncanonicalizable() {
        let root = scratch_dir("normalize-home");
        let modern = root.join(".avibe");
        std::fs::create_dir_all(&modern).expect("create modern home");
        let _canonical_modern = normalize_home_path(&modern).expect("canonical modern home");

        let missing = root.join("future-home");
        let before_create = normalize_home_path(&missing).expect("canonical parent + leaf");
        std::fs::create_dir_all(&missing).expect("create future home");
        let after_create = normalize_home_path(&missing).expect("canonical created home");
        assert_eq!(before_create, after_create);

        let uncanonicalizable = root.join("nonexistent-parent").join("leaf");
        assert!(normalize_home_path(&uncanonicalizable).is_none());

        #[cfg(windows)]
        {
            assert!(
                !_canonical_modern.to_string_lossy().starts_with(r"\\?\"),
                "Windows AVIBE_HOME must not carry the \\\\?\\ verbatim prefix (breaks Python Path.as_uri() / SQLite URI): {:?}",
                _canonical_modern
            );
        }

        #[cfg(unix)]
        {
            let legacy = root.join(".vibe_remote");
            std::os::unix::fs::symlink(&modern, &legacy).expect("symlink legacy home");
            assert_eq!(normalize_home_path(&legacy), Some(_canonical_modern));
        }

        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn apply_clean_external_env_strips_all_desktop_and_python_variables() {
        let mut command = Command::new("vibe");
        let inherited = vec![
            (OsString::from("AVIBE_DESKTOP_RUNTIME_ID"), OsString::from("abc")),
            (OsString::from("AVIBE_DESKTOP_MANAGED_RUNTIME"), OsString::from("1")),
            (OsString::from("AVIBE_DESKTOP_SHELL"), OsString::from("1")),
            (OsString::from("AVIBE_DESKTOP_RUNTIME_ROOT"), OsString::from("/tmp/r")),
            (OsString::from("AVIBE_DESKTOP_BACKENDS_ROOT"), OsString::from("/tmp/b")),
            (OsString::from("AVIBE_DESKTOP_NPM_CLI"), OsString::from("/tmp/npm")),
            (
                OsString::from("VIBE_SHOW_RUNTIME_NODE_BIN"),
                OsString::from("/tmp/node"),
            ),
            (OsString::from("PYTHONPATH"), OsString::from("/tmp/py")),
            (OsString::from("PYTHONHOME"), OsString::from("/tmp/pyhome")),
            (OsString::from("HOME"), OsString::from("/Users/alice")),
        ];
        apply_clean_external_env(&mut command, inherited);
        let removed: Vec<String> = command
            .get_envs()
            .filter(|(_, v)| v.is_none())
            .map(|(k, _)| k.to_string_lossy().into_owned())
            .collect();
        for forbidden in [
            "AVIBE_DESKTOP_RUNTIME_ID",
            "AVIBE_DESKTOP_MANAGED_RUNTIME",
            "AVIBE_DESKTOP_SHELL",
            "AVIBE_DESKTOP_RUNTIME_ROOT",
            "AVIBE_DESKTOP_BACKENDS_ROOT",
            "AVIBE_DESKTOP_NPM_CLI",
            "VIBE_SHOW_RUNTIME_NODE_BIN",
            "PYTHONPATH",
            "PYTHONHOME",
        ] {
            assert!(
                removed.iter().any(|k| k == forbidden),
                "missing env_remove for {forbidden}: {removed:?}"
            );
        }
        assert!(!removed.iter().any(|k| k == "HOME"));
    }

    #[test]
    fn readonly_db_preflight_script_rejects_compatible_open_future_stamp_and_unavailable() {
        assert!(READONLY_DB_PREFLIGHT_SCRIPT.contains("compatible_open"));
        assert!(READONLY_DB_PREFLIGHT_SCRIPT.contains("read_only=True"));
        assert!(READONLY_DB_PREFLIGHT_SCRIPT.contains("sys.exit(3)"));
        // Verify with python3 (when present) that compatible_open=True exits 3,
        // compatible_open=False exits 0, IncompatibleDatabaseRevisionError exits 3,
        // and any other exception exits non-zero (not 0 or 3).
        let Some(python) = ["python3", "python"].into_iter().find(|cmd| {
            Command::new(cmd)
                .arg("--version")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .is_ok_and(|s| s.success())
        }) else {
            return;
        };
        let root = scratch_dir("db-preflight-script");
        std::fs::create_dir_all(root.join("config")).unwrap();
        std::fs::create_dir_all(root.join("storage")).unwrap();
        std::fs::write(
            root.join("config/paths.py"),
            "def get_sqlite_state_path():\n    return 'dummy.sqlite'\n",
        )
        .unwrap();
        std::fs::write(
            root.join("storage/migrations.py"),
            concat!(
                "import os\n",
                "class IncompatibleDatabaseRevisionError(Exception): pass\n",
                "class _Preflight:\n",
                "    def __init__(self, compatible_open): self.compatible_open = compatible_open\n",
                "def preflight_database(path, read_only=False):\n",
                "    assert read_only is True\n",
                "    mode = os.environ['TEST_PREFLIGHT_MODE']\n",
                "    if mode == 'ok': return _Preflight(False)\n",
                "    if mode == 'future': return _Preflight(True)\n",
                "    if mode == 'incompat': raise IncompatibleDatabaseRevisionError('ahead')\n",
                "    raise RuntimeError('locked')\n",
            ),
        )
        .unwrap();

        let run = |mode: &str| {
            let mut cmd = Command::new(python);
            cmd.env("PYTHONPATH", &root)
                .env("TEST_PREFLIGHT_MODE", mode)
                .args(["-c", READONLY_DB_PREFLIGHT_SCRIPT])
                .stdout(Stdio::null())
                .stderr(Stdio::null());
            cmd.status().expect("run python").code()
        };
        assert_eq!(run("ok"), Some(0));
        assert_eq!(run("future"), Some(3));
        assert_eq!(run("incompat"), Some(3));
        let err_code = run("error");
        assert!(err_code != Some(0) && err_code != Some(3), "{err_code:?}");

        // Rollback preflight allows same-epoch compatible_open=True, rejects only
        // IncompatibleDatabaseRevisionError with exit 3, and fails closed on errors.
        let run_rollback = |mode: &str| {
            let mut cmd = Command::new(python);
            cmd.env("PYTHONPATH", &root)
                .env("TEST_PREFLIGHT_MODE", mode)
                .args(["-c", ROLLBACK_DB_PREFLIGHT_SCRIPT])
                .stdout(Stdio::null())
                .stderr(Stdio::null());
            cmd.status().expect("run python").code()
        };
        assert!(ROLLBACK_DB_PREFLIGHT_SCRIPT.contains("read_only=True"));
        assert_eq!(run_rollback("ok"), Some(0));
        assert_eq!(run_rollback("future"), Some(0));
        assert_eq!(run_rollback("incompat"), Some(3));
        let rb_err = run_rollback("error");
        assert!(rb_err != Some(0) && rb_err != Some(3), "{rb_err:?}");
        std::fs::remove_dir_all(root).ok();
    }

    #[test]
    fn home_scoped_stop_uses_distinct_desktop_subcommand() {
        let id = "a".repeat(64);
        let args = home_scoped_stop_arguments(&id);
        assert_eq!(args, ["desktop", "stop-home", "--expect-runtime-id", id.as_str()]);
    }

    #[test]
    fn verify_origin_owner_script_proves_listener_matches_lock_holder_and_rejects_unrelated_listener() {
        assert!(VERIFY_ORIGIN_OWNER_SCRIPT.contains("service_instance_lock_available"));
        assert!(VERIFY_ORIGIN_OWNER_SCRIPT.contains("AVIBE_VERIFY_HOST"));
        assert!(VERIFY_ORIGIN_OWNER_SCRIPT.contains("classify_laddr"));
        let Some(python) = ["python3", "python"].into_iter().find(|cmd| {
            Command::new(cmd)
                .arg("--version")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .is_ok_and(|s| s.success())
        }) else {
            return;
        };
        let root = scratch_dir("verify-origin-owner");
        std::fs::create_dir_all(root.join("config")).unwrap();
        std::fs::create_dir_all(root.join("vibe")).unwrap();
        std::fs::write(
            root.join("config/paths.py"),
            "def get_runtime_ui_pid_path(): return 'ui.pid'\n",
        )
        .unwrap();
        std::fs::write(
            root.join("psutil.py"),
            concat!(
                "import json, os\n",
                "CONN_LISTEN = 'LISTEN'\n",
                "class Error(Exception): pass\n",
                "class AccessDenied(Error): pass\n",
                "class NoSuchProcess(Error): pass\n",
                "_proc_calls = {}\n",
                "class _Addr:\n",
                "    def __init__(self, ip, port):\n",
                "        self.ip = ip\n",
                "        self.port = port\n",
                "class _Conn:\n",
                "    def __init__(self, ip, port, pid):\n",
                "        self.status = CONN_LISTEN\n",
                "        self.laddr = _Addr(ip, port)\n",
                "        self.pid = pid\n",
                "def _configured_listeners():\n",
                "    raw = os.environ.get('TEST_LISTENERS_JSON', '[]')\n",
                "    return json.loads(raw)\n",
                "class Process:\n",
                "    def __init__(self, pid):\n",
                "        _proc_calls[pid] = _proc_calls.get(pid, 0) + 1\n",
                "        vanish = int(os.environ.get('TEST_VANISH_PID', '0'))\n",
                "        vanish_on = int(os.environ.get('TEST_VANISH_CALL', '1'))\n",
                "        if vanish and pid == vanish and _proc_calls[pid] >= vanish_on:\n",
                "            raise NoSuchProcess(pid)\n",
                "        self.pid = pid\n",
                "    def ppid(self): return 1\n",
                "    def net_connections(self, kind='tcp'):\n",
                "        denied = int(os.environ.get('TEST_PROC_DENIED_PID', '0'))\n",
                "        if denied and self.pid == denied:\n",
                "            raise AccessDenied()\n",
                "        return [_Conn(item['ip'], item['port'], self.pid) for item in _configured_listeners() if item['pid'] == self.pid]\n",
                "def net_connections(kind='tcp'):\n",
                "    if os.environ.get('TEST_SYS_DENIED') == '1':\n",
                "        raise AccessDenied()\n",
                "    return [_Conn(item['ip'], item['port'], item['pid']) for item in _configured_listeners()]\n",
                "def process_iter():\n",
                "    if os.environ.get('TEST_PROC_ITER_EMPTY') == '1':\n",
                "        return []\n",
                "    pids = sorted({item['pid'] for item in _configured_listeners() if item.get('pid')})\n",
                "    return [Process(p) for p in pids]\n",
            ),
        )
        .unwrap();
        std::fs::write(
            root.join("vibe/runtime.py"),
            concat!(
                "import os\n",
                "def service_instance_lock_available():\n",
                "    if os.environ.get('TEST_LOCK_FREE') == '1': return True, None\n",
                "    return False, int(os.environ['TEST_LOCK_PID'])\n",
                "def pid_alive(pid): return pid > 0\n",
                "def _process_home_matches_current(proc, require_marker=False):\n",
                "    mode = os.environ.get('TEST_HOME_MATCH', 'true')\n",
                "    if mode == 'none': return None\n",
                "    if mode == 'false': return False\n",
                "    if mode == 'ui_none' and proc.pid == int(os.environ.get('TEST_UI_PID', '0')): return None\n",
                "    # Only home A PIDs (1001, 1002) belong to current home; foreign PID 2009 returns False\n",
                "    return proc.pid in (1001, 1002)\n",
                "def _read_pid_file(path):\n",
                "    v = int(os.environ.get('TEST_UI_PID', '0'))\n",
                "    return v if v > 0 else None\n",
            ),
        )
        .unwrap();

        let run = |host: &str,
                   lock_pid: &str,
                   ui_pid: &str,
                   listeners_json: &str,
                   lock_free: &str,
                   home_match: &str,
                   vanish_pid: &str,
                   vanish_call: &str,
                   sys_denied: &str| {
            Command::new(python)
                .env("PYTHONPATH", &root)
                .env("AVIBE_VERIFY_HOST", host)
                .env("AVIBE_VERIFY_PORT", "5123")
                .env("TEST_LOCK_PID", lock_pid)
                .env("TEST_UI_PID", ui_pid)
                .env("TEST_LISTENERS_JSON", listeners_json)
                .env("TEST_LOCK_FREE", lock_free)
                .env("TEST_HOME_MATCH", home_match)
                .env("TEST_VANISH_PID", vanish_pid)
                .env("TEST_VANISH_CALL", vanish_call)
                .env("TEST_SYS_DENIED", sys_denied)
                .args(["-c", VERIFY_ORIGIN_OWNER_SCRIPT])
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()
                .expect("run python")
                .success()
        };

        // Exact IPv4 match on lock PID -> proved!
        assert!(run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // Exact IPv6 match on UI PID -> proved!
        assert!(run(
            "::1",
            "1001",
            "1002",
            r#"[{"ip":"::1","port":5123,"pid":1002}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // IPv4-mapped IPv6 `::ffff:127.0.0.1` for `127.0.0.1` -> proved!
        assert!(run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"::ffff:127.0.0.1","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // Wildcard `0.0.0.0` for `127.0.0.1`, and dual-stack `::` for both `::1` and `127.0.0.1` -> proved!
        assert!(run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"0.0.0.0","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        assert!(run(
            "::1",
            "1001",
            "0",
            r#"[{"ip":"::","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        assert!(run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"::","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));

        // Codex P2 negative test 1: same port, OTHER loopback family (Home A on [::1]:5123, Home B on 127.0.0.1:5123, target 127.0.0.1) -> MUST REFUSE!
        assert!(!run(
            "127.0.0.1",
            "1001",
            "1002",
            r#"[{"ip":"::1","port":5123,"pid":1002},{"ip":"127.0.0.1","port":5123,"pid":2009}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // Codex P2 negative test 2: same case under per-process fallback (system net_connections AccessDenied) -> MUST REFUSE!
        assert!(!run(
            "127.0.0.1",
            "1001",
            "1002",
            r#"[{"ip":"::1","port":5123,"pid":1002},{"ip":"127.0.0.1","port":5123,"pid":2009}]"#,
            "0",
            "true",
            "0",
            "1",
            "1"
        ));
        // Codex P2 negative test 3: reverse family (Home A on 127.0.0.1:5123, target [::1]:5123) -> MUST REFUSE!
        assert!(!run(
            "::1",
            "1001",
            "0",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // Codex P2 negative test 4: IPv4 wildcard `0.0.0.0` NEVER matches IPv6 target `::1` -> MUST REFUSE!
        assert!(!run(
            "::1",
            "1001",
            "0",
            r#"[{"ip":"0.0.0.0","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // Codex P2 negative test 5: Home A holds wildcard `0.0.0.0:5123` while Home B holds exact `127.0.0.1:5123` -> exact wins -> MUST REFUSE!
        assert!(!run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"0.0.0.0","port":5123,"pid":1001},{"ip":"127.0.0.1","port":5123,"pid":2009}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        // Codex P2 negative test 6: unparseable listener address or non-loopback target host -> MUST REFUSE!
        assert!(!run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"not-an-ip","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        assert!(!run(
            "192.168.1.5",
            "1001",
            "0",
            r#"[{"ip":"192.168.1.5","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));

        // Prior S2 & S2a negative tests (unrelated listener, free lock, no listener, home match None, vanished PIDs):
        assert!(!run(
            "127.0.0.1",
            "1001",
            "1002",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":2009}]"#,
            "0",
            "true",
            "0",
            "1",
            "0"
        ));
        assert!(!run(
            "127.0.0.1",
            "1001",
            "1002",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1001}]"#,
            "1",
            "true",
            "0",
            "1",
            "0"
        ));
        assert!(!run("127.0.0.1", "1001", "1002", "[]", "0", "true", "0", "1", "0"));
        assert!(!run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1001}]"#,
            "0",
            "none",
            "0",
            "1",
            "0"
        ));
        assert!(!run(
            "127.0.0.1",
            "1001",
            "1002",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1002}]"#,
            "0",
            "ui_none",
            "0",
            "1",
            "0"
        ));
        assert!(!run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "1001",
            "1",
            "0"
        ));
        assert!(!run(
            "127.0.0.1",
            "1001",
            "0",
            r#"[{"ip":"127.0.0.1","port":5123,"pid":1001}]"#,
            "0",
            "true",
            "1001",
            "2",
            "0"
        ));

        // GPT P1 negative test 1: per-process AccessDenied on B (serving 127.0.0.1:5123)
        // + wildcard A (serving [::]:5123) under global AccessDenied -> scan is incomplete
        // so wildcard-only evidence MUST REFUSE!
        assert!(!Command::new(python)
            .env("PYTHONPATH", &root)
            .env("AVIBE_VERIFY_HOST", "127.0.0.1")
            .env("AVIBE_VERIFY_PORT", "5123")
            .env("TEST_LOCK_PID", "1001")
            .env("TEST_UI_PID", "1002")
            .env(
                "TEST_LISTENERS_JSON",
                r#"[{"ip":"::","port":5123,"pid":1002},{"ip":"127.0.0.1","port":5123,"pid":2009}]"#,
            )
            .env("TEST_LOCK_FREE", "0")
            .env("TEST_HOME_MATCH", "true")
            .env("TEST_SYS_DENIED", "1")
            .env("TEST_PROC_DENIED_PID", "2009")
            .args(["-c", VERIFY_ORIGIN_OWNER_SCRIPT])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .expect("run python")
            .success());

        // GPT P1 negative test 2: allowed-PIDs-only fallback (global AccessDenied +
        // empty process_iter) + wildcard A ([::]:5123 or 0.0.0.0:5123) -> MUST REFUSE!
        assert!(!Command::new(python)
            .env("PYTHONPATH", &root)
            .env("AVIBE_VERIFY_HOST", "127.0.0.1")
            .env("AVIBE_VERIFY_PORT", "5123")
            .env("TEST_LOCK_PID", "1001")
            .env("TEST_UI_PID", "1002")
            .env("TEST_LISTENERS_JSON", r#"[{"ip":"0.0.0.0","port":5123,"pid":1002}]"#)
            .env("TEST_LOCK_FREE", "0")
            .env("TEST_HOME_MATCH", "true")
            .env("TEST_SYS_DENIED", "1")
            .env("TEST_PROC_ITER_EMPTY", "1")
            .args(["-c", VERIFY_ORIGIN_OWNER_SCRIPT])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .expect("run python")
            .success());

        // Exact address+port match on A is UNAFFECTED by an incomplete scan (e.g. macOS root AccessDenied):
        assert!(Command::new(python)
            .env("PYTHONPATH", &root)
            .env("AVIBE_VERIFY_HOST", "127.0.0.1")
            .env("AVIBE_VERIFY_PORT", "5123")
            .env("TEST_LOCK_PID", "1001")
            .env("TEST_UI_PID", "1002")
            .env(
                "TEST_LISTENERS_JSON",
                r#"[{"ip":"127.0.0.1","port":5123,"pid":1002},{"ip":"::1","port":5123,"pid":2009}]"#,
            )
            .env("TEST_LOCK_FREE", "0")
            .env("TEST_HOME_MATCH", "true")
            .env("TEST_SYS_DENIED", "1")
            .env("TEST_PROC_DENIED_PID", "2009")
            .args(["-c", VERIFY_ORIGIN_OWNER_SCRIPT])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .expect("run python")
            .success());

        std::fs::remove_dir_all(root).ok();
    }

    // The same boundary on Windows, with the two shells people open there.
    #[cfg(windows)]
    #[test]
    fn a_new_windows_terminal_finds_vibe_and_nothing_of_the_user_is_touched() {
        use std::fs;

        let Some(home) = env::var_os("AVIBE_TEST_DESKTOP_TERMINAL_HOME").map(PathBuf::from) else {
            let temp = tempfile::tempdir().unwrap();
            let home = temp.path().join("张 伟");
            let windows = PathBuf::from(env::var_os("SystemRoot").unwrap());
            let system = windows.join("System32");
            let path = env::join_paths([
                system.clone(),
                system.join("WindowsPowerShell").join("v1.0"),
                home.join("tools"),
                home.join(r"AppData\Local\Microsoft\WindowsApps"),
            ])
            .unwrap();
            fs::create_dir_all(home.join("tools")).unwrap();
            let output = Command::new(env::current_exe().unwrap())
                .args([
                    "--exact",
                    "launcher::tests::a_new_windows_terminal_finds_vibe_and_nothing_of_the_user_is_touched",
                ])
                .env("AVIBE_TEST_DESKTOP_TERMINAL_HOME", &home)
                .env("USERPROFILE", &home)
                .env("LOCALAPPDATA", home.join(r"AppData\Local"))
                .env("PATH", path)
                .env_remove("UV_TOOL_BIN_DIR")
                .output()
                .unwrap();
            assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stdout));
            return;
        };
        let local = home.join(r"AppData\Local");
        let app = local.join("bot.avibe.desktop");
        let commands = local.join(r"Microsoft\WindowsApps");
        let entry = commands.join("vibe.cmd");
        let bundle = || PrivateRuntimeBundle::new(app.join("bundle"), app.join("runtime"));
        let ready = |version: &str| {
            let bundle = bundle();
            let tree = bundle.trees_root().join(version).join("0123456789abcdef");
            fs::create_dir_all(&tree).unwrap();
            fs::write(tree.join(".avibe-runtime.json"), "{}").unwrap();
            let python = tree.join("python.cmd");
            fs::write(&python, format!("@echo off\r\necho {version} %*\r\nexit /b 7\r\n")).unwrap();
            let mut resolved = identified(python.clone());
            resolved.cleanup = Some((bundle, tree.clone()));
            resolved.pointer = Some(crate::trampoline::CurrentRuntimePointer::new(
                version.into(),
                "a".repeat(64),
                tree.clone(),
                python,
                tree.join("node.exe"),
                tree.join("npm-cli.js"),
                app.join("backends"),
            ));
            resolved.prune_superseded_with_check(|_, _| Ok(Default::default()));
        };
        let shells = || {
            [
                ("cmd.exe", vec!["/D", "/C", "vibe remote login"]),
                (
                    "powershell.exe",
                    vec![
                        "-NoProfile",
                        "-NonInteractive",
                        "-Command",
                        "vibe remote login; exit $LASTEXITCODE",
                    ],
                ),
            ]
            .map(|(shell, arguments)| Command::new(shell).args(arguments).current_dir(&home).output().unwrap())
        };
        let answers = |version: &str| {
            for out in shells() {
                assert_eq!(
                    String::from_utf8_lossy(&out.stdout).trim(),
                    format!("{version} -I -B -m vibe remote login"),
                    "{}",
                    String::from_utf8_lossy(&out.stderr)
                );
                assert_eq!(out.status.code(), Some(7), "the command's own exit code comes through");
            }
        };

        // Windows makes the folder. Where it is missing it is not on the PATH either.
        ready("3.3.1");
        assert!(!commands.exists());

        fs::create_dir_all(&commands).unwrap();
        ready("3.3.1");
        answers("3.3.1");
        let launcher = fs::read(&entry).unwrap();
        ready("3.3.2");
        assert_eq!(fs::read(&entry).unwrap(), launcher);
        answers("3.3.2");

        // The app's folder is gone without its uninstaller: one plain sentence with the ways on.
        fs::remove_file(app.join("current-runtime.json")).unwrap();
        for out in shells() {
            let message = String::from_utf8_lossy(&out.stderr).into_owned();
            assert!(!out.status.success());
            assert!(out.stdout.is_empty());
            assert!(
                message.contains("reinstall Avibe Desktop") && message.contains(r"WindowsApps\vibe.cmd"),
                "{message}"
            );
        }
        ready("3.3.2");
        answers("3.3.2");
        bundle().remove_all().unwrap();
        assert!(!entry.exists());

        // Somebody else's file of that name stays, byte for byte, whatever Avibe does.
        let foreign = b"@echo off\r\nrem mine\r\nexit /b 0\r\n";
        fs::write(&entry, foreign).unwrap();
        ready("3.3.2");
        bundle().remove_all().unwrap();
        assert_eq!(fs::read(&entry).unwrap(), foreign);
        fs::remove_file(&entry).unwrap();

        // Another vibe that a terminal finds, or that the install script has put into its own folder, goes first.
        for other in [
            home.join("tools").join("vibe.exe"),
            home.join("tools").join("vibe.ps1"),
            home.join(r".local\bin").join("vibe.exe"),
        ] {
            fs::create_dir_all(other.parent().unwrap()).unwrap();
            fs::write(&other, b"his own").unwrap();
            ready("3.3.2");
            assert!(!entry.exists(), "{}", other.display());
            fs::remove_file(&other).unwrap();
        }
        ready("3.3.2");
        answers("3.3.2");
    }

    // The bundled launcher already publishes the pointer at readiness. Exercise
    // that same boundary in a separate process so even a regression that writes
    // through HOME can only reach the fixture, never another test or the user.
    #[cfg(target_os = "macos")]
    #[test]
    fn desktop_terminal_follows_the_ready_runtime_and_is_reversible() {
        use std::fs;
        use std::os::unix::fs::PermissionsExt;

        let Some(home) = env::var_os("AVIBE_TEST_DESKTOP_TERMINAL_HOME") else {
            let temp = tempfile::tempdir().unwrap();
            let home = temp.path().join("Test Home 测试");
            fs::create_dir(&home).unwrap();
            let output = Command::new(env::current_exe().unwrap())
                .args([
                    "--exact",
                    "launcher::tests::desktop_terminal_follows_the_ready_runtime_and_is_reversible",
                ])
                .env_clear()
                .env("AVIBE_TEST_DESKTOP_TERMINAL_HOME", &home)
                .env("HOME", &home)
                .env("SHELL", "/bin/zsh")
                .env("PATH", "/usr/bin:/bin")
                .current_dir(&home)
                .output()
                .unwrap();
            assert!(output.status.success(), "{}", String::from_utf8_lossy(&output.stdout));
            return;
        };
        let home = PathBuf::from(home);
        assert_eq!(
            env::current_dir().unwrap().canonicalize().unwrap(),
            home.canonicalize().unwrap()
        );
        assert_eq!(env::var_os("HOME").as_deref(), Some(home.as_os_str()));
        let app = home.join("Library/Application Support/bot.avibe.desktop");
        let install = app.join("runtime");
        let entry = home.join(".local/bin/vibe");
        let profile = home.join(".zprofile");
        let login = || {
            Command::new("/bin/zsh")
                .args([
                    "-lic",
                    "export PATH=\"$PATH:$HOME/.local/bin\"; command -v vibe && vibe version",
                ])
                .output()
                .unwrap()
        };
        let ready = |version: &str| {
            let bundle = PrivateRuntimeBundle::new(app.join("bundle"), install.clone());
            let tree = bundle.trees_root().join(version).join("0123456789abcdef");
            fs::create_dir_all(&tree).unwrap();
            fs::write(tree.join(".avibe-runtime.json"), "{}").unwrap();
            let python = tree.join("python");
            fs::write(&python, format!("#!/bin/sh\nprintf '%s %s\\n' {version} \"$*\"\n")).unwrap();
            fs::set_permissions(&python, fs::Permissions::from_mode(0o755)).unwrap();
            let mut resolved = identified(python.clone());
            resolved.cleanup = Some((bundle, tree.clone()));
            resolved.pointer = Some(crate::trampoline::CurrentRuntimePointer::new(
                version.into(),
                "a".repeat(64),
                tree.clone(),
                python,
                tree.join("node"),
                tree.join("npm"),
                app.join("backends"),
            ));
            resolved
                .login_path
                .set(crate::login_path::resolve_with(
                    Path::new("/bin/zsh"),
                    Duration::from_secs(5),
                ))
                .unwrap();
            resolved.prune_superseded_with_check(|_, _| Ok(Default::default()));
            tree
        };
        let first = ready("3.2.14");
        assert!(app.join("current-runtime.json").is_file());
        assert!(entry.is_file(), "ready Desktop must publish a terminal launcher");
        let launcher = fs::read(&entry).unwrap();
        assert!(!profile.exists());
        let check = |version: &str| {
            let out = login();
            assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
            assert_eq!(
                String::from_utf8(out.stdout).unwrap(),
                format!("{}\n{version} -I -B -m vibe version\n", entry.display())
            );
        };
        check("3.2.14");
        ready("3.2.15");
        assert!(!first.exists());
        assert_eq!(fs::read(&entry).unwrap(), launcher);
        assert!(!profile.exists());
        check("3.2.15");
        // An older Desktop can remove the pointer or tree without knowing the
        // standalone command. Its error must still tell the user how to proceed.
        let pointer = app.join("current-runtime.json");
        fs::remove_file(&pointer).unwrap();
        let stale = login();
        assert!(!stale.status.success());
        let message = String::from_utf8(stale.stderr).unwrap();
        assert_eq!(message.lines().count(), 1);
        assert!(
            message.contains("rm ~/.local/bin/vibe") && message.contains("reinstall"),
            "{message}"
        );
        // The marker survives changes to the body across Desktop versions.
        let mut changed = launcher;
        changed.extend_from_slice(b"# later renderer\n");
        fs::write(&entry, changed).unwrap();
        let bundle = PrivateRuntimeBundle::new(app.join("bundle"), install.clone());
        bundle.remove_all().unwrap();
        assert!(!entry.exists());
        assert!(!profile.exists());

        // A later install can replace the standalone command. A take-over
        // trampoline shares the installer marker but has separate ownership.
        fs::write(&entry, crate::trampoline::render_unix_trampoline(&pointer).unwrap()).unwrap();
        bundle.remove_all().unwrap();
        assert!(entry.exists());
        fs::remove_file(&entry).unwrap();
        ready("3.2.15");
        check("3.2.15");
        fs::remove_file(&entry).unwrap();
        let external = home.join("external-vibe");
        fs::write(&external, "#!/bin/sh\nexit 42\n").unwrap();
        fs::set_permissions(&external, fs::Permissions::from_mode(0o755)).unwrap();
        std::os::unix::fs::symlink(&external, &entry).unwrap();
        ready("3.2.16");
        bundle.remove_all().unwrap();
        assert_eq!(fs::read_link(&entry).unwrap(), external);
        fs::remove_file(&entry).unwrap();

        // A pre-existing command elsewhere on the login PATH wins, even if
        // the default Desktop slot is empty. Never run it for discovery.
        let other = home.join("other bin");
        fs::create_dir(&other).unwrap();
        std::os::unix::fs::symlink(&external, other.join("vibe")).unwrap();
        let custom_path = "export PATH=\"$HOME/other bin:$PATH\"\n";
        fs::write(&profile, custom_path).unwrap();
        ready("3.2.16");
        assert!(!entry.exists());
        assert_eq!(fs::read_to_string(&profile).unwrap(), custom_path);
        fs::remove_file(other.join("vibe")).unwrap();
        fs::write(&profile, "export PATH=\"$HOME/.local/bin:$PATH\"\n").unwrap();
        let existing = fs::read(&profile).unwrap();
        ready("3.2.16");
        check("3.2.16");
        assert_eq!(fs::read(&profile).unwrap(), existing);
        bundle.remove_all().unwrap();
        assert_eq!(fs::read(&profile).unwrap(), existing);
    }

    #[test]
    fn prune_superseded_keeps_pointed_tree_and_prunes_others_or_skips_when_pointer_unreadable() {
        let root = scratch_dir("prune-n5-pointer-fail");
        let app_dir = root.join("bot.avibe.desktop");
        let install_root = app_dir.join("runtime");
        let trees_root = PrivateRuntimeBundle::new(root.join("bundle"), install_root.clone())
            .trees_root()
            .to_path_buf();
        let stale_tree = trees_root.join("3.2.13").join("0000000000000000");
        let pointed_tree = trees_root.join("3.2.14").join("1111111111111111");
        let new_tree = trees_root.join("3.2.15").join("2222222222222222");
        std::fs::create_dir_all(&stale_tree).unwrap();
        std::fs::create_dir_all(&pointed_tree).unwrap();
        std::fs::create_dir_all(&new_tree).unwrap();
        std::fs::write(stale_tree.join(".avibe-runtime.json"), "{}\n").unwrap();
        std::fs::write(pointed_tree.join(".avibe-runtime.json"), "{}\n").unwrap();
        std::fs::write(new_tree.join(".avibe-runtime.json"), "{}\n").unwrap();

        let pointer_path = crate::trampoline::pointer_path_for_install_root(&install_root).unwrap();
        let make_resolved = |bundle: PrivateRuntimeBundle| ResolvedVibeExecutable {
            command: RuntimeCommand::installed(new_tree.join("python/bin/python3")),
            expected_runtime_id: Some("b".repeat(64)),
            cleanup: Some((bundle, new_tree.clone())),
            pointer: Some(crate::trampoline::CurrentRuntimePointer::new(
                "3.2.15".into(),
                "b".repeat(64),
                new_tree.clone(),
                new_tree.join("python/bin/python3"),
                new_tree.join("tools/bin/node"),
                new_tree.join("tools/npm/bin/npm-cli.js"),
                app_dir.join("backends"),
            )),
            log: BootstrapLog::disabled(),
            login_path: OnceLock::new(),
            wants_runtime_replaced: AtomicBool::new(false),
        };

        // Case 1: newer schema_version 2 points to `pointed_tree` -> publish fails,
        // `pointed_tree` and `new_tree` are KEPT, while `stale_tree` IS pruned (N5).
        let payload = serde_json::json!({
            "schema_version": 2,
            "runtime_root": pointed_tree.to_string_lossy(),
        });
        std::fs::write(&pointer_path, payload.to_string()).unwrap();
        let resolved = make_resolved(PrivateRuntimeBundle::new(root.join("bundle"), install_root.clone()));
        assert!(!resolved.publish_current_runtime_pointer());
        resolved.prune_superseded_with_check(|_, _| Ok(std::collections::HashSet::new()));
        assert!(pointed_tree.exists(), "tree named by existing pointer must be kept");
        assert!(new_tree.exists(), "active tree must be kept");
        assert!(!stale_tree.exists(), "unrelated stale tree must still be pruned");

        // Case 2: pointer is unreadable/corrupt directory -> skip prune entirely!
        let stale_tree2 = trees_root.join("3.2.12").join("3333333333333333");
        std::fs::create_dir_all(&stale_tree2).unwrap();
        std::fs::remove_file(&pointer_path).unwrap();
        std::fs::create_dir_all(&pointer_path).unwrap();
        resolved.prune_superseded_with_check(|_, _| Ok(std::collections::HashSet::new()));
        assert!(
            stale_tree2.exists() && pointed_tree.exists(),
            "unreadable pointer must skip pruning entirely"
        );
        std::fs::remove_dir_all(&root).ok();
    }

    #[cfg(unix)]
    #[test]
    fn prune_superseded_uses_active_bundle_helper_and_logs_one_line_on_deferral() {
        use std::os::unix::fs::PermissionsExt;

        let root = scratch_dir("prune-live-helper");
        let app_dir = root.join("bot.avibe.desktop");
        let install_root = app_dir.join("runtime");
        let log_dir = root.join("logs");
        let log_file = log_dir.join(crate::bootstrap_log::BOOTSTRAP_LOG_NAME);
        let log = BootstrapLog::at(log_file.clone());
        let bundle = PrivateRuntimeBundle::new(root.join("bundle"), install_root.clone());
        let trees_root = bundle.trees_root().to_path_buf();

        let active_root = trees_root.join("3.2.16").join("aaaaaaaaaaaaaaaa");
        let live_old = trees_root.join("3.2.15rc22");
        let idle_old = trees_root.join("3.2.15rc16");
        std::fs::create_dir_all(active_root.join("python/bin")).unwrap();
        std::fs::create_dir_all(live_old.join("bbbbbbbbbbbbbbbb")).unwrap();
        std::fs::create_dir_all(idle_old.join("cccccccccccccccc")).unwrap();

        let active_helper = active_root.join("python/bin/python3");
        let write_helper = |body: &str| {
            std::fs::write(&active_helper, format!("#!/bin/sh\n{body}\n")).unwrap();
            let mut perms = std::fs::metadata(&active_helper).unwrap().permissions();
            perms.set_mode(0o755);
            std::fs::set_permissions(&active_helper, perms).unwrap();
        };
        let make_resolved = |executable: PathBuf| ResolvedVibeExecutable {
            command: RuntimeCommand::installed(executable),
            expected_runtime_id: Some("a".repeat(64)),
            cleanup: Some((
                PrivateRuntimeBundle::new(root.join("bundle"), install_root.clone()),
                active_root.clone(),
            )),
            pointer: None,
            log: log.clone(),
            login_path: OnceLock::new(),
            wants_runtime_replaced: AtomicBool::new(false),
        };

        // 1. Helper outside active_root (inside a candidate tree) is refused before spawning.
        let candidate_exe = live_old.join("bbbbbbbbbbbbbbbb").join("python3");
        std::fs::write(&candidate_exe, "#!/bin/sh\necho '[]'\n").unwrap();
        let mut perms = std::fs::metadata(&candidate_exe).unwrap().permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&candidate_exe, perms).unwrap();
        make_resolved(candidate_exe).prune_superseded();
        assert!(
            live_old.exists() && idle_old.exists(),
            "candidate helper must never be run"
        );

        // 2. Older bundle without the helper / unreadable process list (non-zero exit) keeps all trees and logs one line.
        write_helper("exit 1");
        make_resolved(active_helper.clone()).prune_superseded();
        assert!(
            live_old.exists() && idle_old.exists(),
            "failing helper must keep every tree"
        );

        // 3. Malformed / unexpected JSON path keeps all trees and logs one line.
        write_helper("cat >/dev/null\nprintf '[\"/unrelated/tree\"]'");
        make_resolved(active_helper.clone()).prune_superseded();
        assert!(
            live_old.exists() && idle_old.exists(),
            "invalid helper output must keep every tree"
        );

        // 4. Timeout with a payload larger than pipe capacity must not block stdin write_all.
        write_helper("sleep 5");
        let huge_candidates: Vec<PathBuf> = (0..4000)
            .map(|i| trees_root.join(format!("3.2.15rc{i:04}-{}", "x".repeat(64))))
            .collect();
        let started = Instant::now();
        let err = run_live_runtime_tree_check(
            &RuntimeCommand::installed(active_helper.clone()),
            &active_root,
            &huge_candidates,
            Duration::from_millis(150),
        );
        assert_eq!(err, Err("timeout"));
        assert!(
            started.elapsed() < Duration::from_secs(2),
            "oversized stdin must not stall past deadline"
        );
        assert!(live_old.exists() && idle_old.exists());

        // 4b. Helper that exits 0 without reading an oversized stdin payload fails stdin delivery.
        write_helper("printf '[]'");
        let err = run_live_runtime_tree_check(
            &RuntimeCommand::installed(active_helper.clone()),
            &active_root,
            &huge_candidates,
            Duration::from_secs(2),
        );
        assert_eq!(err, Err("stdin_failed"));

        // 4c. Symlink inside active_root pointing into a candidate tree is rejected physically.
        let escaped_link = active_root.join("python/bin/escaped-python");
        std::os::unix::fs::symlink(live_old.join("bbbbbbbbbbbbbbbb").join("python3"), &escaped_link).unwrap();
        let err = run_live_runtime_tree_check(
            &RuntimeCommand::installed(escaped_link),
            &active_root,
            std::slice::from_ref(&live_old),
            Duration::from_secs(2),
        );
        assert_eq!(err, Err("inactive_helper"));

        // 4d. Helper always receives an absolute AVIBE_HOME (never resolved inside active_root).
        let env_capture = root.join("captured-home.txt");
        write_helper(&format!(
            "cat >/dev/null\nprintf '%s' \"$AVIBE_HOME\" > '{}'\nprintf '[]'",
            env_capture.display()
        ));
        let ok = run_live_runtime_tree_check(
            &RuntimeCommand::installed(active_helper.clone()),
            &active_root,
            std::slice::from_ref(&live_old),
            Duration::from_secs(2),
        );
        assert!(ok.is_ok(), "helper with absolute AVIBE_HOME succeeds: {ok:?}");
        let seen_home = PathBuf::from(std::fs::read_to_string(&env_capture).unwrap());
        assert!(seen_home.is_absolute(), "AVIBE_HOME must be absolute: {seen_home:?}");
        assert!(
            !seen_home.starts_with(&active_root),
            "AVIBE_HOME must never resolve inside active_root: {seen_home:?}"
        );

        // 5. Active helper reports live_old as busy -> live_old stays, idle_old goes.
        let live_json = serde_json::to_string(&vec![live_old.to_string_lossy().into_owned()]).unwrap();
        write_helper(&format!("cat >/dev/null\nprintf '%s' '{live_json}'"));
        make_resolved(active_helper.clone()).prune_superseded();
        assert!(live_old.exists(), "live tree reported by active helper must stay");
        assert!(!idle_old.exists(), "idle tree must be removed");

        // 6. After old process exits, active helper returns [] -> live_old goes on next prune.
        write_helper("cat >/dev/null\nprintf '[]'");
        make_resolved(active_helper).prune_superseded();
        assert!(
            !live_old.exists(),
            "old tree must go once helper reports no live process"
        );

        let logged = std::fs::read_to_string(&log_file).unwrap_or_default();
        let prune_lines: Vec<&str> = logged.lines().filter(|l| l.contains("runtime.prune")).collect();
        assert_eq!(prune_lines.len(), 3, "one log line per deferral: {prune_lines:?}");
        assert!(
            prune_lines[0].contains("reason=\"inactive_helper\""),
            "{}",
            prune_lines[0]
        );
        assert!(prune_lines[1].contains("reason=\"scan_failed\""), "{}", prune_lines[1]);
        assert!(
            prune_lines[2].contains("reason=\"invalid_output\""),
            "{}",
            prune_lines[2]
        );

        std::fs::remove_dir_all(&root).ok();
    }
}
