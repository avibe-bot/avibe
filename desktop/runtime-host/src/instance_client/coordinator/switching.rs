//! The Instances view gets one projection of the active Native selection.
use std::{future::Future, time::Duration};
use tokio::time::{sleep_until, Instant};

use super::{committed_status, Coordinator, Inner};
use crate::instance_client::{protocol::*, transport::Epoch};

const SLOW: Duration = Duration::from_secs(9);
const LIMIT: Duration = Duration::from_secs(45);
pub(super) const TIMEOUT: &str = "instance_switch_timeout";

#[derive(Clone, Copy)]
pub(super) struct SwitchClock {
    started: Instant,
    elapsed: Duration,
}
impl SwitchClock {
    fn due(self, limit: Duration) -> Instant {
        self.started + limit.saturating_sub(self.elapsed)
    }
    pub(super) fn expired(self) -> bool {
        Instant::now() >= self.due(LIMIT)
    }
    pub(super) fn elapsed(self) -> Duration {
        self.elapsed + self.started.elapsed()
    }
}

pub(super) fn timed_out<T>(result: &Result<T, ClientError>) -> bool {
    result.as_ref().is_err_and(|error| error.code == TIMEOUT)
}

impl Inner {
    pub(super) fn clear_switch(&mut self) {
        self.state.instance_switch = None;
        self.switch_elapsed = Duration::ZERO;
        self.switch_active = false;
    }

    fn begin_selection(&mut self, instance_id: String, name: Option<String>, retrying: bool) {
        self.state.instance_switch = Some(InstanceSwitch {
            instance_id,
            name,
            phase: SwitchPhase::Verifying,
            slow: false,
            retryable: true,
            retrying,
            error_code: None,
        });
        self.switch_elapsed = Duration::ZERO;
    }

    fn start_switch_clock(&mut self) -> SwitchClock {
        self.state.connection.status = ConnectionStatus::Switching;
        self.switch_active = true;
        self.state.revision += 1;
        SwitchClock {
            started: Instant::now(),
            elapsed: self.switch_elapsed,
        }
    }
}

impl Coordinator {
    pub(super) fn start_switch(&self, action: &ClientAction, epoch: &Epoch, restoring: bool) -> Option<SwitchClock> {
        if restoring {
            return None;
        }
        let (clock, state) = {
            let mut inner = self.inner.lock().expect("client state");
            epoch.check().ok()?;
            match action {
                ClientAction::SelectInstance { instance_id }
                    if inner.state.account.status == AccountStatus::SignedIn =>
                {
                    let name = inner
                        .state
                        .catalog
                        .instances
                        .iter()
                        .find(|instance| instance.id == *instance_id)
                        .map(|instance| instance.name.clone());
                    inner.begin_selection(instance_id.clone(), name, false);
                }
                ClientAction::DecideConsent { approve }
                    if inner.state.consent.is_some() && inner.state.instance_switch.is_some() =>
                {
                    // The working copy already owns the decision. Once approved,
                    // the person is waiting on the machine and can escape again.
                    if *approve {
                        inner.state.consent = None;
                    }
                }
                _ => return None,
            }
            let clock = inner.start_switch_clock();
            (clock, inner.state.clone())
        };
        self.view.changed(&state);
        Some(clock)
    }

    pub(super) fn retry_switch(&self, expected: u64) -> Result<(Epoch, String, SwitchClock), ClientError> {
        let (epoch, id, clock, state) = {
            let mut inner = self.inner.lock().expect("client state");
            let prior = Epoch::new(self.generation.clone(), expected);
            prior.check()?;
            let selection = inner
                .state
                .instance_switch
                .as_ref()
                .filter(|item| item.retryable && (item.slow || item.error_code.is_some()))
                .filter(|_| inner.state.consent.is_none())
                .ok_or_else(|| ClientError::new("invalid_action"))?;
            let id = selection.instance_id.clone();
            let name = selection.name.clone();
            let epoch = self.advance_locked(&mut inner, Some(expected), false)?;
            inner.selection = None;
            inner.state.connection.pending = None;
            inner.begin_selection(id.clone(), name, true);
            let clock = inner.start_switch_clock();
            (epoch, id, clock, inner.state.clone())
        };
        self.view.changed(&state);
        self.view.invalidate(epoch.value);
        Ok((epoch, id, clock))
    }

    fn switch_changed(&self, epoch: &Epoch, change: impl FnOnce(&mut Inner)) {
        let state = {
            let mut inner = self.inner.lock().expect("client state");
            if epoch.check().is_err() || !inner.switch_active {
                return;
            }
            change(&mut inner);
            inner.state.revision += 1;
            inner.state.clone()
        };
        self.view.changed(&state);
    }

    pub(super) fn switch_phase(&self, epoch: &Epoch, phase: SwitchPhase, name: Option<&str>) {
        self.switch_changed(epoch, |inner| {
            if let Some(progress) = inner.state.instance_switch.as_mut() {
                progress.phase = phase;
                if let Some(name) = name {
                    progress.name = Some(name.to_owned());
                }
            }
        });
    }

    pub fn switch_loading_workbench(&self, epoch: &Epoch) {
        self.switch_phase(epoch, SwitchPhase::LoadingWorkbench, None);
    }

    /// Retry acceptance and the old view's point of no return share the same
    /// owner. The shell's closure only marks its already-staged candidate.
    pub fn begin_terminal_view(&self, epoch: &Epoch, mark: impl FnOnce()) -> Result<(), ClientError> {
        let state = {
            let mut inner = self.inner.lock().expect("client state");
            epoch.check()?;
            mark();
            let Some(progress) = inner.state.instance_switch.as_mut() else {
                return Ok(());
            };
            progress.retryable = false;
            inner.state.revision += 1;
            inner.state.clone()
        };
        self.view.changed(&state);
        Ok(())
    }

    pub(super) async fn watch_switch<T>(
        &self,
        clock: Option<SwitchClock>,
        epoch: &Epoch,
        work: impl Future<Output = Result<T, ClientError>>,
    ) -> Result<Result<T, ClientError>, ()> {
        let Some(clock) = clock else { return Ok(work.await) };
        let invalidated = self.switch_invalidated.notified();
        if let Err(error) = epoch.check() {
            return Ok(Err(error));
        }
        let mut slow = self.state().instance_switch.is_some_and(|item| item.slow);
        tokio::pin!(work, invalidated);
        loop {
            tokio::select! {
                biased;
                _ = &mut invalidated => return Ok(Err(ClientError::new("stale_generation"))),
                _ = sleep_until(clock.due(LIMIT)) => return Err(()),
                result = &mut work => return Ok(result),
                _ = sleep_until(clock.due(SLOW)), if !slow => {
                    self.switch_changed(epoch, |inner| {
                        if let Some(progress) = inner.state.instance_switch.as_mut() { progress.slow = true }
                    });
                    slow = true;
                }
            }
        }
    }

    pub(super) fn switch_failed(&self, epoch: &Epoch, error: &ClientError, admit_failed: bool) {
        if error.code != "consent_denied" {
            self.switch_changed(epoch, |inner| {
                inner.state.consent = None;
                inner.state.connection.pending = None;
                inner.state.connection.status = committed_status(&inner.state);
                if admit_failed {
                    inner.switch_active = false;
                }
                if let Some(progress) = inner.state.instance_switch.as_mut() {
                    progress.error_code = Some(error.code.clone());
                }
            });
        }
    }

    /// An opening that is not tried: the list tells it as a failed one, with its Retry.
    pub(super) fn switch_refused(&self, owner: u64, instance_id: String, name: String) {
        let state = {
            let mut inner = self.inner.lock().expect("client state");
            if self.presentation_owner() != owner {
                return;
            }
            inner.begin_selection(instance_id, Some(name), false);
            if let Some(progress) = inner.state.instance_switch.as_mut() {
                progress.error_code = Some("instance_authorization_unavailable".into());
            }
            inner.state.revision += 1;
            inner.state.clone()
        };
        self.view.changed(&state);
    }

    pub(super) fn project_switch_result(&self, working: &mut Inner, epoch: &Epoch, error: Option<&ClientError>) {
        let inner = self.inner.lock().expect("client state");
        if epoch.check().is_err() {
            return;
        }
        working.clear_switch();
        if let Some(error) = error.filter(|error| error.code != "consent_denied") {
            working.state.instance_switch = inner.state.instance_switch.clone().map(|mut progress| {
                progress.error_code = Some(error.code.clone());
                progress
            });
        } else if working.state.consent.is_some() {
            working.state.instance_switch = inner.state.instance_switch.clone();
        }
    }

    pub(super) async fn expire_switch(
        &self,
        old: &Epoch,
        error: ClientError,
        retire_candidate: bool,
    ) -> Result<Option<DirectResult>, ClientError> {
        let (epoch, state) = {
            let mut inner = self.inner.lock().expect("client state");
            old.check()?;
            if !inner.switch_active {
                // The blocking persistence owner published before this timer took the lock.
                return Ok(None);
            }
            let progress = inner.state.instance_switch.take();
            let epoch = self.advance_locked(&mut inner, Some(old.value), false)?;
            inner.selection = None;
            inner.state.consent = None;
            inner.state.connection.pending = None;
            inner.state.connection.status = committed_status(&inner.state);
            inner.state.instance_switch = progress.map(|mut item| {
                item.error_code = Some(error.code.clone());
                item
            });
            (epoch, inner.state.clone())
        };
        self.view.invalidate(epoch.value);
        self.view.changed(&state);
        if retire_candidate {
            self.recover_commit(old, epoch.value, &error).await;
        }
        Err(error)
    }
}
