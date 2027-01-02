//! Native Show continuations share the coordinator's logical operation lifetime.
//! Receipt of a newer click does not preempt an operation already in progress.
use super::*;
use crate::show_entry::Entry;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ShowReceipt {
    pub serial: u64,
    pub owner: u64,
}

#[derive(Clone)]
pub struct ShowDelivery {
    pub receipt: ShowReceipt,
    pub entry: Entry,
}

/// Captured by the native presentation owner before an instance operation.
/// Never supplied by an Account page or reconstructed after the operation.
#[derive(Clone, Debug)]
pub struct ShowAccountSource {
    pub receipt: ShowReceipt,
    pub window: u64,
    pub document: u64,
    pub label: String,
}

pub enum ShowDeparture {
    Waiting,
    Ready(Option<ShowAccountSource>),
}

pub enum ShowReady {
    Waiting,
    Account(ShowDelivery),
    Runtime(ShowDelivery),
}

#[derive(Default)]
struct State {
    next: u64,
    waiting: Option<(u64, Entry)>,
    accepted: Option<ShowDelivery>,
    operations: usize,
    effect: bool,
    startup_complete: bool,
    settlement_error: Option<ClientError>,
    local_checked: Option<u64>,
    login_return: Option<ShowReceipt>,
}

#[derive(Default)]
pub(super) struct ShowIntents {
    state: Mutex<State>,
}

/// The permit spans only a native effect, never selection or account network IO.
pub struct ShowEffect {
    intents: Arc<ShowIntents>,
    view: Arc<dyn ClientView>,
    pub delivery: ShowDelivery,
}

impl ShowEffect {
    pub fn current(&self) -> bool {
        self.intents
            .state
            .lock()
            .expect("show intents")
            .accepted
            .as_ref()
            .is_some_and(|delivery| delivery.receipt == self.delivery.receipt)
    }
}

impl Drop for ShowEffect {
    fn drop(&mut self) {
        let waiting = {
            let mut state = self.intents.state.lock().expect("show intents");
            state.effect = false;
            state.waiting.is_some()
        };
        if waiting {
            self.view.show_intent_changed();
        }
    }
}

/// Created before entering the actual request future, dropped after it and its
/// retirement cleanup finish. This includes browser-provider and startup gaps.
pub(super) struct ShowOperation {
    intents: Arc<ShowIntents>,
    view: Arc<dyn ClientView>,
    startup: bool,
    settled: bool,
    notify: bool,
}

impl ShowOperation {
    pub(super) fn settle(mut self, error: Option<ClientError>) {
        let mut state = self.intents.state.lock().expect("show intents");
        if error.is_none()
            && state
                .settlement_error
                .as_ref()
                .is_some_and(|existing| existing.code == "entry_retirement_failed")
        {
            state.settlement_error = None;
        } else {
            state.settlement_error = state.settlement_error.take().or(error);
        }
        self.settled = true;
    }

    fn waiting(mut self) {
        self.settled = true;
        self.notify = false;
    }
}

impl Drop for ShowOperation {
    fn drop(&mut self) {
        {
            let mut state = self.intents.state.lock().expect("show intents");
            state.operations -= 1;
            state.startup_complete |= self.startup;
            if !self.settled {
                state.settlement_error = Some(ClientError::new("entry_operation_interrupted"));
            }
        }
        if self.notify {
            self.view.show_intent_changed();
        }
    }
}

impl Coordinator {
    fn begin_show_operation(&self, receipt: ShowReceipt) -> Option<ShowOperation> {
        let mut state = self.show_intents.state.lock().expect("show intents");
        if state.operations != 0
            || state.effect
            || state.waiting.is_some()
            || receipt.owner != self.presentation_owner()
            || !state.accepted.as_ref().is_some_and(|d| d.receipt == receipt)
        {
            return None;
        }
        state.operations += 1;
        Some(ShowOperation {
            intents: self.show_intents.clone(),
            view: self.view.clone(),
            startup: false,
            settled: false,
            notify: true,
        })
    }

    /// The native Account document supplies the receipt; pages never do.
    pub fn show_account_action(&self, receipt: ShowReceipt, action: &ClientAction) -> bool {
        if !self.show_current(receipt) {
            return false;
        }
        let state = self.state();
        match action {
            ClientAction::RequestOtp { .. }
            | ClientAction::SignInPassword { .. }
            | ClientAction::SignInWithProvider { .. }
            | ClientAction::SignInWithPasskey => state.account.status == AccountStatus::SignedOut,
            ClientAction::VerifyOtp { .. } => state.account.status == AccountStatus::Verifying,
            ClientAction::VerifySecondFactor { .. } | ClientAction::VerifyPasskey => {
                state.account.status == AccountStatus::SecondFactorRequired
                    && state.account.gate == Some(SecondFactorGate::Challenge)
            }
            ClientAction::BeginTotpEnrollment | ClientAction::FinishTotpEnrollment { .. } => {
                state.account.status == AccountStatus::SecondFactorRequired
                    && state.account.gate == Some(SecondFactorGate::Enroll)
            }
            ClientAction::DecideConsent { approve: true } => {
                let intents = self.show_intents.state.lock().expect("show intents");
                state.consent.is_some()
                    && intents.accepted.as_ref().is_some_and(|d| {
                        state
                            .connection
                            .pending
                            .as_ref()
                            .is_some_and(|target| d.entry.instance.matches(target))
                    })
            }
            _ => false,
        }
    }

    pub async fn request_from_show_account(
        &self,
        receipt: ShowReceipt,
        request: ClientRequest,
    ) -> (ClientReply, Option<ShowReceipt>) {
        if !self.show_account_action(receipt, &request.action) {
            return (
                self.reply(request.request_id, Err(ClientError::new("stale_generation"))),
                None,
            );
        }
        let Some(operation) = self.begin_show_operation(receipt) else {
            return (
                self.reply(request.request_id, Err(ClientError::new("busy"))),
                Some(receipt),
            );
        };
        let completes_login = matches!(
            request.action,
            ClientAction::VerifyOtp { .. }
                | ClientAction::SignInPassword { .. }
                | ClientAction::SignInWithProvider { .. }
                | ClientAction::SignInWithPasskey
                | ClientAction::VerifySecondFactor { .. }
                | ClientAction::VerifyPasskey
                | ClientAction::FinishTotpEnrollment { .. }
        );
        let reply = self.request_owned(request, false).await;
        if self.credential_io.lock().await.cleanup_error.is_some() {
            // What was left behind has a page of its own, and nothing else can
            // be done before it: this click does not come in front of that.
            self.discard_show(receipt.serial);
        }
        let cleanup = self.view.settle_retired().await.err();
        let renewed = self.transfer_show(receipt);
        if completes_login && reply.ok && reply.state.account.status == AccountStatus::SignedIn {
            self.show_intents.state.lock().expect("show intents").login_return = renewed;
        }
        operation.settle(cleanup);
        (reply, renewed)
    }

    /// Called only from the associated native Account document. A successful
    /// direct login reply arms this once; a page cannot manufacture the arm.
    pub fn complete_show_login(&self, receipt: ShowReceipt, request: ClientRequest) -> ClientReply {
        let state = self.state();
        let eligible = request.version == 1
            && !request.request_id.is_empty()
            && request.request_id.len() <= 128
            && matches!(request.action, ClientAction::ReturnHome)
            && request.expected_generation == state.generation
            && state.account.status == AccountStatus::SignedIn
            && state.consent.is_none()
            && state.connection.pending.is_none()
            && matches!(
                state.connection.status,
                ConnectionStatus::Local | ConnectionStatus::RemoteConnected
            )
            && !matches!(
                state.enrollment.status,
                EnrollmentStatus::Registering | EnrollmentStatus::Conflict | EnrollmentStatus::Failed
            )
            && state.enrollment.error_code.is_none();
        let consumed = {
            let mut intents = self.show_intents.state.lock().expect("show intents");
            if eligible
                && intents.waiting.is_none()
                && intents.operations == 0
                && intents.login_return == Some(receipt)
                && intents.accepted.as_ref().is_some_and(|d| d.receipt == receipt)
                && receipt.owner == self.presentation_owner()
            {
                intents.login_return = None;
                true
            } else {
                false
            }
        };
        if consumed {
            self.view.show_intent_changed();
        }
        self.reply(
            request.request_id,
            if consumed {
                Ok(None)
            } else {
                Err(ClientError::new("stale_generation"))
            },
        )
    }

    /// Called by the native shell on startup/operation/view completion. Selection
    /// decisions live here, alongside the operation they must join.
    pub async fn prepare_show(&self) -> Result<ShowReady, ClientError> {
        let delivery = match self.accept_show() {
            Ok(Some(delivery)) => delivery,
            Ok(None) => return Ok(ShowReady::Waiting),
            Err(error) if error.code == "entry_retirement_failed" => {
                let Some(operation) = ({
                    let mut state = self.show_intents.state.lock().expect("show intents");
                    (state.startup_complete
                        && state.operations == 0
                        && !state.effect
                        && state
                            .settlement_error
                            .as_ref()
                            .is_some_and(|e| e.code == "entry_retirement_failed"))
                    .then(|| {
                        state.operations += 1;
                        ShowOperation {
                            intents: self.show_intents.clone(),
                            view: self.view.clone(),
                            startup: false,
                            settled: false,
                            notify: true,
                        }
                    })
                }) else {
                    return Ok(ShowReady::Waiting);
                };
                let cleanup = self.view.settle_retired().await.err();
                operation.settle(cleanup.clone());
                if let Some(error) = cleanup {
                    return Err(error);
                }
                let Some(delivery) = self.accept_show()? else {
                    return Ok(ShowReady::Waiting);
                };
                delivery
            }
            Err(error) => return Err(error),
        };
        let receipt = delivery.receipt;
        if self.show_intents.state.lock().expect("show intents").login_return == Some(receipt) {
            return Ok(ShowReady::Waiting);
        }
        let local_checked = self.show_intents.state.lock().expect("show intents").local_checked == Some(receipt.serial);
        if !local_checked && matches!(delivery.entry.instance, crate::show_entry::Instance::Local { .. }) {
            let Some(operation) = self.begin_show_operation(receipt) else {
                return Ok(ShowReady::Waiting);
            };
            self.refresh_local().await;
            self.show_intents.state.lock().expect("show intents").local_checked = Some(receipt.serial);
            let cleanup = self.view.settle_retired().await.err();
            operation.settle(cleanup.clone());
            if let Some(error) = cleanup {
                return Err(error);
            }
            if !self.show_current(receipt) {
                return Ok(ShowReady::Waiting);
            }
        }
        let state = self.state();
        if delivery.entry.instance.matches(&state.connection.committed) {
            if state.consent.is_some()
                || state.connection.pending.is_some()
                || matches!(
                    state.account.status,
                    AccountStatus::Verifying | AccountStatus::SecondFactorRequired
                )
            {
                return Ok(ShowReady::Waiting);
            }
            if matches!(self.view.show_departure(&delivery).await?, ShowDeparture::Waiting) {
                return Ok(ShowReady::Waiting);
            }
            return Ok(ShowReady::Runtime(delivery));
        }
        if state.consent.is_some() {
            return if state
                .connection
                .pending
                .as_ref()
                .is_some_and(|t| delivery.entry.instance.matches(t))
            {
                Ok(ShowReady::Account(delivery))
            } else {
                Err(ClientError::new("entry_instance_mismatch"))
            };
        }
        if matches!(delivery.entry.instance, crate::show_entry::Instance::Remote { .. })
            && state.account.status != AccountStatus::SignedIn
        {
            return Ok(ShowReady::Account(delivery));
        }
        let action = match &delivery.entry.instance {
            crate::show_entry::Instance::Local { .. } => {
                // Local descriptor identity must be known before returning.
                let target = ClientTarget::Local {
                    name: state.local.name.clone(),
                    instance_id: state.local.instance_id.clone(),
                };
                if !delivery.entry.instance.matches(&target) {
                    return Err(ClientError::new("entry_instance_mismatch"));
                }
                ClientAction::ReturnLocal
            }
            crate::show_entry::Instance::Remote {
                instance_id,
                canonical_origin,
            } => {
                if !state.catalog.instances.iter().any(|i| {
                    &i.id == instance_id
                        && instance_origin(i).is_ok_and(|url| url.origin().ascii_serialization() == *canonical_origin)
                }) {
                    return Err(ClientError::new("entry_instance_unavailable"));
                }
                ClientAction::SelectInstance {
                    instance_id: instance_id.clone(),
                }
            }
        };
        let ShowDeparture::Ready(account_source) = self.view.show_departure(&delivery).await? else {
            return Ok(ShowReady::Waiting);
        };
        let Some(operation) = self.begin_show_operation(receipt) else {
            return Ok(ShowReady::Waiting);
        };
        let steps = Steps::default();
        let request = ClientRequest {
            version: 1,
            request_id: format!("native-show-{}", receipt.serial),
            expected_generation: state.generation,
            action,
        };
        let reply = self.request_noted(request, false, &steps).await;
        let mut cleanup = self.view.settle_retired().await.err();
        if let Some(renewed) = self.transfer_show(receipt) {
            if let Some(source) = account_source {
                // Only this operation can transfer the pre-operation document,
                // and only for its actual consent result and original target.
                if reply.ok && reply.state.consent.is_some() {
                    cleanup = cleanup.or_else(|| {
                        self.view
                            .show_selection_consent(&source, renewed, &delivery.entry.instance, &reply.state)
                            .err()
                    });
                }
            }
        }
        let busy = reply.error.as_ref().is_some_and(|e| e.code == "busy");
        if busy && cleanup.is_none() {
            operation.waiting();
        } else {
            operation.settle(cleanup.clone());
        }
        if let Some(error) = cleanup {
            return Err(error);
        }
        if steps.signed_out.load(Ordering::SeqCst) != 0 {
            // The account had been signed out elsewhere. The intent goes on as
            // for anybody who is signed out: by way of the sign-in (`Account`).
            return Ok(ShowReady::Waiting);
        }
        if let Some(error) = reply.error {
            // Another existing owner can still hold a descriptor/claim operation.
            // Its release, not a second selection timer, will wake this intent.
            if error.code != "busy" && error.code != "stale_generation" {
                return Err(error);
            }
        }
        Ok(ShowReady::Waiting)
    }

    pub fn receive_show(&self, entry: Entry) -> Result<u64, ClientError> {
        if !entry.validate() {
            return Err(ClientError::new("entry_invalid"));
        }
        let serial = {
            let mut state = self.show_intents.state.lock().expect("show intents");
            state.next += 1;
            let serial = state.next;
            state.waiting = Some((serial, entry));
            serial
        };
        self.view.show_intent_changed();
        Ok(serial)
    }

    pub fn cancel_show(&self) {
        let mut state = self.show_intents.state.lock().expect("show intents");
        state.waiting = None;
        state.accepted = None;
        state.login_return = None;
    }

    pub fn show_pending(&self) -> bool {
        let state = self.show_intents.state.lock().expect("show intents");
        state.waiting.is_some() || state.accepted.is_some()
    }

    /// Acceptance and the effect permit are decided under this same lock.
    pub fn accept_show(&self) -> Result<Option<ShowDelivery>, ClientError> {
        let mut state = self.show_intents.state.lock().expect("show intents");
        if !state.startup_complete || state.operations != 0 || state.effect {
            return Ok(None);
        }
        if let Some(error) = &state.settlement_error {
            return Err(error.clone());
        }
        if let Some((serial, entry)) = state.waiting.take() {
            state.login_return = None;
            state.accepted = Some(ShowDelivery {
                receipt: ShowReceipt {
                    serial,
                    owner: self.presentation_owner(),
                },
                entry,
            });
        }
        if state
            .accepted
            .as_ref()
            .is_some_and(|d| d.receipt.owner != self.presentation_owner())
        {
            state.accepted = None;
        }
        Ok(state.accepted.clone())
    }

    pub fn show_current(&self, receipt: ShowReceipt) -> bool {
        let state = self.show_intents.state.lock().expect("show intents");
        state.waiting.is_none()
            && state.accepted.as_ref().is_some_and(|d| d.receipt == receipt)
            && receipt.owner == self.presentation_owner()
    }

    pub fn show_effect(&self, receipt: ShowReceipt) -> Option<ShowEffect> {
        let mut state = self.show_intents.state.lock().expect("show intents");
        if state.operations != 0
            || state.effect
            || state.waiting.is_some()
            || receipt.owner != self.presentation_owner()
            || state.settlement_error.is_some()
        {
            return None;
        }
        let delivery = state.accepted.as_ref().filter(|d| d.receipt == receipt)?.clone();
        state.effect = true;
        Some(ShowEffect {
            intents: self.show_intents.clone(),
            view: self.view.clone(),
            delivery,
        })
    }

    pub fn show_retirement_failed(&self) {
        self.show_intents.state.lock().expect("show intents").settlement_error =
            Some(ClientError::new("entry_retirement_failed"));
    }

    pub fn finish_show(&self, receipt: ShowReceipt) {
        let mut state = self.show_intents.state.lock().expect("show intents");
        if state.accepted.as_ref().is_some_and(|d| d.receipt == receipt) {
            state.accepted = None;
        }
    }

    pub fn discard_show(&self, serial: u64) {
        let mut state = self.show_intents.state.lock().expect("show intents");
        if state.waiting.as_ref().is_some_and(|(id, _)| *id == serial) {
            state.waiting = None;
        }
        if state.accepted.as_ref().is_some_and(|d| d.receipt.serial == serial) {
            state.accepted = None;
        }
    }

    pub(super) fn show_operation(&self, startup: bool, continued: Option<ShowReceipt>) -> ShowOperation {
        let mut state = self.show_intents.state.lock().expect("show intents");
        if !startup && continued.is_none() {
            state.waiting = None;
            state.accepted = None;
        }
        state.operations += 1;
        ShowOperation {
            intents: self.show_intents.clone(),
            view: self.view.clone(),
            startup,
            settled: false,
            notify: true,
        }
    }

    /// Only an already validated native caller may ask to transfer a receipt.
    /// An ordinary action/escape that retired it can never be adopted afterward.
    pub(super) fn transfer_show(&self, receipt: ShowReceipt) -> Option<ShowReceipt> {
        let mut state = self.show_intents.state.lock().expect("show intents");
        let delivery = state.accepted.as_mut().filter(|d| d.receipt == receipt)?;
        delivery.receipt.owner = self.presentation_owner();
        Some(delivery.receipt)
    }
}
