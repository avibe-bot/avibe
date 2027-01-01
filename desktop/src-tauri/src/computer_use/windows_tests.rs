use super::*;
use avibe_runtime_host::computer_use::COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256;
use avibe_runtime_host::hashing::lower_hex;
use sha2::{Digest, Sha256};
use std::io::Read;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use windows_sys::Win32::Foundation::WAIT_OBJECT_0;
use windows_sys::Win32::System::Threading::{
    OpenProcess, WaitForSingleObject, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE,
};

#[test]
fn windows_requires_explicit_runtime_capability_not_legacy_schema_one() {
    for (payload, verdict) in [
        (
            json!({"computer_use_schema":1,"controller_id":"old"}),
            CapabilityVerdict::Unsupported,
        ),
        (
            json!({"computer_use_windows_schema":0,"controller_id":"new"}),
            CapabilityVerdict::Unsupported,
        ),
        (
            json!({"computer_use_windows_schema":true,"controller_id":"new"}),
            CapabilityVerdict::Unsupported,
        ),
        (
            json!({"computer_use_windows_schema":1,"controller_id":"new"}),
            CapabilityVerdict::Supported,
        ),
        (json!({"computer_use_windows_schema":1}), CapabilityVerdict::Transient),
    ] {
        assert_eq!(classify_capabilities(&payload).verdict, verdict);
    }
    let snapshot = include_bytes!("../../../cua-driver/tools-windows-v0.31.0.json");
    assert_eq!(
        lower_hex(&Sha256::digest(snapshot)),
        COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256
    );
}

#[test]
fn windows_profile_marker_selects_the_packaged_pair_without_probe_paths() {
    let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../cua-driver");
    let paths = Paths {
        state_dir: root.clone(),
        driver: root.join("sources.json"), // stand-in file; never executed
        policy: root.join("policy.yaml"),
        snapshot: root.join("tools-windows-v0.31.0.json"),
    };
    let legacy = include_bytes!("../../../cua-driver/legacy/tools-windows-v0.31.0.json");
    let current = include_bytes!("../../../cua-driver/tools-windows-v0.31.0.json");
    assert_eq!(
        Some(lower_hex(&Sha256::digest(legacy)).as_str()),
        ToolProfile::Legacy.snapshot_sha256(true)
    );
    assert_eq!(
        Some(lower_hex(&Sha256::digest(current)).as_str()),
        ToolProfile::SessionDisplayV1.snapshot_sha256(true)
    );
    for (marker, profile) in [
        (None, ToolProfile::Legacy),
        (Some(json!(null)), ToolProfile::Legacy),
        (Some(json!(1)), ToolProfile::Legacy),
        (Some(json!(true)), ToolProfile::Legacy),
        (Some(json!("")), ToolProfile::Legacy),
        (Some(json!("unknown")), ToolProfile::Legacy),
        (Some(json!("session-display-v1")), ToolProfile::SessionDisplayV1),
    ] {
        let mut payload = json!({"controller_id":"same","computer_use_windows_schema":1,"tool_snapshot":{"path":"outside","sha256":"untrusted"},"policy":"outside"});
        if let Some(value) = marker {
            payload["computer_use_tool_profile"] = value;
        }
        let mut cache = CapabilityCache::default();
        assert_eq!(
            cache.observe(classify_capabilities(&payload)),
            RuntimeSupport::Supported
        );
        let selected = cache.profile().unwrap();
        assert_eq!(selected, profile);
        assert_eq!(
            selected.asset_path(&root.join("tools-windows-v0.31.0.json")),
            if profile == ToolProfile::Legacy {
                root.join("legacy/tools-windows-v0.31.0.json")
            } else {
                root.join("tools-windows-v0.31.0.json")
            }
        );
        let snapshot = paths.tool_snapshot(selected);
        assert_eq!(snapshot.path, selected.asset_path(&paths.snapshot));
        assert_eq!(
            snapshot.sha256,
            lower_hex(&Sha256::digest(std::fs::read(snapshot.path).unwrap()))
        );
        assert!(paths.driver_environment(selected).contains(&(
            "CUA_DRIVER_MANAGED_POLICY_FILE".into(),
            selected.asset_path(&paths.policy).into_os_string(),
        )));
        assert!(paths.assets_valid(selected));
        assert!(!paths
            .driver_environment(selected)
            .iter()
            .any(|(key, _)| key == "AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY"));
        payload["computer_use_windows_schema"] = json!(0);
        assert_eq!(
            cache.observe(classify_capabilities(&payload)),
            RuntimeSupport::Unsupported
        );
        assert_eq!(cache.profile(), None);
    }
}

#[test]
fn desktop_pair_requires_both_exact_markers_and_reverts_on_controller_rollback() {
    let root = std::path::Path::new(r"C:\fixture");
    let paths = Paths {
        state_dir: root.join("state"),
        driver: root.join("cua-driver.exe"),
        policy: root.join("policy.yaml"),
        snapshot: root.join("tools-windows-v0.31.0.json"),
    };
    let mut cache = CapabilityCache::default();
    let mut payload = json!({
        "controller_id": "same", "computer_use_windows_schema": 1,
        "computer_use_desktop_profile": "win-desktop-control-v1"
    });
    cache.observe(classify_capabilities(&payload));
    assert_eq!(cache.profile(), Some(ToolProfile::Legacy));
    payload["computer_use_tool_profile"] = json!("session-display-v1");
    cache.observe(classify_capabilities(&payload));
    let profile = cache.profile().unwrap();
    assert_eq!(profile, ToolProfile::WindowsDesktopControlV1);
    let snapshot = paths.tool_snapshot(profile);
    assert_eq!(snapshot.path, root.join("desktop-control/tools-windows-v0.31.0.json"));
    let desktop = include_bytes!("../../../cua-driver/desktop-control/tools-windows-v0.31.0.json");
    assert_eq!(snapshot.sha256, lower_hex(&Sha256::digest(desktop)));
    let environment = paths.driver_environment(profile);
    assert!(environment.contains(&(
        "CUA_DRIVER_MANAGED_POLICY_FILE".into(),
        root.join(r"desktop-control\policy.yaml").into_os_string(),
    )));
    assert!(environment.contains(&(
        "AVIBE_WINDOWS_DESKTOP_CONTROL_POLICY".into(),
        root.join(r"state\desktop-control-policy.json").into_os_string(),
    )));
    let previous = cache.clone();
    payload["computer_use_desktop_profile"] = json!("mac-desktop-control-v1");
    cache.observe(classify_capabilities(&payload));
    assert!(cohort_changed(&previous, &cache));
    assert_eq!(cache.profile(), Some(ToolProfile::SessionDisplayV1));
}

#[test]
fn windows_health_requires_its_real_provider_not_macos_tcc_passes() {
    let report = json!({"schema_version":"1", "platform":"win32", "driver_version":"0.31.0", "overall":"ok",
    "checks":[
        {"name":"binary_version","status":"pass","message":"ok"},
        {"name":"platform_supported","status":"pass","message":"ok"},
        {"name":"session_active","status":"pass","message":"ok"},
        {"name":"bundle_identity","status":"skip","message":"not applicable on Windows"},
        {"name":"tcc_accessibility","status":"skip","message":"not applicable on Windows"},
        {"name":"tcc_screen_recording","status":"skip","message":"not applicable on Windows"},
        {"name":"ax_capability","status":"pass","message":"ok"},
        {"name":"screen_capture_capability","status":"pass","message":"ok"}
    ]});
    assert!(validate_health(&json!({"structuredContent":report})).is_ok());
    // Startup must reject incomplete or misleading provider evidence. The old
    // validator accepted omitted Windows skips, extra checks, and TCC passes.
    for index in 0..8 {
        let mut missing = report.clone();
        missing["checks"].as_array_mut().unwrap().remove(index);
        assert!(validate_health(&json!({"structuredContent":missing})).is_err());
        let mut wrong = report.clone();
        wrong["checks"][index]["status"] = json!(if (3..6).contains(&index) { "pass" } else { "fail" });
        assert!(validate_health(&json!({"structuredContent":wrong})).is_err());
        let mut duplicate = report.clone();
        duplicate["checks"][index] = report["checks"][(index + 1) % 8].clone();
        assert!(validate_health(&json!({"structuredContent":duplicate})).is_err());
    }
    for index in 3..6 {
        let mut misleading = report.clone();
        misleading["checks"][index]["message"] = json!("permission granted");
        assert!(validate_health(&json!({"structuredContent":misleading})).is_err());
    }
    let mut extra = report.clone();
    extra["checks"]
        .as_array_mut()
        .unwrap()
        .push(json!({"name":"unknown","status":"pass"}));
    assert!(validate_health(&json!({"structuredContent":extra})).is_err());
    let mut wrong_platform = report;
    wrong_platform["platform"] = json!("darwin");
    assert!(validate_health(&json!({"structuredContent":wrong_platform})).is_err());
    assert!(validate_capture(&json!({"content":[{"type":"text","text":"captured"}]})).is_err());
    assert!(validate_capture(&json!({"content":[{"type":"image","data":""}]})).is_err());
    assert!(validate_capture(&json!({"content":[{"type":"image","data":"fixture"}]})).is_ok());
}

#[test]
fn windows_security_refusals_survive_lifecycle_normalization() {
    // Low-level connected-object/token failures must remain a pipe refusal,
    // not get laundered into the generic health error in the published record.
    for reason in ["object_unverified", "token_unverified", "pipe_unverified"] {
        let mut lifecycle = ComputerUseLifecycle::off();
        lifecycle.set_error(stable_error(&io::Error::other(reason), "health_failed"));
        assert_eq!(lifecycle.reason(), Some("pipe_unverified"));
    }
}

#[test]
fn windows_unavailable_activation_controls_preserve_the_off_route() {
    // Capability alone used to enable a no-op tray/Settings action when assets
    // or saving failed. Test the shared production command/tray decision.
    let mut view = MenuView {
        available: true,
        ..MenuView::default()
    };
    assert!(crate::computer_use_control_enabled(&view));
    for (assets, save, enabled, expected) in [
        (true, false, false, false),
        (false, true, false, false),
        (true, false, true, true),
        (false, true, true, true),
    ] {
        view.asset_error = assets;
        view.save_failed = save;
        view.enabled = enabled;
        assert_eq!(crate::computer_use_control_enabled(&view), expected);
    }
    view = MenuView {
        available: true,
        invalid_state: true,
        ..MenuView::default()
    };
    assert!(
        crate::computer_use_control_enabled(&view),
        "recovered invalid state can be enabled"
    );
    view.initialization_error = true;
    assert!(!crate::computer_use_control_enabled(&view));
    view.initialization_error = false;
    view.available = false;
    view.enabled = true;
    assert!(
        !crate::computer_use_control_enabled(&view),
        "rollback disables the tray"
    );
}

#[test]
fn windows_driver_environment_does_not_inherit_arbitrary_parent_values() {
    let values = driver_environment(std::path::Path::new(r"C:\fixture\policy.yaml"), None);
    let allowed = [
        "SystemRoot",
        "WINDIR",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "CUA_DRIVER_EMBEDDED",
        "CUA_DRIVER_RS_TELEMETRY_ENABLED",
        "CUA_DRIVER_RS_UPDATE_CHECK",
        "CUA_DRIVER_EMBEDDED_HOST_PID",
        "CUA_DRIVER_MANAGED_POLICY_FILE",
        "CUA_DRIVER_WINDOW_CHANGE_TIMEOUT_MS",
    ];
    assert!(values
        .iter()
        .all(|(key, _)| allowed.contains(&key.to_string_lossy().as_ref())));
    assert!(values.contains(&(
        "CUA_DRIVER_MANAGED_POLICY_FILE".into(),
        r"C:\fixture\policy.yaml".into()
    )));
    assert!(values.contains(&("CUA_DRIVER_EMBEDDED".into(), "1".into())));
}

#[test]
#[ignore = "child entrypoint for isolated ordinary-user activation test"]
fn owned_child() {
    let root = PathBuf::from(std::env::var_os("AVIBE_ACTIVATION_FIXTURE").expect("test-owned root"));
    if std::env::var_os("AVIBE_OFF_COMPLETION_BARRIER").is_some() {
        // A helper that ignores EOF forces the production Job stop fallback.
        // Never an external/user process: this is another entrypoint of this
        // isolated test executable, under the same owned Job.
        let mut helper = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", "computer_use::tests::off_helper", "--ignored", "--nocapture"])
            .spawn()
            .unwrap();
        std::fs::write(root.join("helper-pid"), helper.id().to_string()).unwrap();
        // Job owns cleanup; retain the child handle without waiting here.
        let _ = helper.try_wait();
    }
    std::fs::write(root.join("started"), "started").unwrap();
    std::io::stdin().read_to_end(&mut Vec::new()).unwrap();
    if std::env::var_os("AVIBE_OFF_COMPLETION_BARRIER").is_some() {
        while !root.join("release-stop").exists() {
            std::thread::sleep(Duration::from_millis(10));
        }
    }
    if std::env::var_os("AVIBE_EXPECT_NON_READY").is_some() {
        let state: Value = serde_json::from_slice(&std::fs::read(root.join("computer-use.json")).unwrap()).unwrap();
        assert_ne!(state["state"], "ready", "non-ready must be published before driver EOF");
    }
    std::fs::write(root.join("retired"), "retired").unwrap();
}

#[test]
#[ignore = "helper entrypoint owned by the native Off fixture's Job"]
fn off_helper() {
    assert!(std::env::var_os("AVIBE_OFF_COMPLETION_BARRIER").is_some());
    std::thread::sleep(Duration::from_secs(30));
}

/// The ordinary-user hosted harness runs this against the production transition
/// function and actual Job, not a mock kill callback or alternate test flags.
#[tokio::test(flavor = "current_thread")]
#[ignore = "requires disposable standard-user account; run by hosted process harness"]
async fn rollback_off_quit_and_failed_publication_retire_owned_driver() {
    require_ordinary_user().unwrap();
    for cause in [
        "rollback",
        "profile_upgrade",
        "profile_rollback",
        "off",
        "quit",
        "write_failure",
        "off_write_failure",
        "off_stop_failure",
    ] {
        let root = tempfile::tempdir().unwrap();
        let executable = std::env::current_exe().unwrap();
        let store = ComputerUseStateStore::new(root.path().join("computer-use.json"));
        let mut lifecycle = ComputerUseLifecycle::off();
        lifecycle.toggle_on(RuntimeSupport::Supported, Grants::all());
        lifecycle.startup_health(HealthResult::Pass, Duration::ZERO);
        let mut record = ComputerUseRecord {
            schema_version: 1,
            enabled: true,
            state: ComputerUsePhase::Ready,
            reason: None,
            shell_pid: std::process::id(),
            instance_id: "fixture".to_owned(),
            generation: 1,
            driver_version: "0.31.0".to_owned(),
            tool_snapshot: ToolSnapshot {
                path: root.path().join("tools.json"),
                sha256: COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256.to_owned(),
            },
            socket_path: Some(PathBuf::from(r"\\.\pipe\unused-activation-fixture")),
            proxy_executable: Some(executable.clone()),
            host_bundle_id: Some("fixture".to_owned()),
        };
        let mut cache = CapabilityCache::default();
        let first_marker = if cause == "profile_rollback" {
            "session-display-v1"
        } else {
            "legacy"
        };
        cache.observe(classify_capabilities(&json!({"controller_id":"same", "computer_use_windows_schema":1, "computer_use_tool_profile": first_marker})));
        let paths = Paths {
            state_dir: root.path().into(),
            driver: executable.clone(),
            policy: root.path().join("policy.yaml"),
            snapshot: root.path().join("tools-windows-v0.31.0.json"),
        };
        record.tool_snapshot = paths.tool_snapshot(cache.profile().unwrap());
        store.write(&record).unwrap();
        let mut env = vec![("AVIBE_ACTIVATION_FIXTURE".into(), root.path().as_os_str().to_owned())];
        if !cause.ends_with("write_failure") {
            env.push(("AVIBE_EXPECT_NON_READY".into(), "1".into()));
        }
        if cause == "off" || cause == "off_stop_failure" {
            env.push(("AVIBE_OFF_COMPLETION_BARRIER".into(), "1".into()));
        }
        if let Some(system_root) = std::env::var_os("SystemRoot") {
            env.push(("SystemRoot".into(), system_root));
        }
        let args: Vec<OsString> = [
            "--exact",
            "computer_use::tests::owned_child",
            "--ignored",
            "--nocapture",
        ]
        .into_iter()
        .map(Into::into)
        .collect();
        let driver = OwnedDriver::spawn_suspended(&executable, &args, &env, root.path())
            .unwrap()
            .resume()
            .unwrap();
        let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, 0, driver.id()) };
        assert!(!handle.is_null());
        let handle = unsafe { OwnedHandle::from_raw_handle(handle) };
        let mut driver = Some(driver);
        let mut pending_off = false;
        timeout(Duration::from_secs(5), async {
            while !root.path().join("started").exists() {
                sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .unwrap();
        let directive = match cause {
            "rollback" => {
                let mut cache = CapabilityCache::default();
                assert_eq!(
                    cache.observe(classify_capabilities(
                        &json!({"controller_id":"same", "computer_use_windows_schema":1})
                    )),
                    RuntimeSupport::Supported
                );
                let support = cache.observe(classify_capabilities(
                    &json!({"controller_id":"same", "computer_use_windows_schema":0}),
                ));
                lifecycle.capabilities(support, Grants::all())
            }
            "profile_upgrade" | "profile_rollback" => {
                let previous = cache.clone();
                let marker = if cause == "profile_upgrade" {
                    "session-display-v1"
                } else {
                    "unknown"
                };
                cache.observe(classify_capabilities(&json!({"controller_id":"same", "computer_use_windows_schema":1, "computer_use_tool_profile":marker})));
                assert!(cohort_changed(&previous, &cache));
                lifecycle.capabilities(RuntimeSupport::Unknown, Grants::all())
            }
            "off" | "off_write_failure" | "off_stop_failure" => lifecycle.toggle_off(),
            "quit" => lifecycle.quit(),
            _ => LifecycleDirective {
                write_state: true,
                ..LifecycleDirective::default()
            },
        };
        record.state = lifecycle.phase();
        record.enabled = lifecycle.enabled();
        record.reason = lifecycle.reason().map(str::to_owned);
        if cause.ends_with("write_failure") {
            let unwritable = ComputerUseStateStore::new(root.path().to_owned()); // file cannot replace a directory
            assert!(apply_transition(
                &unwritable,
                &record,
                directive,
                &mut driver,
                &mut lifecycle,
                &mut pending_off
            )
            .await
            .is_err());
        } else if cause == "off" || cause == "off_stop_failure" {
            let helper_pid: u32 = std::fs::read_to_string(root.path().join("helper-pid"))
                .unwrap()
                .parse()
                .unwrap();
            let helper = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, 0, helper_pid) };
            assert!(!helper.is_null());
            let helper = unsafe { OwnedHandle::from_raw_handle(helper) };
            driver.as_ref().unwrap().assert_member(helper.as_handle());
            if cause == "off_stop_failure" {
                let original_pid = driver.as_ref().unwrap().id();
                driver.as_mut().unwrap().fail_stops(2);
                for _ in 0..2 {
                    assert!(apply_transition(
                        &store,
                        &record,
                        directive.clone(),
                        &mut driver,
                        &mut lifecycle,
                        &mut pending_off
                    )
                    .await
                    .is_err());
                    assert_eq!(
                        driver.as_ref().unwrap().id(),
                        original_pid,
                        "failed stop must retain its owner"
                    );
                    assert!(pending_off);
                    assert!(!lifecycle.enabled());
                    assert_ne!(unsafe { WaitForSingleObject(helper.as_raw_handle(), 0) }, WAIT_OBJECT_0);
                }
            }
            let mut transition = Box::pin(apply_transition(
                &store,
                &record,
                directive,
                &mut driver,
                &mut lifecycle,
                &mut pending_off,
            ));
            assert!(timeout(Duration::from_millis(50), &mut transition).await.is_err());
            let StoredComputerUseState::Current(saved) = store.read() else {
                panic!("off was not written first")
            };
            assert!(!saved.enabled);
            assert_ne!(unsafe { WaitForSingleObject(handle.as_raw_handle(), 0) }, WAIT_OBJECT_0);
            assert_ne!(unsafe { WaitForSingleObject(helper.as_raw_handle(), 0) }, WAIT_OBJECT_0);
            std::fs::write(root.path().join("release-stop"), "release").unwrap();
            transition.await.unwrap();
            assert_eq!(
                unsafe { WaitForSingleObject(helper.as_raw_handle(), 0) },
                WAIT_OBJECT_0,
                "Off cannot complete with an owned helper still alive"
            );
        } else {
            apply_transition(
                &store,
                &record,
                directive,
                &mut driver,
                &mut lifecycle,
                &mut pending_off,
            )
            .await
            .unwrap();
        }
        assert!(driver.is_none());
        assert_eq!(unsafe { WaitForSingleObject(handle.as_raw_handle(), 0) }, WAIT_OBJECT_0);
        assert!(
            root.path().join("retired").is_file(),
            "child did not observe graceful EOF for {cause}"
        );
        if cause.starts_with("profile_") {
            let StoredComputerUseState::Current(retired) = store.read() else {
                panic!("retirement unpublished")
            };
            assert_eq!(retired.state, ComputerUsePhase::NeedsRuntime);
            assert_eq!(
                retired.tool_snapshot, record.tool_snapshot,
                "old pair until Job retirement"
            );
            let starting = lifecycle.capabilities(cache.current(), Grants::all());
            assert!(starting.spawn_daemon);
            record.generation += 1;
            record.state = lifecycle.phase();
            record.tool_snapshot = paths.tool_snapshot(cache.profile().unwrap());
            store.write(&record).unwrap();
            let StoredComputerUseState::Current(replacement) = store.read() else {
                panic!("replacement unpublished")
            };
            assert_ne!(retired.tool_snapshot.path, replacement.tool_snapshot.path);
            assert_ne!(retired.tool_snapshot.sha256, replacement.tool_snapshot.sha256);
        }
        if cause.starts_with("off") {
            assert!(!lifecycle.enabled());
            // The production post-failure lifecycle cannot silently respawn on
            // later capability/health ticks. Only a subsequent explicit On can.
            for tick in 1..=5 {
                if cause == "off_write_failure" {
                    assert!(pending_off);
                    let unwritable = ComputerUseStateStore::new(root.path().to_owned());
                    let off = lifecycle.toggle_off();
                    assert!(
                        apply_transition(&unwritable, &record, off, &mut driver, &mut lifecycle, &mut pending_off)
                            .await
                            .is_err()
                    );
                    assert!(pending_off);
                    assert!(driver.is_none());
                }
                let capability_tick = lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
                assert!(!capability_tick.spawn_daemon);
                apply_transition(
                    &store,
                    &record,
                    capability_tick,
                    &mut driver,
                    &mut lifecycle,
                    &mut pending_off,
                )
                .await
                .unwrap();
                assert_eq!(pending_off, cause == "off_write_failure");
                assert!(
                    !lifecycle
                        .retry_recovery(
                            RuntimeSupport::Supported,
                            Grants::all(),
                            Duration::from_secs(tick * 5),
                            true
                        )
                        .spawn_daemon
                );
                assert!(!lifecycle.enabled());
            }
            if cause == "off_write_failure" {
                let StoredComputerUseState::Current(saved) = store.read() else {
                    panic!("saved record disappeared")
                };
                assert!(saved.enabled, "failed write must not pretend disk is off");
                assert!(
                    ComputerUseLifecycle::from_record(&saved).enabled(),
                    "restart still honors old opt-in"
                );
            }
            // A repeated Disable retries persistence, remains Off, and has no
            // owned process to kill; no toggle-back-to-On semantics.
            for _ in 0..2 {
                let off = lifecycle.toggle_off();
                apply_transition(&store, &record, off, &mut driver, &mut lifecycle, &mut pending_off)
                    .await
                    .unwrap();
                let StoredComputerUseState::Current(saved) = store.read() else {
                    panic!("off not persisted")
                };
                assert!(!saved.enabled);
                assert!(!pending_off, "successful off persistence/teardown settles tick retry");
                assert!(driver.is_none());
                assert!(!ComputerUseLifecycle::from_record(&saved).enabled());
            }
        }
    }
}

#[test]
fn stale_marker_or_missing_driver_marks_windows_assets_invalid() {
    let root = tempfile::tempdir().unwrap();
    let cu = root.path().join("computer-use");
    let legacy = cu.join("legacy");
    std::fs::create_dir_all(&legacy).unwrap();
    let source = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../cua-driver");
    std::fs::copy(source.join("legacy/policy.yaml"), legacy.join("policy.yaml")).unwrap();
    std::fs::copy(
        source.join("legacy/tools-windows-v0.31.0.json"),
        legacy.join("tools-windows-v0.31.0.json"),
    )
    .unwrap();
    let paths = Paths {
        state_dir: root.path().join("state"),
        driver: cu.join("cua-driver.exe"),
        policy: cu.join("policy.yaml"),
        snapshot: cu.join("tools-windows-v0.31.0.json"),
    };
    assert_eq!(paths.driver_issue(), Some("missing"));
    assert!(!paths.assets_valid(ToolProfile::Legacy));

    std::fs::write(&paths.driver, b"driver").unwrap();
    assert_eq!(paths.driver_issue(), None);
    assert!(paths.assets_valid(ToolProfile::Legacy));

    let stale = cu.join("cua-driver.stale");
    std::fs::write(&stale, b"blocked\r\n").unwrap();
    assert_eq!(paths.driver_issue(), Some("stale"));
    assert!(!paths.assets_valid(ToolProfile::Legacy));

    std::fs::remove_file(&stale).unwrap();
    assert_eq!(paths.driver_issue(), None);
    assert!(paths.assets_valid(ToolProfile::Legacy));
}

#[test]
fn stale_driver_error_recovers_automatically_after_healed_install() {
    let root = tempfile::tempdir().unwrap();
    let cu = root.path().join("computer-use");
    let legacy = cu.join("legacy");
    std::fs::create_dir_all(&legacy).unwrap();
    let source = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../cua-driver");
    std::fs::copy(source.join("legacy/policy.yaml"), legacy.join("policy.yaml")).unwrap();
    std::fs::copy(
        source.join("legacy/tools-windows-v0.31.0.json"),
        legacy.join("tools-windows-v0.31.0.json"),
    )
    .unwrap();
    let paths = Paths {
        state_dir: root.path().join("state"),
        driver: cu.join("cua-driver.exe"),
        policy: cu.join("policy.yaml"),
        snapshot: cu.join("tools-windows-v0.31.0.json"),
    };
    std::fs::write(&paths.driver, b"old-driver").unwrap();
    let stale = cu.join("cua-driver.stale");
    std::fs::write(&stale, b"blocked\r\n").unwrap();

    // 1. Persisted enabled state sees the stale marker on launch and latches Error("assets_invalid").
    let store = ComputerUseStateStore::new(paths.state_dir.join(COMPUTER_USE_STATE_FILE));
    let before = ComputerUseRecord {
        schema_version: COMPUTER_USE_SCHEMA_VERSION,
        enabled: true,
        state: ComputerUsePhase::Ready,
        reason: None,
        shell_pid: std::process::id(),
        instance_id: "before-update".to_owned(),
        generation: 1,
        driver_version: COMPUTER_USE_DRIVER_VERSION.to_owned(),
        tool_snapshot: paths.tool_snapshot(ToolProfile::Legacy),
        socket_path: Some(PathBuf::from(r"\\.\pipe\avibe-cua-before-1")),
        proxy_executable: Some(paths.driver.clone()),
        host_bundle_id: Some("bot.avibe.desktop".to_owned()),
    };
    store.write(&before).unwrap();
    let stale_lifecycle = restored_lifecycle(
        &store.read(),
        paths.driver_issue(),
        paths.assets_valid(ToolProfile::Legacy),
    );
    assert!(stale_lifecycle.enabled());
    assert_eq!(stale_lifecycle.phase(), ComputerUsePhase::Error);
    assert_eq!(stale_lifecycle.reason(), Some("assets_invalid"));
    assert!(!stale_lifecycle.recovering());
    let persisted_error = ComputerUseRecord {
        state: stale_lifecycle.phase(),
        reason: stale_lifecycle.reason().map(str::to_owned),
        socket_path: None,
        proxy_executable: None,
        host_bundle_id: None,
        ..before
    };
    store.write(&persisted_error).unwrap();

    // 2. Subsequent good install replaces the driver and clears cua-driver.stale.
    std::fs::remove_file(&stale).unwrap();
    std::fs::write(&paths.driver, b"new-driver").unwrap();
    assert_eq!(paths.driver_issue(), None);
    assert!(paths.assets_valid(ToolProfile::Legacy));

    // 3. On next launch, Computer Use recovers to Ready automatically without any toggle press.
    let mut healed = restored_lifecycle(
        &store.read(),
        paths.driver_issue(),
        paths.assets_valid(ToolProfile::Legacy),
    );
    assert!(healed.enabled());
    assert!(healed.recovering());
    assert_eq!(healed.phase(), ComputerUsePhase::NeedsRuntime);
    let cap = healed.capabilities(RuntimeSupport::Supported, Grants::all());
    assert!(!cap.spawn_daemon);
    assert_eq!(healed.phase(), ComputerUsePhase::Starting);
    let start = healed.retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, false);
    assert!(start.spawn_daemon);
    let ready = healed.startup_health(HealthResult::Pass, Duration::from_secs(1));
    assert!(ready.write_state);
    assert_eq!(healed.phase(), ComputerUsePhase::Ready);
    assert_eq!(healed.reason(), None);

    // 4. An explicitly disabled state stays Off even when assets heal.
    let disabled = ComputerUseRecord {
        enabled: false,
        state: ComputerUsePhase::Off,
        reason: None,
        ..persisted_error
    };
    store.write(&disabled).unwrap();
    let off = restored_lifecycle(
        &store.read(),
        paths.driver_issue(),
        paths.assets_valid(ToolProfile::Legacy),
    );
    assert!(!off.enabled());
    assert_eq!(off.phase(), ComputerUsePhase::Off);
    assert!(!off.recovering());
}
