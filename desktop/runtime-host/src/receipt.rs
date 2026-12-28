//! The bounded stdout protocol for the bundled desktop startup command.

use std::io::{self, Read};
use std::process::ChildStdout;
use std::sync::{Arc, OnceLock};
use std::thread;
use std::time::Duration;
use tokio::sync::Notify;
use tokio::time::Instant;

use serde::Deserialize;

use crate::bootstrap_log::BootstrapLog;

pub const START_RECEIPT_PREFIX: &str = "@avibe-desktop-start:";
pub const START_RECEIPT_MAX_BYTES: usize = 4096;
pub const MAX_RECEIPT_SCHEMA_VERSION: u32 = 4;
pub const MAX_RECEIPT_PATH_BYTES: usize = 1024;

/// Closed vocabulary of namable blocker process labels emitted by
/// `vibe/device_cutover_processes.py`. `"* command unreadable"` is deliberately
/// excluded: per the display rule, a process is named only when both PID and a
/// readable label are known.
pub const VALID_BLOCKER_LABELS: [&str; 10] = [
    "python main.py",
    "python service_main.py",
    "python module main",
    "python module vibe.service_main",
    "python page server",
    "process main.py",
    "process service_main.py",
    "process module main",
    "process module vibe.service_main",
    "process page server",
];

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum StartupReceiptOutcome {
    Ready,
    Failed,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum StartupReceiptReason {
    StartupFailed,
    HandoverRefused,
    HandoverFailed,
    RuntimeClaimRefused,
    RuntimeNotReady,
    InsufficientDiskSpace,
    /// An empty database left by an interrupted first start (v4).
    InterruptedFirstStart,
    /// The database update ran out of disk and rolled back (verified).
    DatabaseDiskFull,
    /// The database update ran out of disk; the rollback could not be verified.
    DatabaseDiskFullUnconfirmed,
    /// The database path is a link whose target is missing (v2).
    RegistryLinkTargetMissing,
    /// The database could not be read (v2).
    RegistryUnreadable,
    /// The database is missing or empty while companion recovery files remain (v2).
    RegistryRecoveryFilesPresent,
    /// The database state could not be established (v2).
    RegistryPhaseUnknown,
    /// The database is in use by another program (v2).
    RegistryBusy,
    /// An update was interrupted half-way and no process can be named (v2).
    PartialCutWaitingForRecovery,
    /// An update was interrupted half-way and is waiting for a named process (v2).
    PartialCutWaitingForProcess,
    /// An update was interrupted half-way and process records conflict (v2).
    PartialCutRecordConflict,
    /// Avibe could not finish its device update (first run or resumed) (v2).
    DeviceRecoveryFailed,
    /// Avibe could not finish its device update because its data is in use (v2).
    DeviceRecoveryBusy,
}

impl StartupReceiptReason {
    pub fn is_v2_only(&self) -> bool {
        matches!(
            self,
            Self::RegistryLinkTargetMissing
                | Self::RegistryUnreadable
                | Self::RegistryRecoveryFilesPresent
                | Self::RegistryPhaseUnknown
                | Self::RegistryBusy
                | Self::PartialCutWaitingForRecovery
                | Self::PartialCutWaitingForProcess
                | Self::PartialCutRecordConflict
                | Self::DeviceRecoveryFailed
                | Self::DeviceRecoveryBusy
        )
    }

    pub fn uses_path(&self) -> bool {
        matches!(
            self,
            Self::RegistryLinkTargetMissing | Self::RegistryUnreadable | Self::RegistryRecoveryFilesPresent
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StartupReceipt {
    pub schema_version: u32,
    pub outcome: StartupReceiptOutcome,
    pub origin: String,
    #[serde(default)]
    pub reason: Option<StartupReceiptReason>,
    #[serde(default)]
    pub pid: Option<u32>,
    #[serde(default)]
    pub label: Option<String>,
    #[serde(default)]
    pub path: Option<String>,
    #[serde(default)]
    pub need_bytes: Option<u64>,
    #[serde(default)]
    pub nothing_changed: Option<bool>,
}

pub(crate) fn is_valid_blocker_label(label: &str) -> bool {
    VALID_BLOCKER_LABELS.contains(&label)
}

fn is_absolute_receipt_path(path: &str) -> bool {
    let bytes = path.as_bytes();
    if bytes.starts_with(b"/") {
        return true;
    }
    if bytes.len() >= 3 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' && matches!(bytes[2], b'\\' | b'/') {
        return true;
    }
    if bytes.len() > 2 && bytes.starts_with(b"\\\\") && !matches!(bytes[2], b'\\' | b'/') {
        return true;
    }
    false
}

fn is_forbidden_path_char(ch: char) -> bool {
    ch.is_control()
        || matches!(
            ch,
            '\u{061C}' | '\u{200E}' | '\u{200F}' | '\u{202A}'..='\u{202E}' | '\u{2066}'..='\u{2069}'
        )
}

pub(crate) fn is_valid_receipt_path(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= MAX_RECEIPT_PATH_BYTES
        && is_absolute_receipt_path(path)
        && !path.chars().any(is_forbidden_path_char)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReceiptEvent {
    Receipt(StartupReceipt),
    Invalid,
    Eof,
    TransportError,
}

pub(crate) const EXIT_DRAIN: Duration = Duration::from_millis(100);

#[derive(Default)]
struct ReceiptState {
    terminal: OnceLock<ReceiptEvent>,
    exited: OnceLock<Instant>,
    changed: Notify,
}

#[derive(Clone, Default)]
pub struct StartupReceiptStream(Arc<ReceiptState>);

impl StartupReceiptStream {
    /// Publish once at the producer. An observer's timeout must never take a
    /// receiver or a wakeup away from the next Retry on this same helper.
    pub(crate) fn deliver(&self, event: ReceiptEvent) {
        if self.0.terminal.set(event).is_ok() {
            self.0.changed.notify_waiters();
        }
    }

    #[cfg(test)]
    pub(crate) fn from_events(events: impl IntoIterator<Item = ReceiptEvent>) -> Self {
        let stream = Self::default();
        for event in events {
            stream.deliver(event);
        }
        stream
    }

    pub fn spawn(mut stdout: ChildStdout, log: BootstrapLog) -> Self {
        let stream = Self::default();
        let writer = stream.clone();
        thread::spawn(move || {
            let event = read_receipts(&mut stdout);
            let drain = matches!(event, ReceiptEvent::Receipt(_));
            if let ReceiptEvent::Receipt(receipt) = &event {
                log.record(
                    "runtime.start.receipt",
                    &[("outcome", format!("{:?}", receipt.outcome))],
                );
            }
            writer.deliver(event);
            // Keep ordinary post-commit output from breaking the helper's pipe.
            // The consumer has one terminal verdict and ignores later messages.
            // A future descendant inheriting stdout can keep only this detached
            // reader blocked; it cannot extend the admission deadline.
            if drain {
                let _ = io::copy(&mut stdout, &mut io::sink());
            }
        });
        stream
    }

    pub fn try_next(&self) -> Option<ReceiptEvent> {
        if self.0.exited.get().is_some_and(|at| at.elapsed() >= EXIT_DRAIN) {
            self.deliver(ReceiptEvent::Eof);
        }
        self.0.terminal.get().cloned()
    }

    pub fn finish(&self) {
        if self.0.exited.set(Instant::now()).is_ok() {
            self.0.changed.notify_waiters();
        }
    }

    pub async fn changed(&self, remaining: Duration) {
        // Register before reading state: a concurrent publication either shows
        // up below or notifies this future. Dropping the wait leaves no worker.
        let changed = self.0.changed.notified();
        if self.0.terminal.get().is_some() {
            return;
        }
        let deadline = Instant::now() + remaining;
        let deadline = self
            .0
            .exited
            .get()
            .map_or(deadline, |at| deadline.min(*at + EXIT_DRAIN));
        let _ = tokio::time::timeout_at(deadline, changed).await;
    }
}

/// One terminal result, at most 4096 retained line bytes and one 8 KiB read.
/// Acceptance is the end of the read batch containing the first valid frame.
/// A second protocol prefix in that batch rejects it; later bytes are outside
/// the acceptance boundary. Only the dedicated reader thread may block on I/O.
fn read_receipts(mut reader: impl Read) -> ReceiptEvent {
    let mut line = Vec::new();
    let mut oversized = false;
    let mut chunk = [0_u8; 8192];
    loop {
        let count = match reader.read(&mut chunk) {
            Ok(0) => {
                return if line.starts_with(START_RECEIPT_PREFIX.as_bytes()) {
                    ReceiptEvent::Invalid
                } else {
                    ReceiptEvent::Eof
                }
            }
            Ok(count) => count,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => return ReceiptEvent::TransportError,
        };
        let mut candidate = None;
        for byte in &chunk[..count] {
            if line.len() < START_RECEIPT_MAX_BYTES {
                line.push(*byte);
            } else {
                oversized = true;
            }
            let protocol = line.starts_with(START_RECEIPT_PREFIX.as_bytes());
            if protocol && (oversized || (line.len() == START_RECEIPT_MAX_BYTES && *byte != b'\n')) {
                return ReceiptEvent::Invalid;
            }
            if protocol && candidate.is_some() {
                return ReceiptEvent::Invalid;
            }
            if *byte == b'\n' {
                if protocol {
                    match parse_frame(&line) {
                        Ok(receipt) => candidate = Some(receipt),
                        Err(()) => return ReceiptEvent::Invalid,
                    }
                }
                line.clear();
                oversized = false;
            }
        }
        if let Some(receipt) = candidate {
            return ReceiptEvent::Receipt(receipt);
        }
    }
}

fn parse_frame(frame: &[u8]) -> Result<StartupReceipt, ()> {
    if frame.len() > START_RECEIPT_MAX_BYTES
        || !frame.starts_with(START_RECEIPT_PREFIX.as_bytes())
        || !frame.ends_with(b"\n")
    {
        return Err(());
    }
    let payload = &frame[START_RECEIPT_PREFIX.len()..frame.len() - 1];
    let mut receipt: StartupReceipt = serde_json::from_slice(payload).map_err(|_| ())?;
    if receipt.schema_version == 4 {
        return (receipt.outcome == StartupReceiptOutcome::Failed
            && receipt.reason == Some(StartupReceiptReason::InterruptedFirstStart)
            && receipt.pid.is_none()
            && receipt.label.is_none()
            && receipt.need_bytes.is_none()
            && receipt.nothing_changed.is_none()
            && receipt.path.as_deref().is_some_and(is_valid_receipt_path))
        .then_some(receipt)
        .ok_or(());
    }
    if receipt.schema_version == 3 {
        return (receipt.outcome == StartupReceiptOutcome::Failed
            && receipt.reason == Some(StartupReceiptReason::InsufficientDiskSpace)
            && receipt.pid.is_none()
            && receipt.label.is_none()
            && receipt.path.as_deref().is_some_and(is_valid_receipt_path)
            && receipt.need_bytes.is_some_and(|n| (1..=(1u64 << 53) - 1).contains(&n))
            && receipt.nothing_changed.is_some())
        .then_some(receipt)
        .ok_or(());
    }
    if receipt.need_bytes.is_some()
        || receipt.nothing_changed.is_some()
        || matches!(
            receipt.reason,
            Some(StartupReceiptReason::InsufficientDiskSpace | StartupReceiptReason::InterruptedFirstStart)
        )
    {
        return Err(());
    }
    match receipt.schema_version {
        1 => {
            if receipt.pid.is_some()
                || receipt.label.is_some()
                || receipt.path.is_some()
                || receipt.reason.as_ref().is_some_and(StartupReceiptReason::is_v2_only)
            {
                return Err(());
            }
            match (&receipt.outcome, &receipt.reason) {
                (StartupReceiptOutcome::Ready, None) => Ok(receipt),
                (StartupReceiptOutcome::Failed, Some(_)) => Ok(receipt),
                _ => Err(()),
            }
        }
        2 => match (&receipt.outcome, receipt.reason.clone()) {
            (StartupReceiptOutcome::Ready, None) => {
                if receipt.pid.is_some() || receipt.label.is_some() || receipt.path.is_some() {
                    return Err(());
                }
                Ok(receipt)
            }
            (StartupReceiptOutcome::Failed, Some(reason)) => {
                if reason == StartupReceiptReason::PartialCutWaitingForProcess {
                    let valid_process = match (receipt.pid, receipt.label.as_deref()) {
                        (Some(pid), Some(label)) if pid > 0 && is_valid_blocker_label(label) => {
                            Some((pid, label.to_owned()))
                        }
                        _ => None,
                    };
                    receipt.path = None;
                    if let Some((pid, label)) = valid_process {
                        receipt.pid = Some(pid);
                        receipt.label = Some(label);
                    } else {
                        receipt.reason = Some(StartupReceiptReason::PartialCutWaitingForRecovery);
                        receipt.pid = None;
                        receipt.label = None;
                    }
                } else if reason.uses_path() {
                    receipt.pid = None;
                    receipt.label = None;
                    receipt.path = receipt.path.filter(|path| is_valid_receipt_path(path));
                } else {
                    receipt.pid = None;
                    receipt.label = None;
                    receipt.path = None;
                }
                Ok(receipt)
            }
            _ => Err(()),
        },
        _ => Err(()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    use std::process::{Command, Stdio};
    use std::time::{Duration, Instant};

    #[test]
    fn accepts_only_the_v1_ready_shape() {
        let frame = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":1,\"outcome\":\"ready\",\"origin\":\"http://127.0.0.1:5123\"}}\n"
        );
        let receipt = parse_frame(frame.as_bytes()).expect("valid ready frame");
        assert_eq!(receipt.outcome, StartupReceiptOutcome::Ready);
        assert_eq!(receipt.reason, None);
    }

    #[test]
    fn database_update_failures_reach_the_shell_as_their_own_reasons() {
        for (reason, expected) in [
            ("database_disk_full", StartupReceiptReason::DatabaseDiskFull),
            (
                "database_disk_full_unconfirmed",
                StartupReceiptReason::DatabaseDiskFullUnconfirmed,
            ),
        ] {
            let frame = format!(
                "{START_RECEIPT_PREFIX}{{\"schema_version\":1,\"outcome\":\"failed\",\"origin\":\"http://127.0.0.1:5123\",\"reason\":\"{reason}\"}}\n"
            );
            let receipt = parse_frame(frame.as_bytes()).expect("valid failed frame");
            assert_eq!(receipt.reason, Some(expected.clone()));
            let code = crate::bootstrap::receipt_failure_notice(Some(expected));
            assert_eq!(serde_json::to_value(code).expect("code serializes"), reason);
        }
    }

    #[test]
    fn requires_a_reason_for_failed_and_rejects_unknown_fields() {
        for payload in [
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123"}"#,
            r#"{"schema_version":1,"outcome":"ready","origin":"http://127.0.0.1:5123","reason":"startup_failed"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"unknown"}"#,
            r#"{"schema_version":1,"outcome":"ready","origin":"http://127.0.0.1:5123","extra":true}"#,
        ] {
            let frame = format!("{START_RECEIPT_PREFIX}{payload}\n");
            assert_eq!(parse_frame(frame.as_bytes()), Err(()));
        }
    }

    #[test]
    fn frame_limit_counts_prefix_json_and_newline() {
        let payload = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":1,\"outcome\":\"ready\",\"origin\":\"{}\"}}\n",
            "a".repeat(START_RECEIPT_MAX_BYTES)
        );
        assert_eq!(parse_frame(payload.as_bytes()), Err(()));
    }

    #[test]
    fn ordinary_output_is_not_a_protocol_event() {
        assert_eq!(
            read_receipts(Cursor::new(b"Web UI:\nordinary output\n"),),
            ReceiptEvent::Eof,
        );
    }

    #[test]
    fn malformed_truncated_and_conflicting_batches_are_terminal() {
        let ready = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":1,\"outcome\":\"ready\",\"origin\":\"http://127.0.0.1:80\"}}\n"
        );
        for bytes in [
            format!("{START_RECEIPT_PREFIX}{{}}invalid\n{ready}"),
            format!("{ready}{ready}"),
            format!("{ready}{START_RECEIPT_PREFIX}"),
            ready.trim_end().to_owned(),
            format!("{START_RECEIPT_PREFIX}{}", "x".repeat(4096)),
        ] {
            assert_eq!(read_receipts(Cursor::new(bytes)), ReceiptEvent::Invalid,);
        }
    }

    /// Retry is already waiting when the previous observation is cancelled.
    /// A verdict must make it ready without another event or a timer tick.
    #[tokio::test(start_paused = true)]
    async fn cancelling_an_observer_does_not_take_the_retrys_wakeup() {
        use std::future::Future;
        use std::task::{Context, Waker};

        let stream = StartupReceiptStream::default();
        let mut previous = Box::pin(stream.changed(Duration::from_secs(1)));
        let mut retry = std::pin::pin!(stream.changed(Duration::from_secs(1)));
        let mut cx = Context::from_waker(Waker::noop());
        assert!(previous.as_mut().poll(&mut cx).is_pending());
        assert!(retry.as_mut().poll(&mut cx).is_pending());
        drop(previous);

        stream.deliver(ReceiptEvent::Invalid);
        assert!(
            retry.as_mut().poll(&mut cx).is_ready(),
            "Retry is notified by the verdict"
        );
        assert_eq!(stream.try_next(), Some(ReceiptEvent::Invalid));
    }

    #[test]
    fn exited_helper_does_not_wait_for_an_inherited_stdout_writer() {
        let python = std::env::var_os("PYTHON").unwrap_or_else(|| "python3".into());
        let mut child = Command::new(python).arg("-c").arg(
            "import subprocess,sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.8)'], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
        ).stdout(Stdio::piped()).stderr(Stdio::null()).spawn().unwrap();
        let stream = StartupReceiptStream::spawn(child.stdout.take().unwrap(), BootstrapLog::disabled());
        assert!(child.wait().unwrap().success());
        let started = Instant::now();
        stream.finish();
        while stream.try_next().is_none() && started.elapsed() < Duration::from_millis(300) {
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(stream.try_next(), Some(ReceiptEvent::Eof));
        assert!(started.elapsed() < Duration::from_millis(300));
        // The controlled writer has a bounded lifetime and owns no Runtime.
        thread::sleep(Duration::from_millis(800));
    }

    #[test]
    fn python_producer_reaches_the_rust_stream_with_real_bytes() {
        let manifest_dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let root = manifest_dir
            .parent()
            .and_then(std::path::Path::parent)
            .expect("repository root");
        let scratch = std::env::temp_dir().join(format!("avibe receipt with spaces 非 ASCII {}", std::process::id()));
        std::fs::create_dir_all(&scratch).expect("scratch directory");
        let python = std::env::var_os("PYTHON").unwrap_or_else(|| "python3".into());
        let mut child = Command::new(&python)
            .current_dir(&scratch)
            .arg("-c")
            .arg(
                "import sys; print('x' * 5120); \
                 sys.path.insert(0, sys.argv[1]); \
                 from vibe.desktop_startup import emit_desktop_start_receipt; \
                 emit_desktop_start_receipt(origin='http://127.0.0.1:5123', outcome='ready')",
            )
            .arg(root)
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .or_else(|_| {
                Command::new("python")
                    .current_dir(&scratch)
                    .arg("-c")
                    .arg(
                        "import sys; print('x' * 5120); \
                         sys.path.insert(0, sys.argv[1]); \
                         from vibe.desktop_startup import emit_desktop_start_receipt; \
                         emit_desktop_start_receipt(origin='http://127.0.0.1:5123', outcome='ready')",
                    )
                    .arg(root)
                    .stdout(Stdio::piped())
                    .stderr(Stdio::null())
                    .spawn()
            })
            .expect("a Python interpreter is available");
        let stdout = child.stdout.take().expect("receipt stdout pipe");
        let stream = StartupReceiptStream::spawn(stdout, BootstrapLog::disabled());
        let status = child.wait().expect("Python producer exits");
        assert!(status.success());

        let deadline = Instant::now() + Duration::from_secs(2);
        let mut receipt = None;
        while Instant::now() < deadline {
            if let Some(ReceiptEvent::Receipt(value)) = stream.try_next() {
                receipt = Some(value);
                break;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        let receipt = receipt.expect("Python receipt reaches the Rust parser");
        assert_eq!(receipt.schema_version, 1);
        assert_eq!(receipt.outcome, StartupReceiptOutcome::Ready);
        assert_eq!(receipt.origin, "http://127.0.0.1:5123");
        std::fs::remove_dir_all(scratch).ok();
    }

    // Exercise the actual ChildStdout and reader thread. Python startup isn't
    // part of the parser's budget: signal only after the one write is flushed,
    // then keep stdout open until the parent has observed the verdict.
    fn assert_invalid_on_open_stdout(bytes: &str) {
        let scratch = tempfile::tempdir().unwrap();
        let written = scratch.path().join("written");
        let script = "import sys; sys.stdout.buffer.write(sys.argv[1].encode('ascii')); \
                      sys.stdout.buffer.flush(); open(sys.argv[2], 'xb').close(); sys.stdin.buffer.read()";
        let spawn = |python| {
            Command::new(python)
                .args(["-c", script, bytes])
                .arg(&written)
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()
        };
        let python = std::env::var_os("PYTHON").unwrap_or_else(|| "python3".into());
        let mut child = spawn(python)
            .or_else(|_| spawn("python".into()))
            .expect("a Python interpreter is available");
        let stream = StartupReceiptStream::spawn(child.stdout.take().unwrap(), BootstrapLog::disabled());
        let setup_deadline = Instant::now() + Duration::from_secs(15);
        while !written.exists() {
            if let Some(status) = child.try_wait().unwrap() {
                panic!("receipt writer exited before flushing stdout: {status}");
            }
            if Instant::now() >= setup_deadline {
                let _ = child.kill();
                let _ = child.wait();
                panic!("receipt writer did not flush stdout");
            }
            thread::sleep(Duration::from_millis(5));
        }

        let deadline = Instant::now() + Duration::from_secs(2);
        let mut event = None;
        while Instant::now() < deadline {
            if let Some(next) = stream.try_next() {
                event = Some(next);
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        let still_running = child.try_wait().unwrap().is_none();
        // Child::wait closes stdin, releasing the writer even on a bad verdict.
        let status = child.wait().unwrap();
        assert_eq!(event, Some(ReceiptEvent::Invalid));
        assert!(still_running, "invalid must precede writer exit");
        assert!(status.success(), "receipt writer exited {status}");
    }

    #[test]
    fn real_stdout_batch_rejects_a_second_receipt_before_acceptance() {
        let frame = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":1,\"outcome\":\"ready\",\"origin\":\"http://127.0.0.1:5123\"}}\n"
        );
        assert_invalid_on_open_stdout(&frame.repeat(2));
    }

    #[test]
    fn real_stdout_reports_an_oversized_prefixed_frame_without_waiting_for_newline() {
        assert_invalid_on_open_stdout(&format!("{START_RECEIPT_PREFIX}{}", "x".repeat(4096)));
    }

    #[test]
    fn v3_space_refusal_reaches_the_notice_only_when_negotiated_and_valid() {
        let payload = serde_json::json!({"schema_version": 3, "outcome": "failed", "origin": "http://127.0.0.1:5123",
            "reason": "insufficient_disk_space", "path": "/database", "need_bytes": 2100000001u64, "nothing_changed": false});
        let parse = |v: &serde_json::Value| parse_frame(format!("{START_RECEIPT_PREFIX}{v}\n").as_bytes());
        let receipt = parse(&payload).unwrap();
        let notice = crate::bootstrap::receipt_failure_notice_from_receipt(&receipt);
        assert_eq!(
            serde_json::to_value(notice).unwrap(),
            serde_json::json!({"code": "insufficient_disk_space",
            "path": "/database", "need_bytes": 2100000001u64, "nothing_changed": false})
        );
        for (key, bad) in [
            ("path", serde_json::json!("relative")),
            ("need_bytes", serde_json::json!(0)),
            ("nothing_changed", serde_json::Value::Null),
            ("schema_version", serde_json::json!(2)),
        ] {
            let mut invalid = payload.clone();
            invalid[key] = bad;
            assert!(parse(&invalid).is_err());
        }
    }

    #[test]
    fn v4_interrupted_first_start_reaches_notice_and_older_runtime_receipts_stay_unchanged() {
        let parse = |v: &serde_json::Value| parse_frame(format!("{START_RECEIPT_PREFIX}{v}\n").as_bytes());
        for valid_path in [
            "/Users/alex/.avibe/state/vibe.sqlite",
            "C:\\Users\\alex\\.avibe\\state\\vibe.sqlite",
        ] {
            let payload = serde_json::json!({
                "schema_version": 4,
                "outcome": "failed",
                "origin": "http://127.0.0.1:5123",
                "reason": "interrupted_first_start",
                "path": valid_path,
            });
            let receipt = parse(&payload).expect("valid v4 frame");
            let notice = crate::bootstrap::receipt_failure_notice_from_receipt(&receipt);
            assert_eq!(
                serde_json::to_value(notice).unwrap(),
                serde_json::json!({
                    "code": "interrupted_first_start",
                    "path": valid_path,
                })
            );
        }

        let base = serde_json::json!({
            "schema_version": 4,
            "outcome": "failed",
            "origin": "http://127.0.0.1:5123",
            "reason": "interrupted_first_start",
            "path": "/Users/alex/.avibe/state/vibe.sqlite",
        });
        for (key, bad) in [
            ("path", serde_json::json!("relative/vibe.sqlite")),
            ("path", serde_json::json!("/tmp/bad\npath")),
            ("path", serde_json::Value::Null),
            ("schema_version", serde_json::json!(3)),
            ("schema_version", serde_json::json!(2)),
            ("schema_version", serde_json::json!(1)),
            ("outcome", serde_json::json!("ready")),
            ("reason", serde_json::json!("runtime_not_ready")),
            ("need_bytes", serde_json::json!(1)),
            ("pid", serde_json::json!(123)),
        ] {
            let mut invalid = base.clone();
            invalid[key] = bad;
            assert!(parse(&invalid).is_err(), "must reject {key}={:?}", invalid[key]);
        }

        // New App receiving an older runtime's v1 fallback receipt still renders today's card.
        let older_runtime = parse(&serde_json::json!({
            "schema_version": 1,
            "outcome": "failed",
            "origin": "http://127.0.0.1:5123",
            "reason": "runtime_not_ready",
        }))
        .expect("older runtime v1 frame");
        assert_eq!(
            crate::bootstrap::receipt_failure_notice_from_receipt(&older_runtime),
            crate::status::BootstrapNotice::new(crate::status::BootstrapNoticeCode::RuntimeDiscoveryFailed)
        );
    }

    #[test]
    fn v1_rejects_v2_reasons_and_v2_fields() {
        for payload in [
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"registry_link_target_missing"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"registry_unreadable"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"registry_recovery_files_present"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"registry_phase_unknown"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"registry_busy"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_waiting_for_recovery"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_waiting_for_process"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_record_conflict"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"device_recovery_failed"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"device_recovery_busy"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"startup_failed","pid":123}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"startup_failed","label":"python main.py"}"#,
            r#"{"schema_version":1,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"startup_failed","path":"/tmp/state.db"}"#,
            r#"{"schema_version":2,"outcome":"ready","origin":"http://127.0.0.1:5123","path":"/tmp/state.db"}"#,
            r#"{"schema_version":3,"outcome":"ready","origin":"http://127.0.0.1:5123"}"#,
        ] {
            let frame = format!("{START_RECEIPT_PREFIX}{payload}\n");
            assert_eq!(parse_frame(frame.as_bytes()), Err(()), "must reject: {payload}");
        }
    }

    #[test]
    fn v2_accepts_and_validates_device_refusal_reasons_and_fields() {
        let with_process = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":2,\"outcome\":\"failed\",\"origin\":\"http://127.0.0.1:5123\",\"reason\":\"partial_cut_waiting_for_process\",\"pid\":4821,\"label\":\"python main.py\"}}\n"
        );
        let parsed = parse_frame(with_process.as_bytes()).expect("valid v2 process refusal");
        assert_eq!(parsed.reason, Some(StartupReceiptReason::PartialCutWaitingForProcess));
        assert_eq!(parsed.pid, Some(4821));
        assert_eq!(parsed.label.as_deref(), Some("python main.py"));
        let notice = crate::bootstrap::receipt_failure_notice_from_receipt(&parsed);
        assert_eq!(
            notice.code,
            crate::status::BootstrapNoticeCode::PartialCutWaitingForProcess
        );
        assert_eq!(notice.pid, Some(4821));
        assert_eq!(notice.label.as_deref(), Some("python main.py"));

        // Invalid pid (0), unknown label, or "command unreadable" drops pid/label
        // and downgrades to the no-process A1 notice.
        for bad in [
            r#"{"schema_version":2,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_waiting_for_process","pid":0,"label":"python main.py"}"#,
            r#"{"schema_version":2,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_waiting_for_process","pid":4821,"label":"bash"}"#,
            r#"{"schema_version":2,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_waiting_for_process","pid":4821,"label":"process command unreadable"}"#,
            r#"{"schema_version":2,"outcome":"failed","origin":"http://127.0.0.1:5123","reason":"partial_cut_waiting_for_process","pid":4821,"label":"python command unreadable"}"#,
        ] {
            let frame = format!("{START_RECEIPT_PREFIX}{bad}\n");
            let downgraded = parse_frame(frame.as_bytes()).expect("sanitized v2 frame");
            assert_eq!(
                downgraded.reason,
                Some(StartupReceiptReason::PartialCutWaitingForRecovery),
                "must downgrade: {bad}"
            );
            assert_eq!(downgraded.pid, None);
            assert_eq!(downgraded.label, None);
        }

        // Record conflict never carries pid or label.
        let conflict = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":2,\"outcome\":\"failed\",\"origin\":\"http://127.0.0.1:5123\",\"reason\":\"partial_cut_record_conflict\",\"pid\":999,\"label\":\"python main.py\"}}\n"
        );
        let parsed = parse_frame(conflict.as_bytes()).expect("valid v2 conflict");
        assert_eq!(parsed.reason, Some(StartupReceiptReason::PartialCutRecordConflict));
        assert_eq!(parsed.pid, None);
        assert_eq!(parsed.label, None);

        // Path validation: accepts absolute POSIX and Windows paths; drops relative,
        // control-char, or oversized paths.
        for valid_path in ["/Users/alice/.avibe/state/state.db", "C:\\Users\\alice\\state.db"] {
            let payload = serde_json::json!({
                "schema_version": 2,
                "outcome": "failed",
                "origin": "http://127.0.0.1:5123",
                "reason": "registry_link_target_missing",
                "path": valid_path,
            });
            let frame = format!("{START_RECEIPT_PREFIX}{payload}\n");
            let parsed = parse_frame(frame.as_bytes()).expect("valid v2 path refusal");
            assert_eq!(parsed.path.as_deref(), Some(valid_path));
        }

        let long_path = format!("/{}", "a".repeat(MAX_RECEIPT_PATH_BYTES + 1));
        for invalid_path in [
            "relative/vibe.sqlite",
            "/tmp/bad\npath",
            "/tmp/bad\0path",
            "/Users/a\u{202E}b/vibe.sqlite",
            "/Users/a\u{2066}b/vibe.sqlite",
            long_path.as_str(),
        ] {
            let payload = serde_json::json!({
                "schema_version": 2,
                "outcome": "failed",
                "origin": "http://127.0.0.1:5123",
                "reason": "registry_unreadable",
                "path": invalid_path,
            });
            let frame = format!("{START_RECEIPT_PREFIX}{payload}\n");
            let parsed = parse_frame(frame.as_bytes()).expect("sanitized v2 path frame");
            assert_eq!(parsed.path, None, "must drop invalid path: {invalid_path:?}");
        }

        // Reason-only v2 device recovery refusals accept the reason and strip any detail fields.
        for (reason_str, expected_reason, expected_code) in [
            (
                "device_recovery_failed",
                StartupReceiptReason::DeviceRecoveryFailed,
                crate::status::BootstrapNoticeCode::DeviceRecoveryFailed,
            ),
            (
                "device_recovery_busy",
                StartupReceiptReason::DeviceRecoveryBusy,
                crate::status::BootstrapNoticeCode::DeviceRecoveryBusy,
            ),
        ] {
            let payload = serde_json::json!({
                "schema_version": 2,
                "outcome": "failed",
                "origin": "http://127.0.0.1:5123",
                "reason": reason_str,
                "pid": 4821,
                "label": "python main.py",
                "path": "/Users/alex/.avibe/state/vibe.sqlite",
            });
            let frame = format!("{START_RECEIPT_PREFIX}{payload}\n");
            let parsed = parse_frame(frame.as_bytes()).expect("valid v2 recovery refusal");
            assert_eq!(parsed.reason, Some(expected_reason));
            assert_eq!(parsed.pid, None);
            assert_eq!(parsed.label, None);
            assert_eq!(parsed.path, None);
            let notice = crate::bootstrap::receipt_failure_notice_from_receipt(&parsed);
            assert_eq!(notice.code, expected_code);
            assert_eq!(notice.pid, None);
            assert_eq!(notice.label, None);
            assert_eq!(notice.path, None);
        }
    }

    #[test]
    fn v2_receipt_path_and_process_fields_never_reach_bootstrap_log() {
        let scratch = tempfile::tempdir().expect("scratch dir");
        let log_path = scratch.path().join("bootstrap.log");
        let log = BootstrapLog::at(log_path.clone());
        let python = std::env::var_os("PYTHON").unwrap_or_else(|| "python3".into());
        let frame = format!(
            "{START_RECEIPT_PREFIX}{{\"schema_version\":2,\"outcome\":\"failed\",\"origin\":\"http://127.0.0.1:5123\",\"reason\":\"registry_link_target_missing\",\"path\":\"/Users/secret-account/.avibe/state/state.db\"}}\n"
        );
        let mut child = Command::new(&python)
            .args([
                "-c",
                "import sys; sys.stdout.write(sys.argv[1]); sys.stdout.flush()",
                &frame,
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("python prints v2 frame");
        let stream = StartupReceiptStream::spawn(child.stdout.take().unwrap(), log);
        assert!(child.wait().expect("child exits").success());

        let deadline = Instant::now() + Duration::from_secs(2);
        let mut seen = None;
        while Instant::now() < deadline {
            if let Some(event) = stream.try_next() {
                seen = Some(event);
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        assert!(matches!(seen, Some(ReceiptEvent::Receipt(_))));
        let log_contents = std::fs::read_to_string(&log_path).expect("bootstrap log written");
        assert!(log_contents.contains("runtime.start.receipt"));
        assert!(
            !log_contents.contains("secret-account"),
            "path must never be logged: {log_contents}"
        );
        assert!(
            !log_contents.contains("state.db"),
            "path must never be logged: {log_contents}"
        );
    }
}
