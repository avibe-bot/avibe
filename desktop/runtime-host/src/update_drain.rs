//! A forward update's private, bounded handoff to the owned local Controller.
//! Dropping an uncommitted attempt withdraws its token; a Controller lease covers
//! process loss. Neither ordinary shell exit nor rollback creates this guard.
use std::{
    path::PathBuf,
    process::Command,
    sync::Arc,
    time::{Duration, Instant},
};

use crate::launcher::ResolvedRuntimeLauncher;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DrainOutcome {
    Prepared,
    Unsupported,
    Refused,
}

pub struct UpdateDrain {
    launcher: Arc<dyn ResolvedRuntimeLauncher>,
    runtime_id: String,
    home: PathBuf,
    token: String,
    withdraw: bool,
}

impl UpdateDrain {
    pub(crate) fn new(launcher: Arc<dyn ResolvedRuntimeLauncher>, runtime_id: String, home: PathBuf) -> Self {
        Self {
            launcher,
            runtime_id,
            home,
            token: uuid::Uuid::new_v4().to_string(),
            withdraw: false,
        }
    }

    pub fn prepare(&mut self) -> Result<(), String> {
        // Arm before dispatch: an interrupted helper may have reached the service.
        self.withdraw = true;
        match self
            .launcher
            .managed_restart_drain("prepare", &self.token, &self.runtime_id, &self.home)
        {
            DrainOutcome::Prepared => Ok(()),
            DrainOutcome::Unsupported => {
                self.withdraw = false;
                Ok(())
            }
            DrainOutcome::Refused => Err("runtime_update_drain_refused".into()),
        }
    }

    /// Replacement succeeded and ownership passed to the existing restart path.
    pub fn commit(&mut self) {
        self.withdraw = false;
    }
}

impl Drop for UpdateDrain {
    fn drop(&mut self) {
        if self.withdraw {
            self.launcher
                .managed_restart_drain("abort", &self.token, &self.runtime_id, &self.home);
        }
    }
}

/// No pipes to drain and no unbounded wait. Exit 2 is the older CLI's argparse
/// rejection of this private command; the new handler uses only 0, 3 and 4.
/// Crashes and timeouts are ambiguous dispatches, so the install is withdrawn.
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
                    _ => DrainOutcome::Refused,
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
                return DrainOutcome::Refused;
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
        fn managed_restart_drain(&self, op: &str, token: &str, id: &str, home: &std::path::Path) -> DrainOutcome {
            assert_eq!(id, "owned-runtime");
            assert_eq!(home, std::path::Path::new("/test-owned-home"));
            self.calls.lock().unwrap().push((op.into(), token.into()));
            self.result
        }
    }
    fn guard(launcher: Arc<Launcher>) -> UpdateDrain {
        UpdateDrain::new(launcher, "owned-runtime".into(), "/test-owned-home".into())
    }
    #[test]
    fn a_forward_handoff_prepares_once_and_only_failed_attempts_abort_the_same_token() {
        for result in [DrainOutcome::Prepared, DrainOutcome::Refused, DrainOutcome::Unsupported] {
            for committed in [true, false] {
                let launcher = Arc::new(Launcher {
                    result,
                    calls: Mutex::new(vec![]),
                });
                let mut drain = guard(launcher.clone());
                let prepared = drain.prepare();
                assert_eq!(prepared.is_ok(), result != DrainOutcome::Refused);
                if committed && prepared.is_ok() {
                    drain.commit();
                }
                drop(drain);
                let calls = launcher.calls.lock().unwrap();
                assert_eq!(calls[0].0, "prepare");
                let abort = result == DrainOutcome::Refused || (!committed && result == DrainOutcome::Prepared);
                assert_eq!(calls.len(), if abort { 2 } else { 1 });
                if abort {
                    assert_eq!(calls[1], ("abort".into(), calls[0].1.clone()));
                }
            }
        }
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
        for outcome in [DrainOutcome::Prepared, DrainOutcome::Refused, DrainOutcome::Unsupported] {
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
                    || drain.prepare(),
                );
                if result.is_ok() {
                    drain.commit();
                }
                drop(drain);
                assert_eq!(result.is_ok(), outcome != DrainOutcome::Refused && !fail_swap);
                assert_eq!(fs.mutations == 0, outcome == DrainOutcome::Refused);
                let calls = launcher.calls.lock().unwrap();
                assert_eq!(calls[0].0, "prepare");
                assert_eq!(
                    calls.last().unwrap().0 == "abort",
                    result.is_err() && outcome != DrainOutcome::Unsupported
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
            (1, DrainOutcome::Refused),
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
            DrainOutcome::Refused
        );
        assert!(start.elapsed() < Duration::from_secs(1));
    }
}
