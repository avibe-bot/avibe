//! The frozen desktop bootstrap contract.
//!
//! Every field here is produced by this crate and consumed by the bootstrap UI.
//! The desktop vertical-slice plan freezes this shape; changing a field name or
//! phase value is a contract change.

use serde::{Deserialize, Serialize};

use crate::origin::LoopbackOrigin;

/// `probing -> ready`, `probing -> starting -> ready | failed`, `probing -> failed`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum BootstrapPhase {
    Probing,
    Starting,
    Ready,
    Failed,
}

impl BootstrapPhase {
    /// Terminal phases end a bootstrap run; the shell only navigates on `Ready`.
    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Ready | Self::Failed)
    }
}

/// Stable bootstrap copy identifiers understood by the bundled UI.
///
/// Rust emits codes, never display prose. The offline desktop bundle maps every
/// value to the central English and Chinese catalogs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BootstrapNoticeCode {
    Preparing,
    Probing,
    Adopted,
    Starting,
    /// Still starting: the service is updating its database.
    DatabaseMigrating,
    Ready,
    InvalidOrigin,
    RuntimeNotFound,
    RuntimeInstallFailed,
    RuntimeDiscoveryFailed,
    InsufficientDiskSpace,
    InterruptedFirstStart,
    RuntimeSpawnFailed,
    RuntimeStopped,
    RuntimeOwnershipLost,
    RuntimeStopFailed,
    LauncherExited,
    ReadyTimeout,
    /// An adopted externally managed Runtime did not return within the wait
    /// budget; Desktop will not start its own Runtime and keeps watching for
    /// it to come back.
    ExternalServiceUnavailable,
    /// The wait reached its ceiling while the service was still updating its
    /// database.
    DatabaseMigrationTimeout,
    WorkbenchNavigationFailed,
    DatabaseDiskFull,
    DatabaseDiskFullUnconfirmed,
    RegistryLinkTargetMissing,
    RegistryUnreadable,
    RegistryRecoveryFilesPresent,
    RegistryPhaseUnknown,
    RegistryBusy,
    PartialCutWaitingForRecovery,
    PartialCutWaitingForProcess,
    PartialCutRecordConflict,
    DeviceRecoveryFailed,
    DeviceRecoveryBusy,
    /// Take-over is stopping the command-line Avibe service.
    TakeoverStopping,
    /// Take-over is starting Desktop's built-in Avibe service.
    TakeoverStarting,
    /// Take-over is updating the terminal `vibe` command.
    TakeoverUpdatingCli,
    /// Take-over failed and is restoring the command-line Avibe service.
    TakeoverRollingBack,
    /// Desktop launched or retried with an unfinished take-over journal and is recovering it.
    TakeoverRecovering,
    /// Take-over did not finish and could not automatically restore the CLI service
    /// while the original script launcher is still intact (stages 1–2).
    TakeoverUnrecoveredCli,
    /// Take-over did not finish and could not automatically restore after the bundled
    /// Runtime started under the fence or the trampoline has a valid pointer (stages 3b, 4a).
    TakeoverUnrecoveredDesktop,
    /// Take-over did not finish and could not automatically restore while the terminal
    /// trampoline is installed with a missing or invalid runtime pointer (stage 4b).
    TakeoverUnrecoveredReinstall,
}

/// Typed, bounded arguments for one localized bootstrap notice.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BootstrapNotice {
    pub code: BootstrapNoticeCode,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub seconds: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pid: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub need_bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub nothing_changed: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub external_reconnect: Option<bool>,
}

impl BootstrapNotice {
    pub const fn new(code: BootstrapNoticeCode) -> Self {
        Self {
            code,
            seconds: None,
            pid: None,
            label: None,
            path: None,
            need_bytes: None,
            nothing_changed: None,
            external_reconnect: None,
        }
    }

    pub const fn timeout(seconds: u64) -> Self {
        Self {
            code: BootstrapNoticeCode::ReadyTimeout,
            seconds: Some(seconds),
            pid: None,
            label: None,
            path: None,
            need_bytes: None,
            nothing_changed: None,
            external_reconnect: None,
        }
    }

    pub fn with_process(code: BootstrapNoticeCode, pid: u32, label: String) -> Self {
        Self {
            code,
            seconds: None,
            pid: Some(pid),
            label: Some(label),
            path: None,
            need_bytes: None,
            nothing_changed: None,
            external_reconnect: None,
        }
    }

    pub fn with_path(code: BootstrapNoticeCode, path: String) -> Self {
        Self {
            code,
            seconds: None,
            pid: None,
            label: None,
            path: Some(path),
            need_bytes: None,
            nothing_changed: None,
            external_reconnect: None,
        }
    }
}

/// One observation of the bootstrap state machine.
///
/// `notice` contains no display prose, command string, environment variable,
/// or raw Runtime process output. For v2 startup refusals, it may carry the
/// typed, validated `pid` and closed-vocabulary `label` of a blocking process
/// or the validated `path` of the database, strictly for text-only display in
/// the bootstrap window — never for logs, diagnostics, or other sinks.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BootstrapStatus {
    pub phase: BootstrapPhase,
    /// A validated loopback origin, or empty. Never unvalidated input — see
    /// [`BootstrapStatus::rejected`].
    pub origin: String,
    /// Current readiness probe attempt; `0` before the first probe is possible.
    pub attempt: u32,
    pub notice: BootstrapNotice,
    /// Whether the user may safely ask the shell to try again.
    pub retryable: bool,
}

impl BootstrapStatus {
    /// Runtime preparation precedes discovery of a validated origin.
    pub fn preparing() -> Self {
        Self {
            phase: BootstrapPhase::Probing,
            origin: String::new(),
            attempt: 0,
            notice: BootstrapNotice::new(BootstrapNoticeCode::Preparing),
            retryable: false,
        }
    }

    /// Runtime preparation for an in-session reconnect to an adopted external
    /// Runtime, suppressing the "Still starting…" slow-start hint.
    pub fn preparing_external_reconnect() -> Self {
        Self {
            notice: BootstrapNotice {
                external_reconnect: Some(true),
                ..BootstrapNotice::new(BootstrapNoticeCode::Preparing)
            },
            ..Self::preparing()
        }
    }

    pub fn probing(origin: &LoopbackOrigin, attempt: u32) -> Self {
        Self {
            phase: BootstrapPhase::Probing,
            origin: origin.as_str().to_owned(),
            attempt,
            notice: BootstrapNotice::new(BootstrapNoticeCode::Probing),
            retryable: false,
        }
    }

    /// Probing an adopted external Runtime during reconnect-only recovery or
    /// Retry (Desktop is waiting to reconnect, not starting a Runtime).
    pub fn reconnecting_external(origin: &LoopbackOrigin, attempt: u32) -> Self {
        Self {
            notice: BootstrapNotice {
                external_reconnect: Some(true),
                ..BootstrapNotice::new(BootstrapNoticeCode::Probing)
            },
            ..Self::probing(origin, attempt)
        }
    }

    pub fn starting(origin: &LoopbackOrigin, attempt: u32) -> Self {
        Self {
            phase: BootstrapPhase::Starting,
            origin: origin.as_str().to_owned(),
            attempt,
            notice: BootstrapNotice::new(BootstrapNoticeCode::Starting),
            retryable: false,
        }
    }

    /// Still starting, while the service updates its database.
    pub fn migrating(origin: &LoopbackOrigin, attempt: u32) -> Self {
        Self {
            notice: BootstrapNotice::new(BootstrapNoticeCode::DatabaseMigrating),
            ..Self::starting(origin, attempt)
        }
    }

    pub fn ready(origin: &LoopbackOrigin, attempt: u32, code: BootstrapNoticeCode) -> Self {
        debug_assert!(matches!(
            code,
            BootstrapNoticeCode::Adopted | BootstrapNoticeCode::Ready
        ));
        Self {
            phase: BootstrapPhase::Ready,
            origin: origin.as_str().to_owned(),
            attempt,
            notice: BootstrapNotice::new(code),
            retryable: false,
        }
    }

    pub fn failed(origin: &LoopbackOrigin, attempt: u32, notice: BootstrapNotice, retryable: bool) -> Self {
        Self {
            phase: BootstrapPhase::Failed,
            origin: origin.as_str().to_owned(),
            attempt,
            notice,
            retryable,
        }
    }

    /// A run that failed before it had an origin at all.
    ///
    /// The rejected value is dropped rather than echoed. It is unvalidated
    /// configuration input, it would reach the WebView as rendered text, and the
    /// error already describes what an acceptable origin looks like without
    /// quoting the bad one. Taking `&LoopbackOrigin` everywhere else is what
    /// makes this the only way to report the failure.
    pub fn rejected(code: BootstrapNoticeCode, retryable: bool) -> Self {
        Self {
            phase: BootstrapPhase::Failed,
            origin: String::new(),
            attempt: 0,
            notice: BootstrapNotice::new(code),
            retryable,
        }
    }

    /// In-progress take-over step rendered on the shell's bootstrap card.
    pub fn takeover_progress(code: BootstrapNoticeCode) -> Self {
        debug_assert!(matches!(
            code,
            BootstrapNoticeCode::TakeoverStopping
                | BootstrapNoticeCode::TakeoverStarting
                | BootstrapNoticeCode::TakeoverUpdatingCli
                | BootstrapNoticeCode::TakeoverRollingBack
                | BootstrapNoticeCode::TakeoverRecovering
        ));
        Self {
            phase: BootstrapPhase::Starting,
            origin: String::new(),
            attempt: 0,
            notice: BootstrapNotice::new(code),
            retryable: false,
        }
    }

    /// Take-over did not finish and could not automatically restore the service.
    /// Origin is omitted so the card renders only the recovery action and
    /// explanation (matching `ui/design: desktop/takeover/unrecovered`).
    /// `TakeoverUnrecoveredCli` (stages 1–2) and `TakeoverUnrecoveredReinstall`
    /// (stage 4b) are retryable; `TakeoverUnrecoveredDesktop` (stages 3b, 4a)
    /// instructs the user to quit and reopen Avibe Desktop without a Retry button.
    pub fn takeover_unrecovered(code: BootstrapNoticeCode) -> Self {
        debug_assert!(matches!(
            code,
            BootstrapNoticeCode::TakeoverUnrecoveredCli
                | BootstrapNoticeCode::TakeoverUnrecoveredDesktop
                | BootstrapNoticeCode::TakeoverUnrecoveredReinstall
        ));
        let retryable = matches!(
            code,
            BootstrapNoticeCode::TakeoverUnrecoveredCli | BootstrapNoticeCode::TakeoverUnrecoveredReinstall
        );
        Self {
            phase: BootstrapPhase::Failed,
            origin: String::new(),
            attempt: 0,
            notice: BootstrapNotice::new(code),
            retryable,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn phases_serialize_as_the_contract_spells_them() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").expect("a loopback origin");
        let status = BootstrapStatus::failed(&origin, 3, BootstrapNotice::timeout(120), true);
        let json = serde_json::to_value(&status).expect("status serializes");

        assert_eq!(json["phase"], "failed");
        assert_eq!(json["origin"], "http://127.0.0.1:5123");
        assert_eq!(json["attempt"], 3);
        assert_eq!(json["notice"]["code"], "ready_timeout");
        assert_eq!(json["notice"]["seconds"], 120);
        assert_eq!(json["retryable"], true);

        let object = json.as_object().expect("status is a JSON object");
        let mut keys: Vec<&str> = object.keys().map(String::as_str).collect();
        keys.sort_unstable();
        // The contract has exactly five fields; extra fields are a contract change.
        assert_eq!(keys, ["attempt", "notice", "origin", "phase", "retryable"]);
    }

    #[test]
    fn every_phase_uses_its_contract_spelling() {
        let cases = [
            (BootstrapPhase::Probing, "probing"),
            (BootstrapPhase::Starting, "starting"),
            (BootstrapPhase::Ready, "ready"),
            (BootstrapPhase::Failed, "failed"),
        ];
        for (phase, expected) in cases {
            assert_eq!(serde_json::to_value(phase).expect("phase serializes"), expected);
        }
    }

    /// The one status produced from a value that was never validated.
    #[test]
    fn a_rejected_origin_is_not_carried_into_the_status() {
        let status = BootstrapStatus::rejected(BootstrapNoticeCode::InvalidOrigin, false);
        assert_eq!(status.phase, BootstrapPhase::Failed);
        assert!(status.origin.is_empty(), "got {:?}", status.origin);
        assert!(!status.retryable);
        assert_eq!(status.attempt, 0);
        assert_eq!(status.notice.code, BootstrapNoticeCode::InvalidOrigin);
    }

    #[test]
    fn preparation_has_no_endpoint_or_probe_attempt_and_is_not_terminal() {
        let status = BootstrapStatus::preparing();
        assert!(!status.phase.is_terminal());
        assert_eq!(
            serde_json::to_value(status).unwrap(),
            serde_json::json!({
                "phase": "probing",
                "origin": "",
                "attempt": 0,
                "notice": { "code": "preparing" },
                "retryable": false,
            })
        );
    }

    #[test]
    fn every_notice_code_uses_its_contract_spelling() {
        let cases = [
            (BootstrapNoticeCode::Preparing, "preparing"),
            (BootstrapNoticeCode::Probing, "probing"),
            (BootstrapNoticeCode::Adopted, "adopted"),
            (BootstrapNoticeCode::Starting, "starting"),
            (BootstrapNoticeCode::DatabaseMigrating, "database_migrating"),
            (BootstrapNoticeCode::Ready, "ready"),
            (BootstrapNoticeCode::InvalidOrigin, "invalid_origin"),
            (BootstrapNoticeCode::RuntimeNotFound, "runtime_not_found"),
            (BootstrapNoticeCode::RuntimeInstallFailed, "runtime_install_failed"),
            (BootstrapNoticeCode::RuntimeDiscoveryFailed, "runtime_discovery_failed"),
            (BootstrapNoticeCode::RuntimeSpawnFailed, "runtime_spawn_failed"),
            (BootstrapNoticeCode::RuntimeStopped, "runtime_stopped"),
            (BootstrapNoticeCode::RuntimeOwnershipLost, "runtime_ownership_lost"),
            (BootstrapNoticeCode::RuntimeStopFailed, "runtime_stop_failed"),
            (BootstrapNoticeCode::LauncherExited, "launcher_exited"),
            (BootstrapNoticeCode::ReadyTimeout, "ready_timeout"),
            (
                BootstrapNoticeCode::ExternalServiceUnavailable,
                "external_service_unavailable",
            ),
            (
                BootstrapNoticeCode::DatabaseMigrationTimeout,
                "database_migration_timeout",
            ),
            (
                BootstrapNoticeCode::WorkbenchNavigationFailed,
                "workbench_navigation_failed",
            ),
            (BootstrapNoticeCode::DatabaseDiskFull, "database_disk_full"),
            (
                BootstrapNoticeCode::DatabaseDiskFullUnconfirmed,
                "database_disk_full_unconfirmed",
            ),
            (BootstrapNoticeCode::InterruptedFirstStart, "interrupted_first_start"),
            (
                BootstrapNoticeCode::RegistryLinkTargetMissing,
                "registry_link_target_missing",
            ),
            (BootstrapNoticeCode::RegistryUnreadable, "registry_unreadable"),
            (
                BootstrapNoticeCode::RegistryRecoveryFilesPresent,
                "registry_recovery_files_present",
            ),
            (BootstrapNoticeCode::RegistryPhaseUnknown, "registry_phase_unknown"),
            (BootstrapNoticeCode::RegistryBusy, "registry_busy"),
            (
                BootstrapNoticeCode::PartialCutWaitingForRecovery,
                "partial_cut_waiting_for_recovery",
            ),
            (
                BootstrapNoticeCode::PartialCutWaitingForProcess,
                "partial_cut_waiting_for_process",
            ),
            (
                BootstrapNoticeCode::PartialCutRecordConflict,
                "partial_cut_record_conflict",
            ),
            (BootstrapNoticeCode::DeviceRecoveryFailed, "device_recovery_failed"),
            (BootstrapNoticeCode::DeviceRecoveryBusy, "device_recovery_busy"),
            (BootstrapNoticeCode::TakeoverStopping, "takeover_stopping"),
            (BootstrapNoticeCode::TakeoverStarting, "takeover_starting"),
            (BootstrapNoticeCode::TakeoverUpdatingCli, "takeover_updating_cli"),
            (BootstrapNoticeCode::TakeoverRollingBack, "takeover_rolling_back"),
            (BootstrapNoticeCode::TakeoverRecovering, "takeover_recovering"),
            (BootstrapNoticeCode::TakeoverUnrecoveredCli, "takeover_unrecovered_cli"),
            (
                BootstrapNoticeCode::TakeoverUnrecoveredDesktop,
                "takeover_unrecovered_desktop",
            ),
            (
                BootstrapNoticeCode::TakeoverUnrecoveredReinstall,
                "takeover_unrecovered_reinstall",
            ),
        ];
        for (code, expected) in cases {
            assert_eq!(serde_json::to_value(code).expect("code serializes"), expected);
        }
    }

    #[test]
    fn takeover_progress_and_unrecovered_keep_five_top_level_keys() {
        let progress = serde_json::to_value(BootstrapStatus::takeover_progress(
            BootstrapNoticeCode::TakeoverUpdatingCli,
        ))
        .expect("progress");
        assert_eq!(progress["phase"], "starting");
        assert_eq!(progress["origin"], "");
        assert_eq!(progress["notice"]["code"], "takeover_updating_cli");
        assert_eq!(progress["retryable"], false);
        let mut keys: Vec<&str> = progress.as_object().unwrap().keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(keys, ["attempt", "notice", "origin", "phase", "retryable"]);

        for (code, expected, expected_retryable) in [
            (
                BootstrapNoticeCode::TakeoverUnrecoveredCli,
                "takeover_unrecovered_cli",
                true,
            ),
            (
                BootstrapNoticeCode::TakeoverUnrecoveredDesktop,
                "takeover_unrecovered_desktop",
                false,
            ),
            (
                BootstrapNoticeCode::TakeoverUnrecoveredReinstall,
                "takeover_unrecovered_reinstall",
                true,
            ),
        ] {
            let unrecovered = serde_json::to_value(BootstrapStatus::takeover_unrecovered(code)).expect("unrecovered");
            assert_eq!(unrecovered["phase"], "failed");
            assert_eq!(unrecovered["origin"], "");
            assert_eq!(unrecovered["notice"]["code"], expected);
            assert_eq!(unrecovered["retryable"], expected_retryable);
            let mut unrec_keys: Vec<&str> = unrecovered.as_object().unwrap().keys().map(String::as_str).collect();
            unrec_keys.sort_unstable();
            assert_eq!(unrec_keys, ["attempt", "notice", "origin", "phase", "retryable"]);
        }
    }

    #[test]
    fn external_reconnect_flag_serializes_only_when_set_and_keeps_five_top_level_keys() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").expect("a loopback origin");
        let plain = serde_json::to_value(BootstrapStatus::probing(&origin, 1)).expect("plain");
        assert!(plain["notice"].get("external_reconnect").is_none());

        let reconnect = serde_json::to_value(BootstrapStatus::reconnecting_external(&origin, 2)).expect("reconnect");
        assert_eq!(reconnect["phase"], "probing");
        assert_eq!(reconnect["notice"]["code"], "probing");
        assert_eq!(reconnect["notice"]["external_reconnect"], true);
        let mut keys: Vec<&str> = reconnect.as_object().unwrap().keys().map(String::as_str).collect();
        keys.sort_unstable();
        assert_eq!(keys, ["attempt", "notice", "origin", "phase", "retryable"]);
    }

    #[test]
    fn only_ready_and_failed_end_a_run() {
        assert!(!BootstrapPhase::Probing.is_terminal());
        assert!(!BootstrapPhase::Starting.is_terminal());
        assert!(BootstrapPhase::Ready.is_terminal());
        assert!(BootstrapPhase::Failed.is_terminal());
    }
}
