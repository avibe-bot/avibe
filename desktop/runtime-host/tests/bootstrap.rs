//! Behavioural coverage for the bootstrap state machine.
//!
//! Every test drives a real `RuntimeHost` through fake collaborators, so the
//! guarantees under test are the ones the shell actually relies on: adopt what
//! is already running, start what is not, never start twice, never navigate
//! before the Runtime answers, and never stop or delete a Runtime this app did
//! not start.
//!
//! Time is virtual (`start_paused`), so the 120-second production wait is
//! exercised in microseconds.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use async_trait::async_trait;
use avibe_runtime_host::deep_link::DeepLinks;
use avibe_runtime_host::{
    bundled_runtime_host, BootstrapLog, BootstrapNoticeCode, BootstrapPhase, BootstrapStatus, BootstrapTrigger,
    CliOutcome, HealthProbe, LaunchError, LaunchExit, LaunchWatch, LaunchedRuntime, LoopbackOrigin, Presence,
    RemovalOutcome, ResolvedRuntimeLauncher, RuntimeHost, RuntimeHostSettings, RuntimeLauncher, StatusSink,
};
use tokio::sync::Notify;

use BootstrapTrigger::{Launch, Recovery, Retry};

const TEST_ORIGIN: &str = "http://127.0.0.1:5123";

fn predecessor() -> String {
    "a".repeat(64)
}

fn bundle_id() -> String {
    "b".repeat(64)
}

fn origin() -> LoopbackOrigin {
    LoopbackOrigin::parse(TEST_ORIGIN).expect("test origin")
}

/// What the origin serves on one probe call.
#[derive(Clone)]
enum Served {
    /// Nothing accepts the connection.
    Nothing,
    /// Something answers, but readiness cannot be proven.
    Starting,
    /// The service is backing up, migrating, or validating its database.
    Migrating,
    /// A ready Controller carrying this desktop identity, or none.
    Ready(Option<String>),
    /// The Controller carries this identity, but its UI runs another one.
    UiMismatch(String),
}

/// Serves `script[n]` on probe call `n`, repeating the last entry, and
/// classifies it against the caller's expected identity as `/ready` does.
struct FakeProbe {
    script: Vec<Served>,
    calls: AtomicUsize,
}

impl FakeProbe {
    fn serving(script: impl IntoIterator<Item = Served>) -> Arc<Self> {
        let script: Vec<Served> = script.into_iter().collect();
        assert!(!script.is_empty(), "a probe script serves something");
        Arc::new(Self {
            script,
            calls: AtomicUsize::new(0),
        })
    }

    /// Nothing proves readiness until call `call`, then an untagged Runtime.
    fn healthy_from(call: usize) -> Arc<Self> {
        let mut script = vec![Served::Starting; call.saturating_sub(1)];
        script.push(Served::Ready(None));
        Self::serving(script)
    }

    fn never_healthy() -> Arc<Self> {
        Self::serving([Served::Starting])
    }

    fn calls(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

#[async_trait]
impl HealthProbe for FakeProbe {
    async fn presence(&self, _origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
        let call = self.calls.fetch_add(1, Ordering::SeqCst);
        let served = self.script[call.min(self.script.len() - 1)].clone();
        let classify = |runtime_id: String, ready: bool| {
            if Some(runtime_id.as_str()) == expected {
                Presence::Mine { ready }
            } else {
                Presence::Foreign { runtime_id, ready }
            }
        };
        match served {
            Served::Nothing => Presence::Absent,
            Served::Starting => Presence::Unknown,
            Served::Migrating => Presence::Migrating,
            Served::Ready(None) => Presence::Unmanaged,
            Served::Ready(Some(runtime_id)) => classify(runtime_id, true),
            Served::UiMismatch(runtime_id) => classify(runtime_id, false),
        }
    }
}

/// Answers like `inner`, except that probe call `held` answers only once the
/// test releases it: a probe still in flight while the host moves on.
struct HeldProbe {
    inner: Arc<FakeProbe>,
    held: usize,
    in_flight: Notify,
    release: Notify,
}

impl HeldProbe {
    fn holding(held: usize, script: impl IntoIterator<Item = Served>) -> Arc<Self> {
        Arc::new(Self {
            inner: FakeProbe::serving(script),
            held,
            in_flight: Notify::new(),
            release: Notify::new(),
        })
    }
}

#[async_trait]
impl HealthProbe for HeldProbe {
    async fn presence(&self, origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
        let call = self.inner.calls();
        let presence = self.inner.presence(origin, expected).await;
        if call == self.held {
            self.in_flight.notify_one();
            self.release.notified().await;
        }
        presence
    }
}

/// A lifecycle verb the host ran through the launcher.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Verb {
    Stop { runtime_id: String },
    RemoveBackends,
    RemoveFiles,
    RemoveUnverifiedFiles,
}

struct LauncherState {
    runtime_id: Option<String>,
    private: bool,
    /// The first `failures` launches report no executable.
    failures: usize,
    /// `None` keeps the launch helper running; `Some` has already seen it exit.
    exit: Option<LaunchExit>,
    /// The Runtime's CLI found its own Runtime in another login session.
    replace_runtime: AtomicBool,
    resolvable: AtomicBool,
    prepares: AtomicUsize,
    launches: AtomicUsize,
    /// Whether each launch asked `vibe start` to hand over a predecessor.
    handover_requests: Mutex<Vec<bool>>,
    prunes: AtomicUsize,
    prune_notify: Notify,
    verbs: Mutex<Vec<Verb>>,
    stop_outcome: Mutex<CliOutcome>,
    remove_backends_outcome: Mutex<CliOutcome>,
}

#[derive(Clone)]
struct FakeLauncher(Arc<LauncherState>);

impl FakeLauncher {
    fn new(runtime_id: Option<String>, private: bool, failures: usize, exit: Option<LaunchExit>) -> Arc<Self> {
        Arc::new(Self(Arc::new(LauncherState {
            runtime_id,
            private,
            failures,
            exit,
            replace_runtime: AtomicBool::new(false),
            resolvable: AtomicBool::new(true),
            prepares: AtomicUsize::new(0),
            launches: AtomicUsize::new(0),
            handover_requests: Mutex::new(Vec::new()),
            prunes: AtomicUsize::new(0),
            prune_notify: Notify::new(),
            verbs: Mutex::new(Vec::new()),
            stop_outcome: Mutex::new(CliOutcome::Completed),
            remove_backends_outcome: Mutex::new(CliOutcome::Completed),
        })))
    }

    /// An installed `vibe`: no Runtime identity and no private files.
    fn working() -> Arc<Self> {
        Self::new(None, false, 0, None)
    }

    /// This app's bundled Runtime.
    fn bundled() -> Arc<Self> {
        Self::new(Some(bundle_id()), true, 0, None)
    }

    /// This app's bundled Runtime, whose start helper has already exited.
    fn bundled_exiting(exit: LaunchExit) -> Arc<Self> {
        Self::new(Some(bundle_id()), true, 0, Some(exit))
    }

    fn failing_first(failures: usize) -> Arc<Self> {
        Self::new(None, false, failures, None)
    }

    /// Spawns successfully, then exits non-zero without starting a Runtime —
    /// what an installed `vibe` too old for the shell's arguments does.
    fn dying() -> Arc<Self> {
        Self::new(None, false, 0, Some(LaunchExit::Failed))
    }

    /// The start helper exits zero, but no Runtime ever answers `/ready`.
    fn zero_exit_without_runtime() -> Arc<Self> {
        Self::new(None, false, 0, Some(LaunchExit::Started))
    }

    fn calls(&self) -> usize {
        self.0.launches.load(Ordering::SeqCst)
    }

    /// How many times a run asked for the login-shell lookup.
    fn prepares(&self) -> usize {
        self.0.prepares.load(Ordering::SeqCst)
    }

    fn handover_requests(&self) -> Vec<bool> {
        self.0.handover_requests.lock().expect("launch recorder").clone()
    }

    fn prunes(&self) -> usize {
        self.0.prunes.load(Ordering::SeqCst)
    }

    async fn wait_for_prunes(&self, expected: usize) {
        while self.prunes() < expected {
            self.0.prune_notify.notified().await;
        }
    }

    fn verbs(&self) -> Vec<Verb> {
        self.0.verbs.lock().expect("verb recorder").clone()
    }

    fn stops(&self) -> Vec<String> {
        self.verbs()
            .into_iter()
            .filter_map(|verb| match verb {
                Verb::Stop { runtime_id } => Some(runtime_id),
                _ => None,
            })
            .collect()
    }

    fn answer_stop(&self, outcome: CliOutcome) {
        *self.0.stop_outcome.lock().expect("stop outcome") = outcome;
    }

    fn answer_remove_backends(&self, outcome: CliOutcome) {
        *self.0.remove_backends_outcome.lock().expect("removal outcome") = outcome;
    }

    /// The endpoint answer asks for the running Runtime to be replaced.
    fn ask_to_replace_runtime(&self) {
        self.0.replace_runtime.store(true, Ordering::SeqCst);
    }

    /// The bundle can no longer be prepared, so no CLI verb can run.
    fn stop_resolving(&self) {
        self.0.resolvable.store(false, Ordering::SeqCst);
    }

    fn record(&self, verb: Verb) {
        self.0.verbs.lock().expect("verb recorder").push(verb);
    }
}

impl RuntimeLauncher for FakeLauncher {
    fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
        if !self.0.resolvable.load(Ordering::SeqCst) {
            return Err(LaunchError::RuntimeInstall);
        }
        Ok(Arc::new(self.clone()))
    }

    fn owns_private_files(&self) -> bool {
        self.0.private
    }

    fn remove_private_files(&self) -> Result<(), LaunchError> {
        self.record(Verb::RemoveFiles);
        Ok(())
    }

    fn remove_unverified_private_files(&self) -> Result<(), LaunchError> {
        self.record(Verb::RemoveUnverifiedFiles);
        Ok(())
    }
}

impl ResolvedRuntimeLauncher for FakeLauncher {
    fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
        Ok(origin())
    }

    fn prepare_launch(&self) {
        self.0.prepares.fetch_add(1, Ordering::SeqCst);
    }

    fn launch(&self, hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
        let call = self.0.launches.fetch_add(1, Ordering::SeqCst) + 1;
        self.0
            .handover_requests
            .lock()
            .expect("launch recorder")
            .push(hand_over);
        if call <= self.0.failures {
            return Err(LaunchError::ExecutableNotFound);
        }
        Ok(LaunchedRuntime {
            pid: 4242,
            watch: match self.0.exit {
                Some(exit) => LaunchWatch::exited(exit),
                None => LaunchWatch::default(),
            },
        })
    }

    fn expected_runtime_id(&self) -> Option<&str> {
        self.0.runtime_id.as_deref()
    }

    fn wants_runtime_replaced(&self) -> bool {
        self.0.replace_runtime.load(Ordering::SeqCst)
    }

    fn stop(&self, runtime_id: &str) -> CliOutcome {
        self.record(Verb::Stop {
            runtime_id: runtime_id.to_owned(),
        });
        self.0.stop_outcome.lock().expect("stop outcome").clone()
    }

    fn remove_backends(&self) -> CliOutcome {
        self.record(Verb::RemoveBackends);
        self.0.remove_backends_outcome.lock().expect("removal outcome").clone()
    }

    fn prune_superseded(&self) {
        self.0.prunes.fetch_add(1, Ordering::SeqCst);
        self.0.prune_notify.notify_one();
    }
}

#[derive(Default)]
struct Recorder {
    statuses: Mutex<Vec<BootstrapStatus>>,
}

impl Recorder {
    fn statuses(&self) -> Vec<BootstrapStatus> {
        self.statuses.lock().expect("recorder is not poisoned").clone()
    }

    fn phases(&self) -> Vec<BootstrapPhase> {
        self.statuses().iter().map(|status| status.phase).collect()
    }
}

impl StatusSink for Recorder {
    fn publish(&self, status: BootstrapStatus) {
        self.statuses.lock().expect("recorder is not poisoned").push(status);
    }
}

/// Production defaults, minus the wall-clock wait: the shell polls every 500ms
/// for two seconds, which under virtual time is five probes.
fn fast_settings() -> RuntimeHostSettings {
    RuntimeHostSettings {
        poll_interval: Duration::from_millis(500),
        ready_timeout: Duration::from_secs(2),
        ..RuntimeHostSettings::default()
    }
}

fn immediate_timeout_settings() -> RuntimeHostSettings {
    RuntimeHostSettings {
        ready_timeout: Duration::ZERO,
        ..RuntimeHostSettings::default()
    }
}

fn runtime_host(probe: Arc<FakeProbe>, launcher: Arc<FakeLauncher>, settings: RuntimeHostSettings) -> RuntimeHost {
    RuntimeHost::new(probe, launcher, settings)
}

async fn boot(host: &RuntimeHost, trigger: BootstrapTrigger) -> BootstrapStatus {
    host.bootstrap(&Recorder::default(), trigger).await
}

#[tokio::test]
async fn preparation_is_visible_before_resolution_and_probing_waits_for_it() {
    struct HeldLauncher {
        recorder: Arc<Recorder>,
        entered: Notify,
        release: Mutex<std::sync::mpsc::Receiver<()>>,
    }

    impl RuntimeLauncher for HeldLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            // Check at entry, rather than after resolve has had time to run.
            assert_eq!(self.recorder.statuses(), vec![BootstrapStatus::preparing()]);
            self.entered.notify_one();
            self.release
                .lock()
                .unwrap()
                .recv_timeout(Duration::from_secs(5))
                .expect("test releases resolution");
            FakeLauncher::working().resolve()
        }
    }

    let recorder = Arc::new(Recorder::default());
    let (release, receiver) = std::sync::mpsc::channel();
    let launcher = Arc::new(HeldLauncher {
        recorder: recorder.clone(),
        entered: Notify::new(),
        release: Mutex::new(receiver),
    });
    let probe = FakeProbe::healthy_from(1);
    let host = RuntimeHost::new(probe.clone(), launcher.clone(), fast_settings());
    let recording = recorder.clone();
    let run = tokio::spawn(async move { host.bootstrap(recording.as_ref(), Launch).await });
    tokio::time::timeout(Duration::from_secs(5), launcher.entered.notified())
        .await
        .expect("resolution entered");

    let held_statuses = recorder.statuses();
    let held_probe_calls = probe.calls();
    release.send(()).unwrap();
    let terminal = run.await.unwrap();

    assert_eq!(held_statuses, vec![BootstrapStatus::preparing()]);
    assert_eq!(held_probe_calls, 0, "no endpoint probes while preparation is blocked");
    assert_eq!(terminal.phase, BootstrapPhase::Ready);
    assert_eq!(recorder.statuses()[1], BootstrapStatus::probing(&origin(), 1));
}

#[tokio::test(start_paused = true)]
async fn a_cold_link_is_consumed_only_after_ready_navigation_commits_and_never_replayed() {
    let launcher = FakeLauncher::working();
    let host = runtime_host(FakeProbe::healthy_from(3), launcher.clone(), fast_settings());
    let recorder = Recorder::default();
    let mut links = DeepLinks::default();
    links.receive(["avibe", "avibe://show/cold.session"]);
    let ready = host.bootstrap(&recorder, Launch).await;
    for status in recorder
        .statuses()
        .iter()
        .filter(|status| status.phase != BootstrapPhase::Ready)
    {
        assert!(links.bootstrap_navigation(status).is_none());
    }
    assert_eq!(ready.phase, BootstrapPhase::Ready);
    let destination = links.bootstrap_navigation(&ready).unwrap();
    assert_eq!(destination.url().as_str(), format!("{}/", ready.origin));
    assert_eq!(links.bootstrap_navigation(&ready).unwrap().url(), destination.url());
    assert!(!links.commit_navigation(&destination, true, 1, 1));
    assert!(links.has_pending(), "root readiness must not consume the Show delivery");
    let origin = LoopbackOrigin::parse(&ready.origin).unwrap();
    let app = links.workbench_navigation(&origin, destination.url()).unwrap();
    assert_eq!(app.show_session(), Some("cold.session"));
    assert!(links.claim_app_launch(&app));
    assert!(!links.claim_app_launch(&app), "one launch for this exact delivery");
    assert!(!links.commit_navigation(&app, false, 1, 1));
    assert!(links.owns_app_launch(&app));
    assert!(links.commit_navigation(&app, true, 1, 1));
    assert!(!links.has_pending());
    assert!(!links.claim_app_launch(&app), "completed delivery cannot replay");
    assert_eq!(links.bootstrap_navigation(&ready).unwrap().url().path(), "/");
    assert_eq!(launcher.calls(), 1);
}

#[tokio::test(start_paused = true)]
async fn bootstrap_failure_discards_the_link_without_navigating_or_replaying_on_retry() {
    let host = runtime_host(FakeProbe::never_healthy(), FakeLauncher::working(), fast_settings());
    let recorder = Recorder::default();
    let mut links = DeepLinks::default();
    links.receive(["avibe://session/failed"]);
    let failed = host.bootstrap(&recorder, Launch).await;
    assert_eq!(failed.phase, BootstrapPhase::Failed);
    assert!(links.bootstrap_navigation(&failed).is_none());
    links.receive(["avibe://session/arrived-after-failure"]);
    let healthy = RuntimeHost::new(FakeProbe::healthy_from(1), FakeLauncher::working(), fast_settings());
    let ready = healthy.bootstrap(&recorder, Retry).await;
    assert_eq!(links.bootstrap_navigation(&ready).unwrap().url().path(), "/");
}

#[tokio::test(start_paused = true)]
async fn a_ready_link_survives_failed_handoffs_until_the_current_window_accepts_it() {
    let host = runtime_host(FakeProbe::healthy_from(1), FakeLauncher::working(), fast_settings());
    let mut links = DeepLinks::default();
    links.receive(["avibe://session/retry"]);
    let ready = boot(&host, Launch).await;
    let origin = LoopbackOrigin::parse(&ready.origin).unwrap();
    let first = links.bootstrap_navigation(&ready).unwrap();
    assert!(!links.commit_navigation(&first, false, 1, 1));
    let handoff_failed = BootstrapStatus::failed(
        &origin,
        ready.attempt,
        avibe_runtime_host::BootstrapNotice::new(BootstrapNoticeCode::WorkbenchNavigationFailed),
        true,
    );
    assert!(links.bootstrap_navigation(&handoff_failed).is_none());
    let retried = boot(&host, Retry).await;
    let replacement = links.bootstrap_navigation(&retried).unwrap();
    assert_eq!(replacement.url(), first.url());
    assert!(!links.commit_navigation(&replacement, true, 1, 2));
    let current = links.bootstrap_navigation(&retried).unwrap();
    assert_eq!(current.url(), first.url());
    assert!(links.commit_navigation(&current, true, 2, 2));
    assert_eq!(links.bootstrap_navigation(&retried).unwrap().url().path(), "/");
}

#[tokio::test(start_paused = true)]
async fn an_already_running_runtime_is_adopted_without_starting_anything() {
    let probe = FakeProbe::healthy_from(1);
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());
    let recorder = Recorder::default();

    let status = host.bootstrap(&recorder, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Ready);
    assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(status.origin, TEST_ORIGIN);
    assert_eq!(status.attempt, 1);
    assert_eq!(launcher.calls(), 0, "an adopted Runtime must never be re-started");
    assert_eq!(probe.calls(), 1);
    assert_eq!(
        recorder.phases(),
        vec![BootstrapPhase::Probing, BootstrapPhase::Probing, BootstrapPhase::Ready]
    );
    assert!(!host.has_launched());
    assert!(!host.has_owned_runtime(), "an untagged Runtime is never this app's");
    assert!(launcher.verbs().is_empty(), "an untagged Runtime is never stopped");
    assert_eq!(launcher.prunes(), 0);
}

#[tokio::test(start_paused = true)]
async fn this_apps_running_runtime_is_adopted_as_its_own_and_superseded_installs_are_pruned() {
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Ready);
    assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(launcher.calls(), 0);
    assert!(launcher.verbs().is_empty());
    launcher.wait_for_prunes(1).await;
    assert_eq!(launcher.prunes(), 1);
    assert!(
        host.has_owned_runtime(),
        "a Runtime carrying this app's identity is stoppable even when an earlier shell started it"
    );
}

#[tokio::test(start_paused = true)]
async fn this_apps_runtime_with_a_stale_ui_is_restarted_rather_than_handed_over() {
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::UiMismatch(bundle_id()), Served::Ready(Some(bundle_id()))]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Ready);
    assert_eq!(status.notice.code, BootstrapNoticeCode::Ready);
    assert_eq!(launcher.calls(), 1, "`vibe start` replaces the stale UI");
    assert!(
        launcher.verbs().is_empty(),
        "this app's own Controller is never handed over"
    );
}

/// After a log-out or a WindowServer crash the shell is gone and its Runtime
/// is still ready, in a login session that ended. Adopting it leaves the user
/// with a Runtime that cannot reach the Keychain or resolve names.
#[tokio::test(start_paused = true)]
async fn launch_and_retry_let_this_apps_start_replace_its_runtime_left_in_another_login_session() {
    for trigger in [Launch, Retry] {
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
        launcher.ask_to_replace_runtime();
        let host = runtime_host(
            FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
            launcher.clone(),
            fast_settings(),
        );
        let recorder = Recorder::default();

        let status = host.bootstrap(&recorder, trigger).await;

        assert_eq!(status.phase, BootstrapPhase::Ready, "{trigger:?}");
        assert_eq!(
            status.notice.code,
            BootstrapNoticeCode::Ready,
            "{trigger:?}: the Runtime the start left, not the one found"
        );
        assert_eq!(
            launcher.handover_requests(),
            [true],
            "{trigger:?}: `vibe start` replaces the Runtime"
        );
        assert!(launcher.verbs().is_empty(), "the host itself never stops it");
        assert!(
            recorder.phases().contains(&BootstrapPhase::Starting),
            "the window shows the bootstrap page while the Runtime is replaced"
        );
        assert!(host.has_owned_runtime());
    }
}

#[tokio::test(start_paused = true)]
async fn a_runtime_being_replaced_is_never_adopted_while_this_apps_start_helper_still_runs() {
    let launcher = FakeLauncher::bundled();
    launcher.ask_to_replace_runtime();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(
        status.notice.code,
        BootstrapNoticeCode::ReadyTimeout,
        "the Runtime answering may be the one the running helper is about to stop"
    );
    assert_eq!(launcher.calls(), 1);
    assert!(launcher.verbs().is_empty());
}

/// The cue replaces this app's own Runtime, on a launch or the user's Try
/// again, and nothing else: every other Runtime is adopted as before.
#[tokio::test(start_paused = true)]
async fn the_replace_cue_stops_nothing_but_this_apps_own_runtime_on_a_launch_or_retry() {
    for (launcher, served, trigger, why) in [
        (
            FakeLauncher::bundled(),
            Served::Ready(Some(bundle_id())),
            Recovery,
            "a shell recovering by itself never replaces a Runtime",
        ),
        (
            FakeLauncher::bundled(),
            Served::Ready(None),
            Launch,
            "a user-managed Avibe is never this app's to replace",
        ),
        (
            FakeLauncher::working(),
            Served::Ready(Some(predecessor())),
            Launch,
            "a shell without a Runtime identity owns no Runtime",
        ),
    ] {
        launcher.ask_to_replace_runtime();
        let host = runtime_host(FakeProbe::serving([served]), launcher.clone(), fast_settings());

        let status = boot(&host, trigger).await;

        assert_eq!(status.phase, BootstrapPhase::Ready, "{why}");
        assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted, "{why}");
        assert_eq!(launcher.calls(), 0, "{why}");
        assert!(launcher.verbs().is_empty(), "{why}");
    }
}

#[tokio::test(start_paused = true)]
async fn launch_and_retry_ask_this_apps_start_to_hand_over_a_desktop_predecessor() {
    for trigger in [Launch, Retry] {
        for predecessor_state in [Served::Ready(Some(predecessor())), Served::UiMismatch(predecessor())] {
            let launcher = FakeLauncher::bundled();
            let host = runtime_host(
                FakeProbe::serving([predecessor_state, Served::Starting, Served::Ready(Some(bundle_id()))]),
                launcher.clone(),
                fast_settings(),
            );

            let status = boot(&host, trigger).await;

            assert_eq!(status.phase, BootstrapPhase::Ready, "{trigger:?}");
            assert_eq!(status.notice.code, BootstrapNoticeCode::Ready);
            assert_eq!(
                launcher.handover_requests(),
                [true],
                "`vibe start` replaces the predecessor"
            );
            assert!(launcher.verbs().is_empty(), "the host itself never stops a predecessor");
            launcher.wait_for_prunes(1).await;
            assert_eq!(launcher.prunes(), 1);
            assert!(host.has_owned_runtime());
        }
    }
}

#[tokio::test(start_paused = true)]
async fn a_predecessor_still_serving_after_this_apps_start_exited_is_never_stopped() {
    // Found on the first probe, and while polling after `vibe start` settled.
    for script in [
        vec![Served::Ready(Some(predecessor()))],
        vec![Served::Nothing, Served::Ready(Some(predecessor()))],
    ] {
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
        let host = runtime_host(FakeProbe::serving(script), launcher.clone(), fast_settings());

        let status = boot(&host, Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeOwnershipLost);
        assert!(status.retryable);
        assert!(launcher.verbs().is_empty());
        assert_eq!(
            launcher.calls(),
            1,
            "a predecessor that stayed is not a reason to start again"
        );
        assert!(!host.has_owned_runtime());
    }
}

#[tokio::test(start_paused = true)]
async fn a_predecessor_is_never_judged_while_this_apps_start_helper_still_runs() {
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Ready(Some(predecessor()))]),
        launcher.clone(),
        fast_settings(),
    );

    // Found while polling, and again on the Retry's first probe.
    for trigger in [Launch, Retry] {
        let status = boot(&host, trigger).await;

        assert_eq!(status.phase, BootstrapPhase::Failed, "{trigger:?}");
        assert_eq!(status.notice.code, BootstrapNoticeCode::ReadyTimeout);
        assert!(status.retryable);
        assert!(
            launcher.verbs().is_empty(),
            "the running helper may still be replacing the predecessor"
        );
        assert_eq!(launcher.calls(), 1, "a second helper must never overlap the first");
    }
}

#[tokio::test(start_paused = true)]
async fn recovery_never_asks_to_hand_over_a_foreign_runtime() {
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(predecessor()))]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Recovery).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeOwnershipLost);
    assert!(status.retryable, "the user's Try again may hand over");
    assert_eq!(launcher.calls(), 0);
    assert!(launcher.verbs().is_empty());

    // Nothing answered, so recovery starts this app's Runtime, but its `vibe
    // start` may not replace a predecessor it then finds, and declines.
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::HandoverRefused);
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Ready(Some(predecessor()))]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Recovery).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeOwnershipLost);
    assert!(status.retryable);
    assert_eq!(
        launcher.handover_requests(),
        [false],
        "recovery must not let `vibe start` stop another shell's Runtime"
    );
    assert!(launcher.verbs().is_empty());
    assert!(!host.has_owned_runtime());
}

#[tokio::test(start_paused = true)]
async fn a_start_that_did_not_replace_its_predecessor_fails_closed_by_its_exit() {
    for (exit, notice) in [
        (LaunchExit::HandoverRefused, BootstrapNoticeCode::RuntimeOwnershipLost),
        (LaunchExit::HandoverFailed, BootstrapNoticeCode::RuntimeStopFailed),
        (LaunchExit::Failed, BootstrapNoticeCode::LauncherExited),
    ] {
        let launcher = FakeLauncher::bundled_exiting(exit);
        let host = runtime_host(
            FakeProbe::serving([Served::Ready(Some(predecessor()))]),
            launcher.clone(),
            fast_settings(),
        );

        let status = boot(&host, Launch).await;

        assert_eq!(status.phase, BootstrapPhase::Failed, "{exit:?}");
        assert_eq!(status.notice.code, notice, "{exit:?}");
        assert!(status.retryable);
        assert_eq!(launcher.handover_requests(), [true]);
        assert!(launcher.verbs().is_empty(), "{exit:?}");
        assert!(!host.has_launched(), "{exit:?} releases the retry slot");
    }
}

#[tokio::test(start_paused = true)]
async fn a_retry_that_finds_a_failed_start_reports_it_and_leaves_the_predecessor_alone() {
    // The helper's non-zero exit landed after the first run timed out.
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Ready(Some(predecessor()))]),
        launcher.clone(),
        immediate_timeout_settings(),
    );
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::ReadyTimeout);
    assert!(host.has_launched());

    let status = boot(&host, Retry).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(status.notice.code, BootstrapNoticeCode::LauncherExited);
    assert!(
        launcher.verbs().is_empty(),
        "a predecessor is never stopped on the way to a failure"
    );
    assert_eq!(launcher.calls(), 1);
}

#[tokio::test(start_paused = true)]
async fn a_shell_without_a_runtime_identity_adopts_a_desktop_runtime_it_can_never_stop() {
    let launcher = FakeLauncher::working();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(predecessor()))]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Ready);
    assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);
    assert!(!host.has_owned_runtime());
    assert_eq!(
        host.stop_owned_runtime().await,
        CliOutcome::Refused {
            reason: "not_owned".to_owned()
        }
    );
    assert!(launcher.verbs().is_empty());
    assert_eq!(launcher.calls(), 0);
}

#[tokio::test(start_paused = true)]
async fn an_absent_runtime_is_started_and_adopted_once_it_answers() {
    let probe = FakeProbe::healthy_from(3);
    let launcher = FakeLauncher::working();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());
    let recorder = Recorder::default();

    let status = host.bootstrap(&recorder, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Ready);
    assert_eq!(launcher.calls(), 1, "exactly one Runtime is started");
    assert!(host.has_launched());
    assert_eq!(
        recorder.phases(),
        vec![
            BootstrapPhase::Probing,
            BootstrapPhase::Probing,
            BootstrapPhase::Starting,
            BootstrapPhase::Starting,
            BootstrapPhase::Ready,
        ]
    );
}

#[tokio::test(start_paused = true)]
async fn a_helper_adopts_untagged_readiness_after_launch_without_handover_pruning_or_removal() {
    // The first probe misses, so the bundled helper is started and exits. The
    // next probe is an external Controller without a desktop identity.
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Ready(None)]),
        launcher.clone(),
        fast_settings(),
    );

    let status = boot(&host, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Ready);
    assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(launcher.calls(), 1);
    assert_eq!(launcher.prunes(), 0);
    assert!(!host.has_owned_runtime());

    // The helper may have created the UI from the private tree even though the
    // adopted Controller is external, so its files are kept.
    assert_eq!(host.remove_private_runtime(Some(&origin())).await, RemovalOutcome::Kept);
    assert!(launcher.verbs().is_empty());
}

#[tokio::test(start_paused = true)]
async fn the_monitor_serves_only_the_adopted_presence_and_rereads_the_owner_on_every_probe() {
    // Another shell's Runtime replaced this app's: serving ends, and so does
    // the authority to stop anything.
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([
            Served::Ready(Some(bundle_id())),
            Served::Ready(Some(bundle_id())),
            Served::Ready(Some(predecessor())),
        ]),
        launcher.clone(),
        fast_settings(),
    );
    boot(&host, Launch).await;
    assert!(host.is_serving(&origin()).await);
    assert!(host.has_owned_runtime());
    assert!(!host.is_serving(&origin()).await);
    assert!(!host.has_owned_runtime());
    assert_eq!(
        host.stop_owned_runtime().await,
        CliOutcome::Refused {
            reason: "not_owned".to_owned()
        }
    );
    assert!(launcher.verbs().is_empty());

    // A probe that proves nothing is not a change of hands.
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([
            Served::Ready(Some(bundle_id())),
            Served::Starting,
            Served::Ready(Some(bundle_id())),
        ]),
        launcher.clone(),
        fast_settings(),
    );
    boot(&host, Launch).await;
    assert!(!host.is_serving(&origin()).await);
    assert!(host.has_owned_runtime());
    assert_eq!(host.stop_owned_runtime().await, CliOutcome::Completed);
    assert_eq!(launcher.stops(), [bundle_id()]);
}

#[tokio::test(start_paused = true)]
async fn a_monitor_probe_overtaken_by_a_new_run_or_a_stop_never_rewrites_ownership() {
    // Window recreation: the monitor's probe found nothing, and a new run
    // adopted this app's Runtime before that answer landed.
    let launcher = FakeLauncher::bundled();
    let probe = HeldProbe::holding(
        1,
        [
            Served::Ready(Some(bundle_id())),
            Served::Nothing,
            Served::Ready(Some(bundle_id())),
        ],
    );
    let host = Arc::new(RuntimeHost::new(probe.clone(), launcher.clone(), fast_settings()));
    boot(&host, Launch).await;
    let monitor = tokio::spawn({
        let host = host.clone();
        async move { host.is_serving(&origin()).await }
    });
    probe.in_flight.notified().await;
    assert_eq!(boot(&host, Recovery).await.notice.code, BootstrapNoticeCode::Adopted);
    probe.release.notify_one();
    monitor.await.expect("monitor probe");
    assert!(
        host.has_owned_runtime(),
        "a stale Absent must not revoke the new run's stop authority"
    );

    // Stop: the monitor's probe found this app's Runtime serving, and the stop
    // completed before that answer landed.
    let launcher = FakeLauncher::bundled();
    let probe = HeldProbe::holding(1, [Served::Ready(Some(bundle_id()))]);
    let host = Arc::new(RuntimeHost::new(probe.clone(), launcher.clone(), fast_settings()));
    boot(&host, Launch).await;
    let monitor = tokio::spawn({
        let host = host.clone();
        async move { host.is_serving(&origin()).await }
    });
    probe.in_flight.notified().await;
    assert_eq!(host.stop_owned_runtime().await, CliOutcome::Completed);
    probe.release.notify_one();
    monitor.await.expect("monitor probe");
    assert!(
        !host.has_owned_runtime(),
        "a stale Mine must not restore stop authority over a stopped Runtime"
    );
    // Nor the evidence that a Runtime may still live: with no origin to ask,
    // uninstall leaves the choice to the user instead of keeping every file.
    launcher.stop_resolving();
    assert_eq!(host.remove_private_runtime(None).await, RemovalOutcome::Unverified);
    assert_eq!(launcher.stops(), [bundle_id()]);
}

#[tokio::test(start_paused = true)]
async fn a_host_without_an_adoption_is_never_serving() {
    let host = runtime_host(FakeProbe::healthy_from(1), FakeLauncher::working(), fast_settings());
    assert!(!host.is_serving(&origin()).await);
}

#[tokio::test(start_paused = true)]
async fn stop_reaches_only_this_apps_runtime_and_takes_its_tunnel_down() {
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
        launcher.clone(),
        fast_settings(),
    );
    boot(&host, Launch).await;

    assert_eq!(host.stop_owned_runtime().await, CliOutcome::Completed);
    assert_eq!(launcher.stops(), [bundle_id()]);
    assert!(!host.has_owned_runtime());
    assert_eq!(
        host.stop_owned_runtime().await,
        CliOutcome::Refused {
            reason: "not_owned".to_owned()
        },
        "a stopped Runtime is not stopped again"
    );
    assert_eq!(launcher.stops().len(), 1);

    for served in [Served::Ready(None), Served::Nothing, Served::Starting] {
        let launcher = FakeLauncher::bundled();
        let host = runtime_host(
            FakeProbe::serving([served]),
            launcher.clone(),
            immediate_timeout_settings(),
        );
        boot(&host, Launch).await;
        assert!(!host.has_owned_runtime());
        assert_eq!(
            host.stop_owned_runtime().await,
            CliOutcome::Refused {
                reason: "not_owned".to_owned()
            }
        );
        assert!(launcher.stops().is_empty());
    }
}

#[tokio::test(start_paused = true)]
async fn a_refused_stop_revokes_authority_and_an_unfinished_one_keeps_it() {
    let refused = CliOutcome::Refused {
        reason: "runtime_id_mismatch".to_owned(),
    };
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
        launcher.clone(),
        fast_settings(),
    );
    boot(&host, Launch).await;
    launcher.answer_stop(refused.clone());
    assert_eq!(host.stop_owned_runtime().await, refused);
    assert!(!host.has_owned_runtime());
    assert_eq!(
        host.stop_owned_runtime().await,
        CliOutcome::Refused {
            reason: "not_owned".to_owned()
        }
    );
    assert_eq!(launcher.stops().len(), 1);
    // A refusal does not prove this app's Runtime gone, so uninstall without
    // an origin to ask keeps the files.
    launcher.stop_resolving();
    assert_eq!(host.remove_private_runtime(None).await, RemovalOutcome::Kept);
    assert_eq!(launcher.stops().len(), 1);

    for unfinished in [
        CliOutcome::Failed {
            part: "service".to_owned(),
        },
        CliOutcome::Unrunnable,
    ] {
        let launcher = FakeLauncher::bundled();
        let host = runtime_host(
            FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
            launcher.clone(),
            fast_settings(),
        );
        boot(&host, Launch).await;
        launcher.answer_stop(unfinished.clone());
        assert_eq!(host.stop_owned_runtime().await, unfinished);
        assert!(host.has_owned_runtime(), "{unfinished:?} keeps the Runtime stoppable");
        launcher.answer_stop(CliOutcome::Completed);
        assert_eq!(host.stop_owned_runtime().await, CliOutcome::Completed);
        assert_eq!(launcher.stops(), [bundle_id(), bundle_id()]);
    }
}

#[tokio::test(start_paused = true)]
async fn neither_stop_nor_uninstall_overlaps_a_launch_that_is_still_running() {
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Ready(Some(bundle_id()))]),
        launcher.clone(),
        fast_settings(),
    );
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Ready);
    assert!(host.has_launched() && host.has_owned_runtime());

    assert_eq!(
        host.stop_owned_runtime().await,
        CliOutcome::Failed {
            part: "launch_pending".to_owned()
        }
    );
    assert_eq!(host.remove_private_runtime(Some(&origin())).await, RemovalOutcome::Kept);
    assert!(launcher.verbs().is_empty());
}

#[tokio::test(start_paused = true)]
async fn uninstall_stops_this_apps_runtime_then_removes_backends_then_its_files() {
    for served in [
        Served::Ready(Some(bundle_id())),
        Served::UiMismatch(bundle_id()),
        Served::Nothing,
    ] {
        let launcher = FakeLauncher::bundled();
        let host = runtime_host(FakeProbe::serving([served]), launcher.clone(), fast_settings());

        assert_eq!(
            host.remove_private_runtime(Some(&origin())).await,
            RemovalOutcome::Removed
        );
        assert_eq!(
            launcher.verbs(),
            [
                Verb::Stop {
                    runtime_id: bundle_id()
                },
                Verb::RemoveBackends,
                Verb::RemoveFiles,
            ]
        );
        assert_eq!(launcher.calls(), 0, "uninstall never starts a Runtime");
    }
}

#[tokio::test(start_paused = true)]
async fn uninstall_keeps_every_file_while_another_runtime_may_use_them() {
    for served in [
        Served::Ready(Some(predecessor())),
        Served::UiMismatch(predecessor()),
        Served::Ready(None),
        Served::Starting,
    ] {
        let launcher = FakeLauncher::bundled();
        let host = runtime_host(FakeProbe::serving([served]), launcher.clone(), fast_settings());

        assert_eq!(host.remove_private_runtime(Some(&origin())).await, RemovalOutcome::Kept);
        assert_eq!(
            host.remove_unverified_private_runtime(Some(&origin())).await,
            RemovalOutcome::Kept,
            "Delete anyway is never offered past a Runtime that answers"
        );
        assert!(launcher.verbs().is_empty(), "nothing is stopped or deleted");
    }
}

#[tokio::test(start_paused = true)]
async fn uninstall_keeps_every_file_when_this_apps_runtime_does_not_confirm_its_stop() {
    for (served, stop, removal) in [
        (
            Served::Ready(Some(bundle_id())),
            CliOutcome::Refused {
                reason: "runtime_id_mismatch".to_owned(),
            },
            RemovalOutcome::Kept,
        ),
        (
            Served::Ready(Some(bundle_id())),
            CliOutcome::Failed {
                part: "service".to_owned(),
            },
            RemovalOutcome::Kept,
        ),
        (
            Served::Ready(Some(bundle_id())),
            CliOutcome::Unrunnable,
            RemovalOutcome::Kept,
        ),
        (Served::Nothing, CliOutcome::Unrunnable, RemovalOutcome::Unverified),
        (
            Served::Nothing,
            CliOutcome::Failed {
                part: "remote_access".to_owned(),
            },
            RemovalOutcome::Kept,
        ),
    ] {
        let launcher = FakeLauncher::bundled();
        launcher.answer_stop(stop.clone());
        let host = runtime_host(FakeProbe::serving([served]), launcher.clone(), fast_settings());

        assert_eq!(host.remove_private_runtime(Some(&origin())).await, removal, "{stop:?}");
        assert_eq!(
            launcher.verbs(),
            [Verb::Stop {
                runtime_id: bundle_id()
            }],
            "{stop:?} deletes nothing"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn uninstall_deletes_the_bundle_only_after_every_backend_install_was_claimed() {
    for (backends, removal) in [
        (
            CliOutcome::Refused {
                reason: "install_locked".to_owned(),
            },
            RemovalOutcome::Kept,
        ),
        (
            CliOutcome::Failed {
                part: "backend_removal_failed".to_owned(),
            },
            RemovalOutcome::Failed,
        ),
        (CliOutcome::Unrunnable, RemovalOutcome::Unverified),
    ] {
        let launcher = FakeLauncher::bundled();
        launcher.answer_remove_backends(backends.clone());
        let host = runtime_host(
            FakeProbe::serving([Served::Ready(Some(bundle_id())), Served::Nothing]),
            launcher.clone(),
            fast_settings(),
        );

        assert_eq!(
            host.remove_private_runtime(Some(&origin())).await,
            removal,
            "{backends:?}"
        );
        assert_eq!(
            launcher.verbs(),
            [
                Verb::Stop {
                    runtime_id: bundle_id()
                },
                Verb::RemoveBackends,
            ],
            "{backends:?} keeps the bundle"
        );
        assert!(!host.has_owned_runtime(), "the stopped Runtime is no longer stoppable");
    }
}

#[tokio::test(start_paused = true)]
async fn delete_anyway_rechecks_the_origin_and_deletes_only_while_nothing_answers() {
    let launcher = FakeLauncher::bundled();
    launcher.answer_stop(CliOutcome::Unrunnable);
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Nothing, Served::Ready(None)]),
        launcher.clone(),
        fast_settings(),
    );
    assert_eq!(
        host.remove_private_runtime(Some(&origin())).await,
        RemovalOutcome::Unverified
    );
    assert_eq!(
        host.remove_unverified_private_runtime(Some(&origin())).await,
        RemovalOutcome::Removed
    );
    assert_eq!(
        host.remove_unverified_private_runtime(Some(&origin())).await,
        RemovalOutcome::Kept,
        "a Runtime that answers again keeps the files"
    );
    assert_eq!(
        launcher.verbs(),
        [
            Verb::Stop {
                runtime_id: bundle_id()
            },
            Verb::RemoveUnverifiedFiles,
        ]
    );
}

#[tokio::test(start_paused = true)]
async fn uninstall_without_an_origin_keeps_the_files_while_a_launched_runtime_may_live() {
    // A never-launched shell whose bundle cannot run has nothing that could
    // still be installing, so only the user's choice is left.
    let launcher = FakeLauncher::bundled();
    launcher.stop_resolving();
    let host = runtime_host(
        FakeProbe::never_healthy(),
        launcher.clone(),
        immediate_timeout_settings(),
    );
    assert_eq!(host.remove_private_runtime(None).await, RemovalOutcome::Unverified);
    assert!(launcher.verbs().is_empty());

    // Once this shell has spawned a helper, a Runtime may be alive whatever the
    // helper reported, so without an origin to ask every file is kept.
    for exit in [LaunchExit::Started, LaunchExit::Failed] {
        let launcher = FakeLauncher::bundled_exiting(exit);
        let host = runtime_host(
            FakeProbe::never_healthy(),
            launcher.clone(),
            immediate_timeout_settings(),
        );
        boot(&host, Launch).await;
        boot(&host, Retry).await;
        assert!(!host.has_launched(), "{exit:?} released the retry slot");
        launcher.stop_resolving();
        assert_eq!(
            host.remove_private_runtime(None).await,
            RemovalOutcome::Kept,
            "{exit:?}"
        );
        assert_eq!(
            host.remove_unverified_private_runtime(None).await,
            RemovalOutcome::Kept,
            "{exit:?}"
        );
        assert!(launcher.verbs().is_empty(), "{exit:?}");
    }
}

#[tokio::test]
async fn uninstall_of_an_installed_runtime_changes_nothing() {
    let launcher = FakeLauncher::working();
    let host = runtime_host(FakeProbe::serving([Served::Nothing]), launcher.clone(), fast_settings());
    assert_eq!(
        host.remove_private_runtime(Some(&origin())).await,
        RemovalOutcome::NotPrivate
    );
    assert_eq!(
        host.remove_unverified_private_runtime(Some(&origin())).await,
        RemovalOutcome::NotPrivate
    );
    assert!(launcher.verbs().is_empty());
}

/// A bundle that cannot be prepared cannot run its CLI to prove its installs
/// stopped. The real bundled host keeps every file until the user chooses to
/// delete them anyway, and never touches anything outside its own roots.
#[tokio::test]
async fn a_broken_bundle_keeps_its_files_until_the_user_deletes_them_anyway() {
    let root = temp_root("broken-bundle");
    let installs = root.join("runtime");
    let backends = root.join("backends");
    std::fs::create_dir_all(installs.join("1.0.0")).unwrap();
    std::fs::create_dir_all(backends.join("opencode")).unwrap();
    std::fs::write(installs.join("1.0.0").join("python"), b"runtime bytes").unwrap();
    std::fs::write(backends.join("opencode").join("bin"), b"backend bytes").unwrap();
    std::fs::write(root.join("unrelated"), b"unrelated state").unwrap();
    let host = bundled_runtime_host(
        root.join("missing-bundle"),
        installs.clone(),
        backends.clone(),
        BootstrapLog::disabled(),
    )
    .expect("the bundled host builds");

    assert_eq!(host.remove_private_runtime(None).await, RemovalOutcome::Unverified);
    assert!(installs.join("1.0.0").join("python").exists());
    assert!(backends.join("opencode").join("bin").exists());

    assert_eq!(
        host.remove_unverified_private_runtime(None).await,
        RemovalOutcome::Removed
    );
    assert!(!installs.exists() && !backends.exists());
    assert_eq!(std::fs::read(root.join("unrelated")).unwrap(), b"unrelated state");
    std::fs::remove_dir_all(root).unwrap();
}

fn temp_root(label: &str) -> PathBuf {
    let unique = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock after epoch")
        .as_nanos();
    let root = std::env::temp_dir().join(format!("avibe-host-{label}-{}-{unique}", std::process::id()));
    std::fs::create_dir_all(&root).unwrap();
    root
}

#[tokio::test(start_paused = true)]
async fn the_shell_learns_of_readiness_only_after_the_runtime_answers() {
    let probe = FakeProbe::healthy_from(4);
    let launcher = FakeLauncher::working();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());
    let recorder = Recorder::default();

    let status = host.bootstrap(&recorder, Launch).await;
    let statuses = recorder.statuses();

    // Ready is emitted once, last, and only on the probe call that succeeded.
    assert_eq!(statuses.iter().filter(|s| s.phase == BootstrapPhase::Ready).count(), 1);
    assert_eq!(statuses.last().map(|s| s.phase), Some(BootstrapPhase::Ready));
    assert_eq!(status.attempt as usize, probe.calls());
    assert!(status.phase.is_terminal());
    assert_eq!(
        Some(&status),
        statuses.last(),
        "the returned status is the published one"
    );
}

#[tokio::test(start_paused = true)]
async fn a_runtime_that_never_answers_fails_with_a_retryable_timeout() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());
    let recorder = Recorder::default();

    let status = host.bootstrap(&recorder, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable, "a slow machine deserves another try");
    assert_eq!(status.notice.code, BootstrapNoticeCode::ReadyTimeout);
    assert_eq!(status.notice.seconds, Some(2));
    assert!(status.attempt > 1, "the wait is polled, not a single shot");
    assert_eq!(launcher.calls(), 1);
    assert!(launcher.verbs().is_empty(), "an unprovable Runtime is never stopped");
    assert!(
        !recorder.phases().contains(&BootstrapPhase::Ready),
        "a timed-out run must never report readiness"
    );
}

#[tokio::test(start_paused = true)]
async fn retrying_after_a_timeout_never_starts_a_second_runtime() {
    // Call 6 is the retry's first probe; the Runtime answers on call 7, after the
    // first run has already given up.
    let probe = FakeProbe::healthy_from(7);
    let launcher = FakeLauncher::working();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());

    let first = boot(&host, Launch).await;
    assert_eq!(first.phase, BootstrapPhase::Failed);
    assert_eq!(launcher.calls(), 1);

    let recorder = Recorder::default();
    let second = host.bootstrap(&recorder, Retry).await;

    assert_eq!(second.phase, BootstrapPhase::Ready);
    assert_eq!(
        launcher.calls(),
        1,
        "the retry must adopt the Runtime it already started"
    );
    assert!(
        recorder.phases().contains(&BootstrapPhase::Starting),
        "the retry still waits on the Runtime it started earlier"
    );
}

#[tokio::test(start_paused = true)]
async fn a_launcher_failure_observed_after_timeout_is_rechecked_on_retry() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::dying();
    let host = runtime_host(probe, launcher.clone(), immediate_timeout_settings());

    // The zero-length budget expires before the polling loop can inspect the
    // watch, matching a real launcher whose non-zero exit lands just after a
    // normal timeout.
    let first = boot(&host, Launch).await;
    assert_eq!(first.phase, BootstrapPhase::Failed);
    assert_eq!(first.notice.code, BootstrapNoticeCode::ReadyTimeout);
    assert_eq!(first.notice.seconds, Some(0));
    assert!(host.has_launched(), "the timed-out launch watch must be retained");
    assert_eq!(launcher.calls(), 1);

    let second = boot(&host, Retry).await;
    assert_eq!(second.phase, BootstrapPhase::Failed);
    assert_eq!(second.notice.code, BootstrapNoticeCode::LauncherExited);
    assert!(
        !host.has_launched(),
        "a retained non-zero exit must release the launch slot"
    );
    assert_eq!(
        launcher.calls(),
        1,
        "observing the failed launch must not start a replacement in the same retry"
    );

    let third = boot(&host, Retry).await;
    assert_eq!(third.phase, BootstrapPhase::Failed);
    assert_eq!(launcher.calls(), 2, "the next retry may start the Runtime again");
}

#[tokio::test(start_paused = true)]
async fn a_long_running_launcher_is_retained_across_repeated_timeouts() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::working();
    let host = runtime_host(probe, launcher.clone(), immediate_timeout_settings());

    let first = boot(&host, Launch).await;
    let second = boot(&host, Retry).await;

    assert_eq!(first.phase, BootstrapPhase::Failed);
    assert_eq!(second.phase, BootstrapPhase::Failed);
    assert!(first.retryable && second.retryable);
    assert!(host.has_launched());
    assert_eq!(
        launcher.calls(),
        1,
        "an unresolved launcher watch remains the same launch across retries"
    );
}

#[tokio::test(start_paused = true)]
async fn a_zero_exit_launch_without_readiness_can_be_retried() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::zero_exit_without_runtime();
    let host = runtime_host(probe, launcher.clone(), immediate_timeout_settings());

    let first = boot(&host, Launch).await;
    assert_eq!(first.phase, BootstrapPhase::Failed);
    assert_eq!(first.notice.code, BootstrapNoticeCode::ReadyTimeout);
    assert!(
        !host.has_launched(),
        "a completed zero-exit helper must not block a retry after readiness timed out"
    );
    assert_eq!(launcher.calls(), 1);

    let second = boot(&host, Retry).await;
    assert_eq!(second.phase, BootstrapPhase::Failed);
    assert_eq!(
        launcher.calls(),
        2,
        "Retry may re-run the idempotent start command once the prior helper completed"
    );
}

#[tokio::test]
async fn readiness_loss_keeps_a_pending_helper_deduplicated() {
    let launcher = FakeLauncher::working();
    let host = runtime_host(
        FakeProbe::never_healthy(),
        launcher.clone(),
        immediate_timeout_settings(),
    );

    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::ReadyTimeout);
    assert!(host.has_launched(), "the timeout retains the pending helper");
    host.release_after_readiness_loss();

    assert!(
        host.has_launched(),
        "a pending helper remains the single recovery owner"
    );
    assert_eq!(launcher.calls(), 1);
}

#[tokio::test(start_paused = true)]
async fn concurrent_bootstraps_start_at_most_one_runtime() {
    let probe = FakeProbe::healthy_from(3);
    let launcher = FakeLauncher::working();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());

    let (left, right) = (Recorder::default(), Recorder::default());
    let (first, second) = tokio::join!(host.bootstrap(&left, Launch), host.bootstrap(&right, Launch));

    // The newer run owns admission. An older in-flight probe must not publish
    // Ready after that run has replaced its epoch, even for the same endpoint.
    assert_eq!(first.phase, BootstrapPhase::Failed);
    assert_eq!(second.phase, BootstrapPhase::Ready);
    assert_eq!(launcher.calls(), 1, "two racing runs must not start two Runtimes");
    assert_eq!(
        launcher.prepares(),
        1,
        "two racing runs must not ask the login shell twice"
    );
}

#[tokio::test(start_paused = true)]
async fn a_missing_executable_fails_retryably_and_the_next_attempt_may_start_one() {
    let probe = FakeProbe::healthy_from(3);
    let launcher = FakeLauncher::failing_first(1);
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());

    let first = boot(&host, Launch).await;
    assert_eq!(first.phase, BootstrapPhase::Failed);
    assert!(first.retryable);
    assert_eq!(launcher.calls(), 1);
    assert!(
        !host.has_launched(),
        "a launch that failed did not start anything, so it must not block the retry"
    );

    let second = boot(&host, Retry).await;
    assert_eq!(second.phase, BootstrapPhase::Ready);
    assert_eq!(launcher.calls(), 2, "the retry is allowed to start the Runtime");
    assert!(host.has_launched());
}

/// An installed `vibe` too old for the shell's arguments spawns fine, rejects an
/// argument, and exits without starting anything. The rest of the ready timeout
/// would then be spent polling an address that will never answer.
#[tokio::test(start_paused = true)]
async fn a_launcher_that_exits_without_starting_anything_gives_up_early() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::dying();
    let host = runtime_host(probe.clone(), launcher.clone(), fast_settings());
    let recorder = Recorder::default();

    let started = tokio::time::Instant::now();
    let status = host.bootstrap(&recorder, Launch).await;
    let waited = started.elapsed();

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable, "updating the Runtime makes the next attempt viable");
    assert_eq!(status.notice.code, BootstrapNoticeCode::LauncherExited);
    assert!(
        waited < fast_settings().ready_timeout,
        "waited {waited:?}, which is the full timeout this abort exists to avoid"
    );
    assert!(!recorder.phases().contains(&BootstrapPhase::Ready));

    // Nothing is running, so the retry has to be allowed to start one.
    assert!(!host.has_launched());
    assert_eq!(boot(&host, Retry).await.phase, BootstrapPhase::Failed);
    assert_eq!(launcher.calls(), 2, "the retry starts a Runtime again");
}

#[tokio::test(start_paused = true)]
async fn a_non_loopback_origin_fails_immediately_and_is_not_retryable() {
    let probe = FakeProbe::healthy_from(1);
    let launcher = FakeLauncher::working();
    let settings = RuntimeHostSettings {
        origin_override: Some("http://avibe.example.com:5123".to_owned()),
        ..fast_settings()
    };
    let host = runtime_host(probe.clone(), launcher.clone(), settings);
    let recorder = Recorder::default();

    let status = host.bootstrap(&recorder, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(!status.retryable, "retrying cannot make a remote origin acceptable");
    assert_eq!(status.attempt, 0);
    assert_eq!(probe.calls(), 0, "a rejected origin is never contacted");
    assert_eq!(launcher.calls(), 0);
    assert_eq!(recorder.phases(), vec![BootstrapPhase::Probing, BootstrapPhase::Failed]);
    // The rejected value is unvalidated input on its way to a WebView, so it is
    // dropped and represented only by a typed notice.
    assert!(status.origin.is_empty(), "got {:?}", status.origin);
    assert_eq!(status.notice.code, BootstrapNoticeCode::InvalidOrigin);
}

#[tokio::test(start_paused = true)]
async fn an_override_origin_is_adopted_only_and_never_starts_the_default_runtime() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::working();
    let settings = RuntimeHostSettings {
        origin_override: Some(TEST_ORIGIN.to_owned()),
        ..fast_settings()
    };
    let host = runtime_host(probe.clone(), launcher.clone(), settings);
    let recorder = Recorder::default();

    let status = host.bootstrap(&recorder, Launch).await;

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable);
    assert_eq!(status.origin, TEST_ORIGIN);
    assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeNotFound);
    assert_eq!(probe.calls(), 1, "the override origin is probed directly");
    assert_eq!(launcher.calls(), 0, "override mode must not launch the default Runtime");
    assert_eq!(
        recorder.phases(),
        vec![BootstrapPhase::Probing, BootstrapPhase::Probing, BootstrapPhase::Failed]
    );
}

#[tokio::test(start_paused = true)]
async fn the_production_wait_is_bounded() {
    let probe = FakeProbe::never_healthy();
    let launcher = FakeLauncher::working();
    let host = runtime_host(probe.clone(), launcher.clone(), RuntimeHostSettings::default());

    let started = tokio::time::Instant::now();
    let status = boot(&host, Launch).await;
    let waited = started.elapsed();

    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable);
    let budget = RuntimeHostSettings::default().ready_timeout;
    assert!(waited >= budget, "waited {waited:?}, expected at least {budget:?}");
    assert!(
        waited < budget + Duration::from_secs(5),
        "waited {waited:?}, which overruns the bound"
    );
}

/// After adopting an externally managed Runtime (`Presence::Unmanaged`),
/// automatic recovery must never spawn this app's private Runtime: it only
/// reconnect-polls across Absent/Unknown/Migrating gaps (honouring the
/// migration pause) and re-adopts once the external Runtime returns.
#[tokio::test(start_paused = true)]
async fn recovery_after_adopting_external_runtime_reconnects_without_spawning() {
    for gap in [
        vec![Served::Nothing, Served::Nothing],
        vec![Served::Starting, Served::Starting],
        vec![Served::Nothing, Served::Starting, Served::Migrating],
    ] {
        let mut script = vec![Served::Ready(None)];
        script.extend(gap.clone());
        script.push(Served::Ready(None));

        let launcher = FakeLauncher::bundled();
        let host = runtime_host(FakeProbe::serving(script), launcher.clone(), fast_settings());

        let initial = boot(&host, Launch).await;
        assert_eq!(initial.phase, BootstrapPhase::Ready);
        assert_eq!(initial.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(launcher.calls(), 0);
        assert!(!host.has_owned_runtime());

        host.release_after_readiness_loss();
        let recorder = Recorder::default();
        let recovered = host.bootstrap(&recorder, Recovery).await;

        assert_eq!(recovered.phase, BootstrapPhase::Ready);
        assert_eq!(recovered.notice.code, BootstrapNoticeCode::Adopted);
        assert_eq!(launcher.calls(), 0, "external recovery must never spawn");
        assert_eq!(launcher.prepares(), 0, "external recovery must never prepare a launch");
        assert!(!host.has_launched());
        assert!(!host.has_owned_runtime());
        let codes: Vec<BootstrapNoticeCode> = recorder.statuses().into_iter().map(|s| s.notice.code).collect();
        assert!(
            !codes.contains(&BootstrapNoticeCode::Starting),
            "reconnect-only recovery must not claim it is starting a Runtime: {codes:?}"
        );
        if gap.iter().any(|s| matches!(s, Served::Migrating)) {
            assert!(
                codes.contains(&BootstrapNoticeCode::DatabaseMigrating),
                "migrating pause must be published during external recovery: {codes:?}"
            );
        }
    }

    // A migration gap longer than the ordinary ready timeout keeps polling
    // under ReadyBudget's migrating pause and adopts when Unmanaged returns.
    struct TimedExternalProbe {
        phase: Mutex<Option<tokio::time::Instant>>,
        migrating_for: Duration,
    }
    #[async_trait]
    impl HealthProbe for TimedExternalProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            let mut started = self.phase.lock().expect("probe clock");
            match *started {
                None => {
                    *started = Some(tokio::time::Instant::now());
                    Presence::Unmanaged
                }
                Some(since) if since.elapsed() < self.migrating_for => Presence::Migrating,
                Some(_) => Presence::Unmanaged,
            }
        }
    }

    let launcher = FakeLauncher::bundled();
    let settings = fast_settings();
    let migrating_for = settings.ready_timeout + Duration::from_secs(5);
    let probe = Arc::new(TimedExternalProbe {
        phase: Mutex::new(None),
        migrating_for,
    });
    let host = RuntimeHost::new(probe, launcher.clone(), settings);

    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();
    let started = tokio::time::Instant::now();
    let recorder = Recorder::default();
    let recovered = host.bootstrap(&recorder, Recovery).await;

    assert_eq!(recovered.phase, BootstrapPhase::Ready);
    assert_eq!(recovered.notice.code, BootstrapNoticeCode::Adopted);
    assert!(started.elapsed() >= migrating_for);
    assert_eq!(launcher.calls(), 0);
    assert!(recorder
        .statuses()
        .iter()
        .any(|s| s.notice.code == BootstrapNoticeCode::DatabaseMigrating));
}

/// When an adopted external Runtime stays away past the readiness budget (or
/// past the migration ceiling, or is replaced by a desktop-managed Runtime),
/// automatic recovery fails closed with a retryable status and never spawns.
#[tokio::test(start_paused = true)]
async fn recovery_after_adopting_external_runtime_fails_closed_without_spawning() {
    for outage in [Served::Nothing, Served::Starting] {
        let launcher = FakeLauncher::bundled();
        let settings = fast_settings();
        let host = runtime_host(
            FakeProbe::serving([Served::Ready(None), outage]),
            launcher.clone(),
            settings.clone(),
        );

        assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
        host.release_after_readiness_loss();

        let started = tokio::time::Instant::now();
        let first = host.bootstrap(&Recorder::default(), Recovery).await;
        assert_eq!(first.phase, BootstrapPhase::Failed);
        assert!(first.retryable);
        assert_eq!(first.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
        assert_eq!(first.notice.seconds, None);
        assert!(first.attempt > 1);
        assert_eq!(started.elapsed(), settings.ready_timeout);
        assert_eq!(launcher.calls(), 0, "outage recovery must never spawn");
        assert_eq!(launcher.prepares(), 0);

        // The external adoption fence survives begin_run() across failed recoveries
        // and Retry alike.
        for trigger in [Recovery, Retry] {
            let next = boot(&host, trigger).await;
            assert_eq!(next.phase, BootstrapPhase::Failed, "{trigger:?}");
            assert!(next.retryable, "{trigger:?}");
            assert_eq!(
                next.notice.code,
                BootstrapNoticeCode::ExternalServiceUnavailable,
                "{trigger:?}"
            );
            assert_eq!(launcher.calls(), 0, "{trigger:?} must never spawn");
        }
    }

    // A migration that outlasts MIGRATION_CEILING fails closed without spawning.
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(None), Served::Migrating]),
        launcher.clone(),
        fast_settings(),
    );
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();
    let started = tokio::time::Instant::now();
    let status = boot(&host, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable);
    assert_eq!(status.notice.code, BootstrapNoticeCode::DatabaseMigrationTimeout);
    assert_eq!(started.elapsed(), avibe_runtime_host::bootstrap::MIGRATION_CEILING);
    assert_eq!(launcher.calls(), 0);

    // If a desktop-managed Runtime (Mine or Foreign) answers during external
    // recovery, recovery adopts only Unmanaged and fails closed without spawning.
    for other in [Served::Ready(Some(bundle_id())), Served::Ready(Some(predecessor()))] {
        for script in [
            vec![Served::Ready(None), other.clone()],
            vec![Served::Ready(None), Served::Nothing, other],
        ] {
            let launcher = FakeLauncher::bundled();
            let host = runtime_host(FakeProbe::serving(script), launcher.clone(), fast_settings());
            assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
            host.release_after_readiness_loss();
            let status = boot(&host, Recovery).await;
            assert_eq!(status.phase, BootstrapPhase::Failed);
            assert!(status.retryable);
            assert_eq!(status.notice.code, BootstrapNoticeCode::RuntimeOwnershipLost);
            assert_eq!(launcher.calls(), 0);
        }
    }

    // An interrupted uninstall (`forget()` after stop when backend removal is
    // refused while the external service is absent) keeps the external fence so
    // post-failure recovery still never spawns Desktop's private Runtime.
    let launcher = FakeLauncher::bundled();
    launcher.answer_remove_backends(CliOutcome::Refused {
        reason: "install_locked".to_owned(),
    });
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(None), Served::Nothing]),
        launcher.clone(),
        fast_settings(),
    );
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(host.remove_private_runtime(Some(&origin())).await, RemovalOutcome::Kept);
    let post_uninstall = boot(&host, Recovery).await;
    assert_eq!(post_uninstall.phase, BootstrapPhase::Failed);
    assert!(post_uninstall.retryable);
    assert_eq!(
        post_uninstall.notice.code,
        BootstrapNoticeCode::ExternalServiceUnavailable
    );
    assert_eq!(launcher.calls(), 0);
}

/// Adopting this app's own Runtime (`Presence::Mine`) leaves automatic recovery
/// unchanged: when the Runtime disappears, Recovery may launch it again.
#[tokio::test(start_paused = true)]
async fn recovery_after_adopting_own_runtime_still_launches_when_absent() {
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let host = runtime_host(
        FakeProbe::serving([
            Served::Ready(Some(bundle_id())),
            Served::Nothing,
            Served::Ready(Some(bundle_id())),
        ]),
        launcher.clone(),
        fast_settings(),
    );

    let initial = boot(&host, Launch).await;
    assert_eq!(initial.phase, BootstrapPhase::Ready);
    assert_eq!(initial.notice.code, BootstrapNoticeCode::Adopted);
    assert!(host.has_owned_runtime());
    assert_eq!(launcher.calls(), 0);

    host.release_after_readiness_loss();
    let recovered = boot(&host, Recovery).await;
    assert_eq!(recovered.phase, BootstrapPhase::Ready);
    assert_eq!(recovered.notice.code, BootstrapNoticeCode::Ready);
    assert!(host.has_owned_runtime());
    assert_eq!(launcher.calls(), 1);
    assert_eq!(launcher.handover_requests(), [false]);
}

/// After an external adoption in this app session, Retry also stays
/// reconnect-only (never spawning when down, reconnecting when it returns),
/// while Launch stays unchanged and adopting `Presence::Mine` clears the fence.
#[tokio::test(start_paused = true)]
async fn retry_after_external_adoption_never_spawns_while_launch_and_mine_clear_stay_unchanged() {
    // First-run Launch with an absent service starts the bundled Runtime unchanged.
    let cold_launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let cold_host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Ready(Some(bundle_id()))]),
        cold_launcher.clone(),
        fast_settings(),
    );
    let cold = boot(&cold_host, Launch).await;
    assert_eq!(cold.phase, BootstrapPhase::Ready);
    assert_eq!(cold.notice.code, BootstrapNoticeCode::Ready);
    assert_eq!(cold_launcher.calls(), 1);

    // After adopting external Unmanaged, both Recovery and Retry fail closed
    // with ExternalServiceUnavailable without spawning when the service is
    // down, and reconnect without spawning once Unmanaged returns.
    struct SwitchableProbe {
        current: Mutex<Presence>,
    }
    #[async_trait]
    impl HealthProbe for SwitchableProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            self.current.lock().expect("probe").clone()
        }
    }

    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let probe = Arc::new(SwitchableProbe {
        current: Mutex::new(Presence::Unmanaged),
    });
    let host = RuntimeHost::new(probe.clone(), launcher.clone(), fast_settings());

    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    assert!(!host.has_owned_runtime());
    assert!(host.has_external_adoption());

    // Service stops: passive watcher probe and reattach_external see nothing,
    // publish nothing, and both Recovery and Retry fail closed without spawning.
    *probe.current.lock().expect("probe") = Presence::Absent;
    host.release_after_readiness_loss();
    assert!(!host.is_external_origin_ready(&origin()).await);
    let silent = Recorder::default();
    assert!(host.reattach_external(&silent, &origin()).await.is_none());
    assert!(silent.statuses().is_empty());
    assert_eq!(launcher.calls(), 0);
    assert_eq!(launcher.prepares(), 0);

    for trigger in [Recovery, Retry] {
        let failed = boot(&host, trigger).await;
        assert_eq!(failed.phase, BootstrapPhase::Failed, "{trigger:?}");
        assert!(failed.retryable, "{trigger:?}");
        assert_eq!(
            failed.notice.code,
            BootstrapNoticeCode::ExternalServiceUnavailable,
            "{trigger:?}"
        );
        assert_eq!(launcher.calls(), 0, "{trigger:?} must not spawn");
        assert_eq!(launcher.prepares(), 0, "{trigger:?} must not prepare a launch");
    }

    // Passive watcher ignores desktop-managed presences and only reattaches
    // once Unmanaged returns (never preparing or spawning).
    *probe.current.lock().expect("probe") = Presence::Foreign {
        runtime_id: predecessor(),
        ready: true,
    };
    assert!(!host.is_external_origin_ready(&origin()).await);
    assert!(host.reattach_external(&Recorder::default(), &origin()).await.is_none());
    *probe.current.lock().expect("probe") = Presence::Unmanaged;
    assert!(host.is_external_origin_ready(&origin()).await);
    let reattached = host
        .reattach_external(&Recorder::default(), &origin())
        .await
        .expect("reattach adopts ready Unmanaged");
    assert_eq!(reattached.phase, BootstrapPhase::Ready);
    assert_eq!(reattached.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(launcher.calls(), 0);
    assert_eq!(launcher.prepares(), 0);

    // Retry reconnects cleanly once Unmanaged returns (no spawn).
    let reconnected = boot(&host, Retry).await;
    assert_eq!(reconnected.phase, BootstrapPhase::Ready);
    assert_eq!(reconnected.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(launcher.calls(), 0);
    assert!(!host.has_owned_runtime());

    // Relaunch path (`Launch`) is unchanged: when the service is absent,
    // `Launch` starts Desktop's bundled Runtime; adopting `Mine` clears the
    // external fence so subsequent Recovery and Retry may launch again.
    struct LaunchThenDropProbe {
        launcher: Arc<FakeLauncher>,
        drop_after_launch: AtomicBool,
    }
    #[async_trait]
    impl HealthProbe for LaunchThenDropProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
            let launches = self.launcher.calls();
            if launches == 0 {
                return Presence::Absent;
            }
            if launches == 1 && self.drop_after_launch.load(Ordering::SeqCst) {
                return Presence::Absent;
            }
            let id = bundle_id();
            if expected == Some(id.as_str()) {
                Presence::Mine { ready: true }
            } else {
                Presence::Foreign {
                    runtime_id: id,
                    ready: true,
                }
            }
        }
    }

    let relaunch_launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let relaunch_probe = Arc::new(LaunchThenDropProbe {
        launcher: relaunch_launcher.clone(),
        drop_after_launch: AtomicBool::new(false),
    });
    let relaunch_host = RuntimeHost::new(relaunch_probe.clone(), relaunch_launcher.clone(), fast_settings());
    let launched = boot(&relaunch_host, Launch).await;
    assert_eq!(launched.phase, BootstrapPhase::Ready);
    assert_eq!(launched.notice.code, BootstrapNoticeCode::Ready);
    assert!(relaunch_host.has_owned_runtime());
    assert_eq!(relaunch_launcher.calls(), 1);

    relaunch_probe.drop_after_launch.store(true, Ordering::SeqCst);
    relaunch_host.release_after_readiness_loss();
    let recovered = boot(&relaunch_host, Recovery).await;
    assert_eq!(recovered.phase, BootstrapPhase::Ready);
    assert_eq!(recovered.notice.code, BootstrapNoticeCode::Ready);
    assert_eq!(relaunch_launcher.calls(), 2);

    // Adopting an already-running Mine via Launch clears the external fence so
    // a later Recovery on an absent origin may launch again.
    let direct_launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let direct_host = runtime_host(
        FakeProbe::serving([
            Served::Ready(None),
            Served::Ready(Some(bundle_id())),
            Served::Nothing,
            Served::Ready(Some(bundle_id())),
        ]),
        direct_launcher.clone(),
        fast_settings(),
    );
    assert_eq!(
        boot(&direct_host, Launch).await.notice.code,
        BootstrapNoticeCode::Adopted
    );
    assert!(direct_host.has_external_adoption());
    assert_eq!(
        boot(&direct_host, Launch).await.notice.code,
        BootstrapNoticeCode::Adopted
    );
    assert!(direct_host.has_owned_runtime());
    assert!(!direct_host.has_external_adoption());
    assert_eq!(direct_launcher.calls(), 0);

    direct_host.release_after_readiness_loss();
    let direct_recovered = boot(&direct_host, Recovery).await;
    assert_eq!(direct_recovered.phase, BootstrapPhase::Ready);
    assert_eq!(direct_recovered.notice.code, BootstrapNoticeCode::Ready);
    assert_eq!(direct_launcher.calls(), 1);
}

/// External recovery bounds every probe to `ReadyBudget::next_check()` and
/// rejects results arriving at or after the deadline before observation,
/// budget extension, or adoption, while preserving earned migration time.
#[tokio::test(start_paused = true)]
async fn recovery_after_adopting_external_runtime_rejects_late_probes_at_deadline_and_ceiling() {
    struct DelayedProbe {
        delay_from_call: usize,
        delay: Duration,
        before: Presence,
        delayed: Presence,
        calls: AtomicUsize,
    }
    #[async_trait]
    impl HealthProbe for DelayedProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            let call = self.calls.fetch_add(1, Ordering::SeqCst);
            if call == 0 {
                return Presence::Unmanaged;
            }
            if call >= self.delay_from_call {
                tokio::time::sleep(self.delay).await;
                return self.delayed.clone();
            }
            self.before.clone()
        }
    }

    // 1. Slow Unmanaged arriving past the 2 s budget (3.5 s) or right at the
    //    2.0 s deadline must not adopt or overshoot the budget.
    for delay in [Duration::from_secs(2), Duration::from_millis(500)] {
        let launcher = FakeLauncher::bundled();
        let settings = fast_settings(); // 500ms poll, 2s ready_timeout
        let probe = Arc::new(DelayedProbe {
            // Calls: 0=Launch(Unmanaged), 1=t0(Absent), 2=t0.5(Absent), 3=t1.0(Absent), 4=t1.5(delayed)
            delay_from_call: 4,
            delay,
            before: Presence::Absent,
            delayed: Presence::Unmanaged,
            calls: AtomicUsize::new(0),
        });
        let host = RuntimeHost::new(probe, launcher.clone(), settings.clone());
        assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
        host.release_after_readiness_loss();

        let started = tokio::time::Instant::now();
        let status = boot(&host, Recovery).await;
        assert_eq!(status.phase, BootstrapPhase::Failed, "delay={delay:?}");
        assert!(status.retryable);
        assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
        assert_eq!(started.elapsed(), settings.ready_timeout, "delay={delay:?}");
        assert_eq!(launcher.calls(), 0);
    }

    // 2. Late Migrating arriving after the 2 s deadline cannot extend an
    //    exhausted wait.
    let launcher = FakeLauncher::bundled();
    let settings = fast_settings();
    let probe = Arc::new(DelayedProbe {
        delay_from_call: 4,
        delay: Duration::from_secs(1),
        before: Presence::Absent,
        delayed: Presence::Migrating,
        calls: AtomicUsize::new(0),
    });
    let host = RuntimeHost::new(probe, launcher.clone(), settings.clone());
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();

    let started = tokio::time::Instant::now();
    let status = boot(&host, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(started.elapsed(), settings.ready_timeout);
    assert_eq!(launcher.calls(), 0);

    // 3. Late Mine arriving at the deadline must be rejected BEFORE
    //    LaunchState::observe() so it neither claims ownership nor reports
    //    RuntimeOwnershipLost past expiry.
    let launcher = FakeLauncher::bundled();
    let settings = fast_settings();
    let probe = Arc::new(DelayedProbe {
        delay_from_call: 4,
        delay: Duration::from_millis(500),
        before: Presence::Absent,
        delayed: Presence::Mine { ready: true },
        calls: AtomicUsize::new(0),
    });
    let host = RuntimeHost::new(probe, launcher.clone(), settings.clone());
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();

    let started = tokio::time::Instant::now();
    let status = boot(&host, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(started.elapsed(), settings.ready_timeout);
    assert!(
        !host.has_owned_runtime(),
        "a probe rejected at deadline must not mutate ownership state"
    );
    assert_eq!(launcher.calls(), 0);

    // 4. Slow Unmanaged completing at 1802 s on the 1800 s migration ceiling
    //    must be rejected at the exact 1800 s ceiling.
    struct CeilingDelayedProbe {
        recovery_started: Mutex<Option<tokio::time::Instant>>,
    }
    #[async_trait]
    impl HealthProbe for CeilingDelayedProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            let elapsed = {
                let mut started = self.recovery_started.lock().expect("clock");
                let Some(since) = *started else {
                    *started = Some(tokio::time::Instant::now());
                    return Presence::Unmanaged;
                };
                since.elapsed()
            };
            if elapsed + Duration::from_secs(1) >= avibe_runtime_host::bootstrap::MIGRATION_CEILING {
                tokio::time::sleep(Duration::from_secs(3)).await;
                return Presence::Unmanaged;
            }
            Presence::Migrating
        }
    }

    let launcher = FakeLauncher::bundled();
    let probe = Arc::new(CeilingDelayedProbe {
        recovery_started: Mutex::new(None),
    });
    let host = RuntimeHost::new(probe, launcher.clone(), fast_settings());
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();

    let started = tokio::time::Instant::now();
    let status = boot(&host, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable);
    assert_eq!(status.notice.code, BootstrapNoticeCode::DatabaseMigrationTimeout);
    assert_eq!(started.elapsed(), avibe_runtime_host::bootstrap::MIGRATION_CEILING);
    assert_eq!(launcher.calls(), 0);

    // 5. Earned migration time (5 s) is preserved after Migrating ends, then
    //    strictly bounded at 5 s + 2 s = 7 s against a late Unmanaged probe.
    struct EarnedMigrationProbe {
        recovery_started: Mutex<Option<tokio::time::Instant>>,
    }
    #[async_trait]
    impl HealthProbe for EarnedMigrationProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            let elapsed = {
                let mut started = self.recovery_started.lock().expect("clock");
                let Some(since) = *started else {
                    *started = Some(tokio::time::Instant::now());
                    return Presence::Unmanaged;
                };
                since.elapsed()
            };
            if elapsed < Duration::from_secs(5) {
                Presence::Migrating
            } else if elapsed >= Duration::from_millis(6500) {
                tokio::time::sleep(Duration::from_secs(2)).await;
                Presence::Unmanaged
            } else {
                Presence::Absent
            }
        }
    }

    let launcher = FakeLauncher::bundled();
    let probe = Arc::new(EarnedMigrationProbe {
        recovery_started: Mutex::new(None),
    });
    let host = RuntimeHost::new(probe, launcher.clone(), fast_settings());
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();

    let started = tokio::time::Instant::now();
    let status = boot(&host, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable);
    assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(started.elapsed(), Duration::from_secs(7));
    assert_eq!(launcher.calls(), 0);
}

/// Adopting an external Runtime on `127.0.0.1:5123` scopes the reconnect-only
/// fence to that origin: rebinding via Recovery to a newly configured endpoint
/// (`127.0.0.1:5124`) that is already serving ready `Mine` adopts it normally
/// instead of failing with `RuntimeOwnershipLost`.
#[tokio::test(start_paused = true)]
async fn recovery_rebind_to_new_origin_adopts_ready_mine_normally() {
    const REBOUND_ORIGIN: &str = "http://127.0.0.1:5124";

    #[derive(Clone)]
    struct RebindLauncher {
        endpoint: Arc<Mutex<LoopbackOrigin>>,
        runtime_id: String,
        launches: Arc<AtomicUsize>,
    }
    impl RuntimeLauncher for RebindLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.clone()))
        }
    }
    impl ResolvedRuntimeLauncher for RebindLauncher {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(self.endpoint.lock().expect("endpoint").clone())
        }
        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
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

    struct PerOriginProbe {
        on_5123: Mutex<Presence>,
        on_5124: Mutex<Presence>,
    }
    #[async_trait]
    impl HealthProbe for PerOriginProbe {
        async fn presence(&self, origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            if origin.as_str() == REBOUND_ORIGIN {
                self.on_5124.lock().expect("5124").clone()
            } else {
                self.on_5123.lock().expect("5123").clone()
            }
        }
    }

    let endpoint = Arc::new(Mutex::new(origin()));
    let launches = Arc::new(AtomicUsize::new(0));
    let launcher = Arc::new(RebindLauncher {
        endpoint: endpoint.clone(),
        runtime_id: bundle_id(),
        launches: launches.clone(),
    });
    let probe = Arc::new(PerOriginProbe {
        on_5123: Mutex::new(Presence::Unmanaged),
        on_5124: Mutex::new(Presence::Mine { ready: true }),
    });
    let host = RuntimeHost::new(probe.clone(), launcher, fast_settings());

    let initial = boot(&host, Launch).await;
    assert_eq!(initial.phase, BootstrapPhase::Ready);
    assert_eq!(initial.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(initial.origin, TEST_ORIGIN);
    assert!(!host.has_owned_runtime());

    // Endpoint rebinds from :5123 to :5124 where ready Mine is already serving.
    *endpoint.lock().expect("endpoint") = LoopbackOrigin::parse(REBOUND_ORIGIN).expect("5124");
    host.release_after_readiness_loss();
    let rebound = boot(&host, Recovery).await;
    assert_eq!(rebound.phase, BootstrapPhase::Ready);
    assert_eq!(rebound.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(rebound.origin, REBOUND_ORIGIN);
    assert!(host.has_owned_runtime());
    assert_eq!(launches.load(Ordering::SeqCst), 0);

    // Adopting Mine on :5124 cleared the external fence, so a later Recovery on
    // an absent origin may launch normally.
    *probe.on_5124.lock().expect("5124") = Presence::Absent;
    host.release_after_readiness_loss();
    let _ = boot(&host, Recovery).await;
    assert_eq!(launches.load(Ordering::SeqCst), 1);
}

/// A port change on the same Avibe home (`:5123` -> `:5124`) while the external
/// service is down must never spawn Desktop's private Runtime on Recovery or
/// Retry: the no-launch fence is scoped to the home, not the port. Only
/// adopting `Mine`, an explicit `Launch`, or proving a genuinely different
/// home permits launching.
#[tokio::test(start_paused = true)]
async fn absent_port_rebind_on_same_home_never_spawns_on_recovery_or_retry() {
    const REBOUND_ORIGIN: &str = "http://127.0.0.1:5124";

    #[derive(Clone)]
    struct HomeAwareLauncher {
        endpoint: Arc<Mutex<LoopbackOrigin>>,
        home: Arc<Mutex<Option<PathBuf>>>,
        runtime_id: String,
        prepares: Arc<AtomicUsize>,
        launches: Arc<AtomicUsize>,
    }
    impl RuntimeLauncher for HomeAwareLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(self.clone()))
        }
    }
    impl ResolvedRuntimeLauncher for HomeAwareLauncher {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(self.endpoint.lock().expect("endpoint").clone())
        }
        fn runtime_home(&self) -> Option<PathBuf> {
            self.home.lock().expect("home").clone()
        }
        fn prepare_launch(&self) {
            self.prepares.fetch_add(1, Ordering::SeqCst);
        }
        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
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

    struct PerOriginProbe {
        on_5123: Mutex<Presence>,
        on_5124: Mutex<Presence>,
    }
    #[async_trait]
    impl HealthProbe for PerOriginProbe {
        async fn presence(&self, origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            if origin.as_str() == REBOUND_ORIGIN {
                self.on_5124.lock().expect("5124").clone()
            } else {
                self.on_5123.lock().expect("5123").clone()
            }
        }
    }

    let origin_5124 = LoopbackOrigin::parse(REBOUND_ORIGIN).expect("5124");

    let temp_homes = temp_root("external-home-fence");
    let shared_home = temp_homes.join("shared-home");
    std::fs::create_dir_all(&shared_home).expect("shared home");

    // 1. Both explicit same-home and unknown-home (`None`) fail closed across
    //    a port rebind from :5123 to :5124 when both ports are Absent.
    for home_value in [Some(shared_home.clone()), None] {
        let endpoint = Arc::new(Mutex::new(origin()));
        let home = Arc::new(Mutex::new(home_value.clone()));
        let prepares = Arc::new(AtomicUsize::new(0));
        let launches = Arc::new(AtomicUsize::new(0));
        let launcher = Arc::new(HomeAwareLauncher {
            endpoint: endpoint.clone(),
            home: home.clone(),
            runtime_id: bundle_id(),
            prepares: prepares.clone(),
            launches: launches.clone(),
        });
        let probe = Arc::new(PerOriginProbe {
            on_5123: Mutex::new(Presence::Unmanaged),
            on_5124: Mutex::new(Presence::Absent),
        });
        let host = RuntimeHost::new(probe.clone(), launcher, fast_settings());

        assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
        assert!(host.has_external_adoption());

        // Move config to :5124 while both ports are Absent.
        *endpoint.lock().expect("endpoint") = origin_5124.clone();
        *probe.on_5123.lock().expect("5123") = Presence::Absent;
        host.release_after_readiness_loss();

        for trigger in [Recovery, Retry] {
            let status = boot(&host, trigger).await;
            assert_eq!(status.phase, BootstrapPhase::Failed, "{home_value:?} {trigger:?}");
            assert!(status.retryable, "{home_value:?} {trigger:?}");
            assert_eq!(
                status.notice.code,
                BootstrapNoticeCode::ExternalServiceUnavailable,
                "{home_value:?} {trigger:?}"
            );
            assert_eq!(status.origin, REBOUND_ORIGIN, "{home_value:?} {trigger:?}");
            assert!(status.attempt > 1, "must reconnect-poll {home_value:?} {trigger:?}");
            assert_eq!(prepares.load(Ordering::SeqCst), 0, "{home_value:?} {trigger:?}");
            assert_eq!(launches.load(Ordering::SeqCst), 0, "{home_value:?} {trigger:?}");
        }

        // Passive watcher reattaches cleanly once the CLI service starts on :5124.
        *probe.on_5124.lock().expect("5124") = Presence::Unmanaged;
        assert!(host.is_external_origin_ready(&origin_5124).await);
        let reattached = host
            .reattach_external(&Recorder::default(), &origin_5124)
            .await
            .expect("passive watcher reattaches on rebound external origin");
        assert_eq!(reattached.phase, BootstrapPhase::Ready);
        assert_eq!(reattached.origin, REBOUND_ORIGIN);
        assert_eq!(prepares.load(Ordering::SeqCst), 0);
        assert_eq!(launches.load(Ordering::SeqCst), 0);

        // Retry on a rebound origin already serving ready Mine adopts Mine
        // normally without spawning and clears the fence.
        *probe.on_5124.lock().expect("5124") = Presence::Absent;
        *endpoint.lock().expect("endpoint") = origin();
        *probe.on_5123.lock().expect("5123") = Presence::Mine { ready: true };
        let adopted_mine = boot(&host, Retry).await;
        assert_eq!(adopted_mine.phase, BootstrapPhase::Ready);
        assert_eq!(adopted_mine.notice.code, BootstrapNoticeCode::Adopted);
        assert!(host.has_owned_runtime());
        assert!(!host.has_external_adoption());
        assert_eq!(launches.load(Ordering::SeqCst), 0);
    }

    // 2. When a genuinely different canonicalizable home is proved
    //    (`Some(home_a) != Some(home_b)`), Recovery on that new home may launch.
    let home_a = temp_homes.join("home-a");
    let home_b = temp_homes.join("home-b");
    std::fs::create_dir_all(&home_a).expect("home_a");
    std::fs::create_dir_all(&home_b).expect("home_b");
    let endpoint = Arc::new(Mutex::new(origin()));
    let home = Arc::new(Mutex::new(Some(home_a)));
    let prepares = Arc::new(AtomicUsize::new(0));
    let launches = Arc::new(AtomicUsize::new(0));
    let launcher = Arc::new(HomeAwareLauncher {
        endpoint: endpoint.clone(),
        home: home.clone(),
        runtime_id: bundle_id(),
        prepares: prepares.clone(),
        launches: launches.clone(),
    });
    let probe = Arc::new(PerOriginProbe {
        on_5123: Mutex::new(Presence::Unmanaged),
        on_5124: Mutex::new(Presence::Absent),
    });
    let host = RuntimeHost::new(probe, launcher, fast_settings());
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);

    *endpoint.lock().expect("endpoint") = origin_5124.clone();
    *home.lock().expect("home") = Some(home_b);
    host.release_after_readiness_loss();
    let _ = boot(&host, Recovery).await;
    assert_eq!(launches.load(Ordering::SeqCst), 1);

    // 3. Uncanonicalizable homes (missing multi-level ancestors) fail closed
    //    instead of lifting the launch fence.
    let uncanon_a = temp_homes.join("missing-parent-a").join("avibe");
    let uncanon_b = temp_homes.join("missing-parent-b").join("avibe");
    let endpoint = Arc::new(Mutex::new(origin()));
    let home = Arc::new(Mutex::new(Some(uncanon_a)));
    let prepares = Arc::new(AtomicUsize::new(0));
    let launches = Arc::new(AtomicUsize::new(0));
    let launcher = Arc::new(HomeAwareLauncher {
        endpoint: endpoint.clone(),
        home: home.clone(),
        runtime_id: bundle_id(),
        prepares: prepares.clone(),
        launches: launches.clone(),
    });
    let probe = Arc::new(PerOriginProbe {
        on_5123: Mutex::new(Presence::Unmanaged),
        on_5124: Mutex::new(Presence::Absent),
    });
    let host = RuntimeHost::new(probe.clone(), launcher, fast_settings());
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    *endpoint.lock().expect("endpoint") = origin_5124.clone();
    *home.lock().expect("home") = Some(uncanon_b);
    *probe.on_5123.lock().expect("5123") = Presence::Absent;
    host.release_after_readiness_loss();
    let failed = boot(&host, Recovery).await;
    assert_eq!(failed.phase, BootstrapPhase::Failed);
    assert_eq!(failed.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(launches.load(Ordering::SeqCst), 0);

    // 4. Mid-session legacy home migration (`~/.vibe_remote -> ~/.avibe` with
    //    back-symlink) plus an offline port change (`5123 -> 5124`): re-
    //    canonicalizing the adopted home recognizes they are the same directory
    //    and keeps both Recovery and Retry reconnect-only.
    #[cfg(unix)]
    {
        let migrated_root = temp_homes.join("mid-session-migration");
        let legacy = migrated_root.join(".vibe_remote");
        let modern = migrated_root.join(".avibe");
        std::fs::create_dir_all(&legacy).expect("legacy home");
        let endpoint = Arc::new(Mutex::new(origin()));
        let home = Arc::new(Mutex::new(Some(legacy.clone())));
        let prepares = Arc::new(AtomicUsize::new(0));
        let launches = Arc::new(AtomicUsize::new(0));
        let launcher = Arc::new(HomeAwareLauncher {
            endpoint: endpoint.clone(),
            home: home.clone(),
            runtime_id: bundle_id(),
            prepares: prepares.clone(),
            launches: launches.clone(),
        });
        let probe = Arc::new(PerOriginProbe {
            on_5123: Mutex::new(Presence::Unmanaged),
            on_5124: Mutex::new(Presence::Absent),
        });
        let host = RuntimeHost::new(probe.clone(), launcher, fast_settings());
        assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);

        // Migrate `.vibe_remote` -> `.avibe` with back-symlink and move port.
        std::fs::rename(&legacy, &modern).expect("rename legacy to modern");
        std::os::unix::fs::symlink(&modern, &legacy).expect("back-symlink");
        *endpoint.lock().expect("endpoint") = origin_5124;
        *home.lock().expect("home") = Some(modern);
        *probe.on_5123.lock().expect("5123") = Presence::Absent;
        host.release_after_readiness_loss();

        for trigger in [Recovery, Retry] {
            let status = boot(&host, trigger).await;
            assert_eq!(status.phase, BootstrapPhase::Failed, "{trigger:?}");
            assert_eq!(
                status.notice.code,
                BootstrapNoticeCode::ExternalServiceUnavailable,
                "{trigger:?}"
            );
            assert_eq!(prepares.load(Ordering::SeqCst), 0, "{trigger:?}");
            assert_eq!(launches.load(Ordering::SeqCst), 0, "{trigger:?}");
        }
    }

    std::fs::remove_dir_all(temp_homes).ok();
}

/// During a fenced external wait:
/// - `Recovery` ends after 30 s of consecutive `Absent` (`ExternalServiceUnavailable`),
/// - `Retry` ends within its short 3 s consecutive-`Absent` grace,
/// - `Unknown` keeps the full 120 s budget and resets consecutive `Absent` time,
/// - intermediate probing statuses mark `external_reconnect = Some(true)` so
///   the UI suppresses the 15 s "Still starting" hint.
#[tokio::test(start_paused = true)]
async fn external_recovery_and_retry_enforce_absent_grace_and_reset_on_non_absent() {
    let prod = RuntimeHostSettings::default(); // 150ms poll, 120s ready_timeout

    // 1. Recovery with 30 s consecutive Absent ends at 30 s (not 120 s) and
    //    marks external_reconnect on probing statuses.
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(
        FakeProbe::serving([Served::Ready(None), Served::Nothing]),
        launcher.clone(),
        prod.clone(),
    );
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    host.release_after_readiness_loss();

    let recorder = Recorder::default();
    let started = tokio::time::Instant::now();
    let status = host.bootstrap(&recorder, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert!(status.retryable);
    assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(started.elapsed(), Duration::from_secs(30));
    assert_eq!(launcher.calls(), 0);
    assert!(
        recorder
            .statuses()
            .iter()
            .filter(|s| s.phase == BootstrapPhase::Probing)
            .all(|s| s.notice.external_reconnect == Some(true)),
        "external reconnect probing statuses must carry external_reconnect=true"
    );

    // 2. Retry with consecutive Absent returns within its short 3 s grace.
    let retry_started = tokio::time::Instant::now();
    let retry_status = boot(&host, Retry).await;
    assert_eq!(retry_status.phase, BootstrapPhase::Failed);
    assert!(retry_status.retryable);
    assert_eq!(
        retry_status.notice.code,
        BootstrapNoticeCode::ExternalServiceUnavailable
    );
    assert_eq!(retry_started.elapsed(), Duration::from_secs(3));
    assert_eq!(launcher.calls(), 0);

    // 3. Recovery with Unknown keeps the full 120 s budget.
    let unknown_launcher = FakeLauncher::bundled();
    let unknown_host = runtime_host(
        FakeProbe::serving([Served::Ready(None), Served::Starting]),
        unknown_launcher.clone(),
        prod.clone(),
    );
    assert_eq!(
        boot(&unknown_host, Launch).await.notice.code,
        BootstrapNoticeCode::Adopted
    );
    unknown_host.release_after_readiness_loss();

    let unknown_started = tokio::time::Instant::now();
    let unknown_status = boot(&unknown_host, Recovery).await;
    assert_eq!(unknown_status.phase, BootstrapPhase::Failed);
    assert_eq!(
        unknown_status.notice.code,
        BootstrapNoticeCode::ExternalServiceUnavailable
    );
    assert_eq!(unknown_started.elapsed(), prod.ready_timeout);
    assert_eq!(unknown_launcher.calls(), 0);

    // 4. Absent for 20 s then Unknown resets the consecutive-Absent grace:
    //    (a) stays Unknown until 45 s then Unmanaged => adopts at 45 s;
    //    (b) Unknown from 20..24 s then Absent again => ends at 24 + 30 = 54 s.
    struct TimedScriptProbe {
        recovery_started: Mutex<Option<tokio::time::Instant>>,
        mode: &'static str,
    }
    #[async_trait]
    impl HealthProbe for TimedScriptProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            let elapsed = {
                let mut started = self.recovery_started.lock().expect("clock");
                let Some(since) = *started else {
                    *started = Some(tokio::time::Instant::now());
                    return Presence::Unmanaged;
                };
                since.elapsed()
            };
            match self.mode {
                "adopt_at_45s" => {
                    if elapsed < Duration::from_secs(20) {
                        Presence::Absent
                    } else if elapsed < Duration::from_secs(45) {
                        Presence::Unknown
                    } else {
                        Presence::Unmanaged
                    }
                }
                "reset_then_absent_at_24s" => {
                    if elapsed < Duration::from_secs(20) {
                        Presence::Absent
                    } else if elapsed < Duration::from_secs(24) {
                        Presence::Unknown
                    } else {
                        Presence::Absent
                    }
                }
                "retry_unknown_then_ready_at_10s" => {
                    if elapsed < Duration::from_secs(10) {
                        Presence::Unknown
                    } else {
                        Presence::Unmanaged
                    }
                }
                _ => Presence::Absent,
            }
        }
    }

    let reset_launcher = FakeLauncher::bundled();
    let reset_host = RuntimeHost::new(
        Arc::new(TimedScriptProbe {
            recovery_started: Mutex::new(None),
            mode: "adopt_at_45s",
        }),
        reset_launcher.clone(),
        prod.clone(),
    );
    assert_eq!(
        boot(&reset_host, Launch).await.notice.code,
        BootstrapNoticeCode::Adopted
    );
    reset_host.release_after_readiness_loss();
    let started = tokio::time::Instant::now();
    let adopted = boot(&reset_host, Recovery).await;
    assert_eq!(adopted.phase, BootstrapPhase::Ready);
    assert_eq!(adopted.notice.code, BootstrapNoticeCode::Adopted);
    assert!(started.elapsed() >= Duration::from_secs(45));
    assert_eq!(reset_launcher.calls(), 0);

    let reset_timeout_launcher = FakeLauncher::bundled();
    let reset_timeout_host = RuntimeHost::new(
        Arc::new(TimedScriptProbe {
            recovery_started: Mutex::new(None),
            mode: "reset_then_absent_at_24s",
        }),
        reset_timeout_launcher.clone(),
        prod.clone(),
    );
    assert_eq!(
        boot(&reset_timeout_host, Launch).await.notice.code,
        BootstrapNoticeCode::Adopted
    );
    reset_timeout_host.release_after_readiness_loss();
    let started = tokio::time::Instant::now();
    let timed_out = boot(&reset_timeout_host, Recovery).await;
    assert_eq!(timed_out.phase, BootstrapPhase::Failed);
    assert_eq!(timed_out.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(started.elapsed(), Duration::from_secs(54));
    assert_eq!(reset_timeout_launcher.calls(), 0);

    // 5. Retry when the external service IS starting (Unknown, not Absent) keeps
    //    waiting past the 3 s Absent grace and adopts once ready.
    let retry_unknown_launcher = FakeLauncher::bundled();
    let retry_unknown_host = RuntimeHost::new(
        Arc::new(TimedScriptProbe {
            recovery_started: Mutex::new(None),
            mode: "retry_unknown_then_ready_at_10s",
        }),
        retry_unknown_launcher.clone(),
        prod,
    );
    assert_eq!(
        boot(&retry_unknown_host, Launch).await.notice.code,
        BootstrapNoticeCode::Adopted
    );
    retry_unknown_host.release_after_readiness_loss();
    let started = tokio::time::Instant::now();
    let retried = boot(&retry_unknown_host, Retry).await;
    assert_eq!(retried.phase, BootstrapPhase::Ready);
    assert_eq!(retried.notice.code, BootstrapNoticeCode::Adopted);
    assert!(started.elapsed() >= Duration::from_secs(10));
    assert_eq!(retry_unknown_launcher.calls(), 0);

    // 6. Late Unmanaged probe completing past the 30 s Recovery or 3 s Retry
    //    Absent grace is aborted at the exact grace deadline without adopting.
    for (trigger, grace) in [
        (Recovery, avibe_runtime_host::bootstrap::EXTERNAL_RECOVERY_ABSENT_GRACE),
        (Retry, avibe_runtime_host::bootstrap::EXTERNAL_RETRY_ABSENT_GRACE),
    ] {
        struct LateAtGraceProbe {
            started: Mutex<Option<tokio::time::Instant>>,
            grace: Duration,
        }
        #[async_trait]
        impl HealthProbe for LateAtGraceProbe {
            async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
                let elapsed = {
                    let mut started = self.started.lock().expect("clock");
                    let Some(since) = *started else {
                        *started = Some(tokio::time::Instant::now());
                        return Presence::Unmanaged;
                    };
                    since.elapsed()
                };
                if elapsed + Duration::from_millis(300) >= self.grace {
                    tokio::time::sleep(Duration::from_secs(2)).await;
                    return Presence::Unmanaged;
                }
                Presence::Absent
            }
        }
        let late_launcher = FakeLauncher::bundled();
        let late_host = RuntimeHost::new(
            Arc::new(LateAtGraceProbe {
                started: Mutex::new(None),
                grace,
            }),
            late_launcher.clone(),
            RuntimeHostSettings::default(),
        );
        assert_eq!(boot(&late_host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
        late_host.release_after_readiness_loss();
        let t0 = tokio::time::Instant::now();
        let late_status = boot(&late_host, trigger).await;
        assert_eq!(late_status.phase, BootstrapPhase::Failed, "{trigger:?}");
        assert_eq!(
            late_status.notice.code,
            BootstrapNoticeCode::ExternalServiceUnavailable,
            "{trigger:?}"
        );
        assert_eq!(t0.elapsed(), grace, "{trigger:?}");
        assert_eq!(late_launcher.calls(), 0, "{trigger:?}");
    }
}

/// Taking over a script-adopted Runtime clears the #5882 external fence, starts
/// Desktop's built-in Runtime on the checked home (without handover), adopts
/// `Presence::Mine`, clears its crash journal, and allows subsequent `Recovery`
/// to spawn Desktop's own Runtime normally.
#[tokio::test(start_paused = true)]
async fn takeover_clears_external_fence_and_adopts_bundled_runtime() {
    use std::path::Path;

    use avibe_runtime_host::migration::{
        run_takeover, AutostartState, BundledStartResult, ExternalVerbOutcome, LockState, TakeoverOps,
    };
    use avibe_runtime_host::{
        BootstrapLog, DatabaseRevisionCheck, ExternalFenceToken, LauncherVerificationError, MigrationStore,
        TakeoverOutcome, TakeoverTimeouts,
    };

    struct HostBackedOps {
        host: Arc<RuntimeHost>,
        probe_state: Arc<Mutex<Served>>,
        launcher: PathBuf,
        home: PathBuf,
        lock_state: Arc<Mutex<LockState>>,
    }

    #[async_trait]
    impl TakeoverOps for HostBackedOps {
        fn is_supported_platform(&self) -> bool {
            true
        }
        fn origin(&self) -> LoopbackOrigin {
            origin()
        }
        fn bound_avibe_home(&self) -> Option<PathBuf> {
            Some(self.home.clone())
        }
        fn has_bundled_runtime(&self) -> bool {
            self.host.has_bundled_runtime()
        }
        fn bundled_runtime_version(&self) -> Option<String> {
            Some("3.2.15-rc.5".to_owned())
        }
        async fn fetch_script_runtime_version(&self) -> Option<String> {
            Some("3.2.15rc4".to_owned())
        }
        async fn check_database_revision(&self, _checked_home: &Path) -> DatabaseRevisionCheck {
            DatabaseRevisionCheck::Compatible
        }
        async fn resolve_verified_script_launcher(
            &self,
            _checked_home: &Path,
        ) -> Result<PathBuf, LauncherVerificationError> {
            Ok(self.launcher.clone())
        }
        async fn verify_recorded_launcher(&self, _checked_home: &Path, _recorded: &Path) -> bool {
            true
        }
        async fn autostart_state(&self, _launcher: &Path, _checked_home: &Path) -> AutostartState {
            AutostartState::Disabled
        }
        async fn autostart_off(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn autostart_on(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn stop_script(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            *self.probe_state.lock().expect("state") = Served::Nothing;
            *self.lock_state.lock().expect("lock") = LockState::Free;
            ExternalVerbOutcome::Ok
        }
        async fn start_script(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            *self.probe_state.lock().expect("state") = Served::Ready(None);
            *self.lock_state.lock().expect("lock") = LockState::Held;
            ExternalVerbOutcome::Ok
        }
        async fn service_lock_state(&self, _checked_home: &Path) -> LockState {
            *self.lock_state.lock().expect("lock")
        }
        async fn verify_origin_owned_by_home(&self, _checked_home: &Path) -> bool {
            true
        }
        async fn probe_presence(&self) -> Presence {
            self.host.probe_origin_presence(&origin()).await
        }
        fn clear_external_fence(&self) -> Option<ExternalFenceToken> {
            self.host.take_external_fence_for_takeover()
        }
        fn restore_external_fence(&self, token: ExternalFenceToken) {
            self.host.restore_external_fence(token);
        }
        async fn restore_external_adoption(&self) -> bool {
            self.host.restore_external_adoption_after_rollback(&origin()).await
        }
        async fn start_bundled(&self, checked_home: &Path) -> BundledStartResult {
            self.host.start_bundled_for_takeover(&origin(), checked_home).await
        }
        async fn stop_bundled_for_rollback(&self, checked_home: &Path, settle_timeout: Duration) -> bool {
            self.host
                .stop_bundled_for_takeover_rollback(&origin(), checked_home, settle_timeout)
                .await
        }
        async fn publish_current_runtime_pointer(&self) -> bool {
            true
        }
        fn planned_trampoline_backup_dir(&self, _launcher: &Path) -> Option<PathBuf> {
            Some(self.home.join("fake-backup"))
        }
        async fn is_trampoline_installed(&self, _launcher: &Path) -> bool {
            true
        }
        async fn trampoline_backup_exists(&self, _backup_dir: &Path) -> bool {
            true
        }
        async fn install_trampoline(
            &self,
            _checked_home: &Path,
            _launcher: &Path,
        ) -> Result<PathBuf, avibe_runtime_host::TakeoverFailureReason> {
            Ok(self.home.join("fake-backup"))
        }
        async fn verify_installed_trampoline(&self, _launcher: &Path, _checked_home: &Path) -> bool {
            true
        }
        async fn restore_trampoline_backup(&self, _launcher: &Path, _backup_dir: &Path) -> bool {
            true
        }
    }

    struct DynamicProbe {
        state: Arc<Mutex<Served>>,
        launcher: Arc<FakeLauncher>,
        last_seen_calls: AtomicUsize,
    }
    #[async_trait]
    impl HealthProbe for DynamicProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
            let calls = self.launcher.calls();
            if calls > self.last_seen_calls.load(Ordering::SeqCst) {
                self.last_seen_calls.store(calls, Ordering::SeqCst);
                let mut st = self.state.lock().expect("state");
                if matches!(*st, Served::Nothing) {
                    *st = Served::Ready(Some(bundle_id()));
                }
            }
            match *self.state.lock().expect("state") {
                Served::Nothing => Presence::Absent,
                Served::Starting => Presence::Unknown,
                Served::Migrating => Presence::Migrating,
                Served::Ready(None) => Presence::Unmanaged,
                Served::Ready(Some(ref id)) if expected == Some(id.as_str()) => Presence::Mine { ready: true },
                Served::Ready(Some(ref id)) => Presence::Foreign {
                    runtime_id: id.clone(),
                    ready: true,
                },
                Served::UiMismatch(ref id) if expected == Some(id.as_str()) => Presence::Mine { ready: false },
                Served::UiMismatch(ref id) => Presence::Foreign {
                    runtime_id: id.clone(),
                    ready: false,
                },
            }
        }
    }

    let tmp = tempfile::tempdir().expect("tempdir");
    let home = tmp.path().join("home");
    std::fs::create_dir_all(&home).unwrap();
    let store = MigrationStore::new(tmp.path().join("desktop-migration.json"));
    let log = BootstrapLog::at(tmp.path().join("bootstrap.log"));

    let state = Arc::new(Mutex::new(Served::Ready(None)));
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let host = Arc::new(RuntimeHost::new(
        Arc::new(DynamicProbe {
            state: state.clone(),
            launcher: launcher.clone(),
            last_seen_calls: AtomicUsize::new(0),
        }),
        launcher.clone(),
        fast_settings(),
    ));

    // Initial launch adopts the script service (external fence active).
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    assert!(host.external_adoption_snapshot().is_some());
    assert!(!host.has_owned_runtime());

    let ops = HostBackedOps {
        host: host.clone(),
        probe_state: state.clone(),
        launcher: tmp.path().join("vibe"),
        home: home.clone(),
        lock_state: Arc::new(Mutex::new(LockState::Held)),
    };
    let timeouts = TakeoverTimeouts {
        release_timeout: Duration::from_secs(2),
        rollback_ready_timeout: Duration::from_secs(2),
        bundled_settle_timeout: Duration::from_secs(1),
        external_verb_timeout: Duration::from_secs(2),
        stop_settle_margin: Duration::from_secs(1),
        poll_interval: Duration::from_millis(20),
    };
    let (outcome, ready_status) = run_takeover(&ops, &store, &log, timeouts, |_| {}).await;
    assert_eq!(
        outcome,
        TakeoverOutcome::Succeeded {
            origin: origin().as_str().to_owned(),
        }
    );
    let ready = ready_status.expect("ready status");
    assert_eq!(ready.phase, BootstrapPhase::Ready);
    assert!(
        host.has_owned_runtime(),
        "host must own the bundled runtime after take-over"
    );
    assert!(
        host.external_adoption_snapshot().is_none(),
        "external fence must be cleared"
    );
    assert!(
        !store.should_prompt_for_home(&home),
        "completed home must not re-prompt"
    );
    assert!(store.load_pending_journals().is_empty(), "journal must be cleared");
    assert_eq!(
        launcher.handover_requests(),
        vec![false],
        "take-over bundled start must never pass hand_over=true"
    );

    // Subsequent readiness loss recovers by spawning Desktop's own Runtime (not fenced).
    host.release_after_readiness_loss();
    *state.lock().expect("state") = Served::Nothing;
    let recovered = boot(&host, Recovery).await;
    assert_eq!(recovered.phase, BootstrapPhase::Ready);
    assert!(launcher.calls() >= 2);
}

/// When Desktop's built-in Runtime fails after launch (including a started-but-
/// unadopted partial start where `owner` was never recorded), rollback stops it
/// via identity-scoped stop, restores the script service, re-adopts the
/// `Unmanaged` monitor baseline (so `is_serving` stays true immediately), AND
/// restores the `#5882` external fence.
#[tokio::test(start_paused = true)]
async fn takeover_rollback_stops_partial_bundled_and_restores_fence_adoption_and_script_service() {
    use std::path::Path;

    use avibe_runtime_host::migration::{
        run_takeover, AutostartState, BundledStartResult, ExternalVerbOutcome, LockState, TakeoverOps,
    };
    use avibe_runtime_host::{
        BootstrapLog, DatabaseRevisionCheck, ExternalFenceToken, LauncherVerificationError, MigrationStore,
        TakeoverOutcome, TakeoverStep, TakeoverTimeouts,
    };

    struct RollbackOps {
        host: Arc<RuntimeHost>,
        probe_state: Arc<Mutex<Served>>,
        launcher: PathBuf,
        home: PathBuf,
        restarted_script: Arc<AtomicUsize>,
        lock_state: Arc<Mutex<LockState>>,
        held_lock_file: Arc<Mutex<Option<std::fs::File>>>,
    }

    #[async_trait]
    impl TakeoverOps for RollbackOps {
        fn is_supported_platform(&self) -> bool {
            true
        }
        fn origin(&self) -> LoopbackOrigin {
            origin()
        }
        fn bound_avibe_home(&self) -> Option<PathBuf> {
            Some(self.home.clone())
        }
        fn has_bundled_runtime(&self) -> bool {
            self.host.has_bundled_runtime()
        }
        fn bundled_runtime_version(&self) -> Option<String> {
            Some("3.2.15-rc.5".to_owned())
        }
        async fn fetch_script_runtime_version(&self) -> Option<String> {
            Some("3.2.15rc4".to_owned())
        }
        async fn check_database_revision(&self, _checked_home: &Path) -> DatabaseRevisionCheck {
            DatabaseRevisionCheck::Compatible
        }
        async fn resolve_verified_script_launcher(
            &self,
            _checked_home: &Path,
        ) -> Result<PathBuf, LauncherVerificationError> {
            Ok(self.launcher.clone())
        }
        async fn verify_recorded_launcher(&self, _checked_home: &Path, _recorded: &Path) -> bool {
            true
        }
        async fn autostart_state(&self, _launcher: &Path, _checked_home: &Path) -> AutostartState {
            AutostartState::Disabled
        }
        async fn autostart_off(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn autostart_on(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn stop_script(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            *self.probe_state.lock().expect("state") = Served::Nothing;
            *self.lock_state.lock().expect("lock") = LockState::Free;
            ExternalVerbOutcome::Ok
        }
        async fn start_script(&self, _launcher: &Path, _checked_home: &Path) -> ExternalVerbOutcome {
            self.restarted_script.fetch_add(1, Ordering::SeqCst);
            *self.probe_state.lock().expect("state") = Served::Ready(None);
            *self.lock_state.lock().expect("lock") = LockState::Held;
            ExternalVerbOutcome::Ok
        }
        async fn service_lock_state(&self, _checked_home: &Path) -> LockState {
            *self.lock_state.lock().expect("lock")
        }
        async fn verify_origin_owned_by_home(&self, _checked_home: &Path) -> bool {
            true
        }
        async fn probe_presence(&self) -> Presence {
            self.host.probe_origin_presence(&origin()).await
        }
        fn clear_external_fence(&self) -> Option<ExternalFenceToken> {
            self.host.take_external_fence_for_takeover()
        }
        fn restore_external_fence(&self, token: ExternalFenceToken) {
            self.host.restore_external_fence(token);
        }
        async fn restore_external_adoption(&self) -> bool {
            self.host.restore_external_adoption_after_rollback(&origin()).await
        }
        async fn start_bundled(&self, checked_home: &Path) -> BundledStartResult {
            let res = self.host.start_bundled_for_takeover(&origin(), checked_home).await;
            if matches!(res, BundledStartResult::Failed { .. }) {
                // Simulate a partial bundled start holding the real lock file AND state despite failing readiness!
                let lock_dir = checked_home.join("runtime");
                let _ = std::fs::create_dir_all(&lock_dir);
                if let Ok(file) = std::fs::OpenOptions::new()
                    .create(true)
                    .write(true)
                    .truncate(false)
                    .open(lock_dir.join("service.lock"))
                {
                    let _ = file.try_lock();
                    *self.held_lock_file.lock().expect("lock file") = Some(file);
                }
                *self.lock_state.lock().expect("lock") = LockState::Held;
            }
            res
        }
        async fn stop_bundled_for_rollback(&self, checked_home: &Path, settle_timeout: Duration) -> bool {
            let stopped = self
                .host
                .stop_bundled_for_takeover_rollback(&origin(), checked_home, settle_timeout)
                .await;
            if stopped {
                *self.held_lock_file.lock().expect("lock file") = None;
                *self.probe_state.lock().expect("state") = Served::Nothing;
                *self.lock_state.lock().expect("lock") = LockState::Free;
            }
            stopped
        }
        async fn publish_current_runtime_pointer(&self) -> bool {
            true
        }
        fn planned_trampoline_backup_dir(&self, _launcher: &Path) -> Option<PathBuf> {
            Some(self.home.join("fake-backup"))
        }
        async fn is_trampoline_installed(&self, _launcher: &Path) -> bool {
            true
        }
        async fn trampoline_backup_exists(&self, _backup_dir: &Path) -> bool {
            true
        }
        async fn install_trampoline(
            &self,
            _checked_home: &Path,
            _launcher: &Path,
        ) -> Result<PathBuf, avibe_runtime_host::TakeoverFailureReason> {
            Ok(self.home.join("fake-backup"))
        }
        async fn verify_installed_trampoline(&self, _launcher: &Path, _checked_home: &Path) -> bool {
            true
        }
        async fn restore_trampoline_backup(&self, _launcher: &Path, _backup_dir: &Path) -> bool {
            true
        }
    }

    struct StateProbe(Arc<Mutex<Served>>);
    #[async_trait]
    impl HealthProbe for StateProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
            match *self.0.lock().expect("state") {
                Served::Nothing => Presence::Absent,
                Served::Starting => Presence::Unknown,
                Served::Migrating => Presence::Migrating,
                Served::Ready(None) => Presence::Unmanaged,
                Served::Ready(Some(ref id)) if expected == Some(id.as_str()) => Presence::Mine { ready: true },
                Served::Ready(Some(ref id)) => Presence::Foreign {
                    runtime_id: id.clone(),
                    ready: true,
                },
                Served::UiMismatch(ref id) if expected == Some(id.as_str()) => Presence::Mine { ready: false },
                Served::UiMismatch(ref id) => Presence::Foreign {
                    runtime_id: id.clone(),
                    ready: false,
                },
            }
        }
    }

    let tmp = tempfile::tempdir().expect("tempdir");
    let home = tmp.path().join("home");
    std::fs::create_dir_all(&home).unwrap();
    let store = MigrationStore::new(tmp.path().join("desktop-migration.json"));
    let log = BootstrapLog::at(tmp.path().join("bootstrap.log"));

    let state = Arc::new(Mutex::new(Served::Ready(None)));
    // Started helper exits 0, yet origin stays Nothing -> readiness times out with NO owner recorded!
    let partial_launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let host = Arc::new(RuntimeHost::new(
        Arc::new(StateProbe(state.clone())),
        partial_launcher.clone(),
        fast_settings(),
    ));

    // Initial launch adopts the script service.
    assert_eq!(boot(&host, Launch).await.notice.code, BootstrapNoticeCode::Adopted);
    assert!(host.external_adoption_snapshot().is_some());

    let restarted = Arc::new(AtomicUsize::new(0));
    let ops = RollbackOps {
        host: host.clone(),
        probe_state: state.clone(),
        launcher: tmp.path().join("vibe"),
        home: home.clone(),
        restarted_script: restarted.clone(),
        lock_state: Arc::new(Mutex::new(LockState::Held)),
        held_lock_file: Arc::new(Mutex::new(None)),
    };
    let timeouts = TakeoverTimeouts {
        release_timeout: Duration::from_secs(2),
        rollback_ready_timeout: Duration::from_secs(2),
        bundled_settle_timeout: Duration::from_secs(1),
        external_verb_timeout: Duration::from_secs(2),
        stop_settle_margin: Duration::from_secs(1),
        poll_interval: Duration::from_millis(20),
    };
    let (outcome, ready_status) = run_takeover(&ops, &store, &log, timeouts, |_| {}).await;
    assert!(
        matches!(
            outcome,
            TakeoverOutcome::FailedRestored {
                failed_step: TakeoverStep::BundledReady,
                ..
            }
        ),
        "{outcome:?}"
    );
    assert!(ready_status.is_none());
    // Must have invoked identity-scoped stop even though owner was never recorded!
    assert_eq!(
        partial_launcher.stops(),
        vec![bundle_id()],
        "rollback must stop started-but-unadopted bundled runtime by identity"
    );
    assert_eq!(restarted.load(Ordering::SeqCst), 1, "script service must be restarted");
    assert!(
        host.external_adoption_snapshot().is_some(),
        "#5882 fence must be restored"
    );
    assert!(
        host.is_serving(&origin()).await,
        "rollback must restore Adoption baseline so monitor is_serving stays true immediately"
    );
    assert!(!host.has_owned_runtime());
    let record = store.load_for_home(&home).expect("migration record after rollback");
    assert!(
        record.migrated_at.is_none(),
        "failed take-over must not mark home completed"
    );
    assert!(
        record.offer_dismissed && !store.should_prompt_for_home(&home),
        "rolled-back take-over counts as answered and must not re-prompt on next launch"
    );
    assert!(
        store.load_pending_journals().is_empty(),
        "journal must be cleared after verified rollback"
    );

    // Verify the restored #5882 fence really holds on subsequent outage Recovery.
    let calls_before_recovery = partial_launcher.calls();
    host.release_after_readiness_loss();
    *state.lock().expect("state") = Served::Nothing;
    let recovery = boot(&host, Recovery).await;
    assert_eq!(recovery.phase, BootstrapPhase::Failed);
    assert_eq!(recovery.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(
        partial_launcher.calls(),
        calls_before_recovery,
        "restored external fence must never spawn bundled runtime on recovery"
    );
}

/// When startup crash-journal recovery leaves a home unrecovered
/// (`RollbackIncomplete`) and arms the `#5882` external fence, subsequent
/// `Recovery` bootstrap MUST stay fenced and never spawn Desktop's built-in
/// Runtime.
#[tokio::test(start_paused = true)]
async fn startup_recovery_fence_prevents_subsequent_bootstrap_from_spawning() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let home = tmp.path().join("home");
    std::fs::create_dir_all(&home).unwrap();

    let launcher = FakeLauncher::bundled();
    let host = runtime_host(FakeProbe::serving([Served::Nothing]), launcher.clone(), fast_settings());
    host.arm_external_fence_for_startup_recovery(origin(), home);

    let status = boot(&host, Recovery).await;
    assert_eq!(status.phase, BootstrapPhase::Failed);
    assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
    assert_eq!(
        launcher.calls(),
        0,
        "armed startup recovery fence must never spawn bundled runtime"
    );
}

/// Negative test for S1: when a partial bundled start helper fails on home A
/// with home A's `service.lock` FREE while an Unmanaged listener occupies the
/// port (and another home B may be running this same Desktop build), rollback
/// MUST NOT dispatch any stop (zero `stop` calls) and MUST fail closed as
/// incomplete without signalling any other home or listener.
#[tokio::test(start_paused = true)]
async fn s1_rollback_never_dispatches_stop_when_home_lock_is_free_and_unmanaged_holds_port() {
    let tmp = tempfile::tempdir().expect("tempdir");
    let home_a = tmp.path().join("home-a");
    std::fs::create_dir_all(&home_a).unwrap();

    // Unmanaged listener occupies origin, while home_a/runtime/service.lock is absent (Free).
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let host = RuntimeHost::new(
        FakeProbe::serving([Served::Ready(None)]),
        launcher.clone(),
        fast_settings(),
    );

    let stopped = host
        .stop_bundled_for_takeover_rollback(&origin(), &home_a, Duration::from_secs(1))
        .await;
    assert!(
        !stopped,
        "rollback must fail closed (incomplete) when home lock is Free and Unmanaged occupies port"
    );
    assert!(
        launcher.stops().is_empty(),
        "rollback must NEVER dispatch stop when home A's lock is Free and origin is Unmanaged (stops={:?})",
        launcher.stops()
    );
}

/// Host-level assertions backing `docs/plans/desktop-migration-unrecovered-state-table.md`:
/// exercises the REAL POSIX trampoline script and REAL `RuntimeHost::bootstrap(..., Retry)`
/// under the `#5882` external fence for every unrecovered stage (1/2, 3b/4a, 4b).
#[cfg(unix)]
#[tokio::test]
async fn unrecovered_state_table_rows_match_real_trampoline_and_host_retry_behavior() {
    use std::os::unix::fs::PermissionsExt;
    use std::process::Command;

    struct SharedProbe(Arc<Mutex<Presence>>);
    #[async_trait]
    impl HealthProbe for SharedProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            self.0.lock().unwrap().clone()
        }
    }

    let tmp = tempfile::tempdir().expect("tempdir");
    let home = tmp.path().join(".avibe");
    let app_dir = tmp.path().join("Application Support").join("bot.avibe.desktop");
    let rt_root = app_dir
        .join("runtime")
        .join("trees.noindex")
        .join("3.2.15")
        .join("aaaaaaaaaaaaaaaa");
    let py_bin = rt_root.join("python").join("bin").join("python3");
    std::fs::create_dir_all(&home).unwrap();
    std::fs::create_dir_all(py_bin.parent().unwrap()).unwrap();
    std::fs::create_dir_all(rt_root.join("bin")).unwrap();
    std::fs::write(rt_root.join(".avibe-runtime.json"), "{}\n").unwrap();
    // Stub bundled python3: prints the Desktop runtime identity it would start with.
    std::fs::write(
        &py_bin,
        "#!/bin/sh\nprintf 'MANAGED=%s ID=%s ARGS=%s\\n' \"${AVIBE_DESKTOP_MANAGED_RUNTIME:-}\" \"${AVIBE_DESKTOP_RUNTIME_ID:-}\" \"$*\"\nexit 0\n",
    )
    .unwrap();
    std::fs::set_permissions(&py_bin, std::fs::Permissions::from_mode(0o755)).unwrap();

    let pointer_path = app_dir.join(avibe_runtime_host::CURRENT_RUNTIME_POINTER_FILE_NAME);
    let pointer = avibe_runtime_host::CurrentRuntimePointer::new(
        "3.2.15".into(),
        bundle_id(),
        rt_root.clone(),
        py_bin.clone(),
        rt_root.join("tools/bin/node"),
        rt_root.join("tools/npm/bin/npm-cli.js"),
        app_dir.join("backends"),
    );
    avibe_runtime_host::trampoline::write_current_runtime_pointer(&pointer_path, &pointer).unwrap();

    // Real script launcher (Stages 1 & 2): starts Unmanaged service without Desktop runtime id.
    let script_vibe = tmp.path().join("bin-script").join("vibe");
    std::fs::create_dir_all(script_vibe.parent().unwrap()).unwrap();
    std::fs::write(
        &script_vibe,
        "#!/bin/sh\nprintf 'UNMANAGED_START ARGS=%s\\n' \"$*\"\nexit 0\n",
    )
    .unwrap();
    std::fs::set_permissions(&script_vibe, std::fs::Permissions::from_mode(0o755)).unwrap();

    // Real POSIX trampoline (Stages 4a & 4b) rendered by production code.
    let tramp_vibe = tmp.path().join("bin-tramp").join("vibe");
    std::fs::create_dir_all(tramp_vibe.parent().unwrap()).unwrap();
    let tramp_body = avibe_runtime_host::trampoline::render_unix_trampoline(&pointer_path).unwrap();
    std::fs::write(&tramp_vibe, tramp_body).unwrap();
    std::fs::set_permissions(&tramp_vibe, std::fs::Permissions::from_mode(0o755)).unwrap();

    // --- Rows 1 & 2: script launcher intact -> `vibe start` starts Unmanaged -> fenced Retry ADOPTS! ---
    let out_script = Command::new(&script_vibe)
        .arg("start")
        .env("AVIBE_HOME", &home)
        .output()
        .expect("run script vibe start");
    assert!(out_script.status.success());
    assert!(String::from_utf8_lossy(&out_script.stdout).contains("UNMANAGED_START ARGS=start"));

    let probe_state = Arc::new(Mutex::new(Presence::Unmanaged));
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
    let host = RuntimeHost::new(
        Arc::new(SharedProbe(probe_state.clone())),
        launcher.clone(),
        fast_settings(),
    );
    host.arm_external_fence_for_startup_recovery(origin(), home.clone());
    let retry_12 = boot(&host, Retry).await;
    assert_eq!(retry_12.phase, BootstrapPhase::Ready);
    assert_eq!(retry_12.notice.code, BootstrapNoticeCode::Adopted);
    assert_eq!(launcher.calls(), 0, "fenced Retry must never spawn bundled runtime");

    // --- Rows 3b & 4a: trampoline with VALID pointer -> `vibe start` runs bundled Mine -> fenced Retry rejects with RuntimeOwnershipLost! ---
    let out_tramp_valid = Command::new(&tramp_vibe)
        .arg("start")
        .env("AVIBE_HOME", &home)
        .env_remove("AVIBE_DESKTOP_MANAGED_RUNTIME")
        .env_remove("AVIBE_DESKTOP_RUNTIME_ID")
        .output()
        .expect("run trampoline vibe start (valid pointer)");
    assert!(
        out_tramp_valid.status.success(),
        "stderr={}",
        String::from_utf8_lossy(&out_tramp_valid.stderr)
    );
    let stdout_valid = String::from_utf8_lossy(&out_tramp_valid.stdout);
    assert!(
        stdout_valid.contains(&format!("MANAGED=1 ID={} ARGS=-I -B -m vibe start", bundle_id())),
        "trampoline start must launch Desktop-managed Mine: {stdout_valid}"
    );

    *probe_state.lock().unwrap() = Presence::Mine { ready: true };
    host.arm_external_fence_for_startup_recovery(origin(), home.clone());
    let retry_4a = boot(&host, Retry).await;
    assert_eq!(retry_4a.phase, BootstrapPhase::Failed);
    assert_eq!(
        retry_4a.notice.code,
        BootstrapNoticeCode::RuntimeOwnershipLost,
        "fenced Retry on same_external_origin does NOT adopt Presence::Mine"
    );
    assert_eq!(launcher.calls(), 0);

    // --- Row 4b: trampoline with MISSING pointer -> `vibe start` exits 1 pointing back to Desktop/CLI reinstall -> fenced Retry stays ExternalServiceUnavailable! ---
    std::fs::remove_file(&pointer_path).unwrap();
    let out_tramp_missing = Command::new(&tramp_vibe)
        .arg("start")
        .env("AVIBE_HOME", &home)
        .output()
        .expect("run trampoline vibe start (missing pointer)");
    assert!(!out_tramp_missing.status.success());
    let stderr_missing = String::from_utf8_lossy(&out_tramp_missing.stderr);
    assert!(
        stderr_missing.contains("Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script)."),
        "trampoline error must name both repair and CLI reinstall escape hatch: {stderr_missing}"
    );

    *probe_state.lock().unwrap() = Presence::Absent;
    host.arm_external_fence_for_startup_recovery(origin(), home.clone());
    let retry_4b = boot(&host, Retry).await;
    assert_eq!(retry_4b.phase, BootstrapPhase::Failed);
    assert_eq!(
        retry_4b.notice.code,
        BootstrapNoticeCode::ExternalServiceUnavailable,
        "fenced Retry with Absent service stays on ExternalServiceUnavailable"
    );
    assert_eq!(launcher.calls(), 0);
}

/// Host-level relaunch verification for Product's question on rows 3b, 4a, and 4b:
/// models "Quit Avibe Desktop, then open it again" end-to-end by running
/// `recover_pending_journal` against a real `MigrationStore`, real POSIX
/// trampoline files, real `current-runtime.json`, and real launcher backups,
/// followed by `RuntimeHost::bootstrap(..., Launch)` (if recovery cleared the
/// journal) or fenced `RuntimeHost::bootstrap(..., Recovery)` (if recovery
/// returned `RollbackIncomplete`), and executes the resulting terminal `vibe`!
#[cfg(unix)]
#[tokio::test]
async fn relaunch_recovery_state_table_confirms_each_3b_4a_4b_outcome() {
    use std::os::unix::fs::PermissionsExt;
    use std::path::Path;
    use std::process::Command;

    use avibe_runtime_host::migration::{
        recover_pending_journal, AutostartState, DatabaseRevisionCheck, ExternalVerbOutcome, JournalRecoveryOutcome,
        LockState, MigrationStore, TakeoverFailureReason, TakeoverOps, TakeoverTimeouts,
    };
    use avibe_runtime_host::trampoline::{
        backup_and_install_trampoline, is_desktop_trampoline_file, restore_trampoline_from_backup,
        trampoline_backup_exists, write_current_runtime_pointer, CurrentRuntimePointer,
    };

    struct SharedProbe(Arc<Mutex<Presence>>);
    #[async_trait]
    impl HealthProbe for SharedProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            self.0.lock().unwrap().clone()
        }
    }

    struct RealFsRelaunchOps {
        home: PathBuf,
        pointer_path: PathBuf,
        pointer: CurrentRuntimePointer,
        backup_root: PathBuf,
        probe_state: Arc<Mutex<Presence>>,
        lock_state: Arc<Mutex<LockState>>,
        allow_pointer_publish: bool,
    }

    #[async_trait]
    impl TakeoverOps for RealFsRelaunchOps {
        fn is_supported_platform(&self) -> bool {
            true
        }
        fn origin(&self) -> LoopbackOrigin {
            origin()
        }
        fn bound_avibe_home(&self) -> Option<PathBuf> {
            Some(self.home.clone())
        }
        fn has_bundled_runtime(&self) -> bool {
            true
        }
        fn bundled_runtime_version(&self) -> Option<String> {
            Some("3.2.15".into())
        }
        async fn expected_bundled_runtime_id(&self) -> Option<String> {
            Some(bundle_id())
        }
        async fn fetch_script_runtime_version(&self) -> Option<String> {
            Some("3.2.15".into())
        }
        async fn check_database_revision(&self, _h: &Path) -> DatabaseRevisionCheck {
            DatabaseRevisionCheck::Compatible
        }
        async fn resolve_verified_script_launcher(
            &self,
            _h: &Path,
        ) -> Result<PathBuf, avibe_runtime_host::LauncherVerificationError> {
            unreachable!()
        }
        async fn verify_recorded_launcher(&self, _h: &Path, recorded: &Path) -> bool {
            !is_desktop_trampoline_file(recorded) && recorded.exists()
        }
        async fn autostart_state(&self, _l: &Path, _h: &Path) -> AutostartState {
            AutostartState::Disabled
        }
        async fn autostart_off(&self, _l: &Path, _h: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn autostart_on(&self, _l: &Path, _h: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn stop_script(&self, _l: &Path, _h: &Path) -> ExternalVerbOutcome {
            ExternalVerbOutcome::Ok
        }
        async fn start_script(&self, launcher: &Path, _h: &Path) -> ExternalVerbOutcome {
            let ok = Command::new(launcher)
                .args(["start", "--no-open-browser"])
                .status()
                .is_ok_and(|s| s.success());
            if ok {
                *self.lock_state.lock().unwrap() = LockState::Held;
                *self.probe_state.lock().unwrap() = Presence::Unmanaged;
                ExternalVerbOutcome::Ok
            } else {
                ExternalVerbOutcome::ExitedNonZero
            }
        }
        async fn service_lock_state(&self, _h: &Path) -> LockState {
            *self.lock_state.lock().unwrap()
        }
        async fn verify_origin_owned_by_home(&self, _h: &Path) -> bool {
            true
        }
        async fn probe_presence(&self) -> Presence {
            self.probe_state.lock().unwrap().clone()
        }
        async fn probe_bundled_presence(&self) -> Presence {
            self.probe_state.lock().unwrap().clone()
        }
        fn clear_external_fence(&self) -> Option<avibe_runtime_host::ExternalFenceToken> {
            None
        }
        fn restore_external_fence(&self, _t: avibe_runtime_host::ExternalFenceToken) {}
        async fn restore_external_adoption(&self) -> bool {
            true
        }
        async fn start_bundled(&self, _h: &Path) -> avibe_runtime_host::migration::BundledStartResult {
            unreachable!()
        }
        async fn stop_bundled_for_rollback(&self, _h: &Path, _t: Duration) -> bool {
            true
        }
        async fn publish_current_runtime_pointer(&self) -> bool {
            if !self.allow_pointer_publish {
                return false;
            }
            write_current_runtime_pointer(&self.pointer_path, &self.pointer).is_ok()
        }
        fn planned_trampoline_backup_dir(&self, launcher: &Path) -> Option<PathBuf> {
            // Deterministic per-launcher dir matching trampoline::backup_dir_for_launcher.
            Some(self.backup_root.join(launcher.file_name()?))
        }
        async fn is_trampoline_installed(&self, launcher: &Path) -> bool {
            is_desktop_trampoline_file(launcher)
        }
        async fn trampoline_backup_exists(&self, backup_dir: &Path) -> bool {
            trampoline_backup_exists(backup_dir)
        }
        async fn install_trampoline(&self, _h: &Path, launcher: &Path) -> Result<PathBuf, TakeoverFailureReason> {
            backup_and_install_trampoline(launcher, &self.pointer_path, &self.backup_root)
                .map_err(|_| TakeoverFailureReason::TrampolineInstallFailed)
        }
        async fn verify_installed_trampoline(&self, launcher: &Path, home: &Path) -> bool {
            let out = Command::new(launcher)
                .args(["version", "--json"])
                .env("AVIBE_HOME", home)
                .env_remove("AVIBE_DESKTOP_MANAGED_RUNTIME")
                .env_remove("AVIBE_DESKTOP_RUNTIME_ID")
                .output();
            let Ok(out) = out else {
                return false;
            };
            if !out.status.success() {
                return false;
            }
            serde_json::from_slice::<serde_json::Value>(&out.stdout)
                .ok()
                .and_then(|v| v.get("version").and_then(|s| s.as_str()).map(str::to_owned))
                .as_deref()
                == Some("3.2.15")
        }
        async fn restore_trampoline_backup(&self, launcher: &Path, backup_dir: &Path) -> bool {
            if !is_desktop_trampoline_file(launcher) && launcher.exists() {
                return true;
            }
            restore_trampoline_from_backup(backup_dir)
        }
    }

    struct ScenarioEnv {
        _tmp: tempfile::TempDir,
        home: PathBuf,
        store: MigrationStore,
        pointer_path: PathBuf,
        pointer: CurrentRuntimePointer,
        backup_root: PathBuf,
        gen_vibe: PathBuf,
        stable_vibe: PathBuf,
    }

    fn make_scenario() -> ScenarioEnv {
        let tmp = tempfile::tempdir().expect("tempdir");
        let home = tmp.path().join(".avibe");
        let app_dir = tmp.path().join("Application Support").join("bot.avibe.desktop");
        let rt_root = app_dir
            .join("runtime")
            .join("trees.noindex")
            .join("3.2.15")
            .join("aaaaaaaaaaaaaaaa");
        let py_bin = rt_root.join("python").join("bin").join("python3");
        std::fs::create_dir_all(&home).unwrap();
        std::fs::create_dir_all(py_bin.parent().unwrap()).unwrap();
        std::fs::create_dir_all(rt_root.join("bin")).unwrap();
        std::fs::write(rt_root.join(".avibe-runtime.json"), "{}\n").unwrap();
        std::fs::write(
            &py_bin,
            "#!/bin/sh\nif [ \"$*\" = \"-I -B -m vibe version --json\" ]; then printf '{\"ok\":true,\"command\":\"version\",\"version\":\"3.2.15\"}\\n'; exit 0; fi\nif [ \"$*\" = \"-I -B -m vibe start\" ]; then printf 'TRAMPOLINE_MINE_START ID=%s\\n' \"${AVIBE_DESKTOP_RUNTIME_ID:-}\"; exit 0; fi\nexit 2\n",
        )
        .unwrap();
        std::fs::set_permissions(&py_bin, std::fs::Permissions::from_mode(0o755)).unwrap();

        let pointer_path = app_dir.join(avibe_runtime_host::CURRENT_RUNTIME_POINTER_FILE_NAME);
        let pointer = CurrentRuntimePointer::new(
            "3.2.15".into(),
            bundle_id(),
            rt_root.clone(),
            py_bin,
            rt_root.join("tools/bin/node"),
            rt_root.join("tools/npm/bin/npm-cli.js"),
            app_dir.join("backends"),
        );

        let gen_vibe = tmp.path().join("gen-bin").join("vibe");
        std::fs::create_dir_all(gen_vibe.parent().unwrap()).unwrap();
        std::fs::write(&gen_vibe, "#!/bin/sh\necho SCRIPT_OK\nexit 0\n").unwrap();
        std::fs::set_permissions(&gen_vibe, std::fs::Permissions::from_mode(0o755)).unwrap();

        let stable_vibe = tmp.path().join("local-bin").join("vibe");
        std::fs::create_dir_all(stable_vibe.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&gen_vibe, &stable_vibe).unwrap();

        ScenarioEnv {
            _tmp: tmp,
            home,
            store: MigrationStore::new(app_dir.join(avibe_runtime_host::MIGRATION_STATE_FILE_NAME)),
            pointer_path,
            pointer,
            backup_root: app_dir.join(avibe_runtime_host::LAUNCHER_BACKUPS_DIR_NAME),
            gen_vibe,
            stable_vibe,
        }
    }

    let timeouts = TakeoverTimeouts {
        release_timeout: Duration::from_secs(2),
        rollback_ready_timeout: Duration::from_secs(2),
        bundled_settle_timeout: Duration::from_secs(1),
        external_verb_timeout: Duration::from_secs(5),
        stop_settle_margin: Duration::from_secs(1),
        poll_interval: Duration::from_millis(20),
    };

    // Helper mirroring desktop/src-tauri/src/migration.rs::recover_pending_journals_on_startup
    // followed by initial Launch (if recovered) or fenced Recovery (if RollbackIncomplete).
    async fn simulate_relaunch(
        sc: &ScenarioEnv,
        ops: &RealFsRelaunchOps,
        probe_state: Arc<Mutex<Presence>>,
        timeouts: TakeoverTimeouts,
    ) -> (JournalRecoveryOutcome, BootstrapStatus) {
        let journal = sc
            .store
            .load_for_home(&sc.home)
            .and_then(|r| r.in_progress)
            .expect("pending journal");
        let rec =
            recover_pending_journal(ops, &sc.store, &sc.home, &journal, &BootstrapLog::disabled(), timeouts).await;
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
        let host = RuntimeHost::new(Arc::new(SharedProbe(probe_state)), launcher, fast_settings());
        let boot_status = if rec == JournalRecoveryOutcome::RollbackIncomplete {
            host.arm_external_fence_for_startup_recovery(origin(), sc.home.clone());
            boot(&host, Recovery).await
        } else {
            boot(&host, Launch).await
        };
        (rec, boot_status)
    }

    // Shared helper asserting Product's literal Form-3 recovery path for both 4a-iii and 4b-iii:
    // (a) real `install.sh` recognizes and replaces the Desktop trampoline via `uv_tool_install`,
    // (b) running `vibe start` invokes the reinstalled script launcher,
    // (c) fenced `RuntimeHost::bootstrap(..., Retry)` ADOPTS `Presence::Unmanaged` -> `Ready`.
    async fn assert_reinstall_then_vibe_start_then_fenced_retry_adopts(
        sc: &ScenarioEnv,
        probe: Arc<Mutex<Presence>>,
        label: &str,
    ) {
        let repo_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .expect("repo root");
        let install_sh = repo_root.join("install.sh");
        let trimmed_install_sh: String = std::fs::read_to_string(&install_sh)
            .expect("read install.sh")
            .lines()
            .filter(|line| line.trim() != r#"main "$@""#)
            .collect::<Vec<_>>()
            .join("\n");
        let fake_uv_dir = sc._tmp.path().join(format!("fake-uv-{label}"));
        std::fs::create_dir_all(&fake_uv_dir).unwrap();
        let fake_uv = fake_uv_dir.join("uv");
        let fake_uv_body = r##"#!/bin/sh
mkdir -p "$UV_TOOL_BIN_DIR"
cat > "$UV_TOOL_BIN_DIR/vibe" <<'STUB'
#!/bin/sh
if [ "$1" = "__activate-install" ] && [ "$2" = "--protocol-version" ]; then
  echo 2
  exit 0
fi
if [ "$1" = "__activate-install" ]; then
  launcher=""
  candidate=""
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --launcher) launcher="$2"; shift 2 ;;
      --candidate) candidate="$2"; shift 2 ;;
      *) shift ;;
    esac
  done
  ln -sf "$candidate" "$launcher"
  exit 0
fi
echo REINSTALLED_OK
exit 0
STUB
chmod +x "$UV_TOOL_BIN_DIR/vibe"
exit 0
"##;
        std::fs::write(&fake_uv, fake_uv_body).unwrap();
        std::fs::set_permissions(&fake_uv, std::fs::Permissions::from_mode(0o755)).unwrap();

        let reinstall_script = sc._tmp.path().join(format!("reinstall-{label}.sh"));
        let stable_bin_dir = sc.stable_vibe.parent().unwrap();
        let script_body = format!(
            "{trimmed_install_sh}\nexport PATH=\"{}:$PATH\"\nAVIBE_RUNTIME_HOME=\"{}\"\nVIBE_TOOL_BIN_DIR=\"{}\"\nis_desktop_trampoline \"{}\" || exit 41\nuv_tool_install avibe-os\n",
            fake_uv_dir.display(),
            sc.home.display(),
            stable_bin_dir.display(),
            sc.stable_vibe.display(),
        );
        std::fs::write(&reinstall_script, script_body).unwrap();
        let reinstall_out = Command::new("bash")
            .arg(&reinstall_script)
            .output()
            .expect("run install.sh uv_tool_install over trampoline");
        assert!(
            reinstall_out.status.success(),
            "[{label}] install.sh must recognize and replace trampoline: stdout={} stderr={}",
            String::from_utf8_lossy(&reinstall_out.stdout),
            String::from_utf8_lossy(&reinstall_out.stderr),
        );
        assert!(
            !is_desktop_trampoline_file(&sc.stable_vibe) && sc.stable_vibe.is_symlink(),
            "[{label}] install.sh must replace trampoline with activated generation symlink"
        );
        let start_out = Command::new(&sc.stable_vibe)
            .arg("start")
            .env("AVIBE_HOME", &sc.home)
            .output()
            .expect("run reinstalled vibe start");
        assert!(
            start_out.status.success(),
            "[{label}] reinstalled vibe start must succeed"
        );
        assert!(String::from_utf8_lossy(&start_out.stdout).contains("REINSTALLED_OK"));

        *probe.lock().unwrap() = Presence::Unmanaged;
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::Started);
        let host = RuntimeHost::new(Arc::new(SharedProbe(probe)), launcher.clone(), fast_settings());
        host.arm_external_fence_for_startup_recovery(origin(), sc.home.clone());
        let after_reinstall = boot(&host, Retry).await;
        assert_eq!(
            after_reinstall.phase,
            BootstrapPhase::Ready,
            "[{label}] fenced Retry must succeed"
        );
        assert_eq!(
            after_reinstall.notice.code,
            BootstrapNoticeCode::Adopted,
            "[{label}] fenced Retry must adopt Unmanaged"
        );
        assert_eq!(
            launcher.calls(),
            0,
            "[{label}] fenced Retry must never spawn bundled runtime"
        );
    }

    // === ROW 3b-i: Mine running, script launcher intact (pre-swap) -> Quit & reopen SUCCEEDS! ===
    {
        let sc = make_scenario();
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        let probe = Arc::new(Mutex::new(Presence::Mine { ready: true }));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Held)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::CompletedAlreadyRunning);
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);
        assert!(!sc.store.has_pending_journal(&sc.home), "journal cleared");
        assert!(sc.pointer_path.is_file(), "pointer published");
        assert!(is_desktop_trampoline_file(&sc.stable_vibe), "trampoline installed");
        assert!(ops.verify_installed_trampoline(&sc.stable_vibe, &sc.home).await);
    }

    // === ROW 3b-persistent (T2): Mine running, persistent publish failure -> every launch ends in RuntimeOwnershipLost ===
    {
        let sc = make_scenario();
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        let probe = Arc::new(Mutex::new(Presence::Mine { ready: true }));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Held)),
            allow_pointer_publish: false,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::RollbackIncomplete);
        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(
            status.notice.code,
            BootstrapNoticeCode::RuntimeOwnershipLost,
            "persistent case (a) failure keeps ending in RuntimeOwnershipLost on every launch (T2)"
        );
        assert!(sc.store.has_pending_journal(&sc.home));
    }

    // === ROW 4a-i: Trampoline swapped, VALID pointer, Mine running -> Quit & reopen SUCCEEDS! ===
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Mine { ready: true }));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Held)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::CompletedAlreadyRunning);
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert!(!sc.store.has_pending_journal(&sc.home));
        assert!(ops.verify_installed_trampoline(&sc.stable_vibe, &sc.home).await);
    }

    // === ROW 4a-ii: Trampoline swapped, VALID pointer, Absent, backup INTACT -> Quit & reopen ROLLS BACK cleanly! ===
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Absent));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Free)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::RolledBack);
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert_eq!(status.notice.code, BootstrapNoticeCode::Adopted);
        assert!(!sc.store.has_pending_journal(&sc.home));
        assert!(!is_desktop_trampoline_file(&sc.stable_vibe), "original script restored");
        assert_eq!(std::fs::read_link(&sc.stable_vibe).unwrap(), sc.gen_vibe);
    }

    // === ROW 4a-iii: Trampoline swapped, VALID pointer, Absent, backup UNRESTORABLE (target deleted) ===
    // First Quit & reopen ALONE loops to ExternalServiceUnavailable; running `vibe start` in terminal
    // starts Mine, and a SECOND Quit & reopen enters case (a) and recovers cleanly!
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        std::fs::remove_file(&sc.gen_vibe).unwrap(); // backup target gone -> restore fails!
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Absent));
        let lock = Arc::new(Mutex::new(LockState::Free));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: lock.clone(),
            allow_pointer_publish: true,
        };
        let (rec1, status1) = simulate_relaunch(&sc, &ops, probe.clone(), timeouts).await;
        assert_eq!(rec1, JournalRecoveryOutcome::RollbackIncomplete);
        assert_eq!(status1.phase, BootstrapPhase::Failed);
        assert_eq!(status1.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
        assert!(sc.store.has_pending_journal(&sc.home), "relaunch alone loops!");

        // Terminal `vibe start` through the valid trampoline starts Mine!
        let out = Command::new(&sc.stable_vibe)
            .arg("start")
            .env("AVIBE_HOME", &sc.home)
            .output()
            .unwrap();
        assert!(out.status.success());
        assert!(String::from_utf8_lossy(&out.stdout).contains("TRAMPOLINE_MINE_START"));
        *probe.lock().unwrap() = Presence::Mine { ready: true };
        *lock.lock().unwrap() = LockState::Held;

        // NOW Quit & reopen enters case (a), clears journal, and adopts Mine!
        let (rec2, status2) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec2, JournalRecoveryOutcome::CompletedAlreadyRunning);
        assert_eq!(status2.phase, BootstrapPhase::Ready);
        assert!(!sc.store.has_pending_journal(&sc.home));
    }

    // === ROW 4a-iii (Product Form-3 literal path): reinstall via real `install.sh` -> `vibe start` -> fenced Retry ADOPTS! ===
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        std::fs::remove_file(&sc.gen_vibe).unwrap(); // backup target gone -> restore fails!
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Absent));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Free)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe.clone(), timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::RollbackIncomplete);
        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);

        // Following Form 3 literally: (a) real install.sh over valid-pointer trampoline ->
        // (b) `vibe start` -> (c) fenced Retry ADOPTS `Presence::Unmanaged` -> Ready!
        assert_reinstall_then_vibe_start_then_fenced_retry_adopts(&sc, probe, "4a-iii").await;
    }

    // === ROW 4b-i: Trampoline swapped, MISSING pointer, Mine running -> Quit & reopen REPUBLISHES pointer & SUCCEEDS! ===
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        std::fs::remove_file(&sc.pointer_path).unwrap(); // pointer missing before relaunch!
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Mine { ready: true }));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Held)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::CompletedAlreadyRunning);
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert!(!sc.store.has_pending_journal(&sc.home));
        assert!(sc.pointer_path.is_file(), "case (a) republished missing pointer");
        assert!(ops.verify_installed_trampoline(&sc.stable_vibe, &sc.home).await);
    }

    // === ROW 4b-ii: Trampoline swapped, MISSING pointer, Absent, backup INTACT -> Quit & reopen ROLLS BACK cleanly! ===
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        std::fs::remove_file(&sc.pointer_path).unwrap();
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Absent));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Free)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe, timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::RolledBack);
        assert_eq!(status.phase, BootstrapPhase::Ready);
        assert!(!sc.store.has_pending_journal(&sc.home));
        assert!(!is_desktop_trampoline_file(&sc.stable_vibe));
    }

    // === ROW 4b-iii: Trampoline swapped, MISSING pointer, Absent, backup UNRESTORABLE -> TRUE CIRCLE! ===
    // Quit & reopen loops to ExternalServiceUnavailable WITHOUT republishing pointer, and terminal
    // `vibe start` still exits 1 pointing to Desktop/reinstall. Reinstalling CLI breaks the circle!
    {
        let sc = make_scenario();
        write_current_runtime_pointer(&sc.pointer_path, &sc.pointer).unwrap();
        let backup_dir = backup_and_install_trampoline(&sc.stable_vibe, &sc.pointer_path, &sc.backup_root).unwrap();
        std::fs::remove_file(&sc.pointer_path).unwrap();
        std::fs::remove_file(&sc.gen_vibe).unwrap(); // backup unrestorable!
        assert!(sc.store.begin_in_progress(
            &sc.home,
            sc.stable_vibe.clone(),
            false,
            Some(origin().as_str().into()),
            Some(bundle_id()),
        ));
        assert!(sc.store.mark_trampoline_backup(&sc.home, backup_dir));
        let probe = Arc::new(Mutex::new(Presence::Absent));
        let ops = RealFsRelaunchOps {
            home: sc.home.clone(),
            pointer_path: sc.pointer_path.clone(),
            pointer: sc.pointer.clone(),
            backup_root: sc.backup_root.clone(),
            probe_state: probe.clone(),
            lock_state: Arc::new(Mutex::new(LockState::Free)),
            allow_pointer_publish: true,
        };
        let (rec, status) = simulate_relaunch(&sc, &ops, probe.clone(), timeouts).await;
        assert_eq!(rec, JournalRecoveryOutcome::RollbackIncomplete);
        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert_eq!(status.notice.code, BootstrapNoticeCode::ExternalServiceUnavailable);
        assert!(
            !sc.pointer_path.exists(),
            "case (c) failure NEVER republishes missing pointer"
        );
        assert!(sc.store.has_pending_journal(&sc.home));

        // Terminal `vibe start` still fails with repair-or-reinstall message (TRUE CIRCLE without CLI reinstall!).
        let out = Command::new(&sc.stable_vibe)
            .arg("start")
            .env("AVIBE_HOME", &sc.home)
            .output()
            .unwrap();
        assert!(!out.status.success());
        assert!(String::from_utf8_lossy(&out.stderr)
            .contains("Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script)."));

        // Following Form 3 literally: (a) real install.sh over broken-pointer trampoline ->
        // (b) `vibe start` -> (c) fenced Retry ADOPTS `Presence::Unmanaged` -> Ready!
        assert_reinstall_then_vibe_start_then_fenced_retry_adopts(&sc, probe, "4b-iii").await;
    }
}

#[tokio::test(start_paused = true)]
async fn stop_new_runtime_for_rollback_covers_broken_cli_ready_slow_runtime_and_occupation() {
    use avibe_runtime_host::RollbackStopOutcome;

    let orig = origin();
    let fail_stop = |_: &str| CliOutcome::Failed {
        part: "cli_broken".into(),
    };
    let ok_stop = |_: &str| CliOutcome::Completed;
    let refused_stop = |_: &str| CliOutcome::Refused {
        reason: "other_owner".into(),
    };

    // Red test (a1, Finding 3): broken new CLI never launched anything ->
    // stop nothing and return Clear when absent or when old predecessor still serves.
    for served in [Served::Nothing, Served::Ready(Some(predecessor()))] {
        let launcher = FakeLauncher::bundled();
        let host = runtime_host(FakeProbe::serving([served]), launcher, fast_settings());
        assert_eq!(
            host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), fail_stop)
                .await,
            RollbackStopOutcome::Clear
        );
    }

    // Red test (a2, Finding 3): new Runtime WAS launched and failed, new CLI's stop is broken ->
    // stop via OLD bundle's command with new bundle_id and return Clear.
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
    launcher.answer_stop(CliOutcome::Failed {
        part: "cli_broken".into(),
    });
    let host = runtime_host(FakeProbe::serving([Served::Nothing]), launcher.clone(), fast_settings());
    assert_eq!(boot(&host, Launch).await.phase, BootstrapPhase::Failed);
    let old_stopped = Arc::new(Mutex::new(Vec::<String>::new()));
    let old_stopped_rec = old_stopped.clone();
    assert_eq!(
        host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), move |id| {
            old_stopped_rec.lock().unwrap().push(id.to_owned());
            CliOutcome::Completed
        })
        .await,
        RollbackStopOutcome::Clear
    );
    assert_eq!(*old_stopped.lock().unwrap(), vec![bundle_id()]);
    assert!(launcher.stops().is_empty());

    // Red test (b, Finding 1b): probes 0..1 during boot see Nothing; probe 2 (rollback initial)
    // sees healthy slow new Runtime is now Ready -> return NewRuntimeReady and NEVER stop it!
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Nothing, Served::Ready(Some(bundle_id()))]),
        launcher,
        fast_settings(),
    );
    assert_eq!(boot(&host, Launch).await.phase, BootstrapPhase::Failed);
    assert_eq!(
        host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), |_| {
            panic!("must never stop a ready new Runtime")
        })
        .await,
        RollbackStopOutcome::NewRuntimeReady
    );

    // Port held by another non-Avibe process (Unknown) => Occupied (Req 5).
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(FakeProbe::serving([Served::Starting]), launcher, fast_settings());
    assert_eq!(
        host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), ok_stop)
            .await,
        RollbackStopOutcome::Occupied
    );

    // Another service holds service.lock (stop Refused) while port is Absent, Unmanaged, or other Foreign => Occupied.
    for served in [
        Served::Nothing,
        Served::Ready(None),
        Served::Ready(Some("other-desktop-id".into())),
    ] {
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
        let host = runtime_host(
            FakeProbe::serving([Served::Nothing, Served::Nothing, Served::Nothing, served]),
            launcher,
            fast_settings(),
        );
        assert_eq!(boot(&host, Launch).await.phase, BootstrapPhase::Failed);
        assert_eq!(
            host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), refused_stop)
                .await,
            RollbackStopOutcome::Occupied
        );
    }

    // Active database migration => Occupied BEFORE issuing stop (probes 0..1 boot, probe 2 Migrating).
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
    let host = runtime_host(
        FakeProbe::serving([Served::Nothing, Served::Nothing, Served::Migrating, Served::Nothing]),
        launcher,
        fast_settings(),
    );
    assert_eq!(boot(&host, Launch).await.phase, BootstrapPhase::Failed);
    assert_eq!(
        host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), |_| {
            panic!("must not stop a Runtime while a database migration is active")
        })
        .await,
        RollbackStopOutcome::Occupied
    );

    // New Runtime still answering unready (UiMismatch) after stop => StopFailed.
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
    let host = runtime_host(
        FakeProbe::serving([
            Served::Nothing,
            Served::Nothing,
            Served::UiMismatch(bundle_id()),
            Served::UiMismatch(bundle_id()),
        ]),
        launcher,
        fast_settings(),
    );
    assert_eq!(boot(&host, Launch).await.phase, BootstrapPhase::Failed);
    assert_eq!(
        host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), ok_stop)
            .await,
        RollbackStopOutcome::StopFailed
    );

    // Launch helper still pending after timeout => StopFailed without issuing stop.
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(FakeProbe::serving([Served::Nothing]), launcher, fast_settings());
    assert_eq!(boot(&host, Launch).await.phase, BootstrapPhase::Failed);
    assert_eq!(
        host.stop_new_runtime_for_rollback(Some(&orig), Some(&predecessor()), |_| {
            panic!("must not stop or accept Clear while a launch helper is still pending")
        })
        .await,
        RollbackStopOutcome::StopFailed
    );
}

#[tokio::test(start_paused = true)]
async fn finding_a_timeout_with_uncollected_helper_requires_two_real_launches_before_rollback() {
    use avibe_runtime_host::update_rollback::{
        run_rollback_if_eligible, RollbackDecision, RollbackOps, SwapOutcome, UpdateRollbackRecord,
        UpdateRollbackStore, UPDATE_ROLLBACK_FILE,
    };
    use avibe_runtime_host::{DatabaseRevisionCheck, RollbackStopOutcome};
    use std::path::Path;

    struct HostRollbackOps<'a>(&'a RuntimeHost);
    impl RollbackOps for HostRollbackOps<'_> {
        fn is_exiting(&self) -> bool {
            false
        }
        fn has_uncollected_launch(&self) -> bool {
            self.0.has_uncollected_launch()
        }
        fn confirm_service_absent(&self) -> bool {
            false
        }
        fn fence_absent_home_for_swap(&self) -> avibe_runtime_host::update_rollback::HomeFenceOutcome {
            avibe_runtime_host::update_rollback::HomeFenceOutcome::Unavailable
        }
        fn check_old_bundle_and_db(&self, _: &Path, _: &str, _: Option<&str>) -> Option<DatabaseRevisionCheck> {
            Some(DatabaseRevisionCheck::Compatible)
        }
        fn stop_new_runtime(&self, _: Option<&str>, _: &Path) -> RollbackStopOutcome {
            RollbackStopOutcome::Clear
        }
        fn persist_skipped_version(&self, _: &str) -> std::io::Result<()> {
            Ok(())
        }
        fn swap_and_launch_old(&self, _: &Path, _: &str, _: Option<&str>) -> Result<SwapOutcome, String> {
            Ok(SwapOutcome::Swapped)
        }
    }

    let root = tempfile::tempdir().unwrap();
    let app_parent = root.path().join("Applications");
    std::fs::create_dir_all(&app_parent).unwrap();
    let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
    store
        .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
        .unwrap();

    // Case 1: helper still pending across timeout -> never counts, never rolls back (1 launch).
    let pending_launcher = FakeLauncher::bundled();
    let pending_host = runtime_host(
        FakeProbe::never_healthy(),
        pending_launcher.clone(),
        immediate_timeout_settings(),
    );
    let s1 = boot(&pending_host, Launch).await;
    assert_eq!(
        run_rollback_if_eligible(
            &store,
            "3.2.16",
            Launch,
            &s1,
            Some(&app_parent),
            &HostRollbackOps(&pending_host),
        ),
        RollbackDecision::WaitPendingLaunch
    );
    assert_eq!(pending_launcher.calls(), 1);
    assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

    // Case 2: helper #1 timed out with uncollected exit, Run 2 collects it (still 1 launch -> failed_starts = 1),
    // then Run 3 performs a REAL 2nd launch -> collected on Run 4 -> only NOW may rollback proceed (2 real launches).
    let launcher = FakeLauncher::bundled_exiting(LaunchExit::Failed);
    let host = runtime_host(
        FakeProbe::never_healthy(),
        launcher.clone(),
        immediate_timeout_settings(),
    );
    let ops = HostRollbackOps(&host);

    let r1 = boot(&host, Launch).await;
    assert_eq!(r1.notice.code, BootstrapNoticeCode::ReadyTimeout);
    assert_eq!(launcher.calls(), 1);
    assert_eq!(
        run_rollback_if_eligible(&store, "3.2.16", Launch, &r1, Some(&app_parent), &ops),
        RollbackDecision::WaitPendingLaunch
    );
    assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

    let r2 = boot(&host, Launch).await;
    assert_eq!(r2.notice.code, BootstrapNoticeCode::LauncherExited);
    assert_eq!(launcher.calls(), 1, "collecting helper #1 must not launch helper #2");
    assert_eq!(
        run_rollback_if_eligible(&store, "3.2.16", Launch, &r2, Some(&app_parent), &ops),
        RollbackDecision::RetryBeforeRollback
    );
    assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);

    let r3 = boot(&host, Launch).await;
    assert_eq!(
        launcher.calls(),
        2,
        "must make a real second launch before any rollback"
    );
    assert_eq!(
        run_rollback_if_eligible(&store, "3.2.16", Launch, &r3, Some(&app_parent), &ops),
        RollbackDecision::WaitPendingLaunch
    );

    let r4 = boot(&host, Launch).await;
    assert_eq!(launcher.calls(), 2);
    assert_eq!(
        run_rollback_if_eligible(&store, "3.2.16", Launch, &r4, Some(&app_parent), &ops),
        RollbackDecision::RolledBack
    );
}

#[tokio::test(start_paused = true)]
async fn handover_failed_with_confirmed_absence_collects_retries_then_succeeds_or_rolls_back() {
    use avibe_runtime_host::update_rollback::{
        cleanup_on_ready, run_rollback_if_eligible, RollbackDecision, RollbackOps, SwapOutcome, UpdateRollbackRecord,
        UpdateRollbackStore, MACOS_ROLLBACK_BACKUP_NAME, UPDATE_ROLLBACK_FILE,
    };
    use avibe_runtime_host::{DatabaseRevisionCheck, RollbackStopOutcome};
    use std::path::Path;

    struct ProbedRollbackOps<'a> {
        host: &'a RuntimeHost,
        home: &'a Path,
        service_absent: bool,
        exiting: bool,
        db_check: Option<DatabaseRevisionCheck>,
        stop_outcome: RollbackStopOutcome,
        verify_fence_held_in_db_check: bool,
        db_checks: std::cell::Cell<usize>,
    }

    impl RollbackOps for ProbedRollbackOps<'_> {
        fn is_exiting(&self) -> bool {
            self.exiting
        }
        fn has_uncollected_launch(&self) -> bool {
            self.host.has_uncollected_launch()
        }
        fn confirm_service_absent(&self) -> bool {
            self.service_absent
        }
        fn fence_absent_home_for_swap(&self) -> avibe_runtime_host::update_rollback::HomeFenceOutcome {
            match avibe_runtime_host::update_rollback::ServiceLockFence::try_acquire(self.home) {
                Ok(fence) => avibe_runtime_host::update_rollback::HomeFenceOutcome::Fenced(fence),
                Err(avibe_runtime_host::update_rollback::LockFenceError::Held) => {
                    avibe_runtime_host::update_rollback::HomeFenceOutcome::Occupied
                }
                Err(avibe_runtime_host::update_rollback::LockFenceError::Unavailable) => {
                    avibe_runtime_host::update_rollback::HomeFenceOutcome::Unavailable
                }
            }
        }
        fn check_old_bundle_and_db(&self, _: &Path, _: &str, _: Option<&str>) -> Option<DatabaseRevisionCheck> {
            let n = self.db_checks.get() + 1;
            self.db_checks.set(n);
            if self.verify_fence_held_in_db_check && n >= 2 {
                assert!(
                    matches!(
                        avibe_runtime_host::update_rollback::ServiceLockFence::try_acquire(self.home),
                        Err(avibe_runtime_host::update_rollback::LockFenceError::Held)
                    ),
                    "home service.lock fence must remain held across final DB preflight"
                );
            }
            self.db_check
        }
        fn stop_new_runtime(&self, _: Option<&str>, _: &Path) -> RollbackStopOutcome {
            if self.verify_fence_held_in_db_check {
                panic!("proven-absent handover must not dispatch build-wide stop_new_runtime");
            }
            self.stop_outcome
        }
        fn persist_skipped_version(&self, _: &str) -> std::io::Result<()> {
            Ok(())
        }
        fn swap_and_launch_old(&self, _: &Path, _: &str, _: Option<&str>) -> Result<SwapOutcome, String> {
            Ok(SwapOutcome::Swapped)
        }
    }

    // 1. Handover exit 2 with confirmed absence -> collects pending launch, retries once, and 2nd try succeeds.
    {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("avibe-home");
        std::fs::create_dir_all(home.join("runtime")).unwrap();
        let app_parent = root.path().join("Applications");
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        std::fs::create_dir_all(&backup).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
            .unwrap();

        // First launch fails with HandoverFailed (exit 2) while nothing serves; second launch reaches Ready.
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::HandoverFailed);
        let probe = FakeProbe::serving([
            Served::Nothing,                  // initial presence before launch 1
            Served::Nothing,                  // poll after launch 1 -> clears HandoverFailed
            Served::Nothing,                  // confirm_service_absent_for_rollback
            Served::Nothing,                  // initial presence before launch 2
            Served::Ready(Some(bundle_id())), // launch 2 becomes ready
        ]);
        let host = runtime_host(probe, launcher.clone(), fast_settings());

        let r1 = boot(&host, Launch).await;
        assert_eq!(r1.phase, BootstrapPhase::Failed);
        assert_eq!(r1.notice.code, BootstrapNoticeCode::RuntimeStopFailed);
        assert_eq!(launcher.calls(), 1);
        assert_eq!(launcher.handover_requests(), vec![true]);

        let parsed_origin = LoopbackOrigin::parse(&r1.origin).ok();
        let absent = host
            .confirm_service_absent_for_rollback(parsed_origin.as_ref(), Some(&home))
            .await;
        assert!(absent, "free service.lock + Absent /ready must confirm absence");
        let ops = ProbedRollbackOps {
            host: &host,
            home: &home,
            service_absent: absent,
            exiting: false,
            db_check: Some(DatabaseRevisionCheck::Compatible),
            stop_outcome: RollbackStopOutcome::Clear,
            verify_fence_held_in_db_check: false,
            db_checks: std::cell::Cell::new(0),
        };
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &r1, Some(&backup), &ops),
            RollbackDecision::RetryBeforeRollback
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);

        // Second try succeeds -> cleanup_on_ready clears rollback record and removes backup.
        let r2 = boot(&host, Launch).await;
        assert_eq!(r2.phase, BootstrapPhase::Ready);
        assert_eq!(launcher.calls(), 2);
        cleanup_on_ready(&store, "3.2.16", Some(&app_parent));
        assert_eq!(store.read().unwrap(), None);
        assert!(!backup.exists());
    }

    // 2. Uncollected launch timed out before exiting with HandoverFailed, then 2nd try ALSO fails -> rolls back.
    {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("avibe-home");
        std::fs::create_dir_all(home.join("runtime")).unwrap();
        let app_parent = root.path().join("Applications");
        let backup = app_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        std::fs::create_dir_all(&backup).unwrap();
        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
            .unwrap();

        let launcher = FakeLauncher::bundled_exiting(LaunchExit::HandoverFailed);
        let host = runtime_host(
            FakeProbe::serving([Served::Nothing]),
            launcher.clone(),
            immediate_timeout_settings(),
        );

        // Launch 1 times out with helper still uncollected -> WaitPendingLaunch.
        let r1 = boot(&host, Launch).await;
        assert_eq!(r1.notice.code, BootstrapNoticeCode::ReadyTimeout);
        assert_eq!(launcher.calls(), 1);
        let ops_wait = ProbedRollbackOps {
            host: &host,
            home: &home,
            service_absent: true,
            exiting: false,
            db_check: Some(DatabaseRevisionCheck::Compatible),
            stop_outcome: RollbackStopOutcome::Clear,
            verify_fence_held_in_db_check: false,
            db_checks: std::cell::Cell::new(0),
        };
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &r1, Some(&backup), &ops_wait),
            RollbackDecision::WaitPendingLaunch
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);

        // Run 2 collects the retained HandoverFailed exit without launching a 2nd helper -> RetryBeforeRollback.
        let r2 = boot(&host, Launch).await;
        assert_eq!(r2.notice.code, BootstrapNoticeCode::RuntimeStopFailed);
        assert_eq!(launcher.calls(), 1);
        let absent2 = host
            .confirm_service_absent_for_rollback(LoopbackOrigin::parse(&r2.origin).ok().as_ref(), Some(&home))
            .await;
        assert!(absent2);
        let ops2 = ProbedRollbackOps {
            host: &host,
            home: &home,
            service_absent: absent2,
            exiting: false,
            db_check: Some(DatabaseRevisionCheck::Compatible),
            stop_outcome: RollbackStopOutcome::Clear,
            verify_fence_held_in_db_check: false,
            db_checks: std::cell::Cell::new(0),
        };
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &r2, Some(&backup), &ops2),
            RollbackDecision::RetryBeforeRollback
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);

        // Run 3 makes a real 2nd launch (times out -> WaitPendingLaunch), Run 4 collects HandoverFailed -> RolledBack.
        let r3 = boot(&host, Launch).await;
        assert_eq!(launcher.calls(), 2);
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &r3, Some(&backup), &ops_wait),
            RollbackDecision::WaitPendingLaunch
        );

        let r4 = boot(&host, Launch).await;
        assert_eq!(r4.notice.code, BootstrapNoticeCode::RuntimeStopFailed);
        assert_eq!(launcher.calls(), 2);
        let absent4 = host
            .confirm_service_absent_for_rollback(LoopbackOrigin::parse(&r4.origin).ok().as_ref(), Some(&home))
            .await;
        assert!(absent4);
        let stop_outcome = host
            .stop_new_runtime_for_rollback(
                LoopbackOrigin::parse(&r4.origin).ok().as_ref(),
                Some(&predecessor()),
                |_| CliOutcome::Completed,
            )
            .await;
        assert_eq!(stop_outcome, RollbackStopOutcome::Clear);
        let ops4 = ProbedRollbackOps {
            host: &host,
            home: &home,
            service_absent: absent4,
            exiting: false,
            db_check: Some(DatabaseRevisionCheck::Compatible),
            stop_outcome,
            verify_fence_held_in_db_check: true,
            db_checks: std::cell::Cell::new(0),
        };
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &r4, Some(&backup), &ops4),
            RollbackDecision::RolledBack
        );
        assert!(
            avibe_runtime_host::update_rollback::ServiceLockFence::try_acquire(&home).is_ok(),
            "Swapped rollback must release service.lock before launching the restored app"
        );

        // Person ending the App in between aborts before mutating state or rolling back.
        store
            .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
            .unwrap();
        let ops_exiting = ProbedRollbackOps {
            host: &host,
            home: &home,
            service_absent: true,
            exiting: true,
            db_check: Some(DatabaseRevisionCheck::Compatible),
            stop_outcome: RollbackStopOutcome::Clear,
            verify_fence_held_in_db_check: false,
            db_checks: std::cell::Cell::new(0),
        };
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &r4, Some(&backup), &ops_exiting),
            RollbackDecision::Exiting
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);
    }
}

#[tokio::test(start_paused = true)]
async fn confirm_service_absent_for_rollback_fails_closed_on_every_unconfirmed_or_occupied_case() {
    use avibe_runtime_host::update_rollback::{
        run_rollback_if_eligible, RollbackDecision, RollbackOps, SwapOutcome, UpdateRollbackRecord,
        UpdateRollbackStore, UPDATE_ROLLBACK_FILE,
    };
    use avibe_runtime_host::{DatabaseRevisionCheck, RollbackStopOutcome};
    use std::path::Path;

    let root = tempfile::tempdir().unwrap();
    let home = root.path().join("avibe-home");
    let runtime_dir = home.join("runtime");
    std::fs::create_dir_all(&runtime_dir).unwrap();
    let orig = origin();

    // 1. Confirmed absent: valid origin, /ready returns Absent, home dir exists, service.lock free (missing or unlocked).
    let launcher = FakeLauncher::bundled();
    let host = runtime_host(FakeProbe::serving([Served::Nothing]), launcher.clone(), fast_settings());
    assert!(
        host.confirm_service_absent_for_rollback(Some(&orig), Some(&home)).await,
        "missing service.lock + Absent /ready is confirmed absent"
    );
    let lock_path = runtime_dir.join("service.lock");
    std::fs::write(&lock_path, b"99999\n").unwrap();
    assert!(
        host.confirm_service_absent_for_rollback(Some(&orig), Some(&home)).await,
        "stale unlocked service.lock + Absent /ready is confirmed absent"
    );

    // 2. Address that does not resolve (origin == None) is NO proof of absence.
    assert!(
        !host.confirm_service_absent_for_rollback(None, Some(&home)).await,
        "missing origin must never count as absent"
    );

    // 3. Unresolved home or non-existent home directory is NO proof of absence.
    assert!(
        !host.confirm_service_absent_for_rollback(Some(&orig), None).await,
        "unresolved home must never count as absent"
    );
    assert!(
        !host
            .confirm_service_absent_for_rollback(Some(&orig), Some(&root.path().join("missing-home")))
            .await,
        "missing home dir must never count as absent"
    );

    // 4. Question without an answer (probe times out past probe_timeout) is NO proof of absence
    //    and fails closed immediately without waiting the full 15 s drain window.
    let held_probe = HeldProbe::holding(0, [Served::Nothing]);
    let timed_out_host = RuntimeHost::new(held_probe, FakeLauncher::bundled(), fast_settings());
    let timeout_start = tokio::time::Instant::now();
    assert!(
        !timed_out_host
            .confirm_service_absent_for_rollback(Some(&orig), Some(&home))
            .await,
        "timed-out probe must never count as absent"
    );
    assert!(
        timeout_start.elapsed() < fast_settings().probe_timeout + Duration::from_secs(1),
        "timed-out probe must fail closed after one probe_timeout instead of waiting 15 s (elapsed {:?})",
        timeout_start.elapsed()
    );

    // 5. Any non-Absent presence (unknown/port taken, unmanaged CLI, foreign predecessor, own runtime, migration)
    //    must stay out. Unknown and Migrating fail closed immediately; live Avibe presence waits out the drain.
    for (label, served, immediate) in [
        ("unknown/other-port-listener", Served::Starting, true),
        ("migrating", Served::Migrating, true),
        ("unmanaged-cli", Served::Ready(None), false),
        ("foreign-predecessor", Served::Ready(Some(predecessor())), false),
        ("own-ready", Served::Ready(Some(bundle_id())), false),
        ("own-ui-mismatch", Served::UiMismatch(bundle_id()), false),
    ] {
        let busy_host = runtime_host(FakeProbe::serving([served]), FakeLauncher::bundled(), fast_settings());
        let started = tokio::time::Instant::now();
        assert!(
            !busy_host
                .confirm_service_absent_for_rollback(Some(&orig), Some(&home))
                .await,
            "{label} must never count as absent"
        );
        let elapsed = started.elapsed();
        if immediate {
            assert!(
                elapsed < Duration::from_secs(1),
                "{label} must fail closed immediately (elapsed {elapsed:?})"
            );
        } else {
            assert!(
                elapsed >= avibe_runtime_host::bootstrap::ROLLBACK_ABSENCE_WAIT
                    && elapsed <= avibe_runtime_host::bootstrap::ROLLBACK_ABSENCE_WAIT + Duration::from_secs(1),
                "{label} must stay bounded at ROLLBACK_ABSENCE_WAIT (elapsed {elapsed:?})"
            );
        }
    }

    // 6. Home taken by another (real OS exclusive lock on service.lock) while port is Absent -> NOT absent!
    let held_file = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock_path)
        .unwrap();
    held_file.lock().expect("acquire exclusive service.lock");
    let lock_start = tokio::time::Instant::now();
    assert!(
        !host.confirm_service_absent_for_rollback(Some(&orig), Some(&home)).await,
        "held service.lock must block absence confirmation even when /ready is Absent"
    );
    assert!(
        lock_start.elapsed() >= avibe_runtime_host::bootstrap::ROLLBACK_ABSENCE_WAIT
            && lock_start.elapsed() <= avibe_runtime_host::bootstrap::ROLLBACK_ABSENCE_WAIT + Duration::from_secs(1),
        "held service.lock must stay bounded at ROLLBACK_ABSENCE_WAIT (elapsed {:?})",
        lock_start.elapsed()
    );
    drop(held_file);
    assert!(
        host.confirm_service_absent_for_rollback(Some(&orig), Some(&home)).await,
        "once lock is released, absence is confirmed again"
    );

    // 7. Refused start (HandoverRefused -> RuntimeOwnershipLost) stays NotEligible even when confirmed absent.
    let app_parent = root.path().join("Applications");
    std::fs::create_dir_all(&app_parent).unwrap();
    let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
    store
        .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
        .unwrap();

    let refused_launcher = FakeLauncher::bundled_exiting(LaunchExit::HandoverRefused);
    let refused_host = runtime_host(FakeProbe::serving([Served::Nothing]), refused_launcher, fast_settings());
    let refused_status = boot(&refused_host, Launch).await;
    assert_eq!(refused_status.notice.code, BootstrapNoticeCode::RuntimeOwnershipLost);

    struct StaticAbsentOps<'a>(&'a RuntimeHost, bool);
    impl RollbackOps for StaticAbsentOps<'_> {
        fn is_exiting(&self) -> bool {
            false
        }
        fn has_uncollected_launch(&self) -> bool {
            self.0.has_uncollected_launch()
        }
        fn confirm_service_absent(&self) -> bool {
            self.1
        }
        fn fence_absent_home_for_swap(&self) -> avibe_runtime_host::update_rollback::HomeFenceOutcome {
            avibe_runtime_host::update_rollback::HomeFenceOutcome::Unavailable
        }
        fn check_old_bundle_and_db(&self, _: &Path, _: &str, _: Option<&str>) -> Option<DatabaseRevisionCheck> {
            Some(DatabaseRevisionCheck::Compatible)
        }
        fn stop_new_runtime(&self, _: Option<&str>, _: &Path) -> RollbackStopOutcome {
            RollbackStopOutcome::Clear
        }
        fn persist_skipped_version(&self, _: &str) -> std::io::Result<()> {
            Ok(())
        }
        fn swap_and_launch_old(&self, _: &Path, _: &str, _: Option<&str>) -> Result<SwapOutcome, String> {
            Ok(SwapOutcome::Swapped)
        }
    }

    assert_eq!(
        run_rollback_if_eligible(
            &store,
            "3.2.16",
            Launch,
            &refused_status,
            Some(&app_parent),
            &StaticAbsentOps(&refused_host, true),
        ),
        RollbackDecision::NotEligible
    );
    assert_eq!(store.read().unwrap().unwrap().failed_starts, 0);
}

#[tokio::test(start_paused = true)]
async fn confirm_service_absent_drains_five_second_shutdown_and_aborts_promptly_on_quit() {
    use avibe_runtime_host::bootstrap::ROLLBACK_ABSENCE_WAIT;
    use avibe_runtime_host::update_rollback::{
        run_rollback_if_eligible, RollbackDecision, RollbackOps, SwapOutcome, UpdateRollbackRecord, UpdateRollbackStore,
    };
    use avibe_runtime_host::{DatabaseRevisionCheck, RollbackStopOutcome};
    use std::path::Path;

    struct DynamicProbe {
        current: Mutex<Served>,
    }
    #[async_trait]
    impl HealthProbe for DynamicProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, expected: Option<&str>) -> Presence {
            let served = self.current.lock().unwrap().clone();
            match served {
                Served::Nothing => Presence::Absent,
                Served::Starting => Presence::Unknown,
                Served::Migrating => Presence::Migrating,
                Served::Ready(None) => Presence::Unmanaged,
                Served::Ready(Some(id)) => {
                    if Some(id.as_str()) == expected {
                        Presence::Mine { ready: true }
                    } else {
                        Presence::Foreign {
                            runtime_id: id,
                            ready: true,
                        }
                    }
                }
                Served::UiMismatch(id) => Presence::Foreign {
                    runtime_id: id,
                    ready: false,
                },
            }
        }
    }

    struct Ops<'a>(&'a RuntimeHost, bool, bool);
    impl RollbackOps for Ops<'_> {
        fn is_exiting(&self) -> bool {
            self.2
        }
        fn has_uncollected_launch(&self) -> bool {
            self.0.has_uncollected_launch()
        }
        fn confirm_service_absent(&self) -> bool {
            self.1
        }
        fn fence_absent_home_for_swap(&self) -> avibe_runtime_host::update_rollback::HomeFenceOutcome {
            avibe_runtime_host::update_rollback::HomeFenceOutcome::Unavailable
        }
        fn check_old_bundle_and_db(&self, _: &Path, _: &str, _: Option<&str>) -> Option<DatabaseRevisionCheck> {
            Some(DatabaseRevisionCheck::Compatible)
        }
        fn stop_new_runtime(&self, _: Option<&str>, _: &Path) -> RollbackStopOutcome {
            RollbackStopOutcome::Clear
        }
        fn persist_skipped_version(&self, _: &str) -> std::io::Result<()> {
            Ok(())
        }
        fn swap_and_launch_old(&self, _: &Path, _: &str, _: Option<&str>) -> Result<SwapOutcome, String> {
            Ok(SwapOutcome::Swapped)
        }
    }

    let root = tempfile::tempdir().unwrap();
    let home = root.path().join("avibe-home");
    let runtime_dir = home.join("runtime");
    std::fs::create_dir_all(&runtime_dir).unwrap();
    let lock_path = runtime_dir.join("service.lock");
    let app_parent = root.path().join("Applications");
    std::fs::create_dir_all(&app_parent).unwrap();
    let orig = origin();

    // Case 1a: old page answers Foreign for 5 s, then exits -> confirmed absent -> RetryBeforeRollback.
    {
        let store = UpdateRollbackStore::new(root.path().join("rb-page-5s.json"));
        store
            .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
            .unwrap();
        let probe = Arc::new(DynamicProbe {
            current: Mutex::new(Served::Ready(Some(predecessor()))),
        });
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::HandoverFailed);
        let host = RuntimeHost::new(probe.clone(), launcher, fast_settings());
        let failed = boot(&host, Launch).await;
        assert_eq!(failed.notice.code, BootstrapNoticeCode::RuntimeStopFailed);

        let probe_release = probe.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(5)).await;
            *probe_release.current.lock().unwrap() = Served::Nothing;
        });

        let started = tokio::time::Instant::now();
        let absent = host
            .confirm_service_absent_for_rollback_with_wait(Some(&orig), Some(&home), ROLLBACK_ABSENCE_WAIT, || false)
            .await;
        let elapsed = started.elapsed();
        assert!(absent, "page disappearing after 5 s must confirm absence");
        assert!(
            elapsed >= Duration::from_secs(5) && elapsed < Duration::from_secs(7),
            "must resume soon after the 5 s exit (elapsed {elapsed:?})"
        );
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                Launch,
                &failed,
                Some(&app_parent),
                &Ops(&host, absent, false)
            ),
            RollbackDecision::RetryBeforeRollback
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);
    }

    // Case 1b: /ready is already Absent, service.lock held for 5 s then released -> RetryBeforeRollback.
    {
        let store = UpdateRollbackStore::new(root.path().join("rb-lock-5s.json"));
        store
            .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
            .unwrap();
        let launcher = FakeLauncher::bundled_exiting(LaunchExit::HandoverFailed);
        let host = runtime_host(FakeProbe::serving([Served::Nothing]), launcher, fast_settings());
        let failed = boot(&host, Launch).await;
        assert_eq!(failed.notice.code, BootstrapNoticeCode::RuntimeStopFailed);

        let held_file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&lock_path)
            .unwrap();
        held_file.lock().expect("acquire exclusive service.lock");
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(5)).await;
            drop(held_file);
        });

        let started = tokio::time::Instant::now();
        let absent = host
            .confirm_service_absent_for_rollback_with_wait(Some(&orig), Some(&home), ROLLBACK_ABSENCE_WAIT, || false)
            .await;
        let elapsed = started.elapsed();
        assert!(absent, "service.lock released after 5 s must confirm absence");
        assert!(
            elapsed >= Duration::from_secs(5) && elapsed < Duration::from_secs(7),
            "must detect lock release promptly after 5 s (elapsed {elapsed:?})"
        );
        assert_eq!(
            run_rollback_if_eligible(
                &store,
                "3.2.16",
                Launch,
                &failed,
                Some(&app_parent),
                &Ops(&host, absent, false)
            ),
            RollbackDecision::RetryBeforeRollback
        );
        assert_eq!(store.read().unwrap().unwrap().failed_starts, 1);
    }

    // Case 2: quit in between ends the bounded wait promptly (for both answering page and held lock).
    {
        let probe = Arc::new(DynamicProbe {
            current: Mutex::new(Served::Ready(Some(predecessor()))),
        });
        let host = RuntimeHost::new(probe, FakeLauncher::bundled(), fast_settings());
        let quit = Arc::new(AtomicBool::new(false));
        let quit_trigger = quit.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(1)).await;
            quit_trigger.store(true, Ordering::SeqCst);
        });
        let started = tokio::time::Instant::now();
        let absent = host
            .confirm_service_absent_for_rollback_with_wait(Some(&orig), Some(&home), ROLLBACK_ABSENCE_WAIT, || {
                quit.load(Ordering::SeqCst)
            })
            .await;
        let elapsed = started.elapsed();
        assert!(!absent, "quit during page drain must return false");
        assert!(
            elapsed >= Duration::from_secs(1) && elapsed < Duration::from_secs(2),
            "quit must interrupt the 15 s drain wait promptly (elapsed {elapsed:?})"
        );
    }
    {
        let host = runtime_host(
            FakeProbe::serving([Served::Nothing]),
            FakeLauncher::bundled(),
            fast_settings(),
        );
        let held_file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(&lock_path)
            .unwrap();
        held_file.lock().expect("acquire exclusive service.lock");
        let quit = Arc::new(AtomicBool::new(false));
        let quit_trigger = quit.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_secs(1)).await;
            quit_trigger.store(true, Ordering::SeqCst);
        });
        let started = tokio::time::Instant::now();
        let absent = host
            .confirm_service_absent_for_rollback_with_wait(Some(&orig), Some(&home), ROLLBACK_ABSENCE_WAIT, || {
                quit.load(Ordering::SeqCst)
            })
            .await;
        let elapsed = started.elapsed();
        drop(held_file);
        assert!(!absent, "quit during lock drain must return false");
        assert!(
            elapsed >= Duration::from_secs(1) && elapsed < Duration::from_secs(2),
            "quit must interrupt the 15 s lock wait promptly (elapsed {elapsed:?})"
        );
    }

    // Case 3: a probe hanging right at the deadline cannot stretch the 15 s bound to 20 s.
    {
        let held_at_end = HeldProbe::holding(1, [Served::Ready(Some(predecessor())), Served::Nothing]);
        let host = RuntimeHost::new(held_at_end, FakeLauncher::bundled(), fast_settings());
        let started = tokio::time::Instant::now();
        let absent = host
            .confirm_service_absent_for_rollback_with_wait(Some(&orig), Some(&home), Duration::from_secs(1), || false)
            .await;
        let elapsed = started.elapsed();
        assert!(!absent, "probe hanging past deadline must fail closed");
        assert!(
            elapsed <= Duration::from_secs(1) + Duration::from_millis(50),
            "deadline must cap probe work, not just sleeps (elapsed {elapsed:?})"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn fence_absent_home_and_post_pause_retry_state_block_concurrent_writers_and_occupancy() {
    use avibe_runtime_host::bootstrap::PostPauseRetryState;
    use avibe_runtime_host::update_rollback::{HomeFenceOutcome, ServiceLockFence};

    let root = tempfile::tempdir().unwrap();
    let home = root.path().join("avibe-home");
    let runtime_dir = home.join("runtime");
    std::fs::create_dir_all(&runtime_dir).unwrap();
    let lock_path = runtime_dir.join("service.lock");
    let orig = origin();

    // 1. fence_absent_home_for_rollback holds an exclusive OS lock on service.lock while Fenced,
    //    blocking any concurrent external start/migration until dropped.
    let absent_host = runtime_host(
        FakeProbe::serving([Served::Nothing]),
        FakeLauncher::bundled(),
        fast_settings(),
    );
    let fenced = absent_host
        .fence_absent_home_for_rollback(Some(&orig), Some(&home))
        .await;
    let HomeFenceOutcome::Fenced(fence) = fenced else {
        panic!("expected Fenced on absent home");
    };
    assert!(
        matches!(
            ServiceLockFence::try_acquire(&home),
            Err(avibe_runtime_host::update_rollback::LockFenceError::Held)
        ),
        "active home fence must exclude external service.lock writers"
    );
    drop(fence);
    assert!(
        ServiceLockFence::try_acquire(&home).is_ok(),
        "dropping fence must release service.lock"
    );

    // 2. If another service holds service.lock when fencing begins:
    //    - Absent / Foreign / Unknown / Migrating -> Occupied (never Fenced!).
    //    - Verified ready Mine holding service.lock -> NewRuntimeReady (adoption only, never swap!).
    let external = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock_path)
        .unwrap();
    external.lock().expect("external service holds lock");
    assert!(matches!(
        absent_host
            .fence_absent_home_for_rollback(Some(&orig), Some(&home))
            .await,
        HomeFenceOutcome::Occupied
    ));
    let foreign_holding_lock = runtime_host(
        FakeProbe::serving([Served::Ready(Some(predecessor()))]),
        FakeLauncher::bundled(),
        fast_settings(),
    );
    assert!(matches!(
        foreign_holding_lock
            .fence_absent_home_for_rollback(Some(&orig), Some(&home))
            .await,
        HomeFenceOutcome::Occupied
    ));
    let late_ready_holding_lock = runtime_host(
        FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
        FakeLauncher::bundled(),
        fast_settings(),
    );
    assert!(matches!(
        late_ready_holding_lock
            .fence_absent_home_for_rollback(Some(&orig), Some(&home))
            .await,
        HomeFenceOutcome::NewRuntimeReady
    ));
    drop(external);

    // 3. With service.lock free, ready Mine -> NewRuntimeReady; other listeners -> Occupied.
    let ready_host = runtime_host(
        FakeProbe::serving([Served::Ready(Some(bundle_id()))]),
        FakeLauncher::bundled(),
        fast_settings(),
    );
    assert!(matches!(
        ready_host
            .fence_absent_home_for_rollback(Some(&orig), Some(&home))
            .await,
        HomeFenceOutcome::NewRuntimeReady
    ));
    for served in [
        Served::Starting,
        Served::Migrating,
        Served::Ready(None),
        Served::Ready(Some(predecessor())),
    ] {
        let busy_host = runtime_host(FakeProbe::serving([served]), FakeLauncher::bundled(), fast_settings());
        assert!(matches!(
            busy_host.fence_absent_home_for_rollback(Some(&orig), Some(&home)).await,
            HomeFenceOutcome::Occupied
        ));
    }

    // 4. Mixed sequence: Launch 1 fails with HandoverFailed (absent) -> RetryBeforeRollback;
    //    Launch 2 fails with ordinary LauncherExited (home still absent) -> fenced rollback
    //    WITHOUT dispatching stop_new_runtime!
    {
        use avibe_runtime_host::update_rollback::{
            run_rollback_if_eligible, RollbackDecision, RollbackOps, SwapOutcome, UpdateRollbackRecord,
            UpdateRollbackStore, UPDATE_ROLLBACK_FILE,
        };
        use avibe_runtime_host::{DatabaseRevisionCheck, RollbackStopOutcome};

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        store
            .write(&UpdateRollbackRecord::pending("3.2.15", "3.2.16", Some(predecessor())))
            .unwrap();
        let app_parent = root.path().join("Applications");
        std::fs::create_dir_all(&app_parent).unwrap();

        struct MixedOps<'a>(&'a RuntimeHost, &'a std::path::Path);
        impl RollbackOps for MixedOps<'_> {
            fn is_exiting(&self) -> bool {
                false
            }
            fn has_uncollected_launch(&self) -> bool {
                self.0.has_uncollected_launch()
            }
            fn confirm_service_absent(&self) -> bool {
                true
            }
            fn fence_absent_home_for_swap(&self) -> HomeFenceOutcome {
                match ServiceLockFence::try_acquire(self.1) {
                    Ok(fence) => HomeFenceOutcome::Fenced(fence),
                    Err(_) => HomeFenceOutcome::Occupied,
                }
            }
            fn check_old_bundle_and_db(
                &self,
                _: &std::path::Path,
                _: &str,
                _: Option<&str>,
            ) -> Option<DatabaseRevisionCheck> {
                Some(DatabaseRevisionCheck::Compatible)
            }
            fn stop_new_runtime(&self, _: Option<&str>, _: &std::path::Path) -> RollbackStopOutcome {
                panic!("mixed handover -> ordinary failure on absent home must not dispatch global stop")
            }
            fn persist_skipped_version(&self, _: &str) -> std::io::Result<()> {
                Ok(())
            }
            fn swap_and_launch_old(
                &self,
                _: &std::path::Path,
                _: &str,
                _: Option<&str>,
            ) -> Result<SwapOutcome, String> {
                Ok(SwapOutcome::Swapped)
            }
        }

        let h1 = runtime_host(
            FakeProbe::serving([Served::Nothing]),
            FakeLauncher::bundled_exiting(LaunchExit::HandoverFailed),
            fast_settings(),
        );
        let s1 = boot(&h1, Launch).await;
        assert_eq!(s1.notice.code, BootstrapNoticeCode::RuntimeStopFailed);
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &s1, Some(&app_parent), &MixedOps(&h1, &home)),
            RollbackDecision::RetryBeforeRollback
        );

        let h2 = runtime_host(
            FakeProbe::serving([Served::Nothing]),
            FakeLauncher::bundled_exiting(LaunchExit::Failed),
            fast_settings(),
        );
        let s2 = boot(&h2, Launch).await;
        assert_eq!(s2.notice.code, BootstrapNoticeCode::LauncherExited);
        assert_eq!(
            run_rollback_if_eligible(&store, "3.2.16", Launch, &s2, Some(&app_parent), &MixedOps(&h2, &home)),
            RollbackDecision::RolledBack
        );
    }

    // 5. post_pause_retry_state + adopt_ready_without_launch:
    //    Absent + free lock -> Proceed; Mine/Unmanaged ready -> AdoptReady (adopts with 0 launches);
    //    if readiness disappears before adoption -> adopt_ready_without_launch returns None with 0 launches!
    assert_eq!(
        absent_host.post_pause_retry_state(Some(&orig), Some(&home)).await,
        PostPauseRetryState::Proceed
    );
    for served in [Served::Ready(Some(bundle_id())), Served::Ready(None)] {
        let adopt_launcher = FakeLauncher::bundled();
        let adopt_host = runtime_host(FakeProbe::serving([served]), adopt_launcher.clone(), fast_settings());
        assert_eq!(
            adopt_host.post_pause_retry_state(Some(&orig), Some(&home)).await,
            PostPauseRetryState::AdoptReady
        );
        let adopted = adopt_host
            .adopt_ready_without_launch(&avibe_runtime_host::DiscardStatus, &orig)
            .await;
        assert!(adopted.is_some_and(|s| s.phase == BootstrapPhase::Ready));
        assert_eq!(adopt_launcher.calls(), 0, "adoption-only must never spawn a helper");
    }
    for disappeared in [
        Served::Nothing,
        Served::Starting,
        Served::Migrating,
        Served::Ready(Some(predecessor())),
    ] {
        let vanished_launcher = FakeLauncher::bundled();
        let vanished_host = runtime_host(
            FakeProbe::serving([disappeared]),
            vanished_launcher.clone(),
            fast_settings(),
        );
        assert!(
            vanished_host
                .adopt_ready_without_launch(&avibe_runtime_host::DiscardStatus, &orig)
                .await
                .is_none(),
            "disappeared/unready listener must return None without launching"
        );
        assert_eq!(vanished_launcher.calls(), 0, "abstained adoption must never spawn");
    }
    for served in [
        Served::Starting,
        Served::Migrating,
        Served::Ready(Some(predecessor())),
        Served::UiMismatch(bundle_id()),
    ] {
        let abstain_host = runtime_host(FakeProbe::serving([served]), FakeLauncher::bundled(), fast_settings());
        assert_eq!(
            abstain_host.post_pause_retry_state(Some(&orig), Some(&home)).await,
            PostPauseRetryState::Abstain
        );
    }
    let held_after_pause = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(&lock_path)
        .unwrap();
    held_after_pause.lock().expect("lock acquired during 30 s pause");
    assert_eq!(
        absent_host.post_pause_retry_state(Some(&orig), Some(&home)).await,
        PostPauseRetryState::Abstain
    );
    drop(held_after_pause);
}
