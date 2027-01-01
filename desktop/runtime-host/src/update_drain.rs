//! A forward update's private, bounded handoff to the owned local Controller.
//! Dropping an uncommitted attempt withdraws its token; a Controller lease covers
//! process loss. Neither ordinary shell exit nor rollback creates this guard.
use std::{
    fs,
    io::{self, Read, Seek},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::Arc,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use crate::launcher::ResolvedRuntimeLauncher;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DrainOutcome {
    Prepared,
    Unsupported,
    Refused,
    Unconfirmed,
}

const HANDOFF_DIR: &str = "update-handoff";
const TICKET: &str = "ticket.json";
const TICKET_MAX_AGE: Duration = Duration::from_secs(15 * 60);
const ACK: &str = "ack";
pub const HANDOFF_ARGUMENT: &str = "--update-handoff";
pub const HANDOFF_ENV: &str = "AVIBE_DESKTOP_UPDATE_HANDOFF";

/// Remove private forward-launch arguments even if the ticket cannot be used.
/// The caller always proceeds with ordinary startup in that case.
pub fn take_update_selector(args: &mut Vec<String>) -> Option<String> {
    if args.first().is_none_or(|arg| arg != HANDOFF_ARGUMENT) {
        return None;
    }
    let selector = (args.len() == 2).then(|| args.pop().unwrap());
    args.clear();
    selector
}

#[derive(Clone, Debug, Eq, PartialEq, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ControllerReceipt {
    pub instance: String,
    pub owner_pid: u32,
    pub owner_start_token: String,
}

#[derive(Clone, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
struct Ticket {
    selector: String,
    token: String,
    instance: String,
    owner_pid: u32,
    owner_start_token: String,
    runtime_id: String,
    home: PathBuf,
    python: PathBuf,
    runtime_root: PathBuf,
    worker_holder: String,
    successor_holder: String,
    target_version: String,
    target_executable: PathBuf,
    issued_unix: u64,
    lease_confirmed: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    prepare_at_cut: bool,
}

pub struct UpdateDrain {
    launcher: Arc<dyn ResolvedRuntimeLauncher>,
    runtime_id: String,
    home: PathBuf,
    selector: String,
    token: String,
    holder: String,
    receipt: Option<ControllerReceipt>,
    lease_confirmed: bool,
    prepare_at_cut: bool,
    directory: Option<PathBuf>,
    committed: bool,
}

fn operation_id() -> String {
    uuid::Uuid::new_v4().to_string()
}

impl UpdateDrain {
    pub(crate) fn new(launcher: Arc<dyn ResolvedRuntimeLauncher>, runtime_id: String, home: PathBuf) -> Self {
        Self {
            launcher,
            runtime_id,
            home,
            selector: operation_id(),
            token: operation_id(),
            holder: operation_id(),
            receipt: None,
            lease_confirmed: false,
            prepare_at_cut: false,
            directory: None,
            committed: false,
        }
    }

    pub fn prepare(&mut self) {
        let (outcome, receipt) = self
            .launcher
            .managed_restart_drain(&["prepare", &self.token, &self.runtime_id, &self.holder], &self.home);
        self.receipt = receipt;
        self.lease_confirmed = outcome == DrainOutcome::Prepared && self.receipt.is_some();
        if let Some(receipt) = &self.receipt {
            if self.lease_confirmed {
                return;
            }
            // A lost reply might have left the fence armed. Try to withdraw
            // this exact attempt. If the listener is stuck, the lease expires.
            self.abort_holder(&self.holder, &receipt.instance);
        }
    }

    /// Windows cannot keep the shell open across NSIS. Preserve the original
    /// Controller's identity without starting the grace period yet.
    pub fn pin_for_cut(&mut self) {
        let (outcome, receipt) = self
            .launcher
            .managed_restart_drain(&["identify", &self.token, &self.runtime_id, &self.holder], &self.home);
        self.receipt = receipt;
        self.prepare_at_cut = outcome == DrainOutcome::Prepared && self.receipt.is_some();
    }

    fn abort_holder(&self, holder: &str, instance: &str) {
        let _ = self
            .launcher
            .managed_restart_drain(&["abort", &self.token, &self.runtime_id, holder, instance], &self.home);
    }

    /// Allocate the same per-attempt private directory for the installer and
    /// successor. Do not publish the ticket until the verified install edge.
    pub fn stage(&mut self, app_data: &Path) -> Result<&Path, String> {
        let root = app_data.join(HANDOFF_DIR);
        make_private_directory(&root, true).map_err(|e| e.to_string())?;
        prune_expired_tickets(&root);
        let dir = root.join(&self.selector);
        make_private_directory(&dir, false).map_err(|e| e.to_string())?;
        self.directory = Some(dir);
        Ok(self.directory.as_deref().unwrap())
    }

    pub fn publish(&mut self, version: &str, executable: &Path) -> Result<(), String> {
        let Some(receipt) = &self.receipt else { return Ok(()) };
        let instance = &receipt.instance;
        let directory = self.directory.as_ref().ok_or("update handoff not staged")?;
        let (python, runtime_root) = self
            .launcher
            .update_drain_runtime_paths()
            .ok_or("update launcher unavailable")?;
        let ticket = Ticket {
            selector: self.selector.clone(),
            token: self.token.clone(),
            instance: instance.clone(),
            owner_pid: receipt.owner_pid,
            owner_start_token: receipt.owner_start_token.clone(),
            runtime_id: self.runtime_id.clone(),
            home: self.home.clone(),
            python: python.into(),
            runtime_root: runtime_root.into(),
            worker_holder: self.holder.clone(),
            successor_holder: operation_id(),
            target_version: version.into(),
            target_executable: executable.into(),
            issued_unix: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map_err(|e| e.to_string())?
                .as_secs(),
            lease_confirmed: self.lease_confirmed,
            prepare_at_cut: self.prepare_at_cut,
        };
        write_ticket(directory, &ticket).map_err(|e| e.to_string())
    }

    pub fn commit(&mut self) {
        self.committed = true;
    }

    pub fn selector(&self) -> Option<&str> {
        self.receipt.as_ref().map(|_| self.selector.as_str())
    }

    pub fn has_lease(&self) -> bool {
        self.lease_confirmed
    }

    pub fn leave_ticket_for_launched_successor(&mut self) {
        self.directory.take();
    }

    pub fn finish_if_successor_signalled(&mut self) -> bool {
        let Some(dir) = self.directory.as_ref() else {
            return false;
        };
        let acknowledged = private_entry(&dir.join(ACK), false);
        if !acknowledged && !private_entry(&dir.join("finished"), false) {
            return false;
        }
        if !acknowledged && self.lease_confirmed {
            if let Some(receipt) = &self.receipt {
                self.abort_holder(&self.holder, &receipt.instance);
            }
        }
        let _ = crate::private_runtime::remove_path_no_follow(dir);
        self.directory = None;
        self.commit();
        true
    }

    pub fn renew(&self) -> DrainOutcome {
        let Some(receipt) = self.receipt.as_ref().filter(|_| self.lease_confirmed) else {
            return DrainOutcome::Unsupported;
        };
        self.launcher
            .managed_restart_drain(
                &["renew", &self.token, &self.runtime_id, &self.holder, &receipt.instance],
                &self.home,
            )
            .0
    }
}

impl Drop for UpdateDrain {
    fn drop(&mut self) {
        if self.committed {
            return;
        }
        if self.lease_confirmed {
            if let Some(receipt) = &self.receipt {
                self.abort_holder(&self.holder, &receipt.instance);
            }
        }
        if let Some(dir) = self.directory.as_ref() {
            let _ = crate::private_runtime::remove_path_no_follow(dir);
        }
    }
}

fn private_entry(path: &Path, directory: bool) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    if meta.file_type().is_symlink() || (if directory { !meta.is_dir() } else { !meta.is_file() }) {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let owner = path
            .parent()
            .and_then(|parent| fs::metadata(parent).ok())
            .map(|parent| parent.uid());
        if Some(meta.uid()) != owner || meta.mode() & 0o077 != 0 {
            return false;
        }
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    true
}

fn make_private_directory(path: &Path, allow_existing: bool) -> io::Result<()> {
    let builder = fs::DirBuilder::new();
    #[cfg(unix)]
    let builder = {
        use std::os::unix::fs::DirBuilderExt;
        let mut builder = builder;
        builder.mode(0o700);
        builder
    };
    match builder.create(path) {
        Ok(()) => Ok(()),
        Err(err) if err.kind() == io::ErrorKind::AlreadyExists && allow_existing && private_entry(path, true) => Ok(()),
        Err(err) => Err(err),
    }
}

fn prune_expired_tickets(root: &Path) {
    let Ok(entries) = fs::read_dir(root) else { return };
    for entry in entries.flatten() {
        let path = entry.path();
        if entry.file_name().to_str().is_some_and(uuid)
            && private_entry(&path, true)
            && fs::symlink_metadata(&path)
                .and_then(|meta| meta.modified())
                .is_ok_and(|modified| modified.elapsed().is_ok_and(|age| age >= TICKET_MAX_AGE))
        {
            let _ = crate::private_runtime::remove_path_no_follow(&path);
        }
    }
}

fn write_ticket(directory: &Path, ticket: &Ticket) -> io::Result<()> {
    use std::io::Write;
    if !private_entry(directory, true) {
        return Err(io::Error::other("invalid handoff directory"));
    }
    let mut file = tempfile::NamedTempFile::new_in(directory)?;
    serde_json::to_writer(&mut file, ticket)?;
    file.flush()?;
    // Publish only after closing the write handle. A Windows reader may
    // otherwise see the new name but be unable to open its contents yet.
    file.into_temp_path()
        .persist_noclobber(directory.join(TICKET))
        .map_err(|e| e.error)?;
    Ok(())
}

fn uuid(value: &str) -> bool {
    uuid::Uuid::parse_str(value).is_ok_and(|id| id.to_string() == value)
}

fn instance_id(value: &str) -> bool {
    value.len() == 32 && value.bytes().all(|b| b.is_ascii_hexdigit())
}

fn valid_start_token(value: &str) -> bool {
    !value.is_empty() && value.len() <= 128 && value.bytes().all(|b| b.is_ascii_graphic())
}

impl Ticket {
    fn read(app_data: &Path, selector: &str, version: &str, exe: &Path) -> Option<(Self, PathBuf)> {
        if !uuid(selector) {
            return None;
        }
        let root = app_data.join(HANDOFF_DIR);
        let directory = root.join(selector);
        let path = directory.join(TICKET);
        if !private_entry(&root, true) || !private_entry(&directory, true) || !private_entry(&path, false) {
            return None;
        }
        let mut options = fs::OpenOptions::new();
        options.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
        }
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            options.custom_flags(0x0020_0000); // FILE_FLAG_OPEN_REPARSE_POINT
        }
        let file = options.open(path).ok()?;
        if !file.metadata().ok()?.is_file() {
            return None;
        }
        let value: Ticket = serde_json::from_reader(file.take(16 * 1024)).ok()?;
        let now = SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_secs();
        let pointer_path = app_data.join(crate::trampoline::CURRENT_RUNTIME_POINTER_FILE_NAME);
        let pointer = crate::trampoline::read_current_runtime_pointer(&pointer_path)?;
        if value.selector != selector
            || !uuid(&value.token)
            || value.token == selector
            || !instance_id(&value.instance)
            || value.owner_pid == 0
            || !valid_start_token(&value.owner_start_token)
            || !uuid(&value.worker_holder)
            || !uuid(&value.successor_holder)
            || (value.prepare_at_cut && value.lease_confirmed)
            || value.target_version != version
            || value.target_executable.canonicalize().ok()? != exe.canonicalize().ok()?
            || value.runtime_id != pointer.runtime_id
            || value.runtime_root != pointer.runtime_root
            || value.python != pointer.python
            || !value.home.is_absolute()
            || now.checked_sub(value.issued_unix)? >= TICKET_MAX_AGE.as_secs()
            || !crate::trampoline::is_current_runtime_pointer_usable(&pointer_path)
        {
            return None;
        }
        Some((value, directory))
    }

    fn call(&self, operation: &str, holder: &str, next: Option<&str>, budget: Duration) -> DrainOutcome {
        let mut command = Command::new(&self.python);
        command.args([
            "-I",
            "-B",
            "-m",
            "vibe",
            "__desktop-update-drain",
            operation,
            &self.token,
            &self.runtime_id,
            holder,
            &self.instance,
        ]);
        if let Some(next) = next {
            command.arg(next);
        }
        command
            .env("AVIBE_HOME", &self.home)
            .env("AVIBE_DESKTOP_RUNTIME_ROOT", &self.runtime_root)
            .env("AVIBE_DESKTOP_RUNTIME_ID", &self.runtime_id)
            .env("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
            .env("AVIBE_DESKTOP_SHELL", "1")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            command.creation_flags(0x08000000);
        }
        run_helper(&mut command, budget)
    }
}

// Only the verified forward successor has a launch proof. Runtime start uses
// it immediately before its existing old-Controller stop boundary.
static SUCCESSOR_CUT_CONTEXT: std::sync::Mutex<Option<String>> = std::sync::Mutex::new(None);

pub(crate) fn successor_cut_context() -> Option<String> {
    SUCCESSOR_CUT_CONTEXT.lock().unwrap().clone()
}

pub struct UpdateSuccessor {
    ticket: Ticket,
    directory: PathBuf,
    release: std::sync::mpsc::Sender<()>,
    renewal: Option<std::thread::JoinHandle<()>>,
    attached: bool,
}

impl UpdateSuccessor {
    pub fn attach(app_data: &Path, selector: &str, version: &str, exe: &Path) -> Option<Self> {
        let (ticket, directory) = Ticket::read(app_data, selector, version, exe)?;
        // A second launcher, including a delayed launch command from an earlier
        // attempt, cannot start a second owner from this ticket.
        write_marker(&directory.join("claimed")).ok()?;
        let helper_budget = Duration::from_secs(4);
        let mut last_confirmed = Instant::now();
        let attached = ticket.lease_confirmed
            && (ticket.call(
                "renew",
                &ticket.worker_holder,
                Some(&ticket.successor_holder),
                helper_budget,
            ) == DrainOutcome::Prepared
                || {
                    last_confirmed = Instant::now();
                    ticket.call("renew", &ticket.successor_holder, None, helper_budget) == DrainOutcome::Prepared
                });
        let (release, wait) = std::sync::mpsc::channel();
        let owner = ticket.clone();
        let renewal = attached.then(|| {
            std::thread::spawn(move || {
                let mut delay = Duration::from_secs(2);
                while matches!(
                    wait.recv_timeout(delay),
                    Err(std::sync::mpsc::RecvTimeoutError::Timeout)
                ) {
                    let remaining = Duration::from_secs(10).saturating_sub(last_confirmed.elapsed());
                    if remaining.is_zero() {
                        break;
                    }
                    let started = Instant::now();
                    match owner.call("renew", &owner.successor_holder, None, helper_budget.min(remaining)) {
                        DrainOutcome::Prepared => {
                            last_confirmed = started;
                            delay = Duration::from_secs(2);
                        }
                        DrainOutcome::Unconfirmed => delay = Duration::from_millis(100),
                        DrainOutcome::Refused | DrainOutcome::Unsupported => break,
                    }
                }
            })
        });
        let guard = Self {
            ticket,
            directory,
            release,
            renewal,
            attached,
        };
        if attached {
            // The old shell may already have discarded the directory. The
            // launch must still open, and the verified owner can still finish.
            let _ = write_marker(&guard.directory.join(ACK));
        }
        // Even an unconfirmed ticket pins the predecessor identity. Only an
        // acknowledged holder is allowed to use it as a lease at the cut.
        let cut_context = serde_json::json!({
            "token": guard.ticket.token,
            "successor_holder": guard.ticket.successor_holder,
            "instance": guard.ticket.instance,
            "owner_pid": guard.ticket.owner_pid,
            "owner_start_token": guard.ticket.owner_start_token,
            "runtime_id": guard.ticket.runtime_id,
            "home": guard.ticket.home,
            "issued_unix": guard.ticket.issued_unix,
            "lease_confirmed": attached,
            "prepare_at_cut": cfg!(windows) && guard.ticket.prepare_at_cut,
        });
        *SUCCESSOR_CUT_CONTEXT.lock().unwrap() = Some(cut_context.to_string());
        Some(guard)
    }

    pub fn ready(&self) {
        if !self.attached && private_entry(&self.directory, true) {
            let _ = write_marker(&self.directory.join("finished"));
        }
    }
}

fn write_marker(path: &Path) -> io::Result<()> {
    let mut options = fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    options.open(path).map(|_| ())
}

impl Drop for UpdateSuccessor {
    fn drop(&mut self) {
        *SUCCESSOR_CUT_CONTEXT.lock().unwrap() = None;
        let _ = self.release.send(());
        if let Some(task) = self.renewal.take() {
            let _ = task.join();
        }
        if self.attached {
            self.ticket
                .call("abort", &self.ticket.successor_holder, None, Duration::from_secs(4));
        }
        if !self.ticket.lease_confirmed {
            // No predecessor is waiting for an acknowledgement of this ticket.
            let _ = crate::private_runtime::remove_path_no_follow(&self.directory);
        }
        // With a lease the predecessor may still be observing ACK/finished.
    }
}

pub(crate) fn run_receipt_helper(command: &mut Command, budget: Duration) -> (DrainOutcome, Option<ControllerReceipt>) {
    // Capture the small private receipt in an unnamed file. A malformed
    // helper cannot fill a pipe while the launcher awaits its exit.
    let Ok(mut output) = tempfile::tempfile() else {
        return (DrainOutcome::Refused, None);
    };
    let Ok(writer) = output.try_clone() else {
        return (DrainOutcome::Refused, None);
    };
    command.stdout(writer);
    let outcome = run_helper(command, budget);
    let receipt = output
        .rewind()
        .ok()
        .and_then(|_| serde_json::from_reader(output.take(512)).ok())
        .filter(|receipt: &ControllerReceipt| {
            instance_id(&receipt.instance) && receipt.owner_pid > 0 && valid_start_token(&receipt.owner_start_token)
        });
    (outcome, receipt)
}

/// No pipes to drain and no unbounded wait. Exit 2 is the older CLI's argparse
/// rejection of this private command; the new handler uses 0, 3, 4 and 5.
/// Crashes and timeouts are ambiguous and never acknowledge a drain.
pub(crate) fn run_helper(command: &mut Command, budget: Duration) -> DrainOutcome {
    let deadline = Instant::now() + budget;
    let Ok(mut child) = command.spawn() else {
        return DrainOutcome::Refused;
    };
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return match status.code() {
                    Some(0) => DrainOutcome::Prepared,
                    Some(2 | 4) => DrainOutcome::Unsupported,
                    Some(3) => DrainOutcome::Refused,
                    _ => DrainOutcome::Unconfirmed,
                }
            }
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10));
            }
            _ => {
                let _ = child.kill();
                // Reap asynchronously: even an unresponsive child cannot extend
                // the install preflight's wall-clock budget.
                std::thread::spawn(move || {
                    let _ = child.wait();
                });
                return DrainOutcome::Unconfirmed;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        launcher::{LaunchError, LaunchedRuntime},
        origin::LoopbackOrigin,
    };
    use std::sync::Mutex;

    struct Launcher {
        result: DrainOutcome,
        calls: Mutex<Vec<(String, String)>>,
    }
    impl ResolvedRuntimeLauncher for Launcher {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            panic!("must use retained owner")
        }
        fn launch(&self, _: bool) -> Result<LaunchedRuntime, LaunchError> {
            panic!("must not restart")
        }
        fn managed_restart_drain(
            &self,
            args: &[&str],
            home: &std::path::Path,
        ) -> (DrainOutcome, Option<ControllerReceipt>) {
            let (op, token, id) = (args[0], args[1], args[2]);
            assert_eq!(id, "owned-runtime");
            assert_eq!(home, std::path::Path::new("/test-owned-home"));
            self.calls.lock().unwrap().push((op.into(), token.into()));
            (
                self.result,
                (self.result != DrainOutcome::Unsupported).then(|| ControllerReceipt {
                    instance: "a".repeat(32),
                    owner_pid: 101,
                    owner_start_token: "30.0".to_owned(),
                }),
            )
        }
    }
    fn guard(launcher: Arc<Launcher>) -> UpdateDrain {
        UpdateDrain::new(launcher, "owned-runtime".into(), "/test-owned-home".into())
    }
    #[test]
    fn a_forward_handoff_prepares_once_and_only_failed_attempts_abort_the_same_token() {
        for result in [
            DrainOutcome::Prepared,
            DrainOutcome::Refused,
            DrainOutcome::Unsupported,
            DrainOutcome::Unconfirmed,
        ] {
            for committed in [true, false] {
                let launcher = Arc::new(Launcher {
                    result,
                    calls: Mutex::new(vec![]),
                });
                let mut drain = guard(launcher.clone());
                drain.prepare();
                assert_eq!(drain.has_lease(), result == DrainOutcome::Prepared);
                if committed {
                    drain.commit();
                }
                drop(drain);
                let calls = launcher.calls.lock().unwrap();
                assert_eq!(calls[0].0, "prepare");
                let abort = matches!(result, DrainOutcome::Refused | DrainOutcome::Unconfirmed)
                    || (!committed && result == DrainOutcome::Prepared);
                assert_eq!(calls.len(), if abort { 2 } else { 1 });
                if abort {
                    assert_eq!(calls[1], ("abort".into(), calls[0].1.clone()));
                }
            }
        }
    }
    #[test]
    fn a_windows_pin_does_not_own_or_withdraw_a_lease() {
        let launcher = Arc::new(Launcher {
            result: DrainOutcome::Prepared,
            calls: Mutex::new(vec![]),
        });
        let mut drain = guard(launcher.clone());
        drain.pin_for_cut();
        assert!(drain.prepare_at_cut && drain.receipt.is_some());
        assert!(!drain.has_lease());
        drop(drain);
        let calls = launcher.calls.lock().unwrap();
        assert_eq!(calls.len(), 1);
        assert_eq!(calls[0].0, "identify");
    }

    #[test]
    fn an_unreached_boundary_does_nothing_and_attempt_tokens_are_distinct() {
        let launcher = Arc::new(Launcher {
            result: DrainOutcome::Prepared,
            calls: Mutex::new(vec![]),
        });
        let first = guard(launcher.clone());
        let second = guard(launcher.clone());
        assert_ne!(first.token, second.token);
        drop((first, second));
        assert!(launcher.calls.lock().unwrap().is_empty());
    }
    #[test]
    fn actual_forward_swap_waits_for_preflight_and_failure_withdraws_without_replacement() {
        use crate::update_rollback::{atomic_swap_forward, SwapFs};
        use std::{io, path::Path};
        struct Fs {
            fail_swap: bool,
            mutations: usize,
        }
        impl SwapFs for Fs {
            fn remove_no_follow(&mut self, _: &Path) -> io::Result<()> {
                self.mutations += 1;
                Ok(())
            }
            fn rename(&mut self, _: &Path, _: &Path) -> io::Result<()> {
                self.mutations += 1;
                Ok(())
            }
            fn atomic_swap(&mut self, _: &Path, _: &Path) -> io::Result<()> {
                self.mutations += 1;
                if self.fail_swap {
                    Err(io::Error::other("injected swap failure"))
                } else {
                    Ok(())
                }
            }
        }
        for outcome in [
            DrainOutcome::Prepared,
            DrainOutcome::Refused,
            DrainOutcome::Unsupported,
            DrainOutcome::Unconfirmed,
        ] {
            for fail_swap in [false, true] {
                let launcher = Arc::new(Launcher {
                    result: outcome,
                    calls: Mutex::new(vec![]),
                });
                let mut drain = guard(launcher.clone());
                let mut fs = Fs {
                    fail_swap,
                    mutations: 0,
                };
                let result = atomic_swap_forward(
                    &mut fs,
                    Path::new("current"),
                    Path::new("replacement"),
                    Path::new("backup"),
                    Path::new("staged"),
                    || {
                        drain.prepare();
                        Ok(())
                    },
                );
                if result.is_ok() {
                    drain.commit();
                }
                drop(drain);
                assert_eq!(result.is_ok(), !fail_swap);
                assert!(fs.mutations > 0);
                let calls = launcher.calls.lock().unwrap();
                assert_eq!(calls[0].0, "prepare");
                assert_eq!(
                    calls.last().unwrap().0 == "abort",
                    matches!(outcome, DrainOutcome::Refused | DrainOutcome::Unconfirmed)
                        || (fail_swap && outcome == DrainOutcome::Prepared)
                );
            }
        }
    }

    #[cfg(unix)]
    #[test]
    fn real_helper_exits_and_timeout_distinguish_unsupported_from_uncertain_dispatch() {
        for (code, expected) in [
            (0, DrainOutcome::Prepared),
            (2, DrainOutcome::Unsupported),
            (4, DrainOutcome::Unsupported),
            (3, DrainOutcome::Refused),
            (5, DrainOutcome::Unconfirmed),
            (1, DrainOutcome::Unconfirmed),
        ] {
            let mut command = Command::new("/bin/sh");
            command.args(["-c", &format!("exit {code}")]);
            assert_eq!(run_helper(&mut command, Duration::from_secs(1)), expected);
        }
        let mut command = Command::new("/bin/sleep");
        command.arg("5");
        let start = Instant::now();
        assert_eq!(
            run_helper(&mut command, Duration::from_millis(30)),
            DrainOutcome::Unconfirmed
        );
        assert!(start.elapsed() < Duration::from_secs(1));
    }

    #[cfg(unix)]
    #[test]
    fn only_the_exact_forward_successor_can_claim_a_private_ticket_once() {
        use crate::trampoline::{CurrentRuntimePointer, CURRENT_RUNTIME_POINTER_FILE_NAME};
        use std::os::unix::fs::PermissionsExt;

        let app_data = tempfile::tempdir().unwrap();
        let root = app_data.path().join("runtime").join("a tree – 陶");
        fs::create_dir_all(&root).unwrap();
        fs::write(root.join(".avibe-runtime.json"), b"{}").unwrap();
        let python = root.join("python");
        let calls = root.join("calls");
        fs::write(
            &python,
            format!("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"{}\"\n", calls.display()),
        )
        .unwrap();
        fs::set_permissions(&python, fs::Permissions::from_mode(0o700)).unwrap();
        let target = app_data.path().join("new app");
        let unrelated = app_data.path().join("other app");
        fs::write(&target, b"").unwrap();
        fs::write(&unrelated, b"").unwrap();
        let pointer = CurrentRuntimePointer::new(
            "1.2.3".into(),
            "a".repeat(64),
            root.clone(),
            python.clone(),
            root.join("node"),
            root.join("npm"),
            app_data.path().join("backends"),
        );
        fs::write(
            app_data.path().join(CURRENT_RUNTIME_POINTER_FILE_NAME),
            serde_json::to_vec(&pointer).unwrap(),
        )
        .unwrap();
        let handoffs = app_data.path().join(HANDOFF_DIR);
        make_private_directory(&handoffs, false).unwrap();
        let ticket = Ticket {
            selector: operation_id(),
            token: operation_id(),
            instance: "e".repeat(32),
            owner_pid: 101,
            owner_start_token: "30.0".to_owned(),
            runtime_id: pointer.runtime_id,
            home: app_data.path().join("our home"),
            python,
            runtime_root: root,
            worker_holder: operation_id(),
            successor_holder: operation_id(),
            target_version: "1.2.4".into(),
            target_executable: target.clone(),
            issued_unix: SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs(),
            lease_confirmed: true,
            prepare_at_cut: false,
        };
        let directory = handoffs.join(&ticket.selector);
        make_private_directory(&directory, false).unwrap();
        write_ticket(&directory, &ticket).unwrap();
        assert!(UpdateSuccessor::attach(app_data.path(), &ticket.selector, "1.2.4", &unrelated).is_none());
        assert!(UpdateSuccessor::attach(app_data.path(), &ticket.selector, "1.2.3", &target).is_none());
        assert!(UpdateSuccessor::attach(app_data.path(), &ticket.token, "1.2.4", &target).is_none());
        assert!(!calls.exists());
        let successor = UpdateSuccessor::attach(app_data.path(), &ticket.selector, "1.2.4", &target).unwrap();
        assert!(directory.join(ACK).is_file());
        assert!(successor_cut_context().unwrap().contains("\"lease_confirmed\":true"));
        assert!(UpdateSuccessor::attach(app_data.path(), &ticket.selector, "1.2.4", &target).is_none());
        drop(successor);
        let calls = fs::read_to_string(calls).unwrap();
        let ops: Vec<_> = calls.lines().collect();
        assert_eq!(ops.len(), 2);
        assert!(ops[0].contains(&format!(
            "renew {} {} {} {} {}",
            ticket.token, ticket.runtime_id, ticket.worker_holder, ticket.instance, ticket.successor_holder
        )));
        assert!(ops[1].contains(&format!(
            "abort {} {} {} {}",
            ticket.token, ticket.runtime_id, ticket.successor_holder, ticket.instance
        )));
        // A verified launch with a lost/no-op transfer still starts. Its
        // identity remains pinned, but Ready is not an acknowledgment.
        let ticket = Ticket {
            selector: operation_id(),
            token: operation_id(),
            ..ticket
        };
        let directory = handoffs.join(&ticket.selector);
        make_private_directory(&directory, false).unwrap();
        write_ticket(&directory, &ticket).unwrap();
        fs::write(&ticket.python, b"#!/bin/sh\nexit 5\n").unwrap();
        let successor = UpdateSuccessor::attach(app_data.path(), &ticket.selector, "1.2.4", &target).unwrap();
        assert!(!directory.join(ACK).exists());
        assert!(successor_cut_context().unwrap().contains("\"lease_confirmed\":false"));
        successor.ready();
        assert!(directory.join("finished").is_file());
        drop(successor);
        assert!(successor_cut_context().is_none());

        // The original launcher can outlive its ticket. The private argv
        // does not become a login or deep-link command on the fallback path.
        let mut launch = vec![HANDOFF_ARGUMENT.to_owned(), ticket.selector];
        let selector = take_update_selector(&mut launch).unwrap();
        crate::private_runtime::remove_path_no_follow(&directory).unwrap();
        assert!(UpdateSuccessor::attach(app_data.path(), &selector, "1.2.4", &target).is_none());
        assert!(launch.is_empty());
    }
}
