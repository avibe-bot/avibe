//! The upgrade through a synthetic Runtime that answers the released loopback
//! endpoints, over the real coordinator and a Runtime host that adopted it.
use super::*;
use crate::{
    instance_client::{
        account::Passkeys,
        coordinator::ClientView,
        protocol::{ClientState, ClientTarget},
        storage::{ConnectionStore, Credentials},
        transport::{Request, Response, Transport},
    },
    launcher::ClaimHelperCommand,
    BootstrapPhase, BootstrapTrigger, DiscardStatus, HealthProbe, LaunchError, LaunchedRuntime, Presence,
    ResolvedRuntimeLauncher, RuntimeHostSettings, RuntimeLauncher,
};
use reqwest::header::{HeaderMap, SET_COOKIE};
use std::sync::Mutex as StdMutex;

type Result<T> = std::result::Result<T, ClientError>;

const ORIGIN: &str = "http://127.0.0.1:40125";

/// A Runtime that predates the claim protocol until it is upgraded.
#[derive(Default)]
struct Runtime {
    managed: bool,
    prereleases: bool,
    /// An update is offered on the stable channel.
    stable_update: bool,
    /// An update is offered once prereleases are on.
    prerelease_update: bool,
    /// The update is a silent release: only a check finds it.
    silent: bool,
    /// Before standalone checks: no `/api/update/check`.
    no_check: bool,
    upgrade_refused: bool,
    /// Cut `POST /api/upgrade` without an answer from Avibe (`network_unavailable`).
    cut_upgrade_request: bool,
    /// Omit the `/api/version.install` key (older Runtime without install progress).
    omit_install_field: bool,
    /// How many `/api/version` polls after a cut `/api/upgrade` still report `install` running.
    install_polls_after_cut: StdMutex<usize>,
    /// Optional single clear-read gap (1 poll with `install: null` on old version) before upgrading.
    single_gap_after_install: StdMutex<usize>,
    /// After `install_polls_after_cut` runs out, keep answering the old version with `install: null` (real server failure).
    fail_after_cut: bool,
    /// The upgrade is accepted, but the Runtime never comes back newer.
    never_restarts: bool,
    /// The newer Runtime still has no claim protocol.
    still_old: bool,
    /// The claim protocol is already there.
    current: bool,
    /// No local description (before 3.2.6rc16); what the owner's config
    /// projection says about the pairing.
    describes: bool,
    paired: Option<&'static str>,
    /// How many claim-route probes are answered 503 before and after the
    /// upgrade, as a Runtime that is busy or restarting.
    unavailable: StdMutex<(usize, usize)>,
    state: StdMutex<(bool, bool)>, // (prereleases switched on here, upgraded)
    calls: StdMutex<Vec<String>>,
}
impl Runtime {
    fn calls(&self) -> Vec<String> {
        self.calls.lock().unwrap().clone()
    }
}
#[async_trait::async_trait]
impl Transport for Runtime {
    async fn send(&self, r: Request) -> Result<Response> {
        assert_eq!(r.url.origin().ascii_serialization(), ORIGIN);
        let path = r.url.path().to_owned();
        self.calls.lock().unwrap().push(format!("{} {path}", r.method));
        let mut headers = HeaderMap::new();
        let (switched, upgraded) = *self.state.lock().unwrap();
        let prereleases = self.prereleases || switched;
        let offered = !upgraded && (self.stable_update || (prereleases && self.prerelease_update));
        let upgrade_sent = self.calls.lock().unwrap().iter().any(|c| c == "POST /api/upgrade");
        let version = |checked: bool| {
            let mut installing = false;
            if self.cut_upgrade_request && upgrade_sent && !upgraded {
                let mut left = self.install_polls_after_cut.lock().unwrap();
                if *left > 0 {
                    *left -= 1;
                    installing = true;
                }
            }
            let mut payload = json!({
                "current": if upgraded { "3.2.9rc1" } else { "3.2.7" },
                "latest": "3.2.9rc1",
                "has_update": offered && (checked || !self.silent),
                "prereleases": prereleases,
                "managed_by": if self.managed { json!("desktop") } else { Value::Null },
            });
            if !self.omit_install_field {
                payload["install"] = if installing {
                    json!({"phase": "installing", "target": "3.2.9rc1", "started_at": "2026-12-23T00:00:00Z"})
                } else {
                    Value::Null
                };
            }
            payload
        };
        let (status, body) = match (r.method.as_str(), path.as_str()) {
            ("GET", "/api/version") => {
                if self.cut_upgrade_request && upgrade_sent && !upgraded && !self.never_restarts && !self.fail_after_cut
                {
                    let left = *self.install_polls_after_cut.lock().unwrap();
                    if left == 0 {
                        let mut gap = self.single_gap_after_install.lock().unwrap();
                        if *gap > 0 {
                            *gap -= 1;
                        } else {
                            self.state.lock().unwrap().1 = true;
                        }
                    }
                }
                let (_, now_upgraded) = *self.state.lock().unwrap();
                let body = if now_upgraded {
                    json!({
                        "current": "3.2.9rc1",
                        "latest": "3.2.9rc1",
                        "has_update": false,
                        "prereleases": prereleases,
                        "managed_by": Value::Null,
                        "install": Value::Null,
                    })
                } else {
                    version(false)
                };
                (200, body)
            }
            ("POST", "/api/update/check") if self.no_check => (404, Value::Null),
            ("POST", "/api/update/check") => {
                assert_eq!(r.body, Some(json!({})));
                assert_eq!(r.headers["x-vibe-csrf-token"], "fixture");
                (200, json!({"ok": true, "snapshot": version(true)}))
            }
            ("GET", "/api/csrf-token") => {
                headers.insert(SET_COOKIE, "vibe_csrf_token=fixture; Path=/".parse().unwrap());
                (200, json!({"csrf_token": "fixture"}))
            }
            ("POST", "/api/update/prereleases") => {
                assert_eq!(r.body, Some(json!({"enabled": true})));
                assert_eq!(r.headers["origin"], ORIGIN);
                self.state.lock().unwrap().0 = true;
                (200, json!({"ok": true}))
            }
            ("POST", "/api/upgrade") => {
                // The released request: no confirmation field, CSRF and Origin as the Workbench sends,
                // naming the offer to install exactly.
                assert_eq!(r.body, Some(json!({"target_version": "3.2.9rc1"})));
                assert_eq!(r.headers["x-vibe-csrf-token"], "fixture");
                if self.managed {
                    (200, json!({"ok": false, "code": "desktop_managed_runtime"}))
                } else if self.upgrade_refused {
                    (200, json!({"ok": false, "message": "Upgrade failed."}))
                } else if self.cut_upgrade_request {
                    return Err(ClientError::new("network_unavailable"));
                } else {
                    if !self.never_restarts {
                        self.state.lock().unwrap().1 = true;
                    }
                    (200, json!({"ok": true, "restarting": true}))
                }
            }
            ("POST", "/api/desktop/claim/v1/admit") => {
                // The probe: an owner POST with an empty body. The handler refuses
                // it; a Runtime without the route answers its unknown-API 404.
                assert_eq!(r.body, Some(json!({})));
                assert_eq!(r.headers["x-vibe-csrf-token"], "fixture");
                let mut unavailable = self.unavailable.lock().unwrap();
                let left = if upgraded {
                    &mut unavailable.1
                } else {
                    &mut unavailable.0
                };
                let has = self.current || (upgraded && !self.still_old);
                if *left > 0 {
                    *left -= 1;
                    (503, Value::Null)
                } else {
                    (if has { 400 } else { 404 }, Value::Null)
                }
            }
            ("GET", "/api/desktop/local-instance") if self.describes || upgraded => (
                200,
                json!({"schema_version":1,"installation_id":null,"device_name":"Studio","binding_revision":"r",
                    "pairing":null,"remote_access":{"configured_enabled":false,"requested":false,"running":false}}),
            ),
            ("GET", "/api/desktop/local-instance") => (404, Value::Null),
            // The released shape: `vibe_cloud` is the config dataclass with
            // credentials removed, plus `paired`; remote-access status has no ID.
            ("GET", "/api/config") => (
                200,
                json!({"remote_access": {"provider": "vibe_cloud", "vibe_cloud": {
                    "enabled": self.paired.is_some(),
                    "instance_id": self.paired.unwrap_or(""),
                    "public_url": "",
                    "paired": self.paired.is_some(),
                }}}),
            ),
            other => panic!("unexpected local request {other:?}"),
        };
        Ok(Response {
            status,
            body: if body.is_null() {
                vec![]
            } else {
                serde_json::to_vec(&body).unwrap()
            },
            headers,
        })
    }
}

#[derive(Clone)]
struct Adopted;
#[async_trait::async_trait]
impl HealthProbe for Adopted {
    async fn presence(&self, _: &LoopbackOrigin, _: Option<&str>) -> Presence {
        Presence::Unmanaged
    }
}
impl RuntimeLauncher for Adopted {
    fn resolve(&self) -> std::result::Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
        Ok(Arc::new(self.clone()))
    }
}
impl ResolvedRuntimeLauncher for Adopted {
    fn endpoint(&self) -> std::result::Result<LoopbackOrigin, LaunchError> {
        Ok(LoopbackOrigin::parse(ORIGIN).unwrap())
    }
    fn launch(&self, _: bool) -> std::result::Result<LaunchedRuntime, LaunchError> {
        panic!("an upgrade never starts a Runtime itself")
    }
    fn claim_helper(&self) -> Option<ClaimHelperCommand> {
        // Never run here: only its presence says the Runtime is this Desktop's.
        Some(ClaimHelperCommand(std::process::Command::new("unused-claim-helper")))
    }
}

struct Quiet;
impl Credentials for Quiet {
    fn read(&self, _: &str) -> Result<Option<Vec<u8>>> {
        Ok(None)
    }
    fn write(&self, _: &str, _: &[u8]) -> Result<()> {
        Ok(())
    }
    fn erase(&self, _: &str) -> Result<()> {
        Ok(())
    }
}
#[async_trait::async_trait]
impl Passkeys for Quiet {
    async fn assert(&self, _: Value, _: Epoch) -> Result<Value> {
        panic!("no passkey in an upgrade")
    }
}
#[async_trait::async_trait]
impl ClientView for Quiet {
    fn changed(&self, _: &ClientState) {}
    fn invalidate(&self, _: u64) {}
    async fn commit(
        &self,
        _: Epoch,
        _: ClientTarget,
        _: Vec<cookie::Cookie<'static>>,
        _: crate::instance_client::transport::NativeRendezvous,
    ) -> Result<()> {
        panic!("no instance view in an upgrade")
    }
    async fn restore(
        &self,
        _: Epoch,
        _: ClientTarget,
        _: crate::instance_client::protocol::RestoreDestination,
    ) -> Result<()> {
        Ok(())
    }
    async fn signed_out(&self, _: Epoch, _: ClientTarget, _: bool) -> Result<()> {
        Ok(())
    }
}

async fn setup(
    runtime: Runtime,
    desktop: &str,
) -> (Arc<Coordinator>, Arc<Runtime>, Arc<RuntimeHost>, tempfile::TempDir) {
    setup_probed(runtime, desktop, Arc::new(Adopted)).await
}
async fn setup_probed(
    runtime: Runtime,
    desktop: &str,
    probe: Arc<dyn HealthProbe>,
) -> (Arc<Coordinator>, Arc<Runtime>, Arc<RuntimeHost>, tempfile::TempDir) {
    let root = tempfile::tempdir().unwrap();
    let store = ConnectionStore::new(root.path().join("connection.json"));
    let record = store.load("Studio").unwrap();
    let runtime = Arc::new(runtime);
    let c = Arc::new(Coordinator::new(
        ClientState::new("Studio".into(), desktop.into(), json!({})),
        record,
        store,
        runtime.clone(),
        Arc::new(Quiet),
        Arc::new(Quiet),
        Arc::new(Quiet),
    ));
    let host = Arc::new(RuntimeHost::new(
        probe,
        Arc::new(Adopted),
        RuntimeHostSettings::default(),
    ));
    assert_eq!(
        host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await.phase,
        BootstrapPhase::Ready
    );
    c.local_origin(Some(LoopbackOrigin::parse(ORIGIN).unwrap()));
    c.note_runtime_too_old();
    (c, runtime, host, root)
}

fn state(result: std::result::Result<DirectResult, ClientError>) -> String {
    match result {
        Ok(DirectResult::LocalRuntimeUpgrade { state }) => state,
        Ok(other) => panic!("unexpected result {other:?}"),
        Err(error) => error.code,
    }
}
fn upgrades(runtime: &Runtime) -> usize {
    runtime.calls().iter().filter(|c| *c == "POST /api/upgrade").count()
}
fn probes(runtime: &Runtime) -> usize {
    runtime
        .calls()
        .iter()
        .filter(|c| *c == "POST /api/desktop/claim/v1/admit")
        .count()
}

/// A claim-route probe that cannot tell (here 503) is neither readiness nor
/// age. Before an upgrade it starts nothing and reports a failure the button
/// can retry. After one it is asked again until the Runtime itself answers.
#[tokio::test(start_paused = true)]
async fn an_inconclusive_probe_is_neither_ready_nor_too_old() {
    let runtime = Runtime {
        describes: true,
        current: true,
        unavailable: StdMutex::new((1, 0)),
        ..Default::default()
    };
    let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
    assert_eq!(
        state(c.upgrade_local_runtime(&host).await),
        "local_runtime_upgrade_failed"
    );
    assert_eq!(upgrades(&runtime), 0);
    assert!(c.state().local.runtime_too_old);

    let runtime = Runtime {
        describes: true,
        stable_update: true,
        unavailable: StdMutex::new((0, 3)),
        ..Default::default()
    };
    let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");
    assert_eq!(upgrades(&runtime), 1);
    // One before the upgrade, three unavailable after it, then the answer.
    assert_eq!(probes(&runtime), 5);
    assert!(!c.state().local.runtime_too_old);
}

/// Upgraded and adopted again, with the claim protocol: the step can be
/// repeated, and this computer's row no longer says it is too old. A
/// prerelease Desktop first turns on the Runtime's prereleases, and leaves
/// them on; a stable one never touches the switch.
#[tokio::test(start_paused = true)]
async fn an_upgrade_runs_the_workbench_calls_and_waits_for_the_runtime_again() {
    for (desktop, offered_on, switches) in [("3.2.9-rc.1", "prerelease", true), ("3.2.9", "stable", false)] {
        let runtime = Runtime {
            stable_update: offered_on == "stable",
            prerelease_update: true,
            describes: true,
            ..Default::default()
        };
        let (c, runtime, host, _root) = setup(runtime, desktop).await;
        assert!(c.state().local.runtime_too_old);
        assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded", "{desktop}");
        let calls = runtime.calls();
        let switched = calls.iter().position(|c| c == "POST /api/update/prereleases");
        let upgraded = calls.iter().position(|c| c == "POST /api/upgrade").unwrap();
        assert_eq!(switched.is_some(), switches, "{desktop}: {calls:?}");
        assert!(switched.is_none_or(|at| at < upgraded));
        assert_eq!(upgrades(&runtime), 1);
        assert!(!c.state().local.runtime_too_old, "{desktop}");
    }
}

/// "Upgrade and try again" is the user's own request: it reads the offer as a
/// check does, so a silent release the unprompted version read leaves out is
/// found and installed by name. A Runtime without the check route has only
/// its version read.
#[tokio::test(start_paused = true)]
async fn an_upgrade_finds_a_silent_release_through_a_check() {
    for (case, silent, no_check, expected) in [
        ("silent, checked", true, false, "upgraded"),
        ("announced, no check route", false, true, "upgraded"),
        ("silent, no check route", true, true, "local_runtime_still_too_old"),
    ] {
        let runtime = Runtime {
            stable_update: true,
            silent,
            no_check,
            describes: true,
            ..Default::default()
        };
        let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
        assert_eq!(state(c.upgrade_local_runtime(&host).await), expected, "{case}");
        assert_eq!(upgrades(&runtime), usize::from(expected == "upgraded"), "{case}");
    }
}

/// Desktop's own Runtime is upgraded by Desktop's update; a Runtime with
/// nothing newer, or one that refuses, is not waited for.
#[tokio::test(start_paused = true)]
async fn what_cannot_be_upgraded_here_is_said_without_waiting() {
    for (case, runtime, expected, upgrade_sent) in [
        (
            "desktop's own",
            Runtime {
                managed: true,
                describes: true,
                stable_update: true,
                ..Default::default()
            },
            "desktop_update",
            false,
        ),
        (
            "nothing newer",
            Runtime {
                describes: true,
                ..Default::default()
            },
            "local_runtime_still_too_old",
            false,
        ),
        (
            "refused",
            Runtime {
                describes: true,
                stable_update: true,
                upgrade_refused: true,
                ..Default::default()
            },
            "local_runtime_upgrade_failed",
            true,
        ),
        (
            "already current",
            Runtime {
                describes: true,
                current: true,
                ..Default::default()
            },
            "upgraded",
            false,
        ),
    ] {
        let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
        let started = tokio::time::Instant::now();
        assert_eq!(state(c.upgrade_local_runtime(&host).await), expected, "{case}");
        assert_eq!(upgrades(&runtime), usize::from(upgrade_sent), "{case}");
        assert!(started.elapsed() < POLL, "{case}");
    }
}

/// After an accepted upgrade: a Runtime that never comes back newer times out
/// after the whole wait; one that comes back still without the claim protocol
/// says so. Either way the button can be pressed again.
#[tokio::test(start_paused = true)]
async fn an_upgrade_that_does_not_help_ends_with_its_own_answer() {
    for (case, runtime, expected) in [
        (
            "never newer",
            Runtime {
                describes: true,
                stable_update: true,
                never_restarts: true,
                ..Default::default()
            },
            "local_runtime_upgrade_timed_out",
        ),
        (
            "still old",
            Runtime {
                describes: true,
                stable_update: true,
                still_old: true,
                ..Default::default()
            },
            "local_runtime_still_too_old",
        ),
    ] {
        let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
        let started = tokio::time::Instant::now();
        assert_eq!(state(c.upgrade_local_runtime(&host).await), expected, "{case}");
        if case == "never newer" {
            assert!(started.elapsed() >= UPGRADE_WAIT);
        }
        assert_eq!(upgrades(&runtime), 1, "{case}");
        assert!(c.state().local.runtime_too_old, "{case}");
        // Not busy afterwards.
        assert_ne!(state(c.upgrade_local_runtime(&host).await), "busy", "{case}");
    }
}

/// A Runtime too old to describe itself keeps this computer's row when its
/// remote-access status says which instance it is bound to, and only then.
#[tokio::test]
async fn a_runtime_too_old_to_describe_itself_still_names_its_binding() {
    for (said, expected) in [(Some("inst_local"), Some("inst_local")), (None, None)] {
        let runtime = Runtime {
            paired: said,
            ..Default::default()
        };
        let (c, _runtime, _host, _root) = setup(runtime, "3.2.9").await;
        c.refresh_local().await;
        let local = c.state().local;
        assert!(local.runtime_too_old);
        assert_eq!(local.instance_id.as_deref(), expected);
    }
}

/// A restart long enough for the shell's monitor to lose the Runtime: the
/// shell unbinds it (`local_origin(None)`) and binds it again after the
/// recovery adopts it. `upgraded` comes only after that rebinding, so the
/// generation the page repeats its step in is not retired behind it.
#[tokio::test(start_paused = true)]
async fn an_upgrade_answers_only_once_the_shell_has_bound_the_runtime_again() {
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        ..Default::default()
    };
    let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
    let shell = {
        let (c, runtime) = (c.clone(), runtime.clone());
        tokio::spawn(async move {
            while upgrades(&runtime) == 0 {
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            c.local_origin(None);
            tokio::time::sleep(Duration::from_secs(20)).await;
            c.local_origin(Some(LoopbackOrigin::parse(ORIGIN).unwrap()));
            c.state().generation
        })
    };
    let started = tokio::time::Instant::now();
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");
    let answered = c.state().generation;
    assert!(started.elapsed() >= Duration::from_secs(20));
    assert_eq!(shell.await.unwrap(), answered);
    assert!(!c.state().local.runtime_too_old);
}

/// A probe that sees nothing at the origin while the Runtime restarts.
#[derive(Clone)]
struct Restarting(Arc<std::sync::atomic::AtomicBool>);
#[async_trait::async_trait]
impl HealthProbe for Restarting {
    async fn presence(&self, _: &LoopbackOrigin, _: Option<&str>) -> Presence {
        if self.0.load(std::sync::atomic::Ordering::SeqCst) {
            Presence::Absent
        } else {
            Presence::Unmanaged
        }
    }
}

/// An upgrade restart shorter than the shell's readiness-loss threshold: the
/// monitor misses the Runtime once, which retires the claim channel, and then
/// sees it again, so no recovery bootstrap re-adopts it. The upgrade arms the
/// channel again for the same Runtime instead of waiting out its five minutes.
#[tokio::test(start_paused = true)]
async fn a_restart_too_short_for_recovery_still_ends_upgraded() {
    let down = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        ..Default::default()
    };
    let (c, runtime, host, _root) = setup_probed(runtime, "3.2.9", Arc::new(Restarting(down.clone()))).await;
    let origin = LoopbackOrigin::parse(ORIGIN).unwrap();
    let monitor = {
        let (runtime, host) = (runtime.clone(), host.clone());
        tokio::spawn(async move {
            while upgrades(&runtime) == 0 {
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
            down.store(true, std::sync::atomic::Ordering::SeqCst);
            assert!(!host.is_serving(&origin).await);
            assert!(host.claim_source().is_none());
            down.store(false, std::sync::atomic::Ordering::SeqCst);
            assert!(host.is_serving(&origin).await);
        })
    };
    let started = tokio::time::Instant::now();
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");
    monitor.await.unwrap();
    assert!(started.elapsed() < Duration::from_secs(30));
    assert!(host.claim_source().is_some());
}

/// When `POST /api/upgrade` is cut after its limit while the Runtime is still
/// installing past `UPGRADE_WAIT` (5 min), "Upgrade and try again" follows the
/// reported install until the new version arrives; if no install runs (or the
/// install finishes with `install_failed`), it fails promptly instead of hanging.
#[tokio::test(start_paused = true)]
async fn a_cut_local_upgrade_follows_a_long_running_install_past_upgrade_wait() {
    // 200 polls at 2s = >6.5 minutes after the cut (past UPGRADE_WAIT = 5 min), then upgraded.
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        cut_upgrade_request: true,
        install_polls_after_cut: StdMutex::new(200),
        ..Default::default()
    };
    let (c, runtime, host, _root) = setup(runtime, "3.2.9").await;
    let started = tokio::time::Instant::now();
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");
    assert!(started.elapsed() > UPGRADE_WAIT);
    assert_eq!(upgrades(&runtime), 1);
    assert!(!c.state().local.runtime_too_old);

    // Cut request when install already finished and new version runs -> upgraded immediately.
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        cut_upgrade_request: true,
        install_polls_after_cut: StdMutex::new(0),
        ..Default::default()
    };
    let (c, _runtime, host, _root) = setup(runtime, "3.2.9").await;
    let started = tokio::time::Instant::now();
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");
    assert!(started.elapsed() < POLL);

    // Cut request where Runtime reports no install on old version -> fails immediately.
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        cut_upgrade_request: true,
        never_restarts: true,
        install_polls_after_cut: StdMutex::new(0),
        ..Default::default()
    };
    let (c, _runtime, host, _root) = setup(runtime, "3.2.9").await;
    let started = tokio::time::Instant::now();
    assert_eq!(
        state(c.upgrade_local_runtime(&host).await),
        "local_runtime_upgrade_failed"
    );
    assert!(started.elapsed() < POLL);

    // Cut request where install runs briefly then disappears (real server: install: null
    // on old version for two consecutive good reads) -> fails promptly instead of waiting 5 min.
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        cut_upgrade_request: true,
        fail_after_cut: true,
        install_polls_after_cut: StdMutex::new(3),
        ..Default::default()
    };
    let (c, _runtime, host, _root) = setup(runtime, "3.2.9").await;
    let started = tokio::time::Instant::now();
    assert_eq!(
        state(c.upgrade_local_runtime(&host).await),
        "local_runtime_upgrade_failed"
    );
    assert!(started.elapsed() < Duration::from_secs(15));

    // Single clear read (1 poll gap before restart) does NOT false-fail: next read sees new version -> upgraded.
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        cut_upgrade_request: true,
        install_polls_after_cut: StdMutex::new(3),
        single_gap_after_install: StdMutex::new(1),
        ..Default::default()
    };
    let (c, _runtime, host, _root) = setup(runtime, "3.2.9").await;
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");

    // Older Runtime omitting `/api/version.install` keeps the bounded compatibility wait after a cut.
    let runtime = Runtime {
        describes: true,
        stable_update: true,
        cut_upgrade_request: true,
        omit_install_field: true,
        install_polls_after_cut: StdMutex::new(3),
        ..Default::default()
    };
    let (c, _runtime, host, _root) = setup(runtime, "3.2.9").await;
    assert_eq!(state(c.upgrade_local_runtime(&host).await), "upgraded");
}
