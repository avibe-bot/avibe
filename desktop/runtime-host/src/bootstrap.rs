//! The bootstrap state machine.
//!
//! One run answers a single question — "is there a Runtime at this origin, and
//! if not, can we get one?" — and reports every step through a [`StatusSink`].
//! The shell navigates only when a run ends in [`BootstrapPhase::Ready`].

use std::env;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

use tokio::time::{sleep, Instant};

use crate::health::{HealthProbe, Presence};
use crate::launcher::{CliOutcome, LaunchError, LaunchExit, LaunchedRuntime, ResolvedRuntimeLauncher, RuntimeLauncher};
use crate::origin::LoopbackOrigin;
use crate::receipt::{ReceiptEvent, StartupReceiptOutcome, StartupReceiptReason};
use crate::status::{BootstrapNotice, BootstrapNoticeCode, BootstrapPhase, BootstrapStatus};

/// Overrides the origin the shell probes and navigates to. Still validated as a
/// loopback origin — this is a development and regression convenience, not a way
/// to point the shell at a remote host.
pub const ORIGIN_ENV: &str = "AVIBE_DESKTOP_ORIGIN";

/// Overrides how long the shell waits for a freshly started Runtime.
pub const READY_TIMEOUT_ENV: &str = "AVIBE_DESKTOP_READY_TIMEOUT_SECONDS";

/// Gap between readiness probes.
pub const DEFAULT_POLL_INTERVAL: Duration = Duration::from_millis(150);

/// How long a starting Runtime has to answer `/ready`.
///
/// Matches `SERVICE_SLOW_START_TIMEOUT_SECONDS` in the Python service so the
/// shell does not give up before the Runtime itself would.
pub const DEFAULT_READY_TIMEOUT: Duration = Duration::from_secs(120);

/// Per-request timeout for a single presence probe.
///
/// It must outlast a refused loopback connect on Windows, which resends the SYN
/// after the RST and refuses only after about 2 s. A shorter budget turns
/// `Absent` into `Unknown`, and uninstall is then blocked.
pub const DEFAULT_PROBE_TIMEOUT: Duration = Duration::from_secs(5);

const READY_TIMEOUT_CEILING_SECONDS: u64 = 600;

/// How long a start may wait in all while its service updates its database.
///
/// Matches `SERVICE_MIGRATION_TIMEOUT_SECONDS` in the Python service, which
/// pauses its own startup budget for the same phase under the same cap.
pub const MIGRATION_CEILING: Duration = Duration::from_secs(30 * 60);

/// How long automatic recovery for an adopted external Runtime waits across
/// consecutive `Presence::Absent` (connection-refused) probes before showing
/// `ExternalServiceUnavailable`. Covers a ~12 s `vibe restart`/`vibe upgrade`
/// gap without keeping a stopped CLI service waiting for the full 120 s budget.
pub const EXTERNAL_RECOVERY_ABSENT_GRACE: Duration = Duration::from_secs(30);

/// How long an explicit Retry for an adopted external Runtime waits across
/// consecutive `Presence::Absent` probes before returning to the
/// `ExternalServiceUnavailable` card.
pub const EXTERNAL_RETRY_ABSENT_GRACE: Duration = Duration::from_secs(3);

/// How often a start waiting on a startup receipt asks whether the service is
/// updating its database. That wait does not poll `/ready` otherwise. Each
/// question is bounded by the probe timeout.
const MIGRATION_PROBE_INTERVAL: Duration = Duration::from_secs(2);

/// The readiness budget of one wait.
///
/// Time the service is seen updating its database is given back to the budget,
/// as the Python start does: an interval is charged to the phase observed at its
/// start. The wait ends when the service is not updating and the budget is
/// spent, or at the ceiling. Without that signal this is the plain deadline.
struct ReadyBudget {
    deadline: Instant,
    ceiling: Instant,
    observed_at: Instant,
    migrating: bool,
    ready_timeout: Duration,
}

impl ReadyBudget {
    fn new(ready_timeout: Duration) -> Self {
        let now = Instant::now();
        Self {
            deadline: now + ready_timeout,
            ceiling: now + ready_timeout.max(MIGRATION_CEILING),
            observed_at: now,
            migrating: false,
            ready_timeout,
        }
    }

    /// Records one observation of the phase. Returns whether it changed.
    fn observe(&mut self, migrating: bool) -> bool {
        let now = Instant::now();
        if self.migrating {
            self.deadline = (self.deadline + now.saturating_duration_since(self.observed_at)).min(self.ceiling);
        }
        self.observed_at = now;
        std::mem::replace(&mut self.migrating, migrating) != migrating
    }

    fn expired(&self) -> bool {
        let now = Instant::now();
        now >= self.ceiling || (!self.migrating && now >= self.deadline)
    }

    /// When the wait must next decide whether it is over.
    fn next_check(&self) -> Instant {
        if self.migrating {
            self.ceiling
        } else {
            self.deadline
        }
    }

    fn starting(&self, origin: &LoopbackOrigin, attempt: u32) -> BootstrapStatus {
        if self.migrating {
            BootstrapStatus::migrating(origin, attempt)
        } else {
            BootstrapStatus::starting(origin, attempt)
        }
    }

    fn reconnecting(&self, origin: &LoopbackOrigin, attempt: u32) -> BootstrapStatus {
        if self.migrating {
            BootstrapStatus::migrating(origin, attempt)
        } else {
            BootstrapStatus::reconnecting_external(origin, attempt)
        }
    }

    /// The timeout as the window states it: that the database update outlasted
    /// the ceiling, the whole wait once the ceiling ended it otherwise, or the
    /// ordinary budget.
    fn timeout_notice(&self) -> BootstrapNotice {
        let at_ceiling = Instant::now() >= self.ceiling;
        if at_ceiling && self.migrating {
            return BootstrapNotice::new(BootstrapNoticeCode::DatabaseMigrationTimeout);
        }
        let seconds = if at_ceiling {
            self.ready_timeout.max(MIGRATION_CEILING)
        } else {
            self.ready_timeout
        };
        BootstrapNotice::timeout(seconds.as_secs())
    }
}

/// Where bootstrap progress goes. The Tauri layer implements this by storing the
/// latest status and emitting it to the bootstrap window; tests record it.
pub trait StatusSink: Send + Sync {
    fn publish(&self, status: BootstrapStatus);
}

/// Drops every intermediate status. For callers that only need the terminal one.
pub struct DiscardStatus;

impl StatusSink for DiscardStatus {
    fn publish(&self, _status: BootstrapStatus) {}
}

#[derive(Debug, Clone)]
pub struct RuntimeHostSettings {
    /// Explicit development/test override. Production discovers the endpoint
    /// through the installed Python Runtime on every bootstrap run.
    pub origin_override: Option<String>,
    pub poll_interval: Duration,
    pub ready_timeout: Duration,
    pub probe_timeout: Duration,
}

impl Default for RuntimeHostSettings {
    fn default() -> Self {
        Self {
            origin_override: None,
            poll_interval: DEFAULT_POLL_INTERVAL,
            ready_timeout: DEFAULT_READY_TIMEOUT,
            probe_timeout: DEFAULT_PROBE_TIMEOUT,
        }
    }
}

impl RuntimeHostSettings {
    /// Applies the documented environment overrides to the defaults.
    pub fn from_env() -> Self {
        let defaults = Self::default();
        Self {
            origin_override: env::var(ORIGIN_ENV).ok().filter(|value| !value.trim().is_empty()),
            ready_timeout: env::var(READY_TIMEOUT_ENV)
                .ok()
                .and_then(|value| parse_timeout(&value))
                .unwrap_or(defaults.ready_timeout),
            ..defaults
        }
    }
}

/// Parses a ready-timeout override, ignoring values that would disable the bound.
fn parse_timeout(raw: &str) -> Option<Duration> {
    let seconds: u64 = raw.trim().parse().ok()?;
    (1..=READY_TIMEOUT_CEILING_SECONDS)
        .contains(&seconds)
        .then(|| Duration::from_secs(seconds))
}

/// What started a bootstrap run.
///
/// Only the app's own launch, including the relaunch after an update, and the
/// user's Try again may stop a Runtime to hand over: a predecessor, or this
/// app's own left in another login session. A shell recovering by itself never
/// does: if two shells ever ran at once, each would otherwise keep stopping the
/// other's Runtime.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BootstrapTrigger {
    Launch,
    Retry,
    /// First automatic recovery after readiness loss: asks `vibe start` to keep
    /// a live unresponsive UI process instead of replacing it during a brief
    /// outage, and never hands over from a foreign desktop Runtime.
    Recovery,
    /// Escalated automatic recovery after a prolonged outage (or after a
    /// handover pause): still never hands over from a foreign desktop Runtime,
    /// but omits the keep-unresponsive-UI hint so a permanently hung UI server
    /// is stopped and replaced while the healthy service keeps its PID.
    RecoveryReplace,
}

impl BootstrapTrigger {
    fn allows_handover(self) -> bool {
        matches!(self, Self::Launch | Self::Retry)
    }

    fn keep_unresponsive_ui(self) -> bool {
        matches!(self, Self::Recovery)
    }
}

/// How removing the app-private Runtime for uninstall ended.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RemovalOutcome {
    /// This app's Runtime was stopped and its private files are gone.
    Removed,
    /// The launcher owns no private files, so nothing was changed.
    NotPrivate,
    /// Something may still be running from or installing into the files: a
    /// Runtime this app did not start, one still starting, or a backend
    /// install. Every file was kept.
    Kept,
    /// The Runtime's CLI could not run, so nothing proved that its installs had
    /// stopped, and nothing was seen running either. Every file was kept; only
    /// the user can choose to delete them anyway.
    Unverified,
    /// Removal began and did not finish. Part of the files may remain.
    Failed,
}

/// Owns one Runtime origin for the lifetime of the shell process.
///
/// A host may run `bootstrap` many times — once at startup and once per retry or
/// recovery. It never overlaps launch commands. A Runtime is this shell's only
/// while its Controller carries the shell's Runtime identity, and only such a
/// Runtime is stopped by Stop, Quit, or uninstall. On handover, this app's
/// start also stops a desktop predecessor with another identity, and this
/// app's own Runtime when its CLI found it in another login session.
/// After a completed successful launch still fails the full readiness budget, a
/// later retry may re-run the idempotent start command to repair missing
/// components.
pub struct RuntimeHost {
    probe: Arc<dyn HealthProbe>,
    launcher: Arc<dyn RuntimeLauncher>,
    settings: RuntimeHostSettings,
    launched_runtime: Mutex<LaunchState>,
    /// Reserves one run's prepare-and-launch step, so concurrent runs ask the
    /// login shell once between them. Only that step takes it: stop and
    /// removal use the launch-state mutex alone and never wait on a lookup.
    launch_reservation: tokio::sync::Mutex<()>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RollbackStopOutcome {
    Clear,
    NewRuntimeReady,
    Occupied,
    StopFailed,
}

/// Result of one read-only look at the endpoint and target home's
/// `service.lock` after the 30 s pause following a handover code-2 failure.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PostPauseRetryState {
    /// `/ready` is `Absent` and `service.lock` is `Free`; safe to start.
    Proceed,
    /// Our own bundled Runtime (`Presence::Mine { ready: true }`) is already
    /// serving; adopt it without launching anything.
    AdoptReady,
    /// Anything else (foreign/unmanaged/unready/migrating/unknown, held or
    /// unreadable lock, unresolved origin/home, timeout, or stopping); abstain.
    Abstain,
}

/// What the last successful bootstrap run adopted: the monitor's baseline.
#[derive(Clone)]
struct Adoption {
    origin: LoopbackOrigin,
    claim_live: tokio::sync::watch::Sender<bool>,
    presence: Presence,
    launcher: Option<Arc<dyn ResolvedRuntimeLauncher>>,
}

/// Read-only snapshot of an adopted externally managed Runtime, exposed for
/// the take-over pre-check and offer status.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExternalAdoptionSnapshot {
    pub origin: LoopbackOrigin,
    pub home: Option<PathBuf>,
    pub has_launcher: bool,
}

/// Opaque token preserving an active `#5882` external-adoption fence across a
/// take-over attempt so rollback can restore it verbatim if bundled start fails.
#[derive(Clone)]
pub struct ExternalFenceToken {
    adoption: ExternalAdoption,
}

impl ExternalFenceToken {
    #[cfg(test)]
    pub(crate) fn for_test(origin: LoopbackOrigin) -> Self {
        Self {
            adoption: ExternalAdoption {
                origin,
                home: None,
                launcher: None,
            },
        }
    }
}

/// What the shell remembers after adopting an externally managed Runtime
/// (`Presence::Unmanaged`).
///
/// Separates two boundaries during in-session `Recovery` and `Retry`:
/// - **Origin-specific adoption**: on the same `origin`, only
///   `Presence::Unmanaged` may be adopted (a desktop-managed Runtime that
///   replaced it fails closed with `RuntimeOwnershipLost`). On a different
///   origin (e.g. a port rebind `5123 -> 5124`), an already-ready `Mine` may
///   be adopted normally.
/// - **Home-scoped launch fence**: changing the configured port does not
///   change the Avibe home `vibe start` would take over. Preparing or
///   launching Desktop's own Runtime stays forbidden unless `Presence::Mine`
///   is adopted, an explicit `BootstrapTrigger::Launch` runs, or a genuinely
///   different `home` is proved. Unknown homes fail closed.
#[derive(Clone)]
struct ExternalAdoption {
    origin: LoopbackOrigin,
    home: Option<PathBuf>,
    launcher: Option<Arc<dyn ResolvedRuntimeLauncher>>,
}

impl ExternalAdoption {
    /// Re-canonicalizes both the previously adopted home and `current_home` so
    /// a mid-session `~/.vibe_remote -> ~/.avibe` migration (leaving a
    /// back-symlink) still compares equal, and any unknown or uncanonicalizable
    /// path fails closed (`true`).
    fn forbids_launch_for(&self, current_home: Option<&Path>) -> bool {
        match (
            self.home.as_deref().and_then(crate::launcher::normalize_home_path),
            current_home.and_then(crate::launcher::normalize_home_path),
        ) {
            (Some(adopted), Some(current)) => adopted == current,
            _ => true,
        }
    }
}

#[derive(Default)]
struct LaunchState {
    attempt: Option<LaunchedRuntime>,
    adoption: Option<Adoption>,
    /// The launcher whose Runtime identity the served Controller last carried.
    /// It is the only stop authority, and it is re-read from every probe.
    owner: Option<Arc<dyn ResolvedRuntimeLauncher>>,
    /// The last externally managed Runtime (`Presence::Unmanaged`) adopted in
    /// this app session. Survives `begin_run()` and `forget()`; cleared only
    /// when `adopt()` adopts `Presence::Mine`.
    adopted_external: Option<ExternalAdoption>,
    /// Last validated loopback origin observed or adopted by this host. Used by
    /// the passive recovery reconnect watcher when a failed recovery could not
    /// re-resolve the endpoint (for example during a disk stall). Cleared on
    /// explicit stop/removal (`forget()`).
    last_origin: Option<LoopbackOrigin>,
    /// Last resolved launcher's expected desktop runtime identity so passive
    /// recovery probes can verify identity without resolving private files on
    /// every tick.
    last_expected_runtime_id: Option<String>,
    /// The shell has evidence that a Runtime may still be alive, whether or not
    /// it is this shell's.
    runtime_may_be_running: bool,
    stopping: bool,
    /// Advances when a bootstrap run begins and when a stop or removal ends. A
    /// probe records what it saw only while the epoch it was sent in is still
    /// current, so one that a new run or a stop overtook cannot rewrite who
    /// owns the origin.
    epoch: u64,
}

impl LaunchState {
    /// Records who serves the origin now, for a probe sent in `epoch`. An
    /// unprovable probe keeps the last owner: a slow `/ready` is not evidence
    /// that the Runtime changed hands.
    fn observe(&mut self, epoch: u64, presence: &Presence, launcher: Option<&Arc<dyn ResolvedRuntimeLauncher>>) {
        if self.stopping || self.epoch != epoch {
            return;
        }
        if self.adoption.as_ref().is_some_and(|a| a.presence != *presence) {
            self.retire_claim();
        }
        match presence {
            Presence::Mine { .. } => {
                self.owner = launcher.cloned();
                self.runtime_may_be_running = true;
            }
            Presence::Unknown | Presence::Migrating => {}
            Presence::Foreign { .. } | Presence::Unmanaged | Presence::Absent => self.owner = None,
        }
    }

    fn launch_pending(&self) -> bool {
        self.attempt.as_ref().is_some_and(|attempt| attempt.watch.pending())
    }

    // Revocation also reaches clones taken by an outstanding readiness probe.
    fn retire_claim(&self) {
        if let Some(adoption) = &self.adoption {
            adoption.claim_live.send_replace(false);
        }
    }

    /// Starts a bootstrap run: the last adoption no longer stands, and no probe
    /// sent before now may record what it saw. Returns the run's epoch.
    fn begin_run(&mut self) -> u64 {
        self.retire_claim();
        self.adoption = None;
        self.epoch += 1;
        self.epoch
    }

    /// Forgets the Runtime a stop or removal ended. The fence stays up until
    /// the caller finishes, and the epoch is kept so no earlier probe can
    /// match it again.
    fn forget(&mut self) {
        self.retire_claim();
        *self = LaunchState {
            adopted_external: self.adopted_external.clone(),
            last_expected_runtime_id: self.last_expected_runtime_id.clone(),
            stopping: self.stopping,
            epoch: self.epoch,
            ..LaunchState::default()
        };
    }

    /// Ends a stop or removal. A probe still in flight saw the Runtime from
    /// before it, so it may no longer record what it saw.
    fn finish_stopping(&mut self) {
        self.stopping = false;
        self.epoch += 1;
    }

    fn retain_completed_attempt_liveness(&mut self) {
        if self.attempt.as_ref().is_some_and(|attempt| attempt.watch.succeeded()) {
            // A successful helper may have started or adopted a Runtime.
            // Completion is not proof of process absence, so releasing the
            // retry slot must retain this fence.
            self.runtime_may_be_running = true;
        }
    }
}

impl RuntimeHost {
    pub fn new(probe: Arc<dyn HealthProbe>, launcher: Arc<dyn RuntimeLauncher>, settings: RuntimeHostSettings) -> Self {
        Self {
            probe,
            launcher,
            settings,
            launched_runtime: Mutex::new(LaunchState::default()),
            launch_reservation: tokio::sync::Mutex::new(()),
        }
    }

    pub fn settings(&self) -> &RuntimeHostSettings {
        &self.settings
    }

    /// A claim uses the executable and literal origin from one successful adoption.
    /// This never resolves a command or probes a port, and override-only hosts have no channel.
    pub(crate) fn claim_source(&self) -> Option<crate::instance_client::machine::ClaimSource> {
        let adoption = {
            let state = self.launched_runtime();
            if state.stopping {
                return None;
            }
            state.adoption.clone()?
        };
        let live = adoption.claim_live.subscribe();
        if !*live.borrow() {
            return None;
        }
        Some(crate::instance_client::machine::ClaimSource {
            command: adoption.launcher?.claim_helper()?,
            origin: adoption.origin,
            live,
        })
    }

    /// Arms the claim channel of the current adoption again after a presence
    /// change retired it, once a fresh probe of the same origin sees the
    /// presence it was adopted with. A Runtime restart shorter than the
    /// shell's readiness-loss threshold (such as an upgrade's) retires the
    /// channel on its first missed probe, and no recovery bootstrap follows.
    /// Claims retired with the old channel stay retired. The claim pipe's own
    /// admission, not this adoption, establishes which root answers the port.
    pub(crate) async fn rearm_claim(&self) -> bool {
        let (adoption, epoch) = {
            let state = self.launched_runtime();
            let Some(adoption) = state.adoption.clone().filter(|_| !state.stopping) else {
                return false;
            };
            if *adoption.claim_live.borrow() {
                return true;
            }
            (adoption, state.epoch)
        };
        let presence = self
            .observe_presence(epoch, &adoption.origin, adoption.launcher.as_ref())
            .await;
        if presence != adoption.presence {
            return false;
        }
        let mut state = self.launched_runtime();
        if state.stopping || state.epoch != epoch {
            return false;
        }
        match state.adoption.as_mut() {
            Some(current) if current.origin == adoption.origin && current.presence == presence => {
                if !*current.claim_live.borrow() {
                    current.claim_live = tokio::sync::watch::channel(true).0;
                }
                true
            }
            _ => false,
        }
    }

    /// The claim source, arming the adoption's channel again first when a
    /// short restart retired it (`rearm_claim`). Every claim entry uses this.
    pub(crate) async fn live_claim_source(&self) -> Option<crate::instance_client::machine::ClaimSource> {
        if let Some(source) = self.claim_source() {
            return Some(source);
        }
        if self.rearm_claim().await {
            self.claim_source()
        } else {
            None
        }
    }

    /// Whether this host retains a launch attempt for launch deduplication.
    pub fn has_launched(&self) -> bool {
        self.launched_runtime().attempt.is_some()
    }

    pub fn has_uncollected_launch(&self) -> bool {
        let mut s = self.launched_runtime();
        if s.attempt
            .as_ref()
            .is_some_and(|a| a.watch.failed() && a.watch.receipt_failure_presented())
        {
            s.attempt = None;
        }
        s.attempt.is_some()
    }

    /// Whether the served Controller last carried this shell's Runtime identity.
    pub fn has_owned_runtime(&self) -> bool {
        self.launched_runtime().owner.is_some()
    }

    /// Whether this host currently holds an active external-adoption fence.
    pub fn has_external_adoption(&self) -> bool {
        let state = self.launched_runtime();
        !state.stopping && state.adopted_external.is_some()
    }

    /// Snapshot of the currently fenced external adoption, if any.
    pub fn external_adoption_snapshot(&self) -> Option<ExternalAdoptionSnapshot> {
        let state = self.launched_runtime();
        if state.stopping {
            return None;
        }
        state.adopted_external.as_ref().map(|ext| ExternalAdoptionSnapshot {
            origin: ext.origin.clone(),
            home: ext.home.clone(),
            has_launcher: ext.launcher.is_some(),
        })
    }

    /// Removes and returns the `#5882` external-adoption fence for an explicit
    /// user-confirmed take-over, allowing rollback to restore it verbatim.
    pub fn take_external_fence_for_takeover(&self) -> Option<ExternalFenceToken> {
        let mut state = self.launched_runtime();
        if state.stopping {
            return None;
        }
        state
            .adopted_external
            .take()
            .map(|adoption| ExternalFenceToken { adoption })
    }

    /// Restores a previously taken `#5882` external-adoption fence during
    /// take-over rollback.
    pub fn restore_external_fence(&self, token: ExternalFenceToken) {
        let mut state = self.launched_runtime();
        if !state.stopping {
            state.adopted_external = Some(token.adoption);
        }
    }

    /// Arms a `#5882` external-adoption fence for `home` and `origin` after
    /// startup crash-journal recovery leaves a home unrecovered (`RollbackIncomplete`),
    /// so subsequent bootstrap runs stay on the external-recovery-only route and
    /// never spawn Desktop's built-in Runtime or hand over an intervening service.
    pub fn arm_external_fence_for_startup_recovery(&self, origin: LoopbackOrigin, home: PathBuf) {
        let mut state = self.launched_runtime();
        if !state.stopping {
            state.adopted_external = Some(ExternalAdoption {
                origin,
                home: Some(home),
                launcher: None,
            });
        }
    }

    /// Read-only presence probe at `origin` (used by take-over release wait and
    /// rollback confirmation without mutating ownership state).
    pub async fn probe_origin_presence(&self, origin: &LoopbackOrigin) -> Presence {
        self.probe.presence(origin, None).await
    }

    /// Read-only presence probe at `origin` parameterized with this host's
    /// bundled Runtime identity (when available), distinguishing `Presence::Mine`
    /// from `Presence::Foreign` and `Presence::Unmanaged`.
    pub async fn probe_bundled_presence(&self, origin: &LoopbackOrigin) -> Presence {
        let launcher = self.launcher.clone();
        let expected = tokio::task::spawn_blocking(move || {
            launcher
                .resolve()
                .ok()
                .and_then(|resolved| resolved.expected_runtime_id().map(str::to_owned))
        })
        .await
        .ok()
        .flatten();
        self.probe.presence(origin, expected.as_deref()).await
    }

    /// Whether this host owns a real bundled private Runtime (false in dev
    /// builds that wrap an external `vibe` on PATH) and is not pinned to a
    /// development origin override.
    pub fn has_bundled_runtime(&self) -> bool {
        self.launcher.owns_private_files() && self.settings.origin_override.is_none()
    }

    /// Starts Desktop's bundled Runtime explicitly pinned to `checked_home`
    /// (`AVIBE_HOME`) and `expected_origin`, WITHOUT `hand_over` (so an
    /// intervening managed service is never handed over). Adopts `Presence::Mine`
    /// on success; returns `Failed` on any non-Mine presence, helper failure, or
    /// timeout while leaving any started helper/process reconcilable via
    /// [`stop_bundled_for_takeover_rollback`].
    pub async fn start_bundled_for_takeover(
        &self,
        expected_origin: &LoopbackOrigin,
        checked_home: &Path,
    ) -> crate::migration::BundledStartResult {
        if !self.launcher.owns_private_files() || self.settings.origin_override.is_some() {
            return crate::migration::BundledStartResult::Failed {
                step: crate::migration::TakeoverStep::StartBundled,
                reason: Some(crate::migration::TakeoverFailureReason::BundledUnavailable),
                spawned: false,
            };
        }
        let run = {
            let mut state = self.launched_runtime();
            if state.stopping {
                return crate::migration::BundledStartResult::Failed {
                    step: crate::migration::TakeoverStep::StartBundled,
                    reason: Some(crate::migration::TakeoverFailureReason::ShellBusy),
                    spawned: false,
                };
            }
            state.begin_run()
        };

        let launcher_factory = self.launcher.clone();
        let resolved = match tokio::task::spawn_blocking(move || launcher_factory.resolve()).await {
            Ok(Ok(resolved)) => resolved,
            _ => {
                return crate::migration::BundledStartResult::Failed {
                    step: crate::migration::TakeoverStep::StartBundled,
                    reason: Some(crate::migration::TakeoverFailureReason::BundledLaunchFailed),
                    spawned: false,
                };
            }
        };
        if resolved.expected_runtime_id().is_none() {
            return crate::migration::BundledStartResult::Failed {
                step: crate::migration::TakeoverStep::StartBundled,
                reason: Some(crate::migration::TakeoverFailureReason::BundledUnavailable),
                spawned: false,
            };
        }

        // Verify nothing else grabbed the origin before launching (no handover!).
        let pre_presence = self.observe_presence(run, expected_origin, Some(&resolved)).await;
        if pre_presence != Presence::Absent {
            return crate::migration::BundledStartResult::Failed {
                step: crate::migration::TakeoverStep::StartBundled,
                reason: Some(crate::migration::TakeoverFailureReason::OriginOccupied),
                spawned: false,
            };
        }

        let reservation = self.launch_reservation.lock().await;
        let prepared = !self.launched_runtime().launch_pending();
        if prepared {
            let preparing = resolved.clone();
            let _ = tokio::task::spawn_blocking(move || preparing.prepare_launch()).await;
        }
        let launched = {
            let mut state = self.launched_runtime();
            if state.stopping {
                Err(LaunchError::RuntimeStop)
            } else {
                if state.attempt.as_ref().is_some_and(|attempt| attempt.watch.succeeded()) {
                    state.retain_completed_attempt_liveness();
                    state.attempt = None;
                }
                if state.attempt.is_none() && prepared {
                    match resolved.launch_with_ready_timeout_for_home(false, self.settings.ready_timeout, checked_home)
                    {
                        Ok(launched) => {
                            state.attempt = Some(launched);
                            state.runtime_may_be_running = true;
                            Ok(true)
                        }
                        Err(err) => Err(err),
                    }
                } else {
                    Ok(false)
                }
            }
        };
        drop(reservation);

        match launched {
            Err(_) => {
                return crate::migration::BundledStartResult::Failed {
                    step: crate::migration::TakeoverStep::StartBundled,
                    reason: Some(crate::migration::TakeoverFailureReason::BundledLaunchFailed),
                    spawned: false,
                };
            }
            Ok(false) => {
                return crate::migration::BundledStartResult::Failed {
                    step: crate::migration::TakeoverStep::StartBundled,
                    reason: Some(crate::migration::TakeoverFailureReason::ShellBusy),
                    spawned: false,
                };
            }
            Ok(true) => {}
        }

        let receipt_watch = self
            .launched_runtime()
            .attempt
            .as_ref()
            .map(|attempt| attempt.watch.clone())
            .filter(|watch| watch.receipt_capable());

        let status = if let Some(watch) = receipt_watch {
            self.wait_for_startup_receipt(
                &DiscardStatus,
                run,
                expected_origin.clone(),
                resolved.clone(),
                Some(checked_home.to_path_buf()),
                1,
                watch,
            )
            .await
        } else {
            let mut budget = ReadyBudget::new(self.settings.ready_timeout);
            let mut attempt = 1u32;
            loop {
                if budget.expired() {
                    self.clear_successful_launch();
                    break BootstrapStatus::failed(expected_origin, attempt, budget.timeout_notice(), true);
                }
                sleep(self.settings.poll_interval).await;
                attempt += 1;
                let presence = self.observe_presence(run, expected_origin, Some(&resolved)).await;
                budget.observe(presence == Presence::Migrating);
                if matches!(presence, Presence::Mine { ready: true }) {
                    break self
                        .adopt(
                            &DiscardStatus,
                            expected_origin,
                            (run, attempt),
                            presence,
                            Some(&resolved),
                            Some(checked_home),
                            BootstrapNoticeCode::Ready,
                        )
                        .await;
                }
                if let Some(notice) = self.retained_exit_failure(expected_origin).await {
                    break BootstrapStatus::failed(expected_origin, attempt, notice, true);
                }
            }
        };

        if status.phase == BootstrapPhase::Ready && self.has_owned_runtime() {
            crate::migration::BundledStartResult::Ready {
                status,
                runtime_id: self.owned_runtime_id(),
            }
        } else {
            crate::migration::BundledStartResult::Failed {
                step: crate::migration::TakeoverStep::BundledReady,
                reason: Some(crate::migration::TakeoverFailureReason::BundledNotReady),
                spawned: true,
            }
        }
    }

    /// Reconciles and stops a bundled Runtime started during take-over — even if
    /// readiness timed out or the final probe failed before `owner` was recorded,
    /// or while the launch helper is still settling. Returns `true` iff the stop
    /// completed or proved no bundled Runtime of this app's identity holds the home.
    pub async fn stop_bundled_for_takeover_rollback(
        &self,
        origin: &LoopbackOrigin,
        checked_home: &Path,
        settle_timeout: Duration,
    ) -> bool {
        // 1. Wait (bounded) for any in-flight start helper to settle so we don't
        //    collide with an actively spawning bundled Runtime.
        let deadline = Instant::now() + settle_timeout;
        loop {
            let pending = self.launched_runtime().launch_pending();
            if !pending {
                break;
            }
            if Instant::now() >= deadline {
                return false;
            }
            sleep(self.settings.poll_interval.min(Duration::from_millis(50))).await;
        }

        // 2. Resolve our bundled launcher + expected identity (from owner if
        //    already recorded, else by resolving the private bundle directly).
        let existing_owner = self.launched_runtime().owner.clone();
        let launcher = match existing_owner {
            Some(owner) => Some(owner),
            None => {
                let factory = self.launcher.clone();
                tokio::task::spawn_blocking(move || factory.resolve().ok())
                    .await
                    .ok()
                    .flatten()
            }
        };
        let Some(launcher) = launcher else {
            return false;
        };
        let Some(runtime_id) = launcher.expected_runtime_id().map(str::to_owned) else {
            return false;
        };

        // 3. Probe the checked home's lock and bundled presence BEFORE
        //    signalling anything:
        //    - If lock is Free and origin is Absent -> home is proved empty,
        //      skip stop completely and succeed.
        //    - If lock is Free and origin is NOT Mine (e.g. an Unmanaged or
        //      Foreign listener took the port), or lock is Unknown -> do NOT
        //      dispatch any stop; fail closed so rollback stays incomplete
        //      without touching another home or listener.
        let lock_path = checked_home.join("runtime").join("service.lock");
        let lock_state = tokio::task::spawn_blocking(move || crate::migration::probe_service_lock_state(&lock_path))
            .await
            .unwrap_or(crate::migration::LockState::Unknown);
        let presence = self.probe.presence(origin, Some(&runtime_id)).await;
        match (lock_state, &presence) {
            (crate::migration::LockState::Free, Presence::Absent) => {
                let mut state = self.launched_runtime();
                state.retain_completed_attempt_liveness();
                state.attempt = None;
                state.owner = None;
                return true;
            }
            (crate::migration::LockState::Free, p) if !matches!(p, Presence::Mine { .. }) => {
                return false;
            }
            (crate::migration::LockState::Unknown, p) if !matches!(p, Presence::Mine { .. }) => {
                return false;
            }
            _ => {}
        }

        // 3. Always run identity-scoped stop on `checked_home` (even if `owner`
        //    was never recorded due to a receipt/readiness timeout!).
        {
            let mut state = self.launched_runtime();
            if state.stopping || state.launch_pending() {
                return false;
            }
            state.retire_claim();
            state.stopping = true;
        }

        let home_owned = checked_home.to_path_buf();
        let stop_launcher = launcher.clone();
        let stop_id = runtime_id.clone();
        let outcome = tokio::task::spawn_blocking(move || stop_launcher.stop_for_home(&stop_id, &home_owned))
            .await
            .unwrap_or_else(|_| CliOutcome::Failed {
                part: "unknown".to_owned(),
            });

        {
            let mut state = self.launched_runtime();
            match &outcome {
                CliOutcome::Completed => state.forget(),
                CliOutcome::Refused { .. } => {
                    state.retain_completed_attempt_liveness();
                    state.attempt = None;
                    state.owner = None;
                }
                CliOutcome::Failed { .. } | CliOutcome::Unrunnable => {}
            }
            state.finish_stopping();
        }

        match outcome {
            CliOutcome::Completed => true,
            CliOutcome::Refused { .. } => {
                // Refused means either nothing was running or another identity answered.
                // Confirm the origin is NOT serving our bundled Runtime.
                let presence = self.probe.presence(origin, Some(&runtime_id)).await;
                !matches!(presence, Presence::Mine { .. })
            }
            CliOutcome::Failed { .. } | CliOutcome::Unrunnable => false,
        }
    }

    /// Re-adopts a verified external (`Presence::Unmanaged`) Runtime into
    /// `RuntimeHost` after a take-over rollback restored both the script service
    /// and the `#5882` external fence, so `is_serving()` stays true immediately
    /// without a 3-miss monitor flash.
    pub async fn restore_external_adoption_after_rollback(&self, origin: &LoopbackOrigin) -> bool {
        self.reattach_external(&DiscardStatus, origin).await.is_some()
    }

    /// Expected Runtime id of this app's bundled Runtime (resolved from the
    /// bundle without mutating launch state), if any.
    pub async fn expected_bundled_runtime_id(&self) -> Option<String> {
        if !self.has_bundled_runtime() {
            return None;
        }
        let launcher = self.launcher.clone();
        tokio::task::spawn_blocking(move || {
            launcher
                .resolve()
                .ok()
                .and_then(|resolved| resolved.expected_runtime_id().map(str::to_owned))
        })
        .await
        .ok()
        .flatten()
    }

    /// Expected Runtime id of the currently owned Runtime, if any.
    pub fn owned_runtime_id(&self) -> Option<String> {
        self.launched_runtime()
            .owner
            .as_ref()
            .and_then(|owner| owner.expected_runtime_id())
            .map(str::to_owned)
    }

    /// Bundled Runtime version declared in the private bundle manifest, if any.
    pub fn bundled_runtime_version(&self) -> Option<String> {
        self.launcher.bundled_runtime_version()
    }

    /// Private Runtime install root (`bot.avibe.desktop/runtime`), if any.
    pub fn private_install_root(&self) -> Option<PathBuf> {
        self.launcher.private_install_root()
    }

    /// Synchronously writes `<app_local_data_dir>/current-runtime.json` for
    /// the active bundled Runtime slot (used during take-over right before
    /// installing the terminal `vibe` trampoline).
    pub async fn publish_current_runtime_pointer(&self) -> bool {
        let existing_owner = self.launched_runtime().owner.clone();
        let factory = self.launcher.clone();
        tokio::task::spawn_blocking(move || match existing_owner {
            Some(owner) => owner.publish_current_runtime_pointer(),
            None => factory
                .resolve()
                .map(|resolved| resolved.publish_current_runtime_pointer())
                .unwrap_or(false),
        })
        .await
        .unwrap_or(false)
    }

    /// Proves that the live TCP listener at `origin` belongs to the service
    /// holding `avibe_home/runtime/service.lock` (failing closed on mismatch or
    /// missing proof).
    pub async fn verify_origin_owned_by_home(&self, avibe_home: &Path, origin: &LoopbackOrigin) -> bool {
        let launcher = self.launcher.clone();
        let home = avibe_home.to_path_buf();
        let origin_owned = origin.clone();
        tokio::task::spawn_blocking(move || match launcher.resolve() {
            Ok(resolved) => resolved.verify_origin_owned_by_home(&home, &origin_owned),
            Err(_) => false,
        })
        .await
        .unwrap_or(false)
    }

    /// Runs the read-only SQLite / Alembic revision pre-check via the bundled
    /// Runtime before stopping a live external service.
    pub async fn check_bundled_database_compatibility(
        &self,
        avibe_home: &Path,
    ) -> crate::migration::DatabaseRevisionCheck {
        let launcher = self.launcher.clone();
        let home = avibe_home.to_path_buf();
        tokio::task::spawn_blocking(move || match launcher.resolve() {
            Ok(resolved) => resolved.database_revision_check(&home),
            Err(_) => crate::migration::DatabaseRevisionCheck::Unavailable,
        })
        .await
        .unwrap_or(crate::migration::DatabaseRevisionCheck::Unavailable)
    }

    /// Last validated loopback origin this host resolved or adopted, if any.
    pub fn last_known_origin(&self) -> Option<LoopbackOrigin> {
        self.launched_runtime().last_origin.clone()
    }

    /// Passively checks whether `origin` now serves a ready Runtime that this
    /// host may adopt without launching or replacing anything (no subprocess
    /// spawns, no launch preparation, no state mutation).
    pub async fn is_recovery_origin_ready(&self, origin: &LoopbackOrigin) -> bool {
        let (stopping, cached_id, external_at_origin) = {
            let state = self.launched_runtime();
            (
                state.stopping,
                state.last_expected_runtime_id.clone(),
                state.adopted_external.as_ref().is_some_and(|e| e.origin == *origin),
            )
        };
        if stopping {
            return false;
        }
        if external_at_origin {
            return self.is_external_origin_ready(origin).await;
        }
        let (expected_id, identified) = if self.settings.origin_override.is_some() {
            (None, false)
        } else if let Some(id) = cached_id {
            (Some(id), true)
        } else if self.has_bundled_runtime() {
            let Some(id) = self.expected_bundled_runtime_id().await else {
                return false;
            };
            self.launched_runtime().last_expected_runtime_id = Some(id.clone());
            (Some(id), true)
        } else {
            (None, false)
        };
        let presence = match tokio::time::timeout(
            self.settings.probe_timeout,
            self.probe.presence(origin, expected_id.as_deref()),
        )
        .await
        {
            Ok(presence) => presence,
            Err(_) => return false,
        };
        let (stopping, external_at_origin) = {
            let state = self.launched_runtime();
            (
                state.stopping,
                state.adopted_external.as_ref().is_some_and(|e| e.origin == *origin),
            )
        };
        if stopping {
            return false;
        }
        if external_at_origin {
            return presence == Presence::Unmanaged;
        }
        match presence {
            Presence::Mine { ready: true } | Presence::Unmanaged => true,
            Presence::Foreign { ready: true, .. } => !identified,
            _ => false,
        }
    }

    /// Passively reattaches to a ready Runtime at `origin` without preparing or
    /// spawning any launch helper and without handing over from a foreign
    /// predecessor. Returns `Some(status)` only when adoption reaches
    /// `BootstrapPhase::Ready`; otherwise publishes nothing and returns `None`.
    pub async fn reattach_ready(&self, sink: &dyn StatusSink, origin: &LoopbackOrigin) -> Option<BootstrapStatus> {
        let (run, external_at_origin) = {
            let mut state = self.launched_runtime();
            if state.stopping {
                return None;
            }
            if state.adopted_external.as_ref().is_some_and(|e| e.origin == *origin) {
                (0, true)
            } else {
                (state.begin_run(), false)
            }
        };
        if external_at_origin {
            return self.reattach_external(sink, origin).await;
        }
        let (resolved, home) = if self.settings.origin_override.is_some() {
            (None, None)
        } else {
            let launcher_factory = self.launcher.clone();
            let resolved = tokio::task::spawn_blocking(move || launcher_factory.resolve().ok())
                .await
                .ok()
                .flatten();
            if self.has_bundled_runtime() && resolved.is_none() {
                return None;
            }
            let home = resolved.as_ref().and_then(|r| r.runtime_home());
            if let Some(id) = resolved
                .as_ref()
                .and_then(|r| r.expected_runtime_id())
                .map(str::to_owned)
            {
                self.launched_runtime().last_expected_runtime_id = Some(id);
            }
            (resolved, home)
        };
        let identified =
            self.has_bundled_runtime() || resolved.as_ref().is_some_and(|r| r.expected_runtime_id().is_some());
        let presence = tokio::time::timeout(
            self.settings.probe_timeout,
            self.observe_presence(run, origin, resolved.as_ref()),
        )
        .await
        .ok()?;
        if !self.receipt_run_current(run) {
            return None;
        }
        let external_at_origin = self
            .launched_runtime()
            .adopted_external
            .as_ref()
            .is_some_and(|e| e.origin == *origin);
        let adoptable = if external_at_origin {
            presence == Presence::Unmanaged
        } else {
            match presence {
                Presence::Mine { ready: true } | Presence::Unmanaged => true,
                Presence::Foreign { ready: true, .. } => !identified,
                _ => false,
            }
        };
        if !adoptable {
            return None;
        }
        let status = self
            .adopt(
                sink,
                origin,
                (run, 1),
                presence,
                resolved.as_ref(),
                home.as_deref(),
                BootstrapNoticeCode::Adopted,
            )
            .await;
        if status.phase == BootstrapPhase::Ready {
            // Reattach may succeed after a previous timed-out helper already
            // exited; drop a finished helper slot while preserving liveness.
            let mut state = self.launched_runtime();
            if state.attempt.as_ref().is_some_and(|attempt| !attempt.watch.pending()) {
                state.retain_completed_attempt_liveness();
                state.attempt = None;
            }
            Some(status)
        } else {
            None
        }
    }

    /// Passively probes whether an externally managed Runtime
    /// (`Presence::Unmanaged`) is serving `origin` again while this host holds
    /// an external-adoption fence, without starting a bootstrap run, mutating
    /// ownership state, or spawning anything.
    pub async fn is_external_origin_ready(&self, origin: &LoopbackOrigin) -> bool {
        let expected = {
            let state = self.launched_runtime();
            let Some(external) = state.adopted_external.as_ref() else {
                return false;
            };
            external
                .launcher
                .as_ref()
                .and_then(|launcher| launcher.expected_runtime_id())
                .map(str::to_owned)
        };
        self.probe.presence(origin, expected.as_deref()).await == Presence::Unmanaged && self.has_external_adoption()
    }

    /// Reattaches directly to an externally managed Runtime
    /// (`Presence::Unmanaged`) at `origin` without resolving endpoints,
    /// preparing a launch, or spawning anything.
    ///
    /// Returns `Some(status)` only when `origin` proves `Presence::Unmanaged`
    /// and adoption completes with `BootstrapPhase::Ready`; otherwise publishes
    /// nothing and returns `None`.
    pub async fn reattach_external(&self, sink: &dyn StatusSink, origin: &LoopbackOrigin) -> Option<BootstrapStatus> {
        let (run, launcher, home) = {
            let mut state = self.launched_runtime();
            if state.stopping {
                return None;
            }
            let external = state.adopted_external.clone()?;
            let run = state.begin_run();
            (run, external.launcher, external.home)
        };
        let expected = launcher.as_ref().and_then(|launcher| launcher.expected_runtime_id());
        // Probe directly without `observe_presence`: seeing `Presence::Mine`
        // while holding an external-adoption fence must not grant owned-runtime
        // stop authority.
        let presence = self.probe.presence(origin, expected).await;
        if presence != Presence::Unmanaged || !self.receipt_run_current(run) {
            return None;
        }
        let status = self
            .adopt(
                sink,
                origin,
                (run, 1),
                Presence::Unmanaged,
                launcher.as_ref(),
                home.as_deref(),
                BootstrapNoticeCode::Adopted,
            )
            .await;
        (status.phase == BootstrapPhase::Ready).then_some(status)
    }

    fn apply_stop_outcome(&self, outcome: &CliOutcome) {
        let mut state = self.launched_runtime();
        match outcome {
            CliOutcome::Completed => state.forget(),
            CliOutcome::Refused { .. } => {
                state.retain_completed_attempt_liveness();
                state.attempt = None;
                state.owner = None;
            }
            CliOutcome::Failed { .. } | CliOutcome::Unrunnable => {}
        }
        state.finish_stopping();
    }

    pub async fn stop_new_runtime_for_rollback(
        &self,
        origin: Option<&LoopbackOrigin>,
        allowed_predecessor_runtime_id: Option<&str>,
        stop: impl FnOnce(&str) -> CliOutcome + Send + 'static,
    ) -> RollbackStopOutcome {
        let launcher = self.launcher.clone();
        let resolved = tokio::task::spawn_blocking(move || launcher.resolve())
            .await
            .ok()
            .and_then(Result::ok);
        let new_id = resolved
            .as_ref()
            .and_then(|r| r.expected_runtime_id())
            .map(str::to_owned);
        let probe_origin = match (origin, resolved) {
            (Some(o), _) => Some(o.clone()),
            (None, Some(r)) => tokio::task::spawn_blocking(move || r.fast_origin_hint().or_else(|| r.endpoint().ok()))
                .await
                .ok()
                .flatten(),
            (None, None) => None,
        };
        let initial = match probe_origin.as_ref() {
            Some(o) => self.probe.presence(o, new_id.as_deref()).await,
            None => Presence::Absent,
        };
        if matches!(initial, Presence::Mine { ready: true }) {
            return RollbackStopOutcome::NewRuntimeReady;
        }
        if initial == Presence::Migrating {
            return RollbackStopOutcome::Occupied;
        }
        let launched = {
            let s = self.launched_runtime();
            s.runtime_may_be_running || s.attempt.is_some() || matches!(initial, Presence::Mine { .. })
        };
        let (presence, stop_refused) = if !launched {
            (initial, false)
        } else {
            let Some(id) = new_id.clone() else {
                return RollbackStopOutcome::StopFailed;
            };
            {
                let mut s = self.launched_runtime();
                if s.stopping || s.launch_pending() {
                    return RollbackStopOutcome::StopFailed;
                }
                s.retire_claim();
                s.stopping = true;
            }
            let outcome = run_blocking(move || stop(&id)).await;
            self.apply_stop_outcome(&outcome);
            let refused = match outcome {
                CliOutcome::Completed => false,
                CliOutcome::Refused { .. } => true,
                _ => return RollbackStopOutcome::StopFailed,
            };
            let after = match probe_origin.as_ref() {
                Some(o) => self.probe.presence(o, new_id.as_deref()).await,
                None => Presence::Absent,
            };
            (after, refused)
        };
        match presence {
            Presence::Mine { ready: true } => RollbackStopOutcome::NewRuntimeReady,
            Presence::Absent if !stop_refused => RollbackStopOutcome::Clear,
            Presence::Foreign { runtime_id, .. } if allowed_predecessor_runtime_id == Some(runtime_id.as_str()) => {
                RollbackStopOutcome::Clear
            }
            Presence::Mine { .. } => RollbackStopOutcome::StopFailed,
            _ => RollbackStopOutcome::Occupied,
        }
    }

    /// Single look at any retained helper, `/ready`, and
    /// `<avibe_home>/runtime/service.lock` after the 30 s handover-retry pause.
    ///
    /// Checks `has_uncollected_launch()` first (which also releases an already
    /// exited presented-receipt helper; a helper still running after 30 s
    /// abstains so launches never overlap). Then probes `/ready` first and
    /// `service.lock` second so neither a starting nor a stopping service can
    /// slip through as free. Fails closed (`Abstain`) on any doubt or
    /// non-bundled listener.
    pub async fn post_pause_retry_state(
        &self,
        origin: Option<&LoopbackOrigin>,
        avibe_home: Option<&Path>,
    ) -> PostPauseRetryState {
        if self.launched_runtime().stopping || self.has_uncollected_launch() {
            return PostPauseRetryState::Abstain;
        }
        let Some(origin) = origin else {
            return PostPauseRetryState::Abstain;
        };
        let launcher = self.launcher.clone();
        let explicit_home = avibe_home.map(Path::to_path_buf);
        let (expected_id, home) = tokio::task::spawn_blocking(move || {
            let resolved = launcher.resolve().ok();
            let expected_id = resolved
                .as_ref()
                .and_then(|r| r.expected_runtime_id().map(str::to_owned));
            let home = explicit_home.or_else(|| resolved.as_ref().and_then(|r| r.runtime_home()));
            (expected_id, home)
        })
        .await
        .unwrap_or((None, None));
        let Some(home) = home else {
            return PostPauseRetryState::Abstain;
        };
        let presence = tokio::time::timeout(
            self.settings.probe_timeout,
            self.probe.presence(origin, expected_id.as_deref()),
        )
        .await
        .ok();
        match presence {
            Some(Presence::Mine { ready: true }) => PostPauseRetryState::AdoptReady,
            Some(Presence::Absent) => {
                let lock_state = tokio::task::spawn_blocking(move || {
                    if !std::fs::metadata(&home).is_ok_and(|meta| meta.is_dir()) {
                        return crate::migration::LockState::Unknown;
                    }
                    let lock_path = home.join("runtime").join("service.lock");
                    crate::migration::probe_service_lock_state(&lock_path)
                })
                .await
                .unwrap_or(crate::migration::LockState::Unknown);
                if lock_state == crate::migration::LockState::Free && !self.launched_runtime().stopping {
                    PostPauseRetryState::Proceed
                } else {
                    PostPauseRetryState::Abstain
                }
            }
            _ => PostPauseRetryState::Abstain,
        }
    }

    /// Adoption-only check for our own ready bundled Runtime
    /// (`Presence::Mine { ready: true }`) at `origin`. Never prepares or spawns
    /// a launch helper and never hands over; returns `None` if readiness no
    /// longer holds.
    pub async fn adopt_ready_without_launch(
        &self,
        sink: &dyn StatusSink,
        origin: &LoopbackOrigin,
    ) -> Option<BootstrapStatus> {
        let run = {
            let mut state = self.launched_runtime();
            if state.stopping {
                return None;
            }
            state.begin_run()
        };
        let launcher_factory = self.launcher.clone();
        let (resolved, home) = tokio::task::spawn_blocking(move || {
            let resolved = launcher_factory.resolve().ok();
            let home = resolved.as_ref().and_then(|r| r.runtime_home());
            (resolved, home)
        })
        .await
        .ok()?;
        let presence = self.observe_presence(run, origin, resolved.as_ref()).await;
        if !self.receipt_run_current(run) || !matches!(presence, Presence::Mine { ready: true }) {
            return None;
        }
        let status = self
            .adopt(
                sink,
                origin,
                (run, 1),
                presence,
                resolved.as_ref(),
                home.as_deref(),
                BootstrapNoticeCode::Ready,
            )
            .await;
        (status.phase == BootstrapPhase::Ready).then_some(status)
    }

    /// Freeze the already-owned local launcher for a forward update only. This
    /// neither changes adoption nor retires its live claim or Web listener.
    pub fn update_drain(&self) -> Result<Option<crate::update_drain::UpdateDrain>, String> {
        let state = self.launched_runtime();
        if state.stopping || state.launch_pending() {
            return Err("runtime_lifecycle_busy".into());
        }
        let Some(owner) = state.owner.clone() else {
            return Ok(None);
        };
        let runtime_id = owner
            .expected_runtime_id()
            .ok_or("runtime_identity_unavailable")?
            .to_owned();
        let home = owner.runtime_home().ok_or("runtime_home_unavailable")?;
        Ok(Some(crate::update_drain::UpdateDrain::new(owner, runtime_id, home)))
    }

    /// Stops this shell's Runtime, scoped to its identity, for Stop and Quit.
    ///
    /// `Refused` with `not_owned` means the shell has no Runtime to stop, and
    /// `Failed` with `launch_pending` that a start or stop is still running.
    /// Neither runs the CLI.
    pub async fn stop_owned_runtime(&self) -> CliOutcome {
        let (launcher, runtime_id) = {
            let mut state = self.launched_runtime();
            let Some((owner, runtime_id)) = state
                .owner
                .clone()
                .and_then(|owner| Some((owner.clone(), owner.expected_runtime_id()?.to_owned())))
            else {
                return CliOutcome::Refused {
                    reason: "not_owned".to_owned(),
                };
            };
            if state.stopping || state.launch_pending() {
                return CliOutcome::Failed {
                    part: "launch_pending".to_owned(),
                };
            }
            state.retire_claim();
            state.stopping = true;
            (owner, runtime_id)
        };
        let outcome = tokio::task::spawn_blocking(move || launcher.stop(&runtime_id))
            .await
            .unwrap_or_else(|_| CliOutcome::Failed {
                part: "unknown".to_owned(),
            });
        self.apply_stop_outcome(&outcome);
        outcome
    }

    /// Whether the origin is still served by the Runtime the last bootstrap
    /// adopted, judged by the same presence contract. Every probe also records
    /// who owns the origin now, unless a bootstrap run began or a stop or
    /// removal ended while it was in flight.
    pub async fn is_serving(&self, origin: &LoopbackOrigin) -> bool {
        let (adoption, epoch) = {
            let state = self.launched_runtime();
            let Some(adoption) = state.adoption.clone() else {
                return false;
            };
            (adoption, state.epoch)
        };
        let presence = self.observe_presence(epoch, origin, adoption.launcher.as_ref()).await;
        presence == adoption.presence
    }

    /// Releases only completed helper retry state after readiness loss.
    ///
    /// Readiness loss is not process-loss evidence. A pending helper remains
    /// retained so recovery cannot overlap it. This transition never changes
    /// stopping state or clears the liveness fence.
    pub fn release_after_readiness_loss(&self) {
        let mut state = self.launched_runtime();
        state.retire_claim();
        if state.stopping {
            return;
        }
        if state
            .attempt
            .as_ref()
            .is_some_and(|attempt| attempt.watch.succeeded() || attempt.watch.failed())
        {
            state.retain_completed_attempt_liveness();
            state.attempt = None;
        }
    }

    /// Stops this app's Runtime and removes its private files, for uninstall.
    ///
    /// Proceeds only while the origin is served by this app's Runtime or by
    /// nothing, and only after the Runtime's own CLI stopped it and deleted the
    /// backend root under every install claim. Installed and user-managed
    /// launchers are never modified.
    pub async fn remove_private_runtime(&self, active_origin: Option<&LoopbackOrigin>) -> RemovalOutcome {
        if !self.launcher.owns_private_files() {
            return RemovalOutcome::NotPrivate;
        }
        if !self.begin_removal() {
            return RemovalOutcome::Kept;
        }
        let outcome = self.remove_verified(active_origin).await;
        self.finish_removal(outcome);
        outcome
    }

    /// Deletes the private files without the Runtime's confirmation, after the
    /// user chose "Delete anyway" for [`RemovalOutcome::Unverified`].
    ///
    /// The origin is checked again first: anything answering there now keeps
    /// every file.
    pub async fn remove_unverified_private_runtime(&self, active_origin: Option<&LoopbackOrigin>) -> RemovalOutcome {
        if !self.launcher.owns_private_files() {
            return RemovalOutcome::NotPrivate;
        }
        if !self.begin_removal() {
            return RemovalOutcome::Kept;
        }
        let (_, presence) = self.removal_presence(active_origin).await;
        let outcome = if presence == Presence::Absent {
            let launcher = self.launcher.clone();
            match tokio::task::spawn_blocking(move || launcher.remove_unverified_private_files()).await {
                Ok(Ok(())) => RemovalOutcome::Removed,
                _ => RemovalOutcome::Failed,
            }
        } else {
            RemovalOutcome::Kept
        };
        self.finish_removal(outcome);
        outcome
    }

    /// Runs the state machine once and returns its terminal status.
    pub async fn bootstrap(&self, sink: &dyn StatusSink, trigger: BootstrapTrigger) -> BootstrapStatus {
        self.bootstrap_inner(sink, trigger, None)
            .await
            .expect("unrestricted bootstrap always produces a terminal status")
    }

    /// Runs the single automatic retry after a handover code-2 pause, bound to
    /// `checked_origin` and without handover (`hand_over = false`).
    ///
    /// Returns `None` without launching anything if resolution moved to a
    /// different origin, an external-home fence applies, or the endpoint no
    /// longer proves `Presence::Absent` (or ready `Presence::Mine`, which is
    /// adopted directly).
    pub async fn bootstrap_after_handover_pause(
        &self,
        sink: &dyn StatusSink,
        checked_origin: &LoopbackOrigin,
    ) -> Option<BootstrapStatus> {
        self.bootstrap_inner(sink, BootstrapTrigger::RecoveryReplace, Some(checked_origin))
            .await
    }

    async fn bootstrap_inner(
        &self,
        sink: &dyn StatusSink,
        trigger: BootstrapTrigger,
        checked_absent_origin: Option<&LoopbackOrigin>,
    ) -> Option<BootstrapStatus> {
        let (run, adopted_external) = {
            let mut state = self.launched_runtime();
            let run = state.begin_run();
            (run, state.adopted_external.clone())
        };
        let external_fence = matches!(
            trigger,
            BootstrapTrigger::Recovery | BootstrapTrigger::RecoveryReplace | BootstrapTrigger::Retry
        )
        .then_some(adopted_external)
        .flatten();
        if checked_absent_origin.is_none() {
            publish(
                sink,
                if external_fence.is_some() {
                    BootstrapStatus::preparing_external_reconnect()
                } else {
                    BootstrapStatus::preparing()
                },
            );
        }
        let (origin, resolved_launcher, resolved_home, forbid_launch_external_home, observed_presence) = match self
            .resolve_for_bootstrap(
                run,
                sink,
                trigger,
                external_fence.as_ref(),
                checked_absent_origin.is_none(),
            )
            .await
        {
            Ok(BootstrapResolution::Adopted(status)) => return Some(status),
            Ok(BootstrapResolution::Endpoint {
                origin,
                launcher,
                home,
                forbid_launch_external_home,
                observed,
            }) => (origin, launcher, home, forbid_launch_external_home, observed),
            Err(error) => {
                if checked_absent_origin.is_some() {
                    return None;
                }
                return Some(publish(
                    sink,
                    BootstrapStatus::rejected(error.notice_code(), error.is_retryable()),
                ));
            }
        };
        let same_external_origin = external_fence
            .as_ref()
            .is_some_and(|external| external.origin == origin);
        {
            let mut state = self.launched_runtime();
            if !state.stopping && state.epoch == run {
                state.last_origin = Some(origin.clone());
                if let Some(id) = resolved_launcher
                    .as_ref()
                    .and_then(|launcher| launcher.expected_runtime_id())
                    .map(str::to_owned)
                {
                    state.last_expected_runtime_id = Some(id);
                }
            }
        }
        if let Some(expected_origin) = checked_absent_origin {
            if &origin != expected_origin || same_external_origin || forbid_launch_external_home {
                return None;
            }
        }
        let identified = resolved_launcher
            .as_ref()
            .is_some_and(|launcher| launcher.expected_runtime_id().is_some());
        // This app's CLI found its own Runtime in a login session other than
        // the one this shell runs in, where the Keychain, and after an ended
        // login the network, are out of reach. A run that may hand over lets
        // its start replace that Runtime instead of adopting it, unless the
        // external-home fence forbids launching on this home.
        let replaces_own = !forbid_launch_external_home
            && trigger.allows_handover()
            && resolved_launcher
                .as_ref()
                .is_some_and(|launcher| launcher.wants_runtime_replaced());

        let mut attempt = 1;
        if checked_absent_origin.is_none() {
            publish(
                sink,
                if same_external_origin || forbid_launch_external_home {
                    BootstrapStatus::reconnecting_external(&origin, attempt)
                } else {
                    BootstrapStatus::probing(&origin, attempt)
                },
            );
        }

        // This app's Runtime and any Runtime that is not a desktop predecessor
        // are adopted. A predecessor with another desktop identity, and this
        // app's own Runtime left in another login session, are replaced only by
        // this app's `vibe start`, and only when this run may hand over.
        let presence = match observed_presence {
            Some(presence) => {
                self.launched_runtime()
                    .observe(run, &presence, resolved_launcher.as_ref());
                presence
            }
            None => self.observe_presence(run, &origin, resolved_launcher.as_ref()).await,
        };
        if checked_absent_origin.is_some() {
            match presence {
                Presence::Mine { ready: true } => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            resolved_launcher.as_ref(),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Ready,
                        )
                        .await,
                    );
                }
                Presence::Absent => {}
                _ => return None,
            }
        } else {
            match presence {
                Presence::Unmanaged => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            resolved_launcher.as_ref(),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await,
                    );
                }
                _ if same_external_origin => {
                    return Some(
                        self.wait_for_external_reconnect(
                            sink,
                            run,
                            &origin,
                            resolved_launcher.as_ref(),
                            resolved_home.as_deref(),
                            attempt,
                            presence,
                            trigger,
                            false,
                        )
                        .await,
                    );
                }
                Presence::Mine { ready: true } if replaces_own => {}
                Presence::Mine { ready: true } => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            resolved_launcher.as_ref(),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await,
                    );
                }
                Presence::Foreign { ready: true, .. } if !identified => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            resolved_launcher.as_ref(),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await,
                    );
                }
                Presence::Foreign { .. }
                    if identified && (!trigger.allows_handover() || forbid_launch_external_home) =>
                {
                    return Some(publish(sink, ownership_lost(&origin, attempt)));
                }
                _ if forbid_launch_external_home => {
                    return Some(
                        self.wait_for_external_reconnect(
                            sink,
                            run,
                            &origin,
                            resolved_launcher.as_ref(),
                            resolved_home.as_deref(),
                            attempt,
                            presence,
                            trigger,
                            true,
                        )
                        .await,
                    );
                }
                // A predecessor to hand over, starting, not provable, or nothing
                // there. `vibe start` is idempotent and decides for itself whether
                // a service already runs, and whether it may replace a predecessor.
                _ => {}
            }
        }

        // A launcher may report its non-zero exit after an earlier bootstrap
        // timed out. Re-check the retained watch before deciding this run is
        // already waiting on a viable launch, reading its last verdict first.
        // For an escalated replacement recovery (`RecoveryReplace`), a stale
        // transient failure from the earlier recovery (such as `RuntimeNotReady`
        // emitted just after the 120s observation budget expired) is superseded
        // by the decision to replace a hung UI: clear the finished slot and
        // proceed to launch, while still surfacing non-recoverable refusals
        // (e.g. disk full or ownership lost).
        if let Some(notice) = self.retained_exit_failure(&origin).await {
            let superseded_by_replace = trigger == BootstrapTrigger::RecoveryReplace
                && matches!(
                    notice.code,
                    BootstrapNoticeCode::RuntimeDiscoveryFailed
                        | BootstrapNoticeCode::ReadyTimeout
                        | BootstrapNoticeCode::LauncherExited
                );
            if !superseded_by_replace {
                return Some(publish(sink, BootstrapStatus::failed(&origin, attempt, notice, true)));
            }
        }
        // A development override points at another local Runtime and is treated
        // as externally managed. The shell must not start a differently
        // configured default Runtime and then wait on the override forever.
        let Some(launcher) = resolved_launcher.clone() else {
            return Some(publish(
                sink,
                BootstrapStatus::failed(
                    &origin,
                    attempt,
                    BootstrapNotice::new(BootstrapNoticeCode::RuntimeNotFound),
                    true,
                ),
            ));
        };

        // The login-shell PATH lookup can wait 10 s on a hanging startup file.
        // It runs here, on a blocking thread, before the launch-state mutex is
        // taken, so a concurrent recovery or stop is not held for that budget.
        // A run that finds an earlier launch still in flight starts nothing, so
        // it does not ask the login shell either. The reservation makes a
        // concurrent run wait here and then find this run's launch in flight.
        let reservation = self.launch_reservation.lock().await;
        let prepared = !self.launched_runtime().launch_pending();
        if prepared {
            let preparing = launcher.clone();
            let _ = tokio::task::spawn_blocking(move || preparing.prepare_launch()).await;
        }
        // The lock makes the decision and launch atomic, so concurrent runs
        // cannot both start the Runtime.
        let launched = self.launch_if_needed(
            launcher.clone(),
            trigger.allows_handover(),
            trigger.keep_unresponsive_ui(),
            prepared,
        );
        drop(reservation);
        if let Err(error) = launched {
            return Some(publish(
                sink,
                BootstrapStatus::failed(
                    &origin,
                    attempt,
                    BootstrapNotice::new(error.notice_code()),
                    error.is_retryable(),
                ),
            ));
        }

        publish(sink, BootstrapStatus::starting(&origin, attempt));

        let receipt_watch = self
            .launched_runtime()
            .attempt
            .as_ref()
            .map(|attempt| attempt.watch.clone())
            .filter(|watch| watch.receipt_capable());
        if let Some(watch) = receipt_watch {
            return Some(
                self.wait_for_startup_receipt(sink, run, origin, launcher, resolved_home, attempt, watch)
                    .await,
            );
        }

        let mut budget = ReadyBudget::new(self.settings.ready_timeout);
        while !budget.expired() {
            sleep(self.settings.poll_interval).await;
            attempt += 1;
            // Read before the probe, so a predecessor judged below was seen
            // after this app's helper had exited.
            let settled = !self.launched_runtime().launch_pending();
            let presence = self.observe_presence(run, &origin, Some(&launcher)).await;
            budget.observe(presence == Presence::Migrating);
            match presence {
                // While the helper runs, this app's Runtime may be the one it
                // is replacing. Once it has exited, the one serving is the
                // one its start left.
                Presence::Mine { ready: true } if replaces_own && !settled => {}
                Presence::Mine { ready: true } => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            Some(&launcher),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Ready,
                        )
                        .await,
                    );
                }
                Presence::Unmanaged => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            Some(&launcher),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await,
                    );
                }
                Presence::Foreign { ready: true, .. } if !identified => {
                    return Some(
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            Some(&launcher),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await,
                    );
                }
                _ => {}
            }
            // A launcher that exited non-zero started nothing, so the remaining
            // wait would be spent polling an address that will never answer.
            // Its exit also says whether it declined or failed a handover.
            if let Some(code) = self.clear_failed_launch() {
                return Some(publish(
                    sink,
                    BootstrapStatus::failed(&origin, attempt, BootstrapNotice::new(code), true),
                ));
            }
            // While the helper runs, a predecessor may be the one it is
            // replacing. Once it has exited, one still serving was not replaced.
            if identified && settled && matches!(presence, Presence::Foreign { .. }) {
                return Some(publish(sink, ownership_lost(&origin, attempt)));
            }
            publish(sink, budget.starting(&origin, attempt));
        }

        // Do not retain a completed zero-exit helper forever when the Runtime
        // still failed the entire readiness budget. An unresolved launcher is
        // retained so Retry cannot overlap a command that is still running.
        self.clear_successful_launch();
        Some(publish(
            sink,
            BootstrapStatus::failed(&origin, attempt, budget.timeout_notice(), true),
        ))
    }

    /// Waits for an externally managed Runtime to answer during in-session
    /// Recovery or Retry without ever preparing or spawning this app's Runtime.
    ///
    /// Reuses [`ReadyBudget`] and its database-migration pause, bounding every
    /// probe strictly to `budget.next_check()`. When `allow_adopt_mine` is
    /// false (same origin as the adopted external Runtime), adopts only
    /// `Presence::Unmanaged`; when true (rebound origin on the same home), also
    /// permits adopting an already-ready `Presence::Mine` (or unowned `Foreign`).
    #[allow(clippy::too_many_arguments)]
    async fn wait_for_external_reconnect(
        &self,
        sink: &dyn StatusSink,
        run: u64,
        origin: &LoopbackOrigin,
        launcher: Option<&Arc<dyn ResolvedRuntimeLauncher>>,
        home: Option<&Path>,
        mut attempt: u32,
        initial_presence: Presence,
        trigger: BootstrapTrigger,
        allow_adopt_mine: bool,
    ) -> BootstrapStatus {
        if !self.receipt_run_current(run) {
            return publish(sink, receipt_invalid(origin, attempt));
        }
        let identified = launcher.is_some_and(|launcher| launcher.expected_runtime_id().is_some());
        if matches!(initial_presence, Presence::Foreign { .. })
            || (!allow_adopt_mine && matches!(initial_presence, Presence::Mine { .. }))
        {
            return publish(sink, ownership_lost(origin, attempt));
        }

        let expected = launcher.and_then(|launcher| launcher.expected_runtime_id());
        let absent_grace = match trigger {
            BootstrapTrigger::Retry => EXTERNAL_RETRY_ABSENT_GRACE,
            _ => EXTERNAL_RECOVERY_ABSENT_GRACE,
        };
        let mut absent_since = (initial_presence == Presence::Absent).then(Instant::now);
        let mut budget = ReadyBudget::new(self.settings.ready_timeout);
        if budget.observe(initial_presence == Presence::Migrating) {
            publish(sink, budget.reconnecting(origin, attempt));
        }

        let next_deadline = |budget: &ReadyBudget, absent_since: Option<Instant>| {
            let budget_deadline = budget.next_check();
            match absent_since {
                Some(since) => budget_deadline.min(since + absent_grace),
                None => budget_deadline,
            }
        };

        loop {
            let deadline = next_deadline(&budget, absent_since);
            if budget.expired() || Instant::now() >= deadline {
                break;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            sleep(self.settings.poll_interval.min(remaining)).await;
            if !self.receipt_run_current(run) {
                return publish(sink, receipt_invalid(origin, attempt));
            }
            let deadline = next_deadline(&budget, absent_since);
            if budget.expired() || Instant::now() >= deadline {
                break;
            }
            attempt += 1;
            let presence = match tokio::time::timeout_at(deadline, self.probe.presence(origin, expected)).await {
                Ok(presence) if Instant::now() < deadline => presence,
                _ => break,
            };
            if !self.receipt_run_current(run) {
                return publish(sink, receipt_invalid(origin, attempt));
            }
            self.launched_runtime().observe(run, &presence, launcher);
            budget.observe(presence == Presence::Migrating);
            if presence == Presence::Absent {
                absent_since.get_or_insert_with(Instant::now);
            } else {
                absent_since = None;
            }
            match presence {
                Presence::Unmanaged => {
                    return self
                        .adopt(
                            sink,
                            origin,
                            (run, attempt),
                            presence,
                            launcher,
                            home,
                            BootstrapNoticeCode::Adopted,
                        )
                        .await;
                }
                Presence::Mine { ready: true } if allow_adopt_mine => {
                    return self
                        .adopt(
                            sink,
                            origin,
                            (run, attempt),
                            presence,
                            launcher,
                            home,
                            BootstrapNoticeCode::Adopted,
                        )
                        .await;
                }
                Presence::Foreign { ready: true, .. } if allow_adopt_mine && !identified => {
                    return self
                        .adopt(
                            sink,
                            origin,
                            (run, attempt),
                            presence,
                            launcher,
                            home,
                            BootstrapNoticeCode::Adopted,
                        )
                        .await;
                }
                Presence::Foreign { .. } => {
                    return publish(sink, ownership_lost(origin, attempt));
                }
                Presence::Mine { ready: false } if allow_adopt_mine => {}
                Presence::Mine { .. } => {
                    return publish(sink, ownership_lost(origin, attempt));
                }
                Presence::Absent | Presence::Unknown | Presence::Migrating => {}
            }
            let next = next_deadline(&budget, absent_since);
            if !budget.expired() && Instant::now() < next {
                publish(sink, budget.reconnecting(origin, attempt));
            }
        }

        if !self.receipt_run_current(run) {
            return publish(sink, receipt_invalid(origin, attempt));
        }
        let timeout_notice = budget.timeout_notice();
        let notice = if timeout_notice.code == BootstrapNoticeCode::DatabaseMigrationTimeout {
            timeout_notice
        } else {
            BootstrapNotice::new(BootstrapNoticeCode::ExternalServiceUnavailable)
        };
        publish(sink, BootstrapStatus::failed(origin, attempt, notice, true))
    }

    #[allow(clippy::too_many_arguments)]
    async fn wait_for_startup_receipt(
        &self,
        sink: &dyn StatusSink,
        run: u64,
        origin: LoopbackOrigin,
        launcher: Arc<dyn ResolvedRuntimeLauncher>,
        home: Option<PathBuf>,
        mut attempt: u32,
        watch: crate::launcher::LaunchWatch,
    ) -> BootstrapStatus {
        let identified = launcher.expected_runtime_id().is_some();
        let mut budget = ReadyBudget::new(self.settings.ready_timeout);
        let mut next_probe = Instant::now() + MIGRATION_PROBE_INTERVAL;
        loop {
            if !self.receipt_run_current(run) {
                return publish(sink, receipt_invalid(&origin, attempt));
            }
            // Whether the service is updating its database: asked at an
            // interval, and once more before the budget may end the wait.
            if budget.expired() || Instant::now() >= next_probe {
                if let Some(migrating) = self.probe_migrating(&origin, &launcher, &watch).await {
                    if budget.observe(migrating) {
                        publish(sink, budget.starting(&origin, attempt));
                    }
                }
                next_probe = Instant::now() + MIGRATION_PROBE_INTERVAL;
            }
            if budget.expired() {
                // The timeout ends this wait, not the helper or its receipt. A
                // helper still running (a database update past the ceiling) is
                // retained, and the next Retry waits on the same receipt for its
                // real outcome.
                self.clear_successful_launch();
                return publish(
                    sink,
                    BootstrapStatus::failed(&origin, attempt, budget.timeout_notice(), true),
                );
            }
            let receipt = match watch.receipt_event() {
                Some(ReceiptEvent::Receipt(receipt)) => Some(receipt),
                Some(ReceiptEvent::Invalid | ReceiptEvent::TransportError | ReceiptEvent::Eof) => {
                    let code = self
                        .clear_failed_launch()
                        .unwrap_or(BootstrapNoticeCode::RuntimeDiscoveryFailed);
                    return publish(
                        sink,
                        BootstrapStatus::failed(&origin, attempt, BootstrapNotice::new(code), true),
                    );
                }
                None => None,
            };
            if let Some(receipt) = receipt {
                if !receipt_matches_origin(&receipt, &origin) {
                    return publish(sink, receipt_invalid(&origin, attempt));
                }
                if receipt.outcome == StartupReceiptOutcome::Failed {
                    let status = publish(
                        sink,
                        BootstrapStatus::failed(&origin, attempt, receipt_failure_notice_from_receipt(&receipt), true),
                    );
                    // Keep the live helper's retry slot, but do not display the
                    // same terminal failure again when its exit is reaped.
                    watch.acknowledge_receipt_failure();
                    return status;
                }
                if let Some(code) = self.clear_failed_launch() {
                    return publish(
                        sink,
                        BootstrapStatus::failed(&origin, attempt, BootstrapNotice::new(code), true),
                    );
                }
                // Receipt acceptance is the startup commit observation. The
                // final probe below is still authoritative for the exact
                // endpoint and Runtime identity, but helper output and exit
                // events observed after this point belong to the monitor.
                launcher.record_bootstrap_event("runtime.start.receipt.accepted");
                attempt += 1;
                let deadline = budget.next_check();
                let remaining = deadline.saturating_duration_since(Instant::now());
                let presence =
                    match tokio::time::timeout(remaining, self.observe_presence(run, &origin, Some(&launcher))).await {
                        Ok(presence) if Instant::now() < deadline => presence,
                        _ => Presence::Unknown,
                    };
                if !self.receipt_run_current(run) {
                    return publish(sink, receipt_invalid(&origin, attempt));
                }
                launcher.record_bootstrap_event("runtime.start.final_presence");
                return match presence {
                    Presence::Mine { ready: true } => {
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            Some(&launcher),
                            home.as_deref(),
                            BootstrapNoticeCode::Ready,
                        )
                        .await
                    }
                    Presence::Unmanaged => {
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            Some(&launcher),
                            home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await
                    }
                    Presence::Foreign { ready: true, .. } if !identified => {
                        self.adopt(
                            sink,
                            &origin,
                            (run, attempt),
                            presence,
                            Some(&launcher),
                            home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await
                    }
                    Presence::Foreign { .. } if identified => publish(sink, ownership_lost(&origin, attempt)),
                    _ => publish(sink, receipt_invalid(&origin, attempt)),
                };
            }
            if let Some(notice) = self.retained_exit_failure(&origin).await {
                return publish(sink, BootstrapStatus::failed(&origin, attempt, notice, true));
            }
            let remaining = budget
                .next_check()
                .min(next_probe)
                .saturating_duration_since(Instant::now());
            let _ = tokio::time::timeout(remaining, watch.receipt_changed(remaining)).await;
        }
    }

    /// Whether the origin says its service is updating its database, or `None`
    /// when the receipt changed first. An answer that does not come within the
    /// probe timeout is "not updating": a service in that phase answers before
    /// it reaches its Controller, and a hung Controller is what the ordinary
    /// budget bounds. The answer is not recorded: it proves nothing about who
    /// owns the origin.
    async fn probe_migrating(
        &self,
        origin: &LoopbackOrigin,
        launcher: &Arc<dyn ResolvedRuntimeLauncher>,
        watch: &crate::launcher::LaunchWatch,
    ) -> Option<bool> {
        let timeout = self.settings.probe_timeout;
        let probe = tokio::time::timeout(timeout, self.probe.presence(origin, launcher.expected_runtime_id()));
        tokio::select! {
            biased;
            presence = probe => Some(presence.is_ok_and(|presence| presence == Presence::Migrating)),
            // Outlasts the probe, so only a receipt event ends the probe early.
            () = watch.receipt_changed(timeout + Duration::from_secs(1)) => None,
        }
    }

    fn receipt_run_current(&self, run: u64) -> bool {
        let state = self.launched_runtime();
        !state.stopping && state.epoch == run
    }

    async fn resolve_for_bootstrap(
        &self,
        run: u64,
        sink: &dyn StatusSink,
        trigger: BootstrapTrigger,
        external_fence: Option<&ExternalAdoption>,
        allow_fast_adopt: bool,
    ) -> Result<BootstrapResolution, LaunchError> {
        if let Some(origin) = self.settings.origin_override.as_deref() {
            return LoopbackOrigin::parse(origin)
                .map(|origin| BootstrapResolution::Endpoint {
                    origin,
                    launcher: None,
                    home: None,
                    forbid_launch_external_home: external_fence.is_some(),
                    observed: None,
                })
                .map_err(|_| LaunchError::InvalidOrigin);
        }
        let launcher = self.launcher.clone();
        let external_for_check = external_fence.cloned();
        let (resolved, hint_origin, resolved_home, forbid_launch_external_home) =
            tokio::task::spawn_blocking(move || {
                let resolved = launcher.resolve()?;
                let hint_origin = resolved.fast_origin_hint();
                let home = resolved.runtime_home();
                let forbid_launch_external_home = external_for_check
                    .as_ref()
                    .is_some_and(|external| external.forbids_launch_for(home.as_deref()));
                Ok::<_, LaunchError>((resolved, hint_origin, home, forbid_launch_external_home))
            })
            .await
            .map_err(|_| LaunchError::EndpointOutput)??;

        let mut hint_probe: Option<(LoopbackOrigin, Presence)> = None;
        if allow_fast_adopt {
            if let Some(hint_origin) = hint_origin {
                let expected = resolved.expected_runtime_id();
                let identified = expected.is_some();
                let presence = self.probe.presence(&hint_origin, expected).await;
                let same_external_origin = external_fence.is_some_and(|external| external.origin == hint_origin);
                let fast_adoptable = if same_external_origin {
                    presence == Presence::Unmanaged
                } else {
                    can_fast_adopt(
                        &presence,
                        identified,
                        trigger,
                        cfg!(target_os = "macos"),
                        !forbid_launch_external_home && resolved.wants_runtime_replaced(),
                    )
                };
                if fast_adoptable {
                    if !self.receipt_run_current(run) {
                        return Ok(BootstrapResolution::Adopted(publish(
                            sink,
                            receipt_invalid(&hint_origin, 1),
                        )));
                    }
                    self.launched_runtime().observe(run, &presence, Some(&resolved));
                    resolved.record_bootstrap_event("endpoint.fast_path.adopted");
                    publish(
                        sink,
                        if external_fence.is_some() {
                            BootstrapStatus::reconnecting_external(&hint_origin, 1)
                        } else {
                            BootstrapStatus::probing(&hint_origin, 1)
                        },
                    );
                    let status = self
                        .adopt(
                            sink,
                            &hint_origin,
                            (run, 1),
                            presence,
                            Some(&resolved),
                            resolved_home.as_deref(),
                            BootstrapNoticeCode::Adopted,
                        )
                        .await;
                    return Ok(BootstrapResolution::Adopted(status));
                }
                hint_probe = Some((hint_origin, presence));
            }
        }

        let endpoint_launcher = resolved.clone();
        let origin = tokio::task::spawn_blocking(move || endpoint_launcher.endpoint())
            .await
            .map_err(|_| LaunchError::EndpointOutput)??;
        let observed = hint_probe
            .filter(|(hint, _)| *hint == origin)
            .map(|(_, presence)| presence);
        Ok(BootstrapResolution::Endpoint {
            origin,
            launcher: Some(resolved),
            home: resolved_home,
            forbid_launch_external_home,
            observed,
        })
    }

    /// Probes the origin, and records the answer only if `epoch`, read when
    /// the probe was sent, is still current.
    async fn observe_presence(
        &self,
        epoch: u64,
        origin: &LoopbackOrigin,
        launcher: Option<&Arc<dyn ResolvedRuntimeLauncher>>,
    ) -> Presence {
        let expected = launcher.and_then(|launcher| launcher.expected_runtime_id());
        let presence = self.probe.presence(origin, expected).await;
        self.launched_runtime().observe(epoch, &presence, launcher);
        presence
    }

    #[allow(clippy::too_many_arguments)]
    async fn adopt(
        &self,
        sink: &dyn StatusSink,
        origin: &LoopbackOrigin,
        run_attempt: (u64, u32),
        presence: Presence,
        launcher: Option<&Arc<dyn ResolvedRuntimeLauncher>>,
        home: Option<&Path>,
        notice: BootstrapNoticeCode,
    ) -> BootstrapStatus {
        let (run, attempt) = run_attempt;
        let mine = matches!(presence, Presence::Mine { .. });
        {
            let mut state = self.launched_runtime();
            if state.stopping || state.epoch != run {
                return publish(sink, receipt_invalid(origin, attempt));
            }
            match presence {
                Presence::Unmanaged => {
                    state.adopted_external = Some(ExternalAdoption {
                        origin: origin.clone(),
                        home: home.map(Path::to_path_buf),
                        launcher: launcher.cloned(),
                    });
                }
                Presence::Mine { .. } => state.adopted_external = None,
                _ => {}
            }
            state.adoption = Some(Adoption {
                origin: origin.clone(),
                claim_live: tokio::sync::watch::channel(true).0,
                presence,
                launcher: launcher.cloned(),
            });
            state.last_origin = Some(origin.clone());
            if let Some(id) = launcher
                .and_then(|launcher| launcher.expected_runtime_id())
                .map(str::to_owned)
            {
                state.last_expected_runtime_id = Some(id);
            }
        }
        let status = publish(sink, BootstrapStatus::ready(origin, attempt, notice));
        // Only this app's own Runtime proves which bundle is current. Run
        // superseded-tree deletion in the background so filesystem cleanup
        // never delays Workbench navigation.
        if let Some(launcher) = launcher.filter(|_| mine).cloned() {
            drop(tokio::task::spawn_blocking(move || launcher.prune_superseded()));
        }
        status
    }

    /// Fences removal against a start or stop that is still running.
    fn begin_removal(&self) -> bool {
        let mut state = self.launched_runtime();
        if state.stopping || state.launch_pending() {
            return false;
        }
        state.retire_claim();
        state.stopping = true;
        true
    }

    fn finish_removal(&self, outcome: RemovalOutcome) {
        let mut state = self.launched_runtime();
        if outcome == RemovalOutcome::Removed {
            state.forget();
        }
        state.finish_stopping();
    }

    async fn remove_verified(&self, active_origin: Option<&LoopbackOrigin>) -> RemovalOutcome {
        let (resolved, presence) = self.removal_presence(active_origin).await;
        if !matches!(presence, Presence::Mine { .. } | Presence::Absent) {
            return RemovalOutcome::Kept;
        }
        let Some(resolved) = resolved else {
            return RemovalOutcome::Unverified;
        };
        let Some(runtime_id) = resolved.expected_runtime_id().map(str::to_owned) else {
            return RemovalOutcome::Kept;
        };
        let stopping = resolved.clone();
        match run_blocking(move || stopping.stop(&runtime_id)).await {
            CliOutcome::Completed => {}
            CliOutcome::Unrunnable if presence == Presence::Absent => return RemovalOutcome::Unverified,
            _ => return RemovalOutcome::Kept,
        }
        self.launched_runtime().forget();
        match run_blocking(move || resolved.remove_backends()).await {
            CliOutcome::Completed => {}
            CliOutcome::Refused { .. } => return RemovalOutcome::Kept,
            CliOutcome::Failed { .. } => return RemovalOutcome::Failed,
            CliOutcome::Unrunnable => return RemovalOutcome::Unverified,
        }
        let launcher = self.launcher.clone();
        match tokio::task::spawn_blocking(move || launcher.remove_private_files()).await {
            Ok(Ok(())) => RemovalOutcome::Removed,
            _ => RemovalOutcome::Failed,
        }
    }

    /// Who serves the origin, judged against the bundle's identity. Without an
    /// origin to ask, any sign of a Runtime this shell started is enough to be
    /// unsure.
    async fn removal_presence(
        &self,
        active_origin: Option<&LoopbackOrigin>,
    ) -> (Option<Arc<dyn ResolvedRuntimeLauncher>>, Presence) {
        let launcher = self.launcher.clone();
        let resolved = tokio::task::spawn_blocking(move || launcher.resolve())
            .await
            .ok()
            .and_then(Result::ok);
        let origin = match (active_origin, &resolved) {
            (Some(origin), _) => Some(origin.clone()),
            (None, Some(resolved)) => {
                let resolved = resolved.clone();
                tokio::task::spawn_blocking(move || resolved.endpoint())
                    .await
                    .ok()
                    .and_then(Result::ok)
            }
            (None, None) => None,
        };
        let presence = match origin {
            Some(origin) => {
                let expected = resolved.as_ref().and_then(|resolved| resolved.expected_runtime_id());
                self.probe.presence(&origin, expected).await
            }
            None => {
                let state = self.launched_runtime();
                if state.runtime_may_be_running || state.attempt.is_some() {
                    Presence::Unknown
                } else {
                    Presence::Absent
                }
            }
        };
        (resolved, presence)
    }

    fn launched_runtime(&self) -> MutexGuard<'_, LaunchState> {
        self.launched_runtime
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Starts the Runtime unless an attempt is still in flight. Only a
    /// launcher this run `prepared` off the lock may start: launching another
    /// would run the login-shell lookup under this mutex. An attempt seen in
    /// flight that has finished since is what such a run waits for, and a
    /// later run prepares before it launches again.
    fn launch_if_needed(
        &self,
        launcher: Arc<dyn ResolvedRuntimeLauncher>,
        hand_over: bool,
        keep_unresponsive_ui: bool,
        prepared: bool,
    ) -> Result<(), LaunchError> {
        let mut state = self.launched_runtime();
        if state.stopping {
            return Err(LaunchError::RuntimeStop);
        }
        if state.attempt.as_ref().is_some_and(|attempt| attempt.watch.succeeded()) {
            state.retain_completed_attempt_liveness();
            state.attempt = None;
        }
        if state.attempt.is_none() && prepared {
            // Spawning the helper is evidence that a Runtime may exist even
            // when the helper later reports failure. Keep that fact separate
            // from retry deduplication and stop authority.
            state.attempt =
                Some(launcher.launch_with_options(hand_over, self.settings.ready_timeout, keep_unresponsive_ui)?);
            state.runtime_may_be_running = true;
        }
        Ok(())
    }

    /// A failed helper releases its retry slot and nothing else. Report its
    /// exit only when this attempt has not already published a valid FAILED.
    fn clear_failed_launch(&self) -> Option<BootstrapNoticeCode> {
        let mut state = self.launched_runtime();
        let code = match state.attempt.as_ref()?.watch.exit()? {
            LaunchExit::Started => return None,
            LaunchExit::HandoverRefused => BootstrapNoticeCode::RuntimeOwnershipLost,
            LaunchExit::HandoverFailed => BootstrapNoticeCode::RuntimeStopFailed,
            LaunchExit::Failed => BootstrapNoticeCode::LauncherExited,
        };
        let presented = state.attempt.as_ref()?.watch.receipt_failure_presented();
        state.attempt = None;
        (!presented).then_some(code)
    }

    /// What a retained helper that exited non-zero has to report.
    ///
    /// Its final receipt frame can arrive up to `EXIT_DRAIN` after the exit, so
    /// wait for it, bounded, then present a failure verdict it carries (such as
    /// `database_disk_full`) ahead of the generic exit code. A verdict already
    /// presented is not shown again; the exit then only releases the retry slot.
    async fn retained_exit_failure(&self, origin: &LoopbackOrigin) -> Option<BootstrapNotice> {
        let watch = self
            .launched_runtime()
            .attempt
            .as_ref()
            .map(|attempt| attempt.watch.clone())?;
        if !watch.failed() {
            return None;
        }
        if watch.receipt_capable() {
            let deadline = Instant::now() + crate::receipt::EXIT_DRAIN * 2;
            while watch.receipt_event().is_none() {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    break;
                }
                watch.receipt_changed(remaining).await;
            }
            if let Some(ReceiptEvent::Receipt(receipt)) = watch.receipt_event() {
                if receipt.outcome == StartupReceiptOutcome::Failed
                    && receipt_matches_origin(&receipt, origin)
                    && !watch.receipt_failure_presented()
                {
                    watch.acknowledge_receipt_failure();
                    let _ = self.clear_failed_launch();
                    return Some(receipt_failure_notice_from_receipt(&receipt));
                }
            }
        }
        self.clear_failed_launch().map(BootstrapNotice::new)
    }

    /// Readiness timeout releases only a completed helper, never the liveness
    /// fence. Pending helpers remain retained so Retry cannot overlap a live
    /// launch.
    fn clear_successful_launch(&self) -> bool {
        let mut state = self.launched_runtime();
        if state.attempt.as_ref().is_some_and(|attempt| attempt.watch.succeeded()) {
            state.retain_completed_attempt_liveness();
            state.attempt = None;
            return true;
        }
        false
    }
}

enum BootstrapResolution {
    Adopted(BootstrapStatus),
    Endpoint {
        origin: LoopbackOrigin,
        launcher: Option<Arc<dyn ResolvedRuntimeLauncher>>,
        home: Option<PathBuf>,
        forbid_launch_external_home: bool,
        observed: Option<Presence>,
    },
}

/// Whether `presence` observed at a config-derived hint origin can be adopted
/// immediately without spawning `vibe desktop endpoint --json`.
///
/// On macOS, a launch or retry that finds this app's own bundled Runtime
/// (`Presence::Mine { ready: true }`) must still let the CLI check whether
/// that Runtime was left in another login session (`replace_runtime`).
/// Recovery never hands over (`replaces_own` is false), non-macOS platforms
/// never request login-session replacement, and an unmanaged or unowned
/// Runtime is never replaced by this app.
fn can_fast_adopt(
    presence: &Presence,
    identified: bool,
    trigger: BootstrapTrigger,
    is_macos: bool,
    wants_runtime_replaced: bool,
) -> bool {
    match presence {
        Presence::Unmanaged => true,
        Presence::Foreign { ready: true, .. } => !identified,
        Presence::Mine { ready: true } => !(wants_runtime_replaced || is_macos && trigger.allows_handover()),
        _ => false,
    }
}

async fn run_blocking(verb: impl FnOnce() -> CliOutcome + Send + 'static) -> CliOutcome {
    tokio::task::spawn_blocking(verb)
        .await
        .unwrap_or_else(|_| CliOutcome::Failed {
            part: "unknown".to_owned(),
        })
}

fn ownership_lost(origin: &LoopbackOrigin, attempt: u32) -> BootstrapStatus {
    BootstrapStatus::failed(
        origin,
        attempt,
        BootstrapNotice::new(BootstrapNoticeCode::RuntimeOwnershipLost),
        true,
    )
}

fn receipt_invalid(origin: &LoopbackOrigin, attempt: u32) -> BootstrapStatus {
    BootstrapStatus::failed(
        origin,
        attempt,
        BootstrapNotice::new(BootstrapNoticeCode::RuntimeDiscoveryFailed),
        true,
    )
}

fn receipt_matches_origin(receipt: &crate::receipt::StartupReceipt, origin: &LoopbackOrigin) -> bool {
    LoopbackOrigin::parse(&receipt.origin).is_ok_and(|receipt_origin| receipt_origin.as_str() == origin.as_str())
}

pub(crate) fn receipt_failure_notice(reason: Option<StartupReceiptReason>) -> BootstrapNoticeCode {
    match reason {
        Some(StartupReceiptReason::HandoverRefused | StartupReceiptReason::RuntimeClaimRefused) => {
            BootstrapNoticeCode::RuntimeOwnershipLost
        }
        Some(StartupReceiptReason::HandoverFailed) => BootstrapNoticeCode::RuntimeStopFailed,
        Some(StartupReceiptReason::InsufficientDiskSpace) => BootstrapNoticeCode::InsufficientDiskSpace,
        Some(StartupReceiptReason::InterruptedFirstStart) => BootstrapNoticeCode::InterruptedFirstStart,
        Some(StartupReceiptReason::RuntimeNotReady) => BootstrapNoticeCode::RuntimeDiscoveryFailed,
        Some(StartupReceiptReason::DatabaseDiskFull) => BootstrapNoticeCode::DatabaseDiskFull,
        Some(StartupReceiptReason::DatabaseDiskFullUnconfirmed) => BootstrapNoticeCode::DatabaseDiskFullUnconfirmed,
        Some(StartupReceiptReason::RegistryLinkTargetMissing) => BootstrapNoticeCode::RegistryLinkTargetMissing,
        Some(StartupReceiptReason::RegistryUnreadable) => BootstrapNoticeCode::RegistryUnreadable,
        Some(StartupReceiptReason::RegistryRecoveryFilesPresent) => BootstrapNoticeCode::RegistryRecoveryFilesPresent,
        Some(StartupReceiptReason::RegistryPhaseUnknown) => BootstrapNoticeCode::RegistryPhaseUnknown,
        Some(StartupReceiptReason::RegistryBusy) => BootstrapNoticeCode::RegistryBusy,
        Some(StartupReceiptReason::PartialCutWaitingForRecovery) => BootstrapNoticeCode::PartialCutWaitingForRecovery,
        Some(StartupReceiptReason::PartialCutWaitingForProcess) => BootstrapNoticeCode::PartialCutWaitingForProcess,
        Some(StartupReceiptReason::PartialCutRecordConflict) => BootstrapNoticeCode::PartialCutRecordConflict,
        Some(StartupReceiptReason::DeviceRecoveryFailed) => BootstrapNoticeCode::DeviceRecoveryFailed,
        Some(StartupReceiptReason::DeviceRecoveryBusy) => BootstrapNoticeCode::DeviceRecoveryBusy,
        Some(StartupReceiptReason::StartupFailed) | None => BootstrapNoticeCode::RuntimeSpawnFailed,
    }
}

pub(crate) fn receipt_failure_notice_from_receipt(receipt: &crate::receipt::StartupReceipt) -> BootstrapNotice {
    match &receipt.reason {
        Some(StartupReceiptReason::InsufficientDiskSpace) => BootstrapNotice {
            need_bytes: receipt.need_bytes,
            nothing_changed: receipt.nothing_changed,
            path: receipt.path.clone(),
            ..BootstrapNotice::new(BootstrapNoticeCode::InsufficientDiskSpace)
        },
        Some(StartupReceiptReason::InterruptedFirstStart) => match receipt.path.as_deref() {
            Some(path) if crate::receipt::is_valid_receipt_path(path) => {
                BootstrapNotice::with_path(BootstrapNoticeCode::InterruptedFirstStart, path.to_owned())
            }
            _ => BootstrapNotice::new(BootstrapNoticeCode::RuntimeDiscoveryFailed),
        },
        Some(StartupReceiptReason::PartialCutWaitingForProcess) => match (receipt.pid, receipt.label.as_deref()) {
            (Some(pid), Some(label)) if pid > 0 && crate::receipt::is_valid_blocker_label(label) => {
                BootstrapNotice::with_process(BootstrapNoticeCode::PartialCutWaitingForProcess, pid, label.to_owned())
            }
            _ => BootstrapNotice::new(BootstrapNoticeCode::PartialCutWaitingForRecovery),
        },
        Some(
            reason @ (StartupReceiptReason::RegistryLinkTargetMissing
            | StartupReceiptReason::RegistryUnreadable
            | StartupReceiptReason::RegistryRecoveryFilesPresent),
        ) => {
            let code = receipt_failure_notice(Some(reason.clone()));
            match receipt.path.as_deref() {
                Some(path) if crate::receipt::is_valid_receipt_path(path) => {
                    BootstrapNotice::with_path(code, path.to_owned())
                }
                _ => BootstrapNotice::new(code),
            }
        }
        other => BootstrapNotice::new(receipt_failure_notice(other.clone())),
    }
}

fn publish(sink: &dyn StatusSink, status: BootstrapStatus) -> BootstrapStatus {
    sink.publish(status.clone());
    status
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::launcher::LaunchWatch;
    use crate::receipt::{ReceiptEvent, StartupReceipt, StartupReceiptOutcome, StartupReceiptStream};
    use crate::status::BootstrapPhase;
    use std::collections::VecDeque;
    use std::sync::atomic::{AtomicUsize, Ordering};

    const ORIGIN: &str = "http://127.0.0.1:5123";

    /// This app's Runtime, ready.
    struct MineProbe;

    /// Nothing serving the origin: bootstrap will try to start one.
    struct AbsentProbe;

    #[async_trait::async_trait]
    impl HealthProbe for MineProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            Presence::Mine { ready: true }
        }
    }

    #[async_trait::async_trait]
    impl HealthProbe for AbsentProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            Presence::Absent
        }
    }

    #[derive(Default)]
    struct CountingLauncher {
        launches: AtomicUsize,
        stops: AtomicUsize,
        prepares: AtomicUsize,
    }

    impl RuntimeLauncher for CountingLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            unreachable!("the tests hand the resolved launcher over directly")
        }
    }

    impl ResolvedRuntimeLauncher for Arc<CountingLauncher> {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(LoopbackOrigin::parse(ORIGIN).expect("test origin"))
        }

        fn prepare_launch(&self) {
            self.prepares.fetch_add(1, Ordering::SeqCst);
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            self.launches.fetch_add(1, Ordering::SeqCst);
            Ok(LaunchedRuntime {
                pid: 1,
                watch: LaunchWatch::exited(LaunchExit::Started),
            })
        }

        fn expected_runtime_id(&self) -> Option<&str> {
            Some("b")
        }

        fn stop(&self, _runtime_id: &str) -> CliOutcome {
            self.stops.fetch_add(1, Ordering::SeqCst);
            CliOutcome::Completed
        }
    }

    #[test]
    fn update_drain_never_resolves_an_unowned_runtime_or_changes_host_lifecycle() {
        let counting = Arc::new(CountingLauncher::default());
        let host = RuntimeHost::new(Arc::new(MineProbe), counting.clone(), RuntimeHostSettings::default());
        assert!(host.update_drain().unwrap().is_none());
        {
            let mut state = host.launched_runtime();
            state.owner = Some(Arc::new(counting.clone()));
        }
        // This test owner lacks a home; do not fall back to ambient discovery.
        assert_eq!(host.update_drain().err().as_deref(), Some("runtime_home_unavailable"));
        assert!(host.has_owned_runtime());
        assert!(!host.launched_runtime().stopping);
        host.launched_runtime().stopping = true;
        assert_eq!(host.update_drain().err().as_deref(), Some("runtime_lifecycle_busy"));
        assert_eq!(counting.stops.load(Ordering::SeqCst), 0);
        assert_eq!(counting.launches.load(Ordering::SeqCst), 0);
    }

    /// While a Stop, Quit, or uninstall is running, nothing starts a Runtime,
    /// no second stop overlaps it, and no probe hands stop authority to or away
    /// from anyone.
    #[tokio::test]
    async fn a_running_stop_fences_launch_stop_and_ownership() {
        let counting = Arc::new(CountingLauncher::default());
        let resolved: Arc<dyn ResolvedRuntimeLauncher> = Arc::new(counting.clone());
        let host = RuntimeHost::new(Arc::new(MineProbe), counting.clone(), RuntimeHostSettings::default());
        {
            let mut state = host.launched_runtime();
            state.owner = Some(resolved.clone());
            state.stopping = true;
        }

        assert!(matches!(
            host.launch_if_needed(resolved.clone(), false, false, true),
            Err(LaunchError::RuntimeStop)
        ));
        assert_eq!(counting.launches.load(Ordering::SeqCst), 0);
        assert_eq!(
            host.stop_owned_runtime().await,
            CliOutcome::Failed {
                part: "launch_pending".to_owned()
            }
        );
        assert_eq!(counting.stops.load(Ordering::SeqCst), 0);

        let origin = LoopbackOrigin::parse(ORIGIN).expect("test origin");
        host.launched_runtime().owner = None;
        let epoch = host.launched_runtime().epoch;
        host.observe_presence(epoch, &origin, Some(&resolved)).await;
        assert!(
            !host.has_owned_runtime(),
            "a probe during a stop must not restore stop authority"
        );
        assert!(!host.launched_runtime().runtime_may_be_running);
    }

    /// Resolves to itself so a bootstrap run can reach `prepare_launch`.
    struct PreparingLauncher {
        inner: Arc<CountingLauncher>,
    }

    #[derive(Clone)]
    struct ReceiptLauncher {
        state: Arc<ReceiptLauncherState>,
    }

    struct ReceiptLauncherState {
        events: Vec<ReceiptEvent>,
        launches: AtomicUsize,
        runtime_id: String,
        exit: Option<LaunchExit>,
    }

    impl ReceiptLauncher {
        fn new(events: impl IntoIterator<Item = ReceiptEvent>) -> Self {
            Self {
                state: Arc::new(ReceiptLauncherState {
                    events: events.into_iter().collect(),
                    launches: AtomicUsize::new(0),
                    runtime_id: "b".repeat(64),
                    exit: None,
                }),
            }
        }

        fn ready(events: impl IntoIterator<Item = ReceiptEvent>) -> Self {
            Self::new(events)
        }

        fn failed_before_acceptance(events: impl IntoIterator<Item = ReceiptEvent>) -> Self {
            let mut launcher = Self::new(events);
            Arc::get_mut(&mut launcher.state)
                .expect("unique receipt launcher state")
                .exit = Some(LaunchExit::Failed);
            launcher
        }

        fn launches(&self) -> usize {
            self.state.launches.load(Ordering::SeqCst)
        }
    }

    impl RuntimeLauncher for ReceiptLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.clone()))
        }
    }

    impl ResolvedRuntimeLauncher for ReceiptLauncher {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(LoopbackOrigin::parse(ORIGIN).expect("test origin"))
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            self.state.launches.fetch_add(1, Ordering::SeqCst);
            let watch = if let Some(exit) = self.state.exit {
                LaunchWatch::with_receipt_and_exit(StartupReceiptStream::from_events(self.state.events.clone()), exit)
            } else {
                LaunchWatch::with_receipt(StartupReceiptStream::from_events(self.state.events.clone()))
            };
            Ok(LaunchedRuntime { pid: 4242, watch })
        }

        fn expected_runtime_id(&self) -> Option<&str> {
            Some(&self.state.runtime_id)
        }

        fn stop(&self, runtime_id: &str) -> CliOutcome {
            assert_eq!(runtime_id, self.state.runtime_id);
            CliOutcome::Completed
        }
    }

    fn ready_receipt(origin: &str) -> ReceiptEvent {
        ReceiptEvent::Receipt(StartupReceipt {
            schema_version: 1,
            outcome: StartupReceiptOutcome::Ready,
            origin: origin.to_owned(),
            reason: None,
            pid: None,
            label: None,
            path: None,
            need_bytes: None,
            nothing_changed: None,
        })
    }

    struct ReceiptProbe {
        calls: AtomicUsize,
    }

    impl ReceiptProbe {
        fn calls(&self) -> usize {
            self.calls.load(Ordering::SeqCst)
        }
    }

    struct SequenceProbe {
        responses: Mutex<VecDeque<Presence>>,
    }

    #[async_trait::async_trait]
    impl HealthProbe for SequenceProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            self.responses
                .lock()
                .expect("sequence probe lock")
                .pop_front()
                .unwrap_or(Presence::Unknown)
        }
    }

    #[async_trait::async_trait]
    impl HealthProbe for ReceiptProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
            if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                return Presence::Absent;
            }
            Presence::Mine {
                ready: expected == Some("b".repeat(64).as_str()),
            }
        }
    }

    impl RuntimeLauncher for PreparingLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.inner.clone()))
        }
    }

    /// The login-shell PATH lookup lives in `prepare_launch`, which bootstrap
    /// runs on a blocking thread before taking the launch-state mutex. A Stop
    /// that already holds that mutex therefore still lets the lookup finish,
    /// and still fences the spawn itself.
    #[tokio::test]
    async fn prepare_launch_runs_before_the_launch_state_mutex_is_taken() {
        let counting = Arc::new(CountingLauncher::default());
        let host = RuntimeHost::new(
            Arc::new(AbsentProbe),
            Arc::new(PreparingLauncher {
                inner: counting.clone(),
            }),
            RuntimeHostSettings {
                origin_override: None,
                ready_timeout: Duration::from_millis(10),
                poll_interval: Duration::from_millis(1),
                probe_timeout: Duration::from_millis(10),
            },
        );
        host.launched_runtime().stopping = true;

        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(counting.prepares.load(Ordering::SeqCst), 1);
        assert_eq!(counting.launches.load(Ordering::SeqCst), 0);
        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeSpawnFailed);
    }

    /// A Retry or recovery run that finds an earlier launch still in flight
    /// starts nothing, so it must not spend the login-shell lookup either.
    #[tokio::test]
    async fn a_run_that_finds_a_launch_in_flight_does_not_prepare_another() {
        let counting = Arc::new(CountingLauncher::default());
        let host = RuntimeHost::new(
            Arc::new(AbsentProbe),
            Arc::new(PreparingLauncher {
                inner: counting.clone(),
            }),
            RuntimeHostSettings {
                origin_override: None,
                ready_timeout: Duration::from_millis(10),
                poll_interval: Duration::from_millis(1),
                probe_timeout: Duration::from_millis(10),
            },
        );
        host.launched_runtime().attempt = Some(LaunchedRuntime {
            pid: 1,
            watch: LaunchWatch::default(),
        });

        host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;

        assert_eq!(counting.prepares.load(Ordering::SeqCst), 0);
        assert_eq!(counting.launches.load(Ordering::SeqCst), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn a_ready_receipt_is_followed_by_one_final_presence_check() {
        let probe = Arc::new(ReceiptProbe {
            calls: AtomicUsize::new(0),
        });
        let launcher = ReceiptLauncher::ready([ready_receipt(ORIGIN)]);
        let host = RuntimeHost::new(
            probe.clone(),
            Arc::new(launcher.clone()),
            RuntimeHostSettings {
                ready_timeout: Duration::from_secs(2),
                poll_interval: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );

        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert_eq!(status.notice.code, BootstrapNoticeCode::Ready);
        assert_eq!(probe.calls(), 2, "initial adoption plus one final receipt check");
        assert_eq!(launcher.launches(), 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_terminal_invalid_receipt_event_refuses_navigation() {
        let probe = Arc::new(ReceiptProbe {
            calls: AtomicUsize::new(0),
        });
        let launcher = ReceiptLauncher::ready([ReceiptEvent::Invalid]);
        let host = RuntimeHost::new(
            probe,
            Arc::new(launcher),
            RuntimeHostSettings {
                ready_timeout: Duration::from_secs(2),
                poll_interval: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );

        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeDiscoveryFailed);
    }

    #[test]
    fn receipt_origin_comparison_uses_the_loopback_canonical_form() {
        for host in ["127.0.0.1", "[::1]"] {
            let expected = LoopbackOrigin::parse(&format!("http://{host}")).expect("default HTTP port");
            let explicit_default = ready_receipt(&format!("http://{host}:80"));
            let distinct = ready_receipt(&format!("http://{host}:81"));

            let ReceiptEvent::Receipt(explicit_default) = explicit_default else {
                unreachable!("test receipt is a receipt event");
            };
            let ReceiptEvent::Receipt(distinct) = distinct else {
                unreachable!("test receipt is a receipt event");
            };

            assert!(receipt_matches_origin(&explicit_default, &expected));
            assert!(!receipt_matches_origin(&distinct, &expected));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_receipt_for_another_origin_refuses_navigation() {
        let probe = Arc::new(ReceiptProbe {
            calls: AtomicUsize::new(0),
        });
        let launcher = ReceiptLauncher::ready([ready_receipt("http://127.0.0.1:5124")]);
        let host = RuntimeHost::new(
            probe.clone(),
            Arc::new(launcher),
            RuntimeHostSettings {
                ready_timeout: Duration::from_secs(2),
                poll_interval: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );

        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeDiscoveryFailed);
        assert_eq!(probe.calls(), 1, "wrong origin precedes the final probe");
    }

    #[tokio::test(start_paused = true)]
    async fn a_receipt_transport_failure_before_publication_refuses_navigation() {
        let probe = Arc::new(ReceiptProbe {
            calls: AtomicUsize::new(0),
        });
        let launcher = ReceiptLauncher::ready([ReceiptEvent::TransportError]);
        let host = RuntimeHost::new(
            probe.clone(),
            Arc::new(launcher),
            RuntimeHostSettings {
                ready_timeout: Duration::from_secs(2),
                poll_interval: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );

        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeDiscoveryFailed);
        assert_eq!(probe.calls(), 1, "transport failure precedes the final probe");
    }

    #[tokio::test(start_paused = true)]
    async fn a_failed_helper_before_receipt_acceptance_refuses_navigation() {
        let launcher = ReceiptLauncher::failed_before_acceptance([ready_receipt(ORIGIN)]);
        let host = RuntimeHost::new(
            Arc::new(ReceiptProbe {
                calls: AtomicUsize::new(0),
            }),
            Arc::new(launcher),
            RuntimeHostSettings {
                ready_timeout: Duration::from_secs(2),
                poll_interval: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );

        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::LauncherExited);
    }

    #[tokio::test(start_paused = true)]
    async fn the_final_presence_probe_remains_authoritative_after_a_ready_receipt() {
        for final_presence in [
            Presence::Absent,
            Presence::Unknown,
            Presence::Mine { ready: false },
            Presence::Foreign {
                runtime_id: "c".repeat(64),
                ready: true,
            },
        ] {
            let probe = Arc::new(SequenceProbe {
                responses: Mutex::new(VecDeque::from([Presence::Absent, final_presence])),
            });
            let host = RuntimeHost::new(
                probe,
                Arc::new(ReceiptLauncher::ready([ready_receipt(ORIGIN)])),
                RuntimeHostSettings {
                    ready_timeout: Duration::from_secs(2),
                    poll_interval: Duration::from_secs(1),
                    ..RuntimeHostSettings::default()
                },
            );

            let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

            assert_eq!(status.phase, BootstrapPhase::Failed);
            assert_ne!(status.notice.code, BootstrapNoticeCode::Ready);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn an_in_flight_receipt_helper_is_retained_after_observation_timeout() {
        struct NeverReadyProbe;

        #[async_trait::async_trait]
        impl HealthProbe for NeverReadyProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                Presence::Absent
            }
        }

        let launcher = ReceiptLauncher::ready([]);
        let host = RuntimeHost::new(
            Arc::new(NeverReadyProbe),
            Arc::new(launcher.clone()),
            RuntimeHostSettings {
                ready_timeout: Duration::ZERO,
                poll_interval: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );

        let first = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        let second = host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;

        assert_eq!(first.notice.code, BootstrapNoticeCode::ReadyTimeout);
        assert_eq!(second.notice.code, BootstrapNoticeCode::ReadyTimeout);
        assert_eq!(launcher.launches(), 1, "Retry must not start a duplicate helper");
        assert!(host.has_launched());
    }

    #[tokio::test]
    async fn a_newer_attempt_or_stop_fences_a_receipts_in_flight_final_probe() {
        struct PausedFinalProbe {
            calls: AtomicUsize,
            entered: tokio::sync::Notify,
            release: tokio::sync::Notify,
            initial: Presence,
        }
        #[async_trait::async_trait]
        impl HealthProbe for PausedFinalProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                match self.calls.fetch_add(1, Ordering::SeqCst) {
                    0 => self.initial.clone(),
                    1 => {
                        self.entered.notify_one();
                        self.release.notified().await;
                        Presence::Mine { ready: true }
                    }
                    _ => Presence::Mine { ready: true },
                }
            }
        }
        for stop in [false, true] {
            let probe = Arc::new(PausedFinalProbe {
                calls: AtomicUsize::new(0),
                entered: tokio::sync::Notify::new(),
                release: tokio::sync::Notify::new(),
                initial: if stop {
                    Presence::Mine { ready: false }
                } else {
                    Presence::Absent
                },
            });
            let mut launcher = ReceiptLauncher::ready([ready_receipt(ORIGIN)]);
            // Stop is permitted only once the helper has settled and actual
            // presence established this Runtime's ownership.
            if stop {
                Arc::get_mut(&mut launcher.state).unwrap().exit = Some(LaunchExit::Started);
            }
            let host = RuntimeHost::new(
                probe.clone(),
                Arc::new(launcher.clone()),
                RuntimeHostSettings::default(),
            );
            let (stale, ()) = tokio::join!(host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch), async {
                probe.entered.notified().await;
                if stop {
                    assert_eq!(host.stop_owned_runtime().await, CliOutcome::Completed);
                } else {
                    assert_eq!(
                        host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await.phase,
                        BootstrapPhase::Ready
                    );
                }
                probe.release.notify_one();
            });
            assert_eq!(stale.phase, BootstrapPhase::Failed);
            assert_eq!(launcher.launches(), 1);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_ready_frame_cannot_extend_the_deadline_for_final_verification() {
        struct SlowFinalProbe(AtomicUsize);
        #[async_trait::async_trait]
        impl HealthProbe for SlowFinalProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                if self.0.fetch_add(1, Ordering::SeqCst) == 0 {
                    return Presence::Absent;
                }
                sleep(Duration::from_secs(5)).await;
                Presence::Mine { ready: true }
            }
        }
        for budget in [Duration::ZERO, Duration::from_secs(1)] {
            let host = RuntimeHost::new(
                Arc::new(SlowFinalProbe(AtomicUsize::new(0))),
                Arc::new(ReceiptLauncher::ready([ready_receipt(ORIGIN)])),
                RuntimeHostSettings {
                    ready_timeout: budget,
                    ..RuntimeHostSettings::default()
                },
            );
            let started = Instant::now();
            assert_eq!(
                host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await.phase,
                BootstrapPhase::Failed
            );
            assert!(started.elapsed() <= budget);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn receipt_timeout_does_not_run_a_second_http_polling_loop() {
        struct CountingAbsentProbe {
            calls: AtomicUsize,
        }

        #[async_trait::async_trait]
        impl HealthProbe for CountingAbsentProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                self.calls.fetch_add(1, Ordering::SeqCst);
                Presence::Absent
            }
        }

        let receipt_probe = Arc::new(CountingAbsentProbe {
            calls: AtomicUsize::new(0),
        });
        let receipt_host = RuntimeHost::new(
            receipt_probe.clone(),
            Arc::new(ReceiptLauncher::ready([])),
            RuntimeHostSettings {
                ready_timeout: Duration::from_millis(30),
                poll_interval: Duration::from_millis(5),
                ..RuntimeHostSettings::default()
            },
        );
        let receipt_status = receipt_host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        let legacy_probe = Arc::new(CountingAbsentProbe {
            calls: AtomicUsize::new(0),
        });
        let legacy_launcher = Arc::new(CountingLauncher::default());
        let legacy_host = RuntimeHost::new(
            legacy_probe.clone(),
            Arc::new(PreparingLauncher { inner: legacy_launcher }),
            RuntimeHostSettings {
                ready_timeout: Duration::from_millis(30),
                poll_interval: Duration::from_millis(5),
                ..RuntimeHostSettings::default()
            },
        );
        let legacy_status = legacy_host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(receipt_status.notice.code, BootstrapNoticeCode::ReadyTimeout);
        assert_eq!(legacy_status.notice.code, BootstrapNoticeCode::ReadyTimeout);
        let receipt_calls = receipt_probe.calls.load(Ordering::SeqCst);
        let legacy_calls = legacy_probe.calls.load(Ordering::SeqCst);
        // The first probe, and one question before the deadline ends the wait
        // (is the service updating its database?). Nothing at the poll interval.
        assert_eq!(receipt_calls, 2, "receipt waiting does not poll /ready");
        assert!(
            legacy_calls > receipt_calls,
            "legacy Rust polling should exceed the receipt path"
        );
    }

    /// A launcher whose login-shell lookup blocks until the test releases it.
    struct BlockedLookup {
        started: std::sync::mpsc::SyncSender<()>,
        release: Mutex<std::sync::mpsc::Receiver<()>>,
    }

    struct ResolvesToBlockedLookup(Arc<BlockedLookup>);

    impl RuntimeLauncher for ResolvesToBlockedLookup {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.0.clone()))
        }

        fn owns_private_files(&self) -> bool {
            true
        }
    }

    impl ResolvedRuntimeLauncher for Arc<BlockedLookup> {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(LoopbackOrigin::parse(ORIGIN).expect("test origin"))
        }

        fn prepare_launch(&self) {
            let _ = self.started.send(());
            let _ = self.release.lock().expect("release channel").recv();
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            Ok(LaunchedRuntime {
                pid: 1,
                watch: LaunchWatch::exited(LaunchExit::Started),
            })
        }
    }

    /// The launch reservation covers only preparing and launching: a stop or
    /// a removal requested while a lookup holds it answers without waiting.
    #[tokio::test]
    async fn stop_and_removal_never_wait_on_a_launch_reservation() {
        let (started_tx, started_rx) = std::sync::mpsc::sync_channel(1);
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let blocked = Arc::new(BlockedLookup {
            started: started_tx,
            release: Mutex::new(release_rx),
        });
        let host = Arc::new(RuntimeHost::new(
            Arc::new(AbsentProbe),
            Arc::new(ResolvesToBlockedLookup(blocked)),
            RuntimeHostSettings {
                origin_override: None,
                ready_timeout: Duration::from_millis(10),
                poll_interval: Duration::from_millis(1),
                probe_timeout: Duration::from_millis(10),
            },
        ));
        let running = tokio::spawn({
            let host = host.clone();
            async move { host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await }
        });
        tokio::task::spawn_blocking(move || started_rx.recv())
            .await
            .expect("lookup watcher")
            .expect("the lookup started and holds the reservation");

        let stop = tokio::time::timeout(Duration::from_secs(5), host.stop_owned_runtime()).await;
        assert!(stop.is_ok(), "a stop waited on the launch reservation");
        let removal = tokio::time::timeout(Duration::from_secs(5), host.remove_private_runtime(None)).await;
        assert!(removal.is_ok(), "a removal waited on the launch reservation");

        release_tx.send(()).expect("release the lookup");
        running.await.expect("the bootstrap run finishes");
    }

    /// An attempt seen in flight may finish before the lock is taken. The run
    /// that saw it did not prepare, so it must not launch: launching would run
    /// the login-shell lookup under the launch-state mutex.
    #[test]
    fn only_a_prepared_run_launches_after_an_in_flight_attempt_finishes() {
        let counting = Arc::new(CountingLauncher::default());
        let resolved: Arc<dyn ResolvedRuntimeLauncher> = Arc::new(counting.clone());
        let host = RuntimeHost::new(Arc::new(AbsentProbe), counting.clone(), RuntimeHostSettings::default());
        host.launched_runtime().attempt = Some(LaunchedRuntime {
            pid: 1,
            watch: LaunchWatch::exited(LaunchExit::Started),
        });

        host.launch_if_needed(resolved.clone(), false, false, false)
            .expect("an unprepared run waits instead");
        assert_eq!(counting.launches.load(Ordering::SeqCst), 0);
        assert_eq!(counting.prepares.load(Ordering::SeqCst), 0);

        host.launch_if_needed(resolved, false, false, true)
            .expect("a prepared run launches");
        assert_eq!(counting.launches.load(Ordering::SeqCst), 1);
    }

    /// Records every status a run publishes.
    #[derive(Default)]
    struct Recorded(Mutex<Vec<BootstrapStatus>>);

    impl StatusSink for Recorded {
        fn publish(&self, status: BootstrapStatus) {
            self.0.lock().expect("recorded statuses").push(status);
        }
    }

    impl Recorded {
        fn codes(&self) -> Vec<BootstrapNoticeCode> {
            self.0
                .lock()
                .expect("recorded statuses")
                .iter()
                .map(|s| s.notice.code)
                .collect()
        }
    }

    /// What the origin answers, by virtual time since the test began: each
    /// `(until, presence)` holds before `until`, the last one after that.
    struct Timeline {
        started: Instant,
        phases: Vec<(Duration, Presence)>,
    }

    impl Timeline {
        fn new(phases: impl IntoIterator<Item = (Duration, Presence)>) -> Arc<Self> {
            Arc::new(Self {
                started: Instant::now(),
                phases: phases.into_iter().collect(),
            })
        }
    }

    #[async_trait::async_trait]
    impl HealthProbe for Timeline {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            let elapsed = self.started.elapsed();
            self.phases
                .iter()
                .find(|(until, _)| elapsed < *until)
                .or(self.phases.last())
                .map(|(_, presence)| presence.clone())
                .expect("a timeline has phases")
        }
    }

    /// One helper for the whole test: every launch hands back the same
    /// receipt, as a retained helper does.
    #[derive(Clone)]
    struct OneHelper {
        watch: LaunchWatch,
        launches: Arc<AtomicUsize>,
        runtime_id: Arc<String>,
    }

    impl OneHelper {
        fn new() -> (Self, StartupReceiptStream) {
            let stream = StartupReceiptStream::from_events([]);
            let helper = Self {
                watch: LaunchWatch::with_receipt(stream.clone()),
                launches: Arc::new(AtomicUsize::new(0)),
                runtime_id: Arc::new("b".repeat(64)),
            };
            (helper, stream)
        }
    }

    impl RuntimeLauncher for OneHelper {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.clone()))
        }
    }

    impl ResolvedRuntimeLauncher for OneHelper {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(LoopbackOrigin::parse(ORIGIN).expect("test origin"))
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            self.launches.fetch_add(1, Ordering::SeqCst);
            Ok(LaunchedRuntime {
                pid: 4242,
                watch: self.watch.clone(),
            })
        }

        fn expected_runtime_id(&self) -> Option<&str> {
            Some(&self.runtime_id)
        }
    }

    fn mine() -> Presence {
        Presence::Mine { ready: true }
    }

    fn secs(seconds: u64) -> Duration {
        Duration::from_secs(seconds)
    }

    /// A start whose service is still updating its database at 120 s is not
    /// a failure: the window says so, and the start completes when it is done.
    #[tokio::test(start_paused = true)]
    async fn a_start_still_migrating_at_the_deadline_keeps_waiting() {
        let (helper, stream) = OneHelper::new();
        let probe = Timeline::new([
            (secs(300), Presence::Migrating),
            (secs(301), Presence::Unknown),
            (secs(1), mine()),
        ]);
        let host = RuntimeHost::new(probe, Arc::new(helper.clone()), RuntimeHostSettings::default());
        let receipt = stream.clone();
        tokio::spawn(async move {
            sleep(secs(305)).await;
            receipt.deliver(ready_receipt(ORIGIN));
        });
        let statuses = Recorded::default();
        let started = Instant::now();

        let status = host.bootstrap(&statuses, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert!(started.elapsed() >= secs(305));
        let codes = statuses.codes();
        assert!(codes.contains(&BootstrapNoticeCode::DatabaseMigrating), "{codes:?}");
        assert!(!codes.contains(&BootstrapNoticeCode::ReadyTimeout), "{codes:?}");
        // Back to the plain line once the update is over.
        let last_migrating = codes
            .iter()
            .rposition(|c| *c == BootstrapNoticeCode::DatabaseMigrating)
            .unwrap();
        assert_eq!(codes[last_migrating + 1], BootstrapNoticeCode::Starting);
    }

    /// The ceiling ends the wait with the existing failure, stating the whole
    /// wait. The helper is kept: Try again waits on it with a fresh budget and
    /// follows the update again.
    #[tokio::test(start_paused = true)]
    async fn the_ceiling_ends_a_migrating_wait_and_try_again_waits_on_the_same_helper() {
        let (helper, stream) = OneHelper::new();
        let finished = MIGRATION_CEILING + secs(600);
        let probe = Timeline::new([(finished, Presence::Migrating), (secs(1), mine())]);
        let host = RuntimeHost::new(probe, Arc::new(helper.clone()), RuntimeHostSettings::default());
        let started = Instant::now();

        let first = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

        assert_eq!(first.phase, BootstrapPhase::Failed);
        assert!(first.retryable);
        assert_eq!(
            first.notice,
            BootstrapNotice::new(BootstrapNoticeCode::DatabaseMigrationTimeout)
        );
        let waited = started.elapsed();
        assert!(
            waited >= MIGRATION_CEILING && waited < MIGRATION_CEILING + secs(5),
            "{waited:?}"
        );

        let receipt = stream.clone();
        tokio::spawn(async move {
            sleep(finished - MIGRATION_CEILING + secs(2)).await;
            receipt.deliver(ready_receipt(ORIGIN));
        });
        let retry = host.bootstrap(&DiscardStatus, BootstrapTrigger::Retry).await;

        assert_eq!(retry.phase, BootstrapPhase::Ready, "{retry:?}");
        assert_eq!(
            helper.launches.load(Ordering::SeqCst),
            1,
            "Try again starts nothing new"
        );
    }

    /// Once the service stops saying it is migrating (it died, and the lock
    /// went with it), the ordinary budget that is left applies and the wait
    /// ends as it does today.
    #[tokio::test(start_paused = true)]
    async fn a_lost_migration_signal_ends_the_wait_as_today() {
        /// Says it is migrating until `lost_at`; after that answers nothing,
        /// as a hung Controller behind `/ready` or a slow refused connect does.
        struct Hangs(Arc<Timeline>);
        #[async_trait::async_trait]
        impl HealthProbe for Hangs {
            async fn presence(&self, origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
                let presence = self.0.presence(origin, expected).await;
                if presence != Presence::Migrating {
                    sleep(secs(10)).await;
                }
                presence
            }
        }
        for (lost_at, ends_by, hangs) in [
            (secs(60), secs(185), false),
            (secs(500), secs(625), false),
            (secs(60), secs(190), true),
        ] {
            let (helper, _stream) = OneHelper::new();
            let timeline = Timeline::new([(lost_at, Presence::Migrating), (secs(1), Presence::Absent)]);
            let probe: Arc<dyn HealthProbe> = if hangs { Arc::new(Hangs(timeline)) } else { timeline };
            let host = RuntimeHost::new(probe, Arc::new(helper), RuntimeHostSettings::default());
            let started = Instant::now();

            let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;

            assert_eq!(status.phase, BootstrapPhase::Failed);
            assert_eq!(status.notice, BootstrapNotice::timeout(120));
            let waited = started.elapsed();
            assert!(
                waited > lost_at + secs(110) && waited < ends_by,
                "{lost_at:?} hangs={hangs}: {waited:?}"
            );
        }
    }

    /// Without the signal (an older service, or a start with no database
    /// work) the wait and what it publishes are what they were.
    #[tokio::test(start_paused = true)]
    async fn without_the_migration_signal_the_wait_is_unchanged() {
        let (helper, _stream) = OneHelper::new();
        let host = RuntimeHost::new(
            Timeline::new([(secs(1), Presence::Unknown)]),
            Arc::new(helper),
            RuntimeHostSettings::default(),
        );
        let statuses = Recorded::default();
        let started = Instant::now();

        let status = host.bootstrap(&statuses, BootstrapTrigger::Launch).await;

        assert_eq!(started.elapsed(), DEFAULT_READY_TIMEOUT);
        assert_eq!(status.notice, BootstrapNotice::timeout(120));
        assert_eq!(
            statuses.codes(),
            [
                BootstrapNoticeCode::Preparing,
                BootstrapNoticeCode::Probing,
                BootstrapNoticeCode::Starting,
                BootstrapNoticeCode::ReadyTimeout,
            ]
        );
    }

    /// The wait without a receipt (an installed `vibe`) follows the same signal.
    #[tokio::test(start_paused = true)]
    async fn a_legacy_start_still_migrating_at_the_deadline_keeps_waiting() {
        let counting = Arc::new(CountingLauncher::default());
        let probe = Timeline::new([(secs(300), Presence::Migrating), (secs(1), Presence::Unmanaged)]);
        let host = RuntimeHost::new(
            probe,
            Arc::new(PreparingLauncher { inner: counting }),
            RuntimeHostSettings::default(),
        );
        let statuses = Recorded::default();

        let status = host.bootstrap(&statuses, BootstrapTrigger::Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Ready, "{status:?}");
        assert!(statuses.codes().contains(&BootstrapNoticeCode::DatabaseMigrating));
    }

    #[test]
    fn production_discovers_the_origin_from_the_installed_runtime() {
        let settings = RuntimeHostSettings::default();
        assert!(settings.origin_override.is_none());
    }

    #[test]
    fn the_default_wait_is_not_shorter_than_the_service_slow_start_budget() {
        // `SERVICE_SLOW_START_TIMEOUT_SECONDS` in vibe/service_manager.py.
        assert!(RuntimeHostSettings::default().ready_timeout >= Duration::from_secs(120));
    }

    #[test]
    fn a_timeout_override_must_be_a_positive_bounded_number_of_seconds() {
        assert_eq!(parse_timeout("1"), Some(Duration::from_secs(1)));
        assert_eq!(parse_timeout("30"), Some(Duration::from_secs(30)));
        assert_eq!(parse_timeout("600"), Some(Duration::from_secs(600)));
        assert_eq!(parse_timeout("  30  "), Some(Duration::from_secs(30)));
        for rejected in ["", "0", "-1", "abc", "30s", "1e3", "601", "18446744073709551616"] {
            assert_eq!(parse_timeout(rejected), None, "override {rejected:?}");
        }
    }

    #[test]
    fn can_fast_adopt_enforces_macos_handover_and_ownership_invariants() {
        let foreign_ready = Presence::Foreign {
            runtime_id: "a".repeat(64),
            ready: true,
        };
        let foreign_unready = Presence::Foreign {
            runtime_id: "a".repeat(64),
            ready: false,
        };
        for trigger in [
            BootstrapTrigger::Launch,
            BootstrapTrigger::Retry,
            BootstrapTrigger::Recovery,
        ] {
            for identified in [false, true] {
                for is_macos in [false, true] {
                    // Unmanaged Runtimes are never replaced by this app.
                    assert!(can_fast_adopt(
                        &Presence::Unmanaged,
                        identified,
                        trigger,
                        is_macos,
                        false
                    ));
                    // Foreign ready Runtimes are adopted only by unowned shells.
                    assert_eq!(
                        can_fast_adopt(&foreign_ready, identified, trigger, is_macos, false),
                        !identified
                    );
                    // Own ready Runtime: macOS launch/retry must still ask CLI about login session.
                    let expected_mine = !(is_macos && trigger.allows_handover());
                    assert_eq!(
                        can_fast_adopt(&Presence::Mine { ready: true }, identified, trigger, is_macos, false),
                        expected_mine
                    );
                    assert!(!can_fast_adopt(
                        &Presence::Mine { ready: true },
                        identified,
                        trigger,
                        is_macos,
                        true
                    ));
                    // Non-ready or absent presences never fast-adopt.
                    for non_adoptable in [
                        Presence::Mine { ready: false },
                        foreign_unready.clone(),
                        Presence::Migrating,
                        Presence::Absent,
                        Presence::Unknown,
                    ] {
                        assert!(!can_fast_adopt(&non_adoptable, identified, trigger, is_macos, false));
                    }
                }
            }
        }
    }

    #[derive(Clone)]
    struct FastPathLauncher {
        state: Arc<FastPathLauncherState>,
    }

    struct FastPathLauncherState {
        hint: Option<LoopbackOrigin>,
        runtime_id: Option<String>,
        replace_on_endpoint: bool,
        wants_replace: std::sync::atomic::AtomicBool,
        endpoint_calls: AtomicUsize,
        launch_calls: AtomicUsize,
        events: Mutex<Vec<String>>,
    }

    impl FastPathLauncher {
        fn new(hint: Option<&str>, runtime_id: Option<&str>, replace_on_endpoint: bool) -> Self {
            Self {
                state: Arc::new(FastPathLauncherState {
                    hint: hint.map(|raw| LoopbackOrigin::parse(raw).expect("hint origin")),
                    runtime_id: runtime_id.map(str::to_owned),
                    replace_on_endpoint,
                    wants_replace: std::sync::atomic::AtomicBool::new(false),
                    endpoint_calls: AtomicUsize::new(0),
                    launch_calls: AtomicUsize::new(0),
                    events: Mutex::new(Vec::new()),
                }),
            }
        }

        fn endpoint_calls(&self) -> usize {
            self.state.endpoint_calls.load(Ordering::SeqCst)
        }

        fn launch_calls(&self) -> usize {
            self.state.launch_calls.load(Ordering::SeqCst)
        }

        fn events(&self) -> Vec<String> {
            self.state.events.lock().expect("events").clone()
        }
    }

    impl RuntimeLauncher for FastPathLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.clone()))
        }
    }

    impl ResolvedRuntimeLauncher for FastPathLauncher {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            self.state.endpoint_calls.fetch_add(1, Ordering::SeqCst);
            if self.state.replace_on_endpoint {
                self.state.wants_replace.store(true, Ordering::SeqCst);
            }
            Ok(LoopbackOrigin::parse(ORIGIN).expect("test origin"))
        }

        fn fast_origin_hint(&self) -> Option<LoopbackOrigin> {
            self.state.hint.clone()
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            self.state.launch_calls.fetch_add(1, Ordering::SeqCst);
            Ok(LaunchedRuntime {
                pid: 4242,
                watch: LaunchWatch::exited(LaunchExit::Started),
            })
        }

        fn expected_runtime_id(&self) -> Option<&str> {
            self.state.runtime_id.as_deref()
        }

        fn wants_runtime_replaced(&self) -> bool {
            self.state.wants_replace.load(Ordering::SeqCst)
        }

        fn record_bootstrap_event(&self, event: &str) {
            self.state.events.lock().expect("events").push(event.to_owned());
        }
    }

    struct FixedProbe(Presence);

    #[async_trait::async_trait]
    impl HealthProbe for FixedProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            self.0.clone()
        }
    }

    #[tokio::test]
    async fn fast_path_adopts_ready_unmanaged_runtime_without_running_endpoint_helper() {
        for trigger in [
            BootstrapTrigger::Launch,
            BootstrapTrigger::Retry,
            BootstrapTrigger::Recovery,
        ] {
            let launcher = FastPathLauncher::new(Some(ORIGIN), Some(&"b".repeat(64)), false);
            let host = RuntimeHost::new(
                Arc::new(FixedProbe(Presence::Unmanaged)),
                Arc::new(launcher.clone()),
                RuntimeHostSettings::default(),
            );
            let recorded = Recorded::default();

            let status = host.bootstrap(&recorded, trigger).await;

            assert_eq!(status.phase, BootstrapPhase::Ready, "{trigger:?}");
            assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted, "{trigger:?}");
            assert_eq!(status.origin, ORIGIN);
            assert_eq!(launcher.endpoint_calls(), 0, "{trigger:?}: must skip endpoint()");
            assert_eq!(launcher.launch_calls(), 0);
            assert!(!host.has_owned_runtime());
            assert_eq!(
                recorded.codes(),
                [
                    BootstrapNoticeCode::Preparing,
                    BootstrapNoticeCode::Probing,
                    BootstrapNoticeCode::Adopted,
                ]
            );
            assert_eq!(launcher.events(), ["endpoint.fast_path.adopted"]);
        }
    }

    #[tokio::test]
    async fn fast_path_adopts_own_runtime_on_recovery_and_respects_macos_handover_check() {
        let runtime_id = "b".repeat(64);

        // Recovery never hands over, so fast-path adopts own Runtime even on macOS.
        let recovery_launcher = FastPathLauncher::new(Some(ORIGIN), Some(&runtime_id), true);
        let recovery_host = RuntimeHost::new(
            Arc::new(MineProbe),
            Arc::new(recovery_launcher.clone()),
            RuntimeHostSettings::default(),
        );
        let recovery_status = recovery_host
            .bootstrap(&DiscardStatus, BootstrapTrigger::Recovery)
            .await;
        assert_eq!(recovery_status.phase, BootstrapPhase::Ready);
        assert_eq!(recovery_status.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(recovery_launcher.endpoint_calls(), 0);
        assert!(recovery_host.has_owned_runtime());

        // Launch with own Runtime: macOS must fall back to endpoint() to check
        // `replace_runtime`; non-macOS adopts directly via fast path.
        let launch_launcher = FastPathLauncher::new(Some(ORIGIN), Some(&runtime_id), true);
        let launch_host = RuntimeHost::new(
            Arc::new(MineProbe),
            Arc::new(launch_launcher.clone()),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(1),
                ready_timeout: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );
        let launch_status = launch_host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        assert_eq!(launch_status.phase, BootstrapPhase::Ready);
        if cfg!(target_os = "macos") {
            assert_eq!(
                launch_launcher.endpoint_calls(),
                1,
                "macOS Launch must check endpoint() for login-session replacement"
            );
            assert_eq!(launch_launcher.launch_calls(), 1);
            assert_eq!(launch_status.notice.code, BootstrapNoticeCode::Ready);
        } else {
            assert_eq!(launch_launcher.endpoint_calls(), 0);
            assert_eq!(launch_launcher.launch_calls(), 0);
            assert_eq!(launch_status.notice.code, BootstrapNoticeCode::Adopted);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn fast_path_falls_back_to_endpoint_when_hint_presence_is_not_adoptable() {
        let runtime_id = "b".repeat(64);
        for presence in [
            Presence::Absent,
            Presence::Unknown,
            Presence::Migrating,
            Presence::Mine { ready: false },
            Presence::Foreign {
                runtime_id: "a".repeat(64),
                ready: true,
            },
        ] {
            let launcher = FastPathLauncher::new(Some(ORIGIN), Some(&runtime_id), false);
            let host = RuntimeHost::new(
                Arc::new(FixedProbe(presence.clone())),
                Arc::new(launcher.clone()),
                RuntimeHostSettings {
                    poll_interval: Duration::from_millis(1),
                    ready_timeout: Duration::from_millis(5),
                    ..RuntimeHostSettings::default()
                },
            );
            let _ = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
            assert_eq!(
                launcher.endpoint_calls(),
                1,
                "non-adoptable presence {presence:?} must fall back to endpoint()"
            );
        }
    }

    /// Deleting superseded Runtime trees must not block `BootstrapPhase::Ready`
    /// or Workbench navigation.
    #[tokio::test]
    async fn prune_superseded_runs_in_background_without_blocking_ready_navigation() {
        struct BlockedPruneLauncher {
            entered: std::sync::mpsc::SyncSender<()>,
            release: Mutex<std::sync::mpsc::Receiver<()>>,
        }
        impl RuntimeLauncher for BlockedPruneLauncher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                unreachable!("wrapped in Arc launcher")
            }
        }
        struct WrapBlockedPrune(Arc<BlockedPruneLauncher>);
        impl RuntimeLauncher for WrapBlockedPrune {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.0.clone()))
            }
        }
        impl ResolvedRuntimeLauncher for Arc<BlockedPruneLauncher> {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                Ok(LoopbackOrigin::parse(ORIGIN).expect("test origin"))
            }
            fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                unreachable!("already ready")
            }
            fn expected_runtime_id(&self) -> Option<&str> {
                Some("b")
            }
            fn prune_superseded(&self) {
                let _ = self.entered.send(());
                let _ = self.release.lock().expect("release channel").recv();
            }
        }

        let (entered_tx, entered_rx) = std::sync::mpsc::sync_channel(1);
        let (release_tx, release_rx) = std::sync::mpsc::channel();
        let blocked = Arc::new(BlockedPruneLauncher {
            entered: entered_tx,
            release: Mutex::new(release_rx),
        });
        let host = RuntimeHost::new(
            Arc::new(MineProbe),
            Arc::new(WrapBlockedPrune(blocked)),
            RuntimeHostSettings::default(),
        );

        let status = tokio::time::timeout(
            Duration::from_secs(2),
            host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery),
        )
        .await
        .expect("bootstrap must publish Ready without waiting for prune_superseded");
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);

        // Confirm prune_superseded actually started in the background, then unblock it.
        tokio::task::spawn_blocking(move || entered_rx.recv_timeout(Duration::from_secs(2)))
            .await
            .expect("watcher joins")
            .expect("prune_superseded ran in background");
        release_tx.send(()).expect("release blocked prune");
    }

    /// Cold start on a matching config hint must not probe the same absent
    /// loopback port twice before calling `launch`, while a mismatching hint
    /// must still probe the authoritative `endpoint()` origin before launching.
    #[tokio::test(start_paused = true)]
    async fn cold_launch_reuses_matching_hint_probe_and_reprobes_on_origin_mismatch() {
        struct RecordingColdProbe {
            probed_origins: Mutex<Vec<String>>,
            launched: Arc<AtomicUsize>,
        }
        #[async_trait::async_trait]
        impl HealthProbe for RecordingColdProbe {
            async fn presence(&self, origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                self.probed_origins
                    .lock()
                    .expect("probed origins")
                    .push(origin.as_str().to_owned());
                if self.launched.load(Ordering::SeqCst) > 0 {
                    Presence::Mine { ready: true }
                } else {
                    Presence::Absent
                }
            }
        }

        #[derive(Clone)]
        struct ColdLauncher {
            hint: LoopbackOrigin,
            runtime_id: String,
            endpoint_calls: Arc<AtomicUsize>,
            launches: Arc<AtomicUsize>,
            probes_before_launch: Arc<Mutex<Option<Vec<String>>>>,
            probe: Arc<RecordingColdProbe>,
        }
        impl RuntimeLauncher for ColdLauncher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.clone()))
            }
        }
        impl ResolvedRuntimeLauncher for ColdLauncher {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                self.endpoint_calls.fetch_add(1, Ordering::SeqCst);
                Ok(LoopbackOrigin::parse(ORIGIN).expect("endpoint origin"))
            }
            fn fast_origin_hint(&self) -> Option<LoopbackOrigin> {
                Some(self.hint.clone())
            }
            fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                *self.probes_before_launch.lock().expect("snapshot") =
                    Some(self.probe.probed_origins.lock().expect("probed origins").clone());
                self.launches.fetch_add(1, Ordering::SeqCst);
                Ok(LaunchedRuntime {
                    pid: 4242,
                    watch: LaunchWatch::exited(LaunchExit::Started),
                })
            }
            fn expected_runtime_id(&self) -> Option<&str> {
                Some(&self.runtime_id)
            }
        }

        // 1. Matching hint origin: probes only once before calling launch().
        let launches = Arc::new(AtomicUsize::new(0));
        let probe = Arc::new(RecordingColdProbe {
            probed_origins: Mutex::new(Vec::new()),
            launched: launches.clone(),
        });
        let launcher = ColdLauncher {
            hint: LoopbackOrigin::parse(ORIGIN).expect("hint"),
            runtime_id: "b".repeat(64),
            endpoint_calls: Arc::new(AtomicUsize::new(0)),
            launches: launches.clone(),
            probes_before_launch: Arc::new(Mutex::new(None)),
            probe: probe.clone(),
        };
        let host = RuntimeHost::new(
            probe.clone(),
            Arc::new(launcher.clone()),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(10),
                ready_timeout: Duration::from_secs(2),
                ..RuntimeHostSettings::default()
            },
        );
        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert_eq!(status.notice.code, BootstrapNoticeCode::Ready);
        assert_eq!(launcher.endpoint_calls.load(Ordering::SeqCst), 1);
        assert_eq!(launches.load(Ordering::SeqCst), 1);
        assert_eq!(
            launcher.probes_before_launch.lock().expect("snapshot").as_deref(),
            Some([ORIGIN.to_owned()].as_slice()),
            "matching hint origin must not be probed twice before launch()"
        );

        // 2. Mismatching hint origin: discards stale hint probe and probes
        // authoritative endpoint() origin before launching.
        let other_hint = "http://127.0.0.1:5199";
        let launches = Arc::new(AtomicUsize::new(0));
        let probe = Arc::new(RecordingColdProbe {
            probed_origins: Mutex::new(Vec::new()),
            launched: launches.clone(),
        });
        let launcher = ColdLauncher {
            hint: LoopbackOrigin::parse(other_hint).expect("other hint"),
            runtime_id: "b".repeat(64),
            endpoint_calls: Arc::new(AtomicUsize::new(0)),
            launches: launches.clone(),
            probes_before_launch: Arc::new(Mutex::new(None)),
            probe: probe.clone(),
        };
        let host = RuntimeHost::new(
            probe.clone(),
            Arc::new(launcher.clone()),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(10),
                ready_timeout: Duration::from_secs(2),
                ..RuntimeHostSettings::default()
            },
        );
        let status = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert_eq!(
            launcher.probes_before_launch.lock().expect("snapshot").as_deref(),
            Some([other_hint.to_owned(), ORIGIN.to_owned()].as_slice()),
            "mismatching hint origin must still probe authoritative endpoint before launch()"
        );
    }

    #[tokio::test(start_paused = true)]
    async fn fast_path_external_recovery_adopts_only_unmanaged_and_never_spawns() {
        struct SequenceProbe {
            script: Vec<Presence>,
            calls: AtomicUsize,
        }
        #[async_trait::async_trait]
        impl HealthProbe for SequenceProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                let idx = self.calls.fetch_add(1, Ordering::SeqCst);
                self.script[idx.min(self.script.len() - 1)].clone()
            }
        }

        let runtime_id = "b".repeat(64);
        let launcher = FastPathLauncher::new(Some(ORIGIN), Some(&runtime_id), false);
        let probe = Arc::new(SequenceProbe {
            script: vec![
                // 1. Launch fast-adopts Unmanaged.
                Presence::Unmanaged,
                // 2. Recovery fast-adopts Unmanaged without endpoint().
                Presence::Unmanaged,
                // 3. Recovery sees Mine on hint: must not fast-adopt Mine, fails closed.
                Presence::Mine { ready: true },
                // 4. Recovery sees Absent on hint, then Unmanaged during reconnect poll.
                Presence::Absent,
                Presence::Unmanaged,
            ],
            calls: AtomicUsize::new(0),
        });
        let host = RuntimeHost::new(
            probe,
            Arc::new(launcher.clone()),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(10),
                ready_timeout: Duration::from_secs(2),
                ..RuntimeHostSettings::default()
            },
        );

        let initial = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        assert_eq!(initial.phase, BootstrapPhase::Ready);
        assert_eq!(initial.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(launcher.endpoint_calls(), 0);

        let fast_recovered = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
        assert_eq!(fast_recovered.phase, BootstrapPhase::Ready);
        assert_eq!(fast_recovered.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(launcher.endpoint_calls(), 0);
        assert_eq!(launcher.launch_calls(), 0);

        let mine_rejected = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
        assert_eq!(mine_rejected.phase, BootstrapPhase::Failed);
        assert!(mine_rejected.retryable);
        assert_eq!(mine_rejected.notice.code, BootstrapNoticeCode::RuntimeOwnershipLost);
        assert_eq!(launcher.endpoint_calls(), 1);
        assert_eq!(launcher.launch_calls(), 0);

        let polled_recovered = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
        assert_eq!(polled_recovered.phase, BootstrapPhase::Ready);
        assert_eq!(polled_recovered.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(launcher.endpoint_calls(), 2);
        assert_eq!(launcher.launch_calls(), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn fast_path_external_recovery_scopes_fence_to_adopted_origin_and_verifies_authoritative_endpoint() {
        const REBOUND_ORIGIN: &str = "http://127.0.0.1:5124";

        #[derive(Clone)]
        struct DynamicOriginLauncher {
            hint: Arc<Mutex<Option<LoopbackOrigin>>>,
            endpoint: Arc<Mutex<LoopbackOrigin>>,
            runtime_id: String,
            endpoint_calls: Arc<AtomicUsize>,
            launch_calls: Arc<AtomicUsize>,
        }
        impl RuntimeLauncher for DynamicOriginLauncher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.clone()))
            }
        }
        impl ResolvedRuntimeLauncher for DynamicOriginLauncher {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                self.endpoint_calls.fetch_add(1, Ordering::SeqCst);
                Ok(self.endpoint.lock().expect("endpoint").clone())
            }
            fn fast_origin_hint(&self) -> Option<LoopbackOrigin> {
                self.hint.lock().expect("hint").clone()
            }
            fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                self.launch_calls.fetch_add(1, Ordering::SeqCst);
                Ok(LaunchedRuntime {
                    pid: 4242,
                    watch: LaunchWatch::exited(LaunchExit::Started),
                })
            }
            fn expected_runtime_id(&self) -> Option<&str> {
                Some(&self.runtime_id)
            }
        }

        struct OriginProbe {
            answers: Mutex<std::collections::HashMap<String, Presence>>,
        }
        #[async_trait::async_trait]
        impl HealthProbe for OriginProbe {
            async fn presence(&self, origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                self.answers
                    .lock()
                    .expect("answers")
                    .get(origin.as_str())
                    .cloned()
                    .unwrap_or(Presence::Absent)
            }
        }

        let origin_5123 = LoopbackOrigin::parse(ORIGIN).expect("5123");
        let origin_5124 = LoopbackOrigin::parse(REBOUND_ORIGIN).expect("5124");
        let runtime_id = "b".repeat(64);
        let settings = RuntimeHostSettings {
            poll_interval: Duration::from_millis(100),
            ready_timeout: Duration::from_secs(1),
            ..RuntimeHostSettings::default()
        };

        // 1. Unverified hint moves to :5124 (Absent), while authoritative
        //    endpoint() still points to :5123 (Absent). Recovery must NOT
        //    infer permission to spawn from the unverified :5124 hint.
        let launcher = DynamicOriginLauncher {
            hint: Arc::new(Mutex::new(Some(origin_5123.clone()))),
            endpoint: Arc::new(Mutex::new(origin_5123.clone())),
            runtime_id: runtime_id.clone(),
            endpoint_calls: Arc::new(AtomicUsize::new(0)),
            launch_calls: Arc::new(AtomicUsize::new(0)),
        };
        let probe = Arc::new(OriginProbe {
            answers: Mutex::new(std::collections::HashMap::from([(
                ORIGIN.to_owned(),
                Presence::Unmanaged,
            )])),
        });
        let host = RuntimeHost::new(probe.clone(), Arc::new(launcher.clone()), settings.clone());

        let initial = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
        assert_eq!(initial.phase, BootstrapPhase::Ready);
        assert_eq!(initial.origin, ORIGIN);

        *launcher.hint.lock().expect("hint") = Some(origin_5124.clone());
        probe
            .answers
            .lock()
            .expect("answers")
            .insert(ORIGIN.to_owned(), Presence::Absent);

        let mismatch_recovery = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
        assert_eq!(mismatch_recovery.phase, BootstrapPhase::Failed);
        assert_eq!(
            mismatch_recovery.notice.code,
            BootstrapNoticeCode::ExternalServiceUnavailable
        );
        assert_eq!(mismatch_recovery.origin, ORIGIN);
        assert_eq!(launcher.endpoint_calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            launcher.launch_calls.load(Ordering::SeqCst),
            0,
            "an unverified hint must never authorize spawning on the adopted external origin"
        );

        // 2. Rebind to :5124 serving ready Mine: validated hint (:5124 != :5123)
        //    adopts Mine normally instead of failing with RuntimeOwnershipLost.
        *launcher.endpoint.lock().expect("endpoint") = origin_5124.clone();
        probe
            .answers
            .lock()
            .expect("answers")
            .insert(REBOUND_ORIGIN.to_owned(), Presence::Mine { ready: true });

        let rebound = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
        assert_eq!(rebound.phase, BootstrapPhase::Ready);
        assert_eq!(rebound.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(rebound.origin, REBOUND_ORIGIN);
        assert!(host.has_owned_runtime());
        assert_eq!(launcher.launch_calls.load(Ordering::SeqCst), 0);

        // 3. Rebinding to Unmanaged on :5124 updates the external origin to :5124
        //    so subsequent Recovery on :5124 is reconnect-only.
        let launcher2 = DynamicOriginLauncher {
            hint: Arc::new(Mutex::new(Some(origin_5123.clone()))),
            endpoint: Arc::new(Mutex::new(origin_5123.clone())),
            runtime_id,
            endpoint_calls: Arc::new(AtomicUsize::new(0)),
            launch_calls: Arc::new(AtomicUsize::new(0)),
        };
        let probe2 = Arc::new(OriginProbe {
            answers: Mutex::new(std::collections::HashMap::from([
                (ORIGIN.to_owned(), Presence::Unmanaged),
                (REBOUND_ORIGIN.to_owned(), Presence::Unmanaged),
            ])),
        });
        let host2 = RuntimeHost::new(probe2.clone(), Arc::new(launcher2.clone()), settings);
        assert_eq!(
            host2.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await.origin,
            ORIGIN
        );
        *launcher2.hint.lock().expect("hint") = Some(origin_5124.clone());
        *launcher2.endpoint.lock().expect("endpoint") = origin_5124;
        assert_eq!(
            host2.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await.origin,
            REBOUND_ORIGIN
        );
        probe2
            .answers
            .lock()
            .expect("answers")
            .insert(REBOUND_ORIGIN.to_owned(), Presence::Absent);
        let failed = host2.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
        assert_eq!(failed.phase, BootstrapPhase::Failed);
        assert_eq!(failed.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
        assert_eq!(failed.origin, REBOUND_ORIGIN);
        assert_eq!(launcher2.launch_calls.load(Ordering::SeqCst), 0);

        // 4. Absent rebind on the same home (:5123 adopted, hint + endpoint
        //    both move to :5124 while both ports are Absent): BOTH Recovery and
        //    Retry stay reconnect-only with zero launches.
        let launcher3 = DynamicOriginLauncher {
            hint: Arc::new(Mutex::new(Some(origin_5123.clone()))),
            endpoint: Arc::new(Mutex::new(origin_5123.clone())),
            runtime_id: "b".repeat(64),
            endpoint_calls: Arc::new(AtomicUsize::new(0)),
            launch_calls: Arc::new(AtomicUsize::new(0)),
        };
        let probe3 = Arc::new(OriginProbe {
            answers: Mutex::new(std::collections::HashMap::from([(
                ORIGIN.to_owned(),
                Presence::Unmanaged,
            )])),
        });
        let host3 = RuntimeHost::new(
            probe3.clone(),
            Arc::new(launcher3.clone()),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(100),
                ready_timeout: Duration::from_secs(1),
                ..RuntimeHostSettings::default()
            },
        );
        assert_eq!(
            host3.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await.origin,
            ORIGIN
        );
        let rebound_origin = LoopbackOrigin::parse(REBOUND_ORIGIN).expect("5124");
        *launcher3.hint.lock().expect("hint") = Some(rebound_origin.clone());
        *launcher3.endpoint.lock().expect("endpoint") = rebound_origin;
        probe3.answers.lock().expect("answers").clear();

        for trigger in [BootstrapTrigger::Recovery, BootstrapTrigger::Retry] {
            let status = host3.bootstrap(&DiscardStatus, trigger).await;
            assert_eq!(status.phase, BootstrapPhase::Failed, "{trigger:?}");
            assert_eq!(
                status.notice.code,
                BootstrapNoticeCode::ExternalServiceUnavailable,
                "{trigger:?}"
            );
            assert_eq!(status.origin, REBOUND_ORIGIN, "{trigger:?}");
            assert_eq!(
                launcher3.launch_calls.load(Ordering::SeqCst),
                0,
                "{trigger:?} must never spawn on absent same-home port rebind"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn receipt_handover_failed_uses_pause_to_drain_helper_and_leaves_ordinary_road_unchanged() {
        use crate::launcher::{LaunchExit, LaunchWatch, LaunchedRuntime};
        use crate::receipt::{
            ReceiptEvent, StartupReceipt, StartupReceiptOutcome, StartupReceiptReason, StartupReceiptStream,
        };
        use crate::update_rollback::{
            run_rollback_if_eligible, RollbackDecision, RollbackOps, SwapOutcome, UpdateRollbackRecord,
            UpdateRollbackStore, UPDATE_ROLLBACK_FILE,
        };
        use std::sync::atomic::AtomicUsize;

        const ORIGIN: &str = "http://127.0.0.1:5123";
        let origin = LoopbackOrigin::parse(ORIGIN).expect("origin");

        #[derive(Clone)]
        struct ReceiptLauncher {
            watches: Arc<Mutex<Vec<LaunchWatch>>>,
            launches: Arc<AtomicUsize>,
            home: PathBuf,
        }
        impl RuntimeLauncher for ReceiptLauncher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.clone()))
            }
            fn owns_private_files(&self) -> bool {
                true
            }
        }
        impl ResolvedRuntimeLauncher for ReceiptLauncher {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                Ok(LoopbackOrigin::parse(ORIGIN).expect("origin"))
            }
            fn runtime_home(&self) -> Option<PathBuf> {
                Some(self.home.clone())
            }
            fn expected_runtime_id(&self) -> Option<&str> {
                Some("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")
            }
            fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                let idx = self.launches.fetch_add(1, Ordering::SeqCst);
                let watch = self.watches.lock().expect("watches")[idx].clone();
                Ok(LaunchedRuntime { pid: 1, watch })
            }
        }

        struct AbsentProbe;
        #[async_trait::async_trait]
        impl HealthProbe for AbsentProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                Presence::Absent
            }
        }

        struct Ops<'a>(&'a RuntimeHost);
        impl RollbackOps for Ops<'_> {
            fn is_exiting(&self) -> bool {
                false
            }
            fn has_uncollected_launch(&self) -> bool {
                self.0.has_uncollected_launch()
            }
            fn check_old_bundle_and_db(
                &self,
                _: &Path,
                _: &str,
                _: Option<&str>,
            ) -> Option<crate::migration::DatabaseRevisionCheck> {
                panic!("must not enter rollback exchange")
            }
            fn stop_new_runtime(&self, _: Option<&str>, _: &Path) -> RollbackStopOutcome {
                panic!("must not stop runtime")
            }
            fn persist_skipped_version(&self, _: &str) -> std::io::Result<()> {
                panic!("must not skip version")
            }
            fn swap_and_launch_old(&self, _: &Path, _: &str, _: Option<&str>) -> Result<SwapOutcome, String> {
                panic!("must not swap bundle")
            }
        }

        let make_receipt = |reason: StartupReceiptReason| {
            ReceiptEvent::Receipt(StartupReceipt {
                schema_version: 1,
                outcome: StartupReceiptOutcome::Failed,
                origin: ORIGIN.to_owned(),
                reason: Some(reason),
                pid: None,
                label: None,
                path: None,
                need_bytes: None,
                nothing_changed: None,
            })
        };

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("avibe-home");
        std::fs::create_dir_all(home.join("runtime")).unwrap();
        let app_parent = root.path().join("Applications");
        std::fs::create_dir_all(&app_parent).unwrap();

        // 1. Handover receipt shown -> RetryBeforeRollback immediately (failed_starts stays 0);
        //    helper exits during the 30 s pause -> post_pause_retry_state releases it and returns
        //    Proceed -> exactly one second launch.
        {
            let store = UpdateRollbackStore::new(root.path().join("rb-drains.json"));
            store
                .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", None))
                .unwrap();
            let w1 = LaunchWatch::with_receipt(StartupReceiptStream::from_events([make_receipt(
                StartupReceiptReason::HandoverFailed,
            )]));
            let w2 = LaunchWatch::with_receipt(StartupReceiptStream::from_events([make_receipt(
                StartupReceiptReason::HandoverFailed,
            )]));
            let launcher = ReceiptLauncher {
                watches: Arc::new(Mutex::new(vec![w1.clone(), w2])),
                launches: Arc::new(AtomicUsize::new(0)),
                home: home.clone(),
            };
            let host = RuntimeHost::new(
                Arc::new(AbsentProbe),
                Arc::new(launcher.clone()),
                RuntimeHostSettings {
                    poll_interval: Duration::from_millis(10),
                    ready_timeout: Duration::from_secs(1),
                    probe_timeout: Duration::from_millis(50),
                    ..RuntimeHostSettings::default()
                },
            );

            let s1 = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
            assert_eq!(s1.notice.code, BootstrapNoticeCode::RuntimeStopFailed);
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &s1,
                    Some(&app_parent),
                    &Ops(&host)
                ),
                RollbackDecision::RetryBeforeRollback
            );
            assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

            w1.record_exit_for_test(LaunchExit::HandoverFailed);
            assert_eq!(
                host.post_pause_retry_state(Some(&origin), Some(&home)).await,
                PostPauseRetryState::Proceed
            );
            let _s2 = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
            assert_eq!(launcher.launches.load(Ordering::SeqCst), 2);
        }

        // 2. Sister case: code-2 receipt shown, helper STILL running after the 30 s pause ->
        //    post_pause_retry_state returns Abstain -> zero second launch (today's card).
        {
            let w_stuck = LaunchWatch::with_receipt(StartupReceiptStream::from_events([make_receipt(
                StartupReceiptReason::HandoverFailed,
            )]));
            let launcher = ReceiptLauncher {
                watches: Arc::new(Mutex::new(vec![w_stuck])),
                launches: Arc::new(AtomicUsize::new(0)),
                home: home.clone(),
            };
            let host = RuntimeHost::new(
                Arc::new(AbsentProbe),
                Arc::new(launcher.clone()),
                RuntimeHostSettings {
                    poll_interval: Duration::from_millis(10),
                    ready_timeout: Duration::from_secs(1),
                    probe_timeout: Duration::from_millis(50),
                    ..RuntimeHostSettings::default()
                },
            );

            let s1 = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
            assert_eq!(s1.notice.code, BootstrapNoticeCode::RuntimeStopFailed);
            assert_eq!(
                host.post_pause_retry_state(Some(&origin), Some(&home)).await,
                PostPauseRetryState::Abstain
            );
            assert_eq!(launcher.launches.load(Ordering::SeqCst), 1);
        }

        // 3. Ordinary failure (StartupFailed -> RuntimeSpawnFailed) with a shown receipt and a
        //    slow helper keeps the unchanged master road (WaitPendingLaunch).
        {
            let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
            store
                .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", None))
                .unwrap();
            let w_slow = LaunchWatch::with_receipt(StartupReceiptStream::from_events([make_receipt(
                StartupReceiptReason::StartupFailed,
            )]));
            let launcher = ReceiptLauncher {
                watches: Arc::new(Mutex::new(vec![w_slow])),
                launches: Arc::new(AtomicUsize::new(0)),
                home,
            };
            let host = RuntimeHost::new(
                Arc::new(AbsentProbe),
                Arc::new(launcher),
                RuntimeHostSettings {
                    poll_interval: Duration::from_millis(10),
                    ready_timeout: Duration::from_secs(1),
                    probe_timeout: Duration::from_millis(50),
                    ..RuntimeHostSettings::default()
                },
            );

            let s1 = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
            assert_eq!(s1.notice.code, BootstrapNoticeCode::RuntimeSpawnFailed);
            assert_eq!(
                run_rollback_if_eligible(
                    &store,
                    "3.2.16",
                    BootstrapTrigger::Launch,
                    &s1,
                    Some(&app_parent),
                    &Ops(&host)
                ),
                RollbackDecision::WaitPendingLaunch
            );
            assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);
        }
    }

    #[tokio::test]
    async fn escalated_recovery_replace_clears_stale_not_ready_receipt_and_launches_replacement() {
        use crate::receipt::{ReceiptEvent, StartupReceipt, StartupReceiptOutcome, StartupReceiptReason};
        use std::sync::atomic::AtomicBool;

        #[derive(Clone)]
        struct OptionReceiptLauncher {
            watches: Arc<Mutex<Vec<LaunchWatch>>>,
            keep_ui_calls: Arc<Mutex<Vec<bool>>>,
            on_launch_ready: Option<Arc<AtomicBool>>,
        }
        impl RuntimeLauncher for OptionReceiptLauncher {
            fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
                Ok(Arc::new(self.clone()))
            }
        }
        impl ResolvedRuntimeLauncher for OptionReceiptLauncher {
            fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
                Ok(LoopbackOrigin::parse(ORIGIN).expect("origin"))
            }
            fn expected_runtime_id(&self) -> Option<&str> {
                Some("own-runtime")
            }
            fn launch(&self, hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
                self.launch_with_options(hand_over, Duration::from_secs(1), false)
            }
            fn launch_with_options(
                &self,
                _hand_over: bool,
                _ready_timeout: Duration,
                keep_unresponsive_ui: bool,
            ) -> Result<LaunchedRuntime, LaunchError> {
                let mut calls = self.keep_ui_calls.lock().unwrap();
                let idx = calls.len();
                calls.push(keep_unresponsive_ui);
                if let Some(ready) = &self.on_launch_ready {
                    ready.store(true, Ordering::SeqCst);
                }
                let watch = self.watches.lock().unwrap()[idx].clone();
                Ok(LaunchedRuntime {
                    pid: 1000 + idx as u32,
                    watch,
                })
            }
        }

        struct ToggleProbe(Arc<AtomicBool>);
        #[async_trait::async_trait]
        impl HealthProbe for ToggleProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                if self.0.load(Ordering::SeqCst) {
                    Presence::Mine { ready: true }
                } else {
                    Presence::Unknown
                }
            }
        }

        let make_failed_receipt = |reason: StartupReceiptReason| {
            ReceiptEvent::Receipt(StartupReceipt {
                schema_version: 1,
                origin: ORIGIN.to_owned(),
                outcome: StartupReceiptOutcome::Failed,
                reason: Some(reason),
                pid: None,
                label: None,
                path: None,
                need_bytes: None,
                nothing_changed: None,
            })
        };
        let make_ready_receipt = || {
            ReceiptEvent::Receipt(StartupReceipt {
                schema_version: 1,
                origin: ORIGIN.to_owned(),
                outcome: StartupReceiptOutcome::Ready,
                reason: None,
                pid: None,
                label: None,
                path: None,
                need_bytes: None,
                nothing_changed: None,
            })
        };

        // Case 1: Earlier Recovery timed out at 120s before its helper emitted
        // `Failed (RuntimeNotReady)` and exited. Escalated RecoveryReplace must
        // clear the stale slot, launch a replacement with keep_ui=false, and
        // reach Ready once the replacement answers.
        let ready = Arc::new(AtomicBool::new(false));
        let stale_not_ready = LaunchWatch::with_receipt_and_exit(
            StartupReceiptStream::from_events([make_failed_receipt(StartupReceiptReason::RuntimeNotReady)]),
            LaunchExit::Failed,
        );
        let replacement_ready = LaunchWatch::with_receipt_and_exit(
            StartupReceiptStream::from_events([make_ready_receipt()]),
            LaunchExit::Started,
        );
        let keep_ui_calls = Arc::new(Mutex::new(Vec::new()));
        let launcher = OptionReceiptLauncher {
            watches: Arc::new(Mutex::new(vec![replacement_ready])),
            keep_ui_calls: keep_ui_calls.clone(),
            on_launch_ready: Some(ready.clone()),
        };
        let host = RuntimeHost::new(
            Arc::new(ToggleProbe(ready.clone())),
            Arc::new(launcher),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(5),
                ready_timeout: Duration::from_secs(1),
                probe_timeout: Duration::from_millis(50),
                ..RuntimeHostSettings::default()
            },
        );
        // Simulate an unpresented stale Failed(RuntimeNotReady) helper retained
        // from the earlier timed-out Recovery.
        host.launched_runtime().attempt = Some(LaunchedRuntime {
            pid: 999,
            watch: stale_not_ready,
        });
        let escalated = host.bootstrap(&DiscardStatus, BootstrapTrigger::RecoveryReplace).await;
        assert_eq!(escalated.phase, BootstrapPhase::Ready);
        assert_eq!(*keep_ui_calls.lock().unwrap(), vec![false]);

        // Case 2: Non-recoverable DatabaseDiskFull from the retained helper is
        // NOT superseded by RecoveryReplace and launches no replacement.
        let disk_full_calls = Arc::new(Mutex::new(Vec::new()));
        let disk_full_watch = LaunchWatch::with_receipt_and_exit(
            StartupReceiptStream::from_events([make_failed_receipt(StartupReceiptReason::DatabaseDiskFull)]),
            LaunchExit::Failed,
        );
        let disk_full_host = RuntimeHost::new(
            Arc::new(ToggleProbe(Arc::new(AtomicBool::new(false)))),
            Arc::new(OptionReceiptLauncher {
                watches: Arc::new(Mutex::new(Vec::new())),
                keep_ui_calls: disk_full_calls.clone(),
                on_launch_ready: None,
            }),
            RuntimeHostSettings {
                poll_interval: Duration::from_millis(5),
                ready_timeout: Duration::from_secs(1),
                probe_timeout: Duration::from_millis(50),
                ..RuntimeHostSettings::default()
            },
        );
        disk_full_host.launched_runtime().attempt = Some(LaunchedRuntime {
            pid: 998,
            watch: disk_full_watch,
        });
        let refused = disk_full_host
            .bootstrap(&DiscardStatus, BootstrapTrigger::RecoveryReplace)
            .await;
        assert_eq!(refused.phase, BootstrapPhase::Failed);
        assert_eq!(refused.notice.code, BootstrapNoticeCode::DatabaseDiskFull);
        assert!(disk_full_calls.lock().unwrap().is_empty());
    }
}

#[cfg(test)]
#[path = "bootstrap_receipt_tests.rs"]
mod receipt_integration;
