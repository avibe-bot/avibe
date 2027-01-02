//! One owner for account state, credential writes and selection generations.
use std::{
    collections::HashSet,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex,
    },
};

use async_trait::async_trait;
use reqwest::Method;

use super::{
    account::{AccountFlow, Passkeys, ProviderAttempt, SystemBrowser},
    enrollment::EnrollmentFlow,
    loopback::CallbackCopy,
    protocol::*,
    selection::{Recheck, Selection, SESSION_COOKIE},
    storage::{ConnectionRecord, ConnectionStore, Credentials, InstanceRecency},
    transport::{Epoch, NativeRendezvous, NativeSession, Transport},
};
mod claim_binding;
pub use claim_binding::{AccountRecoveryRequest, RecoveryDelivery, RecoveryWork};
pub mod claims;
mod ended;
mod kept;
mod local_upgrade;
mod show_intent;
mod switching;
mod updates;
use super::instance_update::InstanceUpdate;
use crate::LoopbackOrigin;
use kept::KeptSessions;
pub use show_intent::{ShowAccountSource, ShowDelivery, ShowDeparture, ShowEffect, ShowReady, ShowReceipt};
use updates::CommittedUpdate;

#[async_trait]
pub trait ClientView: Send + Sync {
    fn changed(&self, state: &ClientState);
    fn show_intent_changed(&self) {}
    /// Await only windows already retired by a prior native invalidation.
    async fn settle_retired(&self) -> Result<(), ClientError> {
        Ok(())
    }
    /// Ask the current native Account document before leaving or selecting.
    async fn show_departure(&self, _delivery: &ShowDelivery) -> Result<ShowDeparture, ClientError> {
        Ok(ShowDeparture::Ready(None))
    }
    fn show_selection_consent(
        &self,
        _source: &ShowAccountSource,
        _renewed: ShowReceipt,
        _target: &crate::show_entry::Instance,
        _state: &ClientState,
    ) -> Result<(), ClientError> {
        Ok(())
    }
    /// Only the native shell implements local updater intents. They never use
    /// the selected Runtime's session, cookies or account persistence.
    fn desktop_update(&self, _action: ClientAction, _epoch: Epoch) -> Result<(), ClientError> {
        Err(ClientError::new("invalid_action"))
    }
    /// The committed instance's cookies as its WebView holds them, for exactly
    /// `origin`. Read only to recover the shell's own instance requests after
    /// the instance rotated or renewed its sign-in through the page.
    fn instance_cookies(&self, _epoch: &Epoch, _origin: &url::Url) -> Option<Vec<cookie::Cookie<'static>>> {
        None
    }
    /// Retire callbacks from generations strictly before this cutoff.
    fn invalidate(&self, generation: u64);
    /// Local lifecycle invalidation may interrupt a physical store replacement.
    /// Restore that staged presentation without displacing a committed remote.
    fn local_rebound(&self, _epoch: Epoch) {}
    /// A staged view now matches the published committed identity.
    fn committed(&self, epoch: Epoch) -> Result<(), ClientError> {
        epoch.check()
    }
    /// Whether this exact operation crossed irreversible native retirement.
    fn terminal_commit(&self, _epoch: &Epoch) -> bool {
        false
    }
    /// Retire an unpublished candidate without restoring a retired document.
    async fn abort_commit(&self, _epoch: Epoch) -> Result<(), ClientError> {
        Ok(())
    }
    /// Stage a fresh disposable store; check the epoch before every UI callback.
    async fn commit(
        &self,
        epoch: Epoch,
        target: ClientTarget,
        cookies: Vec<cookie::Cookie<'static>>,
        rendezvous: NativeRendezvous,
    ) -> Result<(), ClientError>;
    /// Cancel presentation and restore the last committed route, without auth.
    async fn restore(
        &self,
        epoch: Epoch,
        target: ClientTarget,
        destination: RestoreDestination,
    ) -> Result<(), ClientError>;
    /// Erase and destroy every Desktop-owned instance store, including offline.
    async fn signed_out(&self, epoch: Epoch, local: ClientTarget, cleanup_failed: bool) -> Result<(), ClientError>;
    /// avibe.bot ended the account in answer to something asked here, and the
    /// sign-out that followed is through; `owner` is its action owner. Said once,
    /// and only to whoever asked: what they asked from is gone.
    fn account_ended(&self, _owner: u64) {}
    /// Presentation only, after the cleanup error is readable by get_state.
    async fn signout_failed(&self, _epoch: Epoch) -> Result<(), ClientError> {
        Ok(())
    }
}

/// What one request did on its way, as action owners; zero for what it did not.
/// Only that tells its own step from somebody else's in the same moment.
#[derive(Default)]
struct Steps {
    /// It was admitted.
    became: AtomicU64,
    /// It signed the account out, because avibe.bot said so.
    signed_out: AtomicU64,
}

#[derive(Clone)]
struct Inner {
    state: ClientState,
    account: AccountFlow,
    local: Option<NativeSession>,
    selection: Option<Selection>,
    update_session: Option<Arc<CommittedUpdate>>,
    record: ConnectionRecord,
    recency: InstanceRecency,
    restore_allowed: bool,
    committed_view_generation: Option<u64>,
    display_account: Option<String>,
    /// A claim step found this computer's Runtime without the claim protocol
    /// (`local_upgrade.rs`). Kept across descriptor refreshes, which cannot see it.
    claim_protocol_missing: bool,
    switch_elapsed: std::time::Duration,
    switch_active: bool,
}

/// An ordinary transaction publishes a working copy, so it excludes both descriptor
/// publication and claim transitions. A descriptor poll publishes only local display
/// fields: it is not a competing writer of the account, claim or credential slot.
/// So only `account` (held by every ordinary transaction, never by the poll) or
/// a claim transition refuses a person's action; a poll in flight is waited out.
struct Operations {
    account: tokio::sync::Mutex<()>,
    descriptor: tokio::sync::Mutex<()>,
    claim: tokio::sync::Mutex<()>,
    view: Arc<dyn ClientView>,
}
type OperationLocks<'a> = (
    tokio::sync::MutexGuard<'a, ()>,
    tokio::sync::MutexGuard<'a, ()>,
    tokio::sync::MutexGuard<'a, ()>,
);
struct OperationGuard<'a> {
    locks: Option<OperationLocks<'a>>,
    view: &'a dyn ClientView,
}
impl Drop for OperationGuard<'_> {
    fn drop(&mut self) {
        drop(self.locks.take());
        self.view.show_intent_changed();
    }
}
impl Operations {
    async fn lock(&self) -> OperationGuard<'_> {
        OperationGuard {
            locks: Some((
                self.account.lock().await,
                self.descriptor.lock().await,
                self.claim.lock().await,
            )),
            view: self.view.as_ref(),
        }
    }
    /// A person's action: refused at once by a competing transaction or claim
    /// transition, but it waits for a descriptor poll's loopback read to end.
    async fn admit(&self) -> Result<OperationGuard<'_>, tokio::sync::TryLockError> {
        let account = self.account.try_lock()?;
        let descriptor = self.descriptor.lock().await;
        Ok(OperationGuard {
            locks: Some((account, descriptor, self.claim.try_lock()?)),
            view: self.view.as_ref(),
        })
    }
    /// Tests hold the gate as an ordinary transaction does.
    #[cfg(test)]
    fn try_lock(&self) -> Result<OperationGuard<'_>, tokio::sync::TryLockError> {
        Ok(OperationGuard {
            locks: Some((
                self.account.try_lock()?,
                self.descriptor.try_lock()?,
                self.claim.try_lock()?,
            )),
            view: self.view.as_ref(),
        })
    }
}

/// The value of this installation's device cookie for the instance of an ID at
/// an address. Both come from avibe.bot's list: a known instance that is listed
/// at another address must not be sent the value its own address knows.
pub type DeviceCookie = Arc<dyn Fn(&str, &url::Url) -> Option<String> + Send + Sync>;

pub struct Coordinator {
    inner: Arc<Mutex<Inner>>,
    // A live private helper is never copied into a Working account transaction.
    claims: Arc<Mutex<claims::Claims>>,
    binding: Mutex<claim_binding::BindingSlot>,
    generation: Arc<AtomicU64>,
    action_generation: Arc<AtomicU64>,
    switch_invalidated: tokio::sync::Notify,
    // Read/check may queue behind the descriptor monitor, never behind a grant as authority to retry it.
    descriptor_refresh: tokio::sync::Mutex<()>,
    operation: Operations,
    credential_io: Arc<tokio::sync::Mutex<CredentialWrites>>,
    signing_out: Arc<AtomicBool>,
    restore_started: AtomicBool,
    show_intents: Arc<show_intent::ShowIntents>,
    /// Public sign-in switch reads: the last one started, and the newest one
    /// shown. A read never waits on or for the account; only its own order counts.
    sign_in_reads: AtomicU64,
    sign_in_shown: AtomicU64,
    /// One local Runtime upgrade at a time (`local_upgrade.rs`).
    upgrading: AtomicBool,
    /// Instance sessions opened in this run (`kept.rs`).
    kept: Mutex<KeptSessions>,
    /// The instance opened again after its sign-in ended, and when (`ended.rs`).
    reopened: tokio::sync::Mutex<Option<(String, tokio::time::Instant)>>,
    transport: Arc<dyn Transport>,
    credentials: Arc<dyn Credentials>,
    store: ConnectionStore,
    passkeys: Arc<dyn Passkeys>,
    browser: Arc<dyn SystemBrowser>,
    /// What an instance knows this installation by (`with_device`).
    device: DeviceCookie,
    view: Arc<dyn ClientView>,
}

/// A build with no system browser offers no provider sign-in.
struct NoBrowser;
impl SystemBrowser for NoBrowser {
    fn open(&self, _url: &url::Url) -> Result<(), ClientError> {
        Err(ClientError::new("provider_unavailable"))
    }
    /// Never shown: with no browser the attempt ends before any redirect.
    fn callback_copy(&self, _locale: UiLocale) -> CallbackCopy {
        CallbackCopy::default()
    }
}

struct CredentialWrites {
    ids: HashSet<String>,
    cleanup_error: Option<ClientError>,
}

impl Coordinator {
    pub fn new(
        mut state: ClientState,
        record: ConnectionRecord,
        store: ConnectionStore,
        transport: Arc<dyn Transport>,
        credentials: Arc<dyn Credentials>,
        passkeys: Arc<dyn Passkeys>,
        view: Arc<dyn ClientView>,
    ) -> Self {
        if state.account.status == AccountStatus::SignedOut && record.account_id.is_some() {
            state.account.restoring = true;
        }
        let generation = Arc::new(AtomicU64::new(state.generation));
        let action_generation = Arc::new(AtomicU64::new(state.generation));
        let credential_ids = record.account_id.iter().cloned().collect();
        let recency = store.load_recency();
        Self {
            inner: Arc::new(Mutex::new(Inner {
                state,
                account: AccountFlow::new(transport.clone(), passkeys.supported()),
                local: None,
                selection: None,
                update_session: None,
                record,
                recency,
                restore_allowed: true,
                committed_view_generation: None,
                display_account: None,
                claim_protocol_missing: false,
                switch_elapsed: std::time::Duration::ZERO,
                switch_active: false,
            })),
            claims: Arc::new(Mutex::new(claims::Claims::default())),
            binding: Mutex::new(claim_binding::BindingSlot::default()),
            generation,
            action_generation,
            switch_invalidated: tokio::sync::Notify::new(),
            descriptor_refresh: tokio::sync::Mutex::new(()),
            operation: Operations {
                account: Default::default(),
                descriptor: Default::default(),
                claim: Default::default(),
                view: view.clone(),
            },
            credential_io: Arc::new(tokio::sync::Mutex::new(CredentialWrites {
                ids: credential_ids,
                cleanup_error: None,
            })),
            signing_out: Arc::new(AtomicBool::new(false)),
            restore_started: AtomicBool::new(false),
            show_intents: Arc::default(),
            sign_in_reads: AtomicU64::new(0),
            sign_in_shown: AtomicU64::new(0),
            upgrading: AtomicBool::new(false),
            kept: Mutex::default(),
            reopened: Default::default(),
            transport,
            credentials,
            store,
            passkeys,
            browser: Arc::new(NoBrowser),
            device: Arc::new(|_, _| None),
            view,
        }
    }

    /// Names this installation to each instance, by the instance's ID and its
    /// address: the same in every run, and another one everywhere else.
    pub fn with_device(mut self, device: DeviceCookie) -> Self {
        self.device = device;
        self
    }

    /// The person's default browser for provider sign-in.
    pub fn with_browser(mut self, browser: Arc<dyn SystemBrowser>) -> Self {
        self.browser = browser;
        self
    }

    /// Ends an unfinished sign-in in place: a running first factor (a browser or
    /// passkey wait), an email code waiting, or an owed second factor ("sign in
    /// with a different account"). The window stays; the attempt's session is
    /// dropped. A stored account that never finished signing in (restored at
    /// launch, owing its second factor) is forgotten as the iPhone signs out:
    /// its record first, then its keychain entry, so a restart cannot bring it
    /// back. A signed-in account cannot be ended this way; the waiting call
    /// sees its generation move and drops whatever arrives.
    async fn abort_sign_in(&self) -> Result<(), ClientError> {
        let (epoch, forget) = {
            let mut inner = self.inner.lock().expect("client state");
            if inner.state.account.status == AccountStatus::SignedIn {
                return Err(ClientError::new("invalid_action"));
            }
            let guard = SignoutGuard::acquire(&self.signing_out, inner.record.account_id.is_some())?;
            let epoch = self.advance_locked(&mut inner, None, false)?;
            self.supersede_binding();
            inner.account = AccountFlow::new(self.transport.clone(), self.passkeys.supported());
            inner.state.account = AccountState {
                status: AccountStatus::SignedOut,
                identity: None,
                email: None,
                gate: None,
                methods: vec![],
                restoring: false,
            };
            let forgotten = inner.record.account_id.take();
            if forgotten.is_some() {
                // The instance a launch opens again goes with its account.
                inner.record.last_committed = inner.state.connection.committed.clone();
            }
            let forget = forgotten.map(|id| (id, inner.record.clone(), guard));
            (epoch, forget)
        };
        self.view.invalidate(epoch.value);
        self.view.changed(&self.state());
        let Some((id, record, guard)) = forget else {
            return Ok(());
        };
        let io = self.credential_io.clone();
        let credentials = self.credentials.clone();
        let store = self.store.clone();
        // The forget has already been accepted. Its owner survives cancellation
        // both while queued behind a write and after crossing into blocking I/O.
        tokio::spawn(async move {
            let mut owned = io.lock_owned().await;
            tokio::task::spawn_blocking(move || {
                let _forget = guard;
                let saved = store_call(|| store.save(&record));
                let erased = store_call(|| credentials.erase(&id));
                let result = saved.and(erased);
                if result.is_ok() {
                    owned.ids.remove(&id);
                }
                result
            })
            .await
            .map_err(|_| ClientError::new("credentials_unavailable"))?
        })
        .await
        .map_err(|_| ClientError::new("credentials_unavailable"))?
    }

    /// Reads avibe.bot's public sign-in switches into the published state.
    /// Public data from the fixed control plane: it takes no operation lock,
    /// touches no account, and no account change fences it. Reads publish in
    /// the order they started, so a slow earlier read never replaces a newer one.
    async fn refresh_sign_in_methods(&self) -> Result<(), ClientError> {
        let read = self.sign_in_reads.fetch_add(1, Ordering::SeqCst) + 1;
        let mut methods = AccountFlow::read_sign_in_methods(self.transport.clone()).await?;
        // Passkey sign-in needs this OS's passkey sheet as well as avibe.bot's switch.
        methods.passkey = methods.passkey && self.passkeys.supported();
        let state = {
            let mut inner = self.inner.lock().expect("client state");
            if read < self.sign_in_shown.load(Ordering::SeqCst) {
                return Ok(());
            }
            self.sign_in_shown.store(read, Ordering::SeqCst);
            if inner.state.sign_in == methods {
                return Ok(());
            }
            inner.state.sign_in = methods;
            inner.state.revision += 1;
            inner.state.clone()
        };
        self.view.changed(&state);
        Ok(())
    }

    /// Provider sign-in's start and browser round trip (#3946). The operation
    /// lock is held only to start the attempt; the wait holds none, so runtime
    /// monitoring and updates keep running, and the code is committed later
    /// under the lock. Starting advances the generation, which retires any
    /// earlier attempt; a newer one in turn ends this wait.
    async fn browse_provider(
        &self,
        provider: SignInProvider,
        locale: UiLocale,
        expected: u64,
        restoring: bool,
    ) -> Result<(Epoch, ProviderAttempt, String), ClientError> {
        let (epoch, mut attempt) = {
            if self.signing_out.load(Ordering::SeqCst) {
                return Err(ClientError::new("busy"));
            }
            let Ok(_operation) = self.operation.admit().await else {
                return Err(ClientError::new("busy"));
            };
            if let Some(error) = self.credential_io.lock().await.cleanup_error.clone() {
                return Err(error);
            }
            if self.state().account.status == AccountStatus::SignedIn {
                return Err(ClientError::new("invalid_action"));
            }
            let epoch = self.advance(Some(expected), restoring)?;
            let copy = self.browser.callback_copy(locale);
            match AccountFlow::start_provider_sign_in(provider, self.transport.clone(), epoch.clone(), &copy).await {
                Ok(attempt) => (epoch, attempt),
                Err(error) => {
                    self.end_provider_attempt(&epoch);
                    return Err(error);
                }
            }
        };
        match attempt.browse(self.browser.as_ref(), &epoch).await {
            Ok(code) => Ok((epoch, attempt, code)),
            Err(error) => {
                self.end_provider_attempt(&epoch);
                Err(error)
            }
        }
    }

    /// An attempt that ended without a code changes nothing of the account, as
    /// any failed first factor: the previous attempt and its code stay. It
    /// publishes the generation it advanced to, unless something newer owns
    /// the account now.
    fn end_provider_attempt(&self, epoch: &Epoch) {
        let state = {
            let mut inner = self.inner.lock().expect("client state");
            if epoch.check().is_err() {
                return;
            }
            inner.state.revision += 1;
            inner.state.clone()
        };
        self.view.changed(&state);
    }
    pub fn state(&self) -> ClientState {
        self.inner.lock().expect("client state").state.clone()
    }
    pub fn epoch(&self) -> Epoch {
        Epoch::new(self.generation.clone(), self.generation.load(Ordering::SeqCst))
    }
    /// A local lifecycle change interrupts callbacks but does not replace an
    /// unfinished presentation. Accepted account/selection/escape actions do.
    pub fn presentation_owner(&self) -> u64 {
        self.action_generation.load(Ordering::SeqCst)
    }
    pub fn presentation_epoch(&self, owner: u64) -> Result<Epoch, ClientError> {
        let inner = self.inner.lock().expect("client state");
        if self.action_generation.load(Ordering::SeqCst) != owner {
            return Err(ClientError::new("stale_generation"));
        }
        Ok(Epoch::new(self.generation.clone(), inner.state.generation))
    }
    /// Terminal presentation work must survive local lifecycle changes after
    /// retiring its Account document. Only a newer action or window retirement
    /// may supersede it; this fence deliberately does not use `generation`.
    pub fn presentation_owner_epoch(&self, owner: u64) -> Result<Epoch, ClientError> {
        let epoch = Epoch::new(self.action_generation.clone(), owner);
        epoch.check()?;
        Ok(epoch)
    }
    /// Receipt for the view selection that reached public state publication.
    /// Target equality cannot distinguish a reconnect to the same instance.
    pub fn committed_view_generation(&self) -> Option<u64> {
        self.inner.lock().expect("client state").committed_view_generation
    }

    /// Actual physical destruction retires presentation authority immediately.
    /// A subsequent shell recreation uses the existing safe-local escape owner.
    pub fn window_destroyed(&self) -> u64 {
        let epoch = {
            let mut inner = self.inner.lock().expect("client state");
            let epoch = self
                .advance_locked(&mut inner, None, false)
                .expect("unconditional window retirement");
            inner.selection = None;
            inner.state.consent = None;
            inner.state.connection.pending = None;
            inner.state.connection.status = committed_status(&inner.state);
            epoch
        };
        self.view.invalidate(epoch.value);
        epoch.value
    }

    /// Local lifecycle supplies only its validated loopback origin. Rebinding
    /// cannot overwrite a committed remote target or reuse the old local jar.
    pub fn local_origin(&self, origin: Option<LoopbackOrigin>) {
        let mut inner = self.inner.lock().expect("client state");
        let url = origin.map(|origin| origin.navigation_url());
        if inner.local.as_ref().map(|local| &local.origin) == url.as_ref() {
            return;
        }
        let value = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        inner.state.generation = value;
        inner.clear_switch();
        self.switch_invalidated.notify_waiters();
        self.claims.lock().expect("claim owner").retire();
        inner.selection = None;
        inner.state.consent = None;
        inner.state.connection.pending = None;
        inner.state.connection.status = committed_status(&inner.state);
        inner.state.local.instance_id = None;
        inner.state.local.slug = None;
        inner.state.local.remote_access_url = None;
        inner.local = url.map(|url| NativeSession::new(url, self.transport.clone()));
        if inner.local.is_none() {
            inner.state.local.remote_access = RemoteAccessState::Unavailable;
        }
        inner.state.revision += 1;
        let state = inner.state.clone();
        drop(inner);
        self.view.invalidate(value);
        self.view.changed(&state);
        self.view.local_rebound(Epoch::new(self.generation.clone(), value));
    }
    pub async fn refresh_local(&self) {
        // Order: monitor queue, then descriptor exclusion. Never hold the claim
        // permit across descriptor HTTP: synchronous direct replies cannot queue.
        let _monitor = self.descriptor_refresh.lock().await;
        let _descriptor = self.operation.descriptor.lock().await;
        let (mut local, mut sample, epoch) = {
            let current = self.inner.lock().expect("client state");
            let Some(local) = current.local.clone() else { return };
            (
                local,
                current.state.clone(),
                Epoch::new(self.generation.clone(), current.state.generation),
            )
        };
        local.fence(epoch.clone());
        let result = EnrollmentFlow::read(&mut local, &mut sample).await;
        let state = {
            let mut current = self.inner.lock().expect("client state");
            if epoch.check().is_err() {
                return;
            }
            match result {
                Ok(_) => {
                    current.state.local = sample.local;
                    current.state.local.runtime_too_old = current.claim_protocol_missing;
                    if current.state.connection.committed.is_local() {
                        current.state.connection.committed = sample.connection.committed;
                    }
                }
                Err(error) => {
                    current.state.local.remote_access = RemoteAccessState::Unavailable;
                    current.state.local.remote_access_url = None;
                    // Too old to describe itself: what it still says of its
                    // binding (`EnrollmentFlow::read`) keeps this computer's row.
                    let too_old = error.code == super::machine::TOO_OLD;
                    current.state.local.runtime_too_old = too_old || current.claim_protocol_missing;
                    current.state.local.instance_id = if too_old { sample.local.instance_id } else { None };
                }
            }
            refresh_display(&mut current);
            current.state.revision += 1;
            current.state.clone()
        };
        self.view.changed(&state);
    }
    pub fn desktop_update(&self, update: serde_json::Value) {
        let mut inner = self.inner.lock().expect("client state");
        inner.state.desktop.update = update;
        inner.state.revision += 1;
        let state = inner.state.clone();
        drop(inner);
        self.view.changed(&state);
    }
    fn advance(&self, expected: Option<u64>, restoring: bool) -> Result<Epoch, ClientError> {
        let (epoch, cleared) = {
            let mut inner = self.inner.lock().expect("client state");
            let was_restoring = inner.state.account.restoring;
            let epoch = self.advance_locked(&mut inner, expected, restoring)?;
            let cleared = (was_restoring && !inner.state.account.restoring).then(|| inner.state.clone());
            (epoch, cleared)
        };
        self.view.invalidate(epoch.value);
        if let Some(state) = cleared {
            self.view.changed(&state);
        }
        Ok(epoch)
    }
    fn advance_locked(&self, inner: &mut Inner, expected: Option<u64>, restoring: bool) -> Result<Epoch, ClientError> {
        if expected.is_some_and(|value| value != inner.state.generation) || (restoring && !inner.restore_allowed) {
            return Err(ClientError::new("stale_generation"));
        }
        if !restoring {
            inner.restore_allowed = false;
            inner.state.account.restoring = false;
        }
        let value = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        inner.state.generation = value;
        inner.clear_switch();
        self.switch_invalidated.notify_waiters();
        self.claims.lock().expect("claim owner").retire();
        inner.state.revision += 1;
        self.action_generation.store(value, Ordering::SeqCst);
        Ok(Epoch::new(self.generation.clone(), value))
    }
    fn reply(&self, id: String, result: Result<Option<DirectResult>, ClientError>) -> ClientReply {
        let (direct, error) = match result {
            Ok(direct) => (direct, None),
            Err(error) => (None, Some(error)),
        };
        ClientReply {
            version: 1,
            request_id: id,
            ok: error.is_none(),
            state: self.state(),
            result: direct,
            error,
        }
    }

    pub async fn request(&self, request: ClientRequest) -> ClientReply {
        if matches!(
            request.action,
            ClientAction::GetState | ClientAction::RefreshSignInMethods
        ) {
            return self.request_owned(request, false).await;
        }
        let operation = self.show_operation(false, None);
        let steps = Steps::default();
        let reply = self.request_noted(request, false, &steps).await;
        operation.settle(self.view.settle_retired().await.err());
        self.tell_account_ended(&steps);
        reply
    }

    fn tell_account_ended(&self, steps: &Steps) {
        match steps.signed_out.load(Ordering::SeqCst) {
            0 => {}
            owner => self.view.account_ended(owner),
        }
    }

    /// A native link captures both values before scheduling its local return.
    /// Only lifecycle may advance generation while this action owner remains.
    /// Completion receives the actual accepted owner, not expected + 1.
    /// User Cancel/ReturnLocal keep their unconditional escape semantics.
    pub async fn return_local_if_current(
        &self,
        expected_generation: u64,
        action_owner: u64,
    ) -> Result<u64, ClientError> {
        let operation = self.show_operation(false, None);
        let result = self
            .escape(ClientAction::ReturnLocal, Some(expected_generation), Some(action_owner))
            .await;
        operation.settle(self.view.settle_retired().await.err());
        result
    }

    async fn request_owned(&self, request: ClientRequest, restoring: bool) -> ClientReply {
        self.request_noted(request, restoring, &Steps::default()).await
    }

    async fn request_noted(&self, mut request: ClientRequest, restoring: bool, steps: &Steps) -> ClientReply {
        if request.version != 1 || request.request_id.is_empty() || request.request_id.len() > 128 {
            return self.reply(request.request_id, Err(ClientError::new("invalid_request")));
        }
        if matches!(request.action, ClientAction::GetState) {
            let error = self.credential_io.lock().await.cleanup_error.clone();
            return self.reply(request.request_id, error.map_or(Ok(None), Err));
        }
        // Escape always fences old work. It can never restore old credentials.
        if matches!(
            request.action,
            ClientAction::Cancel | ClientAction::ReturnHome | ClientAction::ReturnLocal | ClientAction::SignOut { .. }
        ) {
            let expected = matches!(request.action, ClientAction::SignOut { .. } | ClientAction::ReturnHome)
                .then_some(request.expected_generation);
            let result = self.escape(request.action, expected, None).await.map(|_| None);
            return self.reply(request.request_id, result);
        }
        // Like an escape, it never waits for the operation it ends.
        if matches!(request.action, ClientAction::AbortSignIn) {
            let result = self.abort_sign_in().await.map(|_| None);
            return self.reply(request.request_id, result);
        }
        if matches!(request.action, ClientAction::RefreshSignInMethods) {
            let result = self.refresh_sign_in_methods().await.map(|_| None);
            return self.reply(request.request_id, result);
        }
        // An OS or build with no passkey sheet refuses before anything starts:
        // no generation move, no request, no system class touched.
        if matches!(request.action, ClientAction::SignInWithPasskey) && !self.passkeys.supported() {
            return self.reply(request.request_id, Err(ClientError::new("passkey_unavailable")));
        }
        let mut provider = None;
        if let ClientAction::SignInWithProvider {
            provider: which,
            locale,
        } = &request.action
        {
            match self
                .browse_provider(*which, *locale, request.expected_generation, restoring)
                .await
            {
                Ok(found) => provider = Some(found),
                Err(error) => return self.reply(request.request_id, Err(error)),
            }
        }
        if self.signing_out.load(Ordering::SeqCst) {
            return self.reply(request.request_id, Err(ClientError::new("busy")));
        }
        if request.action.is_instance_update() {
            let result = self.instance_action(request.expected_generation, request.action).await;
            return self.reply(request.request_id, result.map(|_| None));
        }
        let retry = if matches!(request.action, ClientAction::RetryInstanceSwitch) {
            match self.retry_switch(request.expected_generation) {
                Ok((epoch, instance_id, clock)) => {
                    request.expected_generation = epoch.value;
                    request.action = ClientAction::SelectInstance { instance_id };
                    Some((epoch, clock))
                }
                Err(error) => return self.reply(request.request_id, Err(error)),
            }
        } else {
            None
        };
        let expected = provider
            .as_ref()
            .map_or(request.expected_generation, |(epoch, ..)| epoch.value);
        let desktop_update = request.action.is_desktop_update();
        let admission = async {
            let operation = if provider.is_some() || retry.is_some() {
                self.operation.lock().await
            } else {
                self.operation.admit().await.map_err(|_| ClientError::new("busy"))?
            };
            if !desktop_update {
                self.prepare_request(expected, restoring).await?;
            }
            Ok(operation)
        };
        let admitted = if let Some((epoch, clock)) = &retry {
            match self.watch_switch(Some(*clock), epoch, admission).await {
                Ok(result) => {
                    if let Err(error) = &result {
                        self.switch_failed(epoch, error, true);
                    }
                    result
                }
                Err(()) => {
                    // No work was staged by this retry. The previous owner is
                    // still responsible for its own view or credential write.
                    let result = self
                        .expire_switch(epoch, ClientError::new(switching::TIMEOUT), false)
                        .await;
                    return self.reply(request.request_id, result);
                }
            }
        } else {
            admission.await
        };
        let _operation = match admitted {
            Ok(operation) => operation,
            Err(error) => return self.reply(request.request_id, Err(error)),
        };
        if desktop_update {
            let epoch = Epoch::new(self.generation.clone(), request.expected_generation);
            let result = epoch
                .check()
                .and_then(|_| self.view.desktop_update(request.action, epoch.clone()))
                .and_then(|_| epoch.check())
                .map(|_| None);
            // The updater publishes its own live projection. An account-state
            // clone/persist here could overwrite progress or mutate credentials.
            return self.reply(request.request_id, result);
        }
        let (epoch, mut provider) = match provider {
            Some((epoch, attempt, code)) => (Some(epoch), Some((attempt, code))),
            None => (None, None),
        };
        let retry_clock = retry.as_ref().map(|(_, clock)| *clock);
        let epoch = if let Some(epoch) = epoch.or(retry.map(|(epoch, _)| epoch)) {
            epoch
        } else if matches!(
            request.action,
            ClientAction::RequestOtp { .. }
                | ClientAction::SignInPassword { .. }
                | ClientAction::SignInWithPasskey
                | ClientAction::SelectInstance { .. }
        ) {
            match self.advance(Some(request.expected_generation), restoring) {
                Ok(epoch) => {
                    steps.became.store(epoch.value, Ordering::SeqCst);
                    epoch
                }
                Err(error) => return self.reply(request.request_id, Err(error)),
            }
        } else {
            Epoch::new(self.generation.clone(), request.expected_generation)
        };
        // No new forward or review can be admitted while this operation owns the gate.
        let mut working = self.inner.lock().expect("client state").clone();
        working.account.fence(epoch.clone());
        if let Some(local) = &mut working.local {
            local.fence(epoch.clone());
        }
        if let Some(selection) = &mut working.selection {
            selection.session.fence(epoch.clone());
        }
        // A failed first factor used its own candidate jar. Its signed_out reply
        // cannot revoke the published account (which may still owe MFA).
        let first_factor_candidate = matches!(
            request.action,
            ClientAction::RequestOtp { .. }
                | ClientAction::VerifyOtp { .. }
                | ClientAction::SignInPassword { .. }
                | ClientAction::SignInWithProvider { .. }
                | ClientAction::SignInWithPasskey
        );
        let owner = self.presentation_owner();
        let clock = retry_clock.or_else(|| self.start_switch(&request.action, &epoch, restoring));
        let result = match self
            .watch_switch(
                clock,
                &epoch,
                self.execute(&mut working, request.action, &epoch, provider.as_mut()),
            )
            .await
        {
            Ok(result) => result,
            Err(()) => {
                let result = self
                    .expire_switch(&epoch, ClientError::new(switching::TIMEOUT), true)
                    .await;
                return self.reply(request.request_id, result);
            }
        };
        if epoch.check().is_err() || (result.is_err() && self.view.terminal_commit(&epoch)) {
            let error = result.err().unwrap_or_else(|| ClientError::new("stale_generation"));
            self.recover_commit(&epoch, owner, &error).await;
            let reply = self.reply(request.request_id, Err(error));
            if let Some((attempt, _)) = &mut provider {
                attempt.complete(&reply);
            }
            return reply;
        }
        if !first_factor_candidate
            && result
                .as_ref()
                .err()
                .is_some_and(|error| matches!(error.code.as_str(), "signed_out" | "account_changed"))
        {
            let cleanup = self
                .escape(ClientAction::SignOut { intent_id: None }, Some(epoch.value), None)
                .await;
            if let Ok(owner) = cleanup {
                steps.signed_out.store(owner, Ordering::SeqCst);
            }
            return self.reply(request.request_id, cleanup.and(result));
        }
        if let Err(error) = &result {
            if clock.is_some() {
                self.switch_failed(&epoch, error, false);
            }
            self.recover_commit(&epoch, owner, error).await;
            working.selection = None;
            working.state.consent = None;
            working.state.connection.pending = None;
            working.state.connection.status = committed_status(&working.state);
        }
        if clock.is_some() {
            self.project_switch_result(&mut working, &epoch, result.as_ref().err());
        }
        let persistence = self
            .watch_switch(clock, &epoch, self.persist(working, &epoch, clock))
            .await;
        let persistence = match persistence {
            Ok(result) if !switching::timed_out(&result) => result,
            _ => {
                let result = self
                    .expire_switch(&epoch, ClientError::new(switching::TIMEOUT), true)
                    .await;
                return self.reply(request.request_id, result);
            }
        };
        if persistence.is_err() || epoch.check().is_err() {
            let error = persistence
                .as_ref()
                .err()
                .cloned()
                .unwrap_or_else(|| ClientError::new("stale_generation"));
            self.recover_commit(&epoch, owner, &error).await;
        }
        let reply = self.reply(
            request.request_id,
            match (result, persistence) {
                // One-time recovery codes must survive an unrelated storage failure.
                (Ok(Some(direct)), _) => Ok(Some(direct)),
                (result, Ok(())) => result,
                (_, Err(error)) => Err(error),
            },
        );
        // The page offers its next step (the code field after RequestOtp) on
        // this change, so the gate is free before the change is published.
        drop(_operation);
        self.view.changed(&self.state());
        if let Some((attempt, _)) = &mut provider {
            attempt.complete(&reply);
        }
        reply
    }

    async fn prepare_request(&self, expected: u64, restoring: bool) -> Result<(), ClientError> {
        // A stale request cannot evict a live binding. An admitted request
        // fences it before waiting on credential I/O, so the writer can roll
        // back rather than publish underneath this request.
        {
            let inner = self.inner.lock().expect("client state");
            if inner.state.generation != expected || (restoring && !inner.restore_allowed) {
                return Err(ClientError::new("stale_generation"));
            }
            self.supersede_binding();
            self.claims.lock().expect("claim owner").retire();
        }
        if let Some(error) = self.credential_io.lock().await.cleanup_error.clone() {
            return Err(error);
        }
        let cleared = {
            let mut inner = self.inner.lock().expect("client state");
            if inner.state.generation != expected || (restoring && !inner.restore_allowed) {
                return Err(ClientError::new("stale_generation"));
            }
            if !restoring {
                inner.restore_allowed = false;
                if inner.state.account.restoring {
                    inner.state.account.restoring = false;
                    inner.state.revision += 1;
                    Some(inner.state.clone())
                } else {
                    None
                }
            } else {
                None
            }
        };
        if let Some(state) = cleared {
            self.view.changed(&state);
        }
        Ok(())
    }

    async fn execute(
        &self,
        working: &mut Inner,
        action: ClientAction,
        epoch: &Epoch,
        provider: Option<&mut (ProviderAttempt, String)>,
    ) -> Result<Option<DirectResult>, ClientError> {
        let mut direct = None;
        match action {
            ClientAction::RequestOtp { email } => {
                working
                    .account
                    .request_otp(email, epoch.clone(), &mut working.state)
                    .await?
            }
            ClientAction::SignInPassword { email, password } => {
                working
                    .account
                    .sign_in_password(email, password, epoch.clone(), &mut working.state)
                    .await?;
            }
            ClientAction::VerifyOtp { code } => {
                working.account.verify_otp(code, &mut working.state).await?;
            }
            ClientAction::SignInWithProvider { .. } => {
                let (attempt, code) = provider.ok_or_else(|| ClientError::new("invalid_action"))?;
                working
                    .account
                    .finish_provider_sign_in(attempt, std::mem::take(code), epoch.clone(), &mut working.state)
                    .await?;
            }
            ClientAction::SignInWithPasskey => {
                working
                    .account
                    .sign_in_with_passkey(self.passkeys.as_ref(), epoch.clone(), &mut working.state)
                    .await?;
            }
            ClientAction::VerifySecondFactor { method, code } => {
                working.account.verify_factor(method, code, &mut working.state).await?;
            }
            ClientAction::VerifyPasskey => {
                working
                    .account
                    .verify_passkey(self.passkeys.as_ref(), epoch.clone(), &mut working.state)
                    .await?;
            }
            ClientAction::BeginTotpEnrollment => direct = Some(working.account.begin_totp(&working.state).await?),
            ClientAction::FinishTotpEnrollment { code } => {
                direct = Some(working.account.finish_totp(code, &mut working.state).await?);
            }
            ClientAction::RefreshInstances => {
                if working.state.account.status == AccountStatus::SignedOut {
                    return Err(ClientError::new("authentication_required"));
                }
                working.account.discover(&mut working.state).await?;
            }
            // A retained old document cannot start a new enrollment or restart a connector
            // using a listener's descriptor. New claim actions have their own private owner.
            ClientAction::RetryEnrollment | ClientAction::RetryLocalRemoteAccess => {
                return Err(ClientError::new("invalid_action"));
            }
            ClientAction::SelectInstance { instance_id } => {
                if working.state.account.status != AccountStatus::SignedIn {
                    return Err(ClientError::new("authentication_required"));
                }
                let (instance, origin) =
                    Selection::find(&mut working.account, &mut working.state, &instance_id).await?;
                let mut ended = None;
                let resumed = self.resume(working, &instance, &origin, epoch, &mut ended).await?;
                if let Some(selection) = resumed {
                    working.state.connection.status = ConnectionStatus::Switching;
                    working.state.connection.pending = Some(selection.target()?);
                    working.state.consent = None;
                    working.selection = Some(selection);
                    self.commit_selection(working, epoch).await?;
                } else {
                    working.selection = Some(
                        Selection::begin(
                            instance,
                            origin.clone(),
                            (self.device)(&instance_id, &origin),
                            ended,
                            &mut working.state,
                            self.transport.clone(),
                            epoch.clone(),
                        )
                        .await?,
                    );
                    self.authorize(working, epoch, "inspect").await?;
                }
            }
            ClientAction::DecideConsent { approve } => {
                if working.state.consent.is_none() {
                    return Err(ClientError::new("invalid_action"));
                }
                self.authorize(working, epoch, if approve { "approve" } else { "deny" })
                    .await?;
            }
            _ => return Err(ClientError::new("invalid_action")),
        }
        // Successful account authentication never prepares, starts or grants a machine claim.
        epoch.check()?;
        Ok(direct)
    }
    async fn authorize(&self, working: &mut Inner, epoch: &Epoch, decision: &str) -> Result<(), ClientError> {
        let selection = working
            .selection
            .as_mut()
            .ok_or_else(|| ClientError::new("invalid_action"))?;
        let ready = match selection
            .authorize(&mut working.account, &mut working.state, decision)
            .await
        {
            // Here avibe.bot only refuses an account that has ended since it was
            // read. Asked for the account itself, it says so.
            Err(error) if error.code == "unauthorized" => {
                working.account.discover(&mut working.state).await?;
                return Err(error);
            }
            answer => answer?,
        };
        if ready {
            self.commit_selection(working, epoch).await?;
        }
        Ok(())
    }

    /// The session this run kept for `instance` at `origin` (`kept.rs`), once
    /// the instance has said again that it is this account's there and may
    /// be read. `None` when there is none, or the instance refuses it (signed
    /// out, expired, another account's, bound again): a new sign-in follows,
    /// and `ended` is the session cookie it refused.
    /// When the instance gives no answer that says either, the session stays
    /// kept and the opening fails, rather than signing in again.
    async fn resume(
        &self,
        working: &Inner,
        instance: &Instance,
        origin: &url::Url,
        epoch: &Epoch,
        ended: &mut Option<String>,
    ) -> Result<Option<Selection>, ClientError> {
        let Some(account) = working
            .state
            .account
            .identity
            .as_ref()
            .map(|account| account.id.clone())
        else {
            return Ok(None);
        };
        let (kept, dropped) = self
            .kept
            .lock()
            .expect("kept sessions")
            .find(&account, &instance.id, origin);
        sign_out_sessions(dropped);
        let Some(kept) = kept else {
            return Ok(None);
        };
        let mut asked_view = false;
        loop {
            let mut session = kept.session();
            session.fence(epoch.clone());
            let mut selection = Selection::resumed(instance.clone(), session);
            match selection.recheck(&working.state).await {
                Recheck::Ready => return Ok(Some(selection)),
                Recheck::Unavailable(error) => return Err(error),
                Recheck::Refused if !asked_view => {
                    // The instance's page may hold a rotation this jar never
                    // saw: take that page's cookies for this exact origin once.
                    asked_view = true;
                    let view = self.view.clone();
                    let (checked, at) = (epoch.clone(), origin.clone());
                    let cookies = tokio::task::spawn_blocking(move || view.instance_cookies(&checked, &at))
                        .await
                        .ok()
                        .flatten();
                    epoch.check()?;
                    if cookies.is_some_and(|cookies| kept.adopt(cookies)) {
                        continue;
                    }
                }
                Recheck::Refused => {}
            }
            *ended = kept.session().cookie_value(SESSION_COOKIE);
            let refused = self.kept.lock().expect("kept sessions").forget(&kept);
            sign_out_sessions(refused);
            return Ok(None);
        }
    }

    /// Shows the verified selection and makes it the committed instance.
    async fn commit_selection(&self, working: &mut Inner, epoch: &Epoch) -> Result<(), ClientError> {
        let selection = working
            .selection
            .as_mut()
            .ok_or_else(|| ClientError::new("invalid_action"))?;
        let target = selection.target()?;
        let account = working
            .state
            .account
            .identity
            .as_ref()
            .ok_or_else(|| ClientError::new("authentication_required"))?;
        self.switch_phase(epoch, SwitchPhase::Connecting, Some(&selection.instance.name));
        let rendezvous = NativeRendezvous::new(account.id.clone(), selection.session.clone());
        self.view
            .commit(
                epoch.clone(),
                target.clone(),
                selection.session.runtime_cookies()?,
                rendezvous,
            )
            .await?;
        epoch.check()?;
        working.state.connection = ConnectionState {
            status: ConnectionStatus::RemoteConnected,
            committed: target.clone(),
            pending: None,
        };
        working.state.remote_auxiliary = RemoteAuxiliary::DisabledIncomplete;
        working.committed_view_generation = Some(epoch.value);
        working.state.current_instance = Some(selection.instance.clone());
        working.state.instance_update = Some(InstanceUpdate::loading(selection.instance.id.clone()));
        let session = Arc::new(CommittedUpdate::new(selection.session.clone()));
        working.update_session = Some(session.clone());
        working.display_account = working
            .state
            .account
            .identity
            .as_ref()
            .map(|account| account.id.clone());
        if let Some(account) = &working.display_account {
            // Checked under this lock: a sign-out advances the generation
            // before it takes every kept session, so none outlives it.
            let dropped = {
                let mut kept = self.kept.lock().expect("kept sessions");
                epoch.check()?;
                kept.keep(account, &target, session)
            };
            sign_out_sessions(dropped);
        }
        working.selection = None;
        Ok(())
    }

    async fn persist(
        &self,
        mut working: Inner,
        epoch: &Epoch,
        clock: Option<switching::SwitchClock>,
    ) -> Result<(), ClientError> {
        let commit = AccountCommit {
            inner: self.inner.clone(),
            claims: self.claims.clone(),
            credentials: self.credentials.clone(),
            store: self.store.clone(),
            view: self.view.clone(),
        };
        let epoch = epoch.clone();
        let mut owned = self.credential_io.clone().lock_owned().await;
        // This is the handoff. Cancelling the wait below cannot unlock another
        // writer between snapshot, publication, rollback, and key retirement.
        tokio::task::spawn_blocking(move || commit.finish(&mut working, &epoch, &mut owned, clock))
            .await
            .map_err(|_| ClientError::new("credentials_unavailable"))?
    }
}

struct AccountCommit {
    inner: Arc<Mutex<Inner>>,
    claims: Arc<Mutex<claims::Claims>>,
    credentials: Arc<dyn Credentials>,
    store: ConnectionStore,
    view: Arc<dyn ClientView>,
}
// Preserve the previous blocking-task error boundary around external storage
// calls, without giving the OS work or its rollback a different lock lifetime.
fn store_call<T>(f: impl FnOnce() -> Result<T, ClientError>) -> Result<T, ClientError> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(f))
        .unwrap_or_else(|_| Err(ClientError::new("credentials_unavailable")))
}
impl AccountCommit {
    fn finish(
        &self,
        working: &mut Inner,
        epoch: &Epoch,
        owned: &mut CredentialWrites,
        clock: Option<switching::SwitchClock>,
    ) -> Result<(), ClientError> {
        epoch.check()?;
        if let Some(error) = &owned.cleanup_error {
            return Err(error.clone());
        }
        let signed_in = working.state.account.status == AccountStatus::SignedIn;
        let stored = working.record.account_id.clone();
        if signed_in {
            let account = working
                .state
                .account
                .identity
                .as_ref()
                .ok_or_else(|| ClientError::new("authentication_required"))?;
            working.record.account_id = Some(account.id.clone());
            working.account.resumes = Some(account.id.clone());
        }
        // The key this commit writes: the signed-in account's, or the stored
        // account's when this unfinished sign-in continues it. Another
        // unfinished sign-in writes no key and leaves the stored record as is.
        let written_id = if signed_in || working.record.account_id == working.account.resumes {
            working.record.account_id.clone()
        } else {
            None
        };
        // A different account that signed in retires the stored one, in three
        // phases under credential_io: (1) its key and record are written,
        // touching nothing of the old account; (2) the final epoch check and
        // the in-memory commit are the one linearization point; (3) only once
        // (2) committed is the old key erased. Every failure before (2) rolls
        // back with the old account untouched; a failure in (3) never
        // restores the old record or undoes the committed account.
        // The instance a launch opens again belongs to the account it was
        // opened under: another account that signs in starts from what is open.
        let same_account = stored == working.record.account_id;
        let retired_id = stored.filter(|old| signed_in && working.record.account_id.as_ref() != Some(old));
        let committed_id = working.record.account_id.clone();
        working.record.last_committed = remembered(&working.record, &working.state, same_account, false);
        if let Some(id) = &written_id {
            // Own the key before the blocking write starts. Sign-out waits for
            // this lock and erases even a write whose public commit was fenced.
            owned.ids.insert(id.clone());
        }
        let bytes = working.account.session.persist()?;
        let record = working.record.clone();
        let credentials = self.credentials.clone();
        let store = self.store.clone();
        let checked = epoch.clone();
        let write_id = written_id.clone();
        // Already on the blocking owner of credential_io. Keep the platform's
        // undo handle alive through the in-memory commit, even if publish fails.
        let checkpoint = write_id
            .as_deref()
            .map(|id| store_call(|| credentials.begin_write(id)))
            .transpose();
        let (mut saved, previous) = match checkpoint {
            Err(error) => (Err(error), None),
            Ok(mut previous) => {
                let saved = store_call(|| {
                    checked.check()?;
                    if let Some(write) = previous.as_mut() {
                        write.publish(&bytes)?;
                    }
                    checked.check()?;
                    store.save(&record)
                });
                (saved, previous)
            }
        };
        let mut recency = None;
        let rollback_record = {
            let mut current = self.inner.lock().expect("client state");
            let opened = working.committed_view_generation != current.committed_view_generation;
            if !opened {
                working.state.instance_update.clone_from(&current.state.instance_update);
                working.update_session.clone_from(&current.update_session);
            }
            let expired = clock.is_some_and(switching::SwitchClock::expired);
            if let Some(clock) = clock.filter(|_| working.state.consent.is_some()) {
                // Consent may be published even when the credential save fails.
                working.switch_elapsed = clock.elapsed();
            }
            if expired {
                saved = Err(ClientError::new(switching::TIMEOUT));
            }
            if saved.is_ok() && epoch.check().is_ok() && opened {
                saved = self.view.committed(epoch.clone());
            }
            if epoch.check().is_err() || saved.is_err() {
                let error = saved
                    .as_ref()
                    .err()
                    .cloned()
                    .unwrap_or_else(|| ClientError::new("stale_generation"));
                let record = current.record.clone();
                // First-factor/one-time-result state stays readable on a
                // storage error. A failed target selection never publishes.
                if epoch.check().is_ok() && !opened && !expired {
                    working.state.enrollment.error_code = Some(error.code.clone());
                    working.record = record.clone();
                    working.state.sign_in = current.state.sign_in.clone();
                    working.state.revision = current.state.revision + 1;
                    refresh_display(working);
                    self.claims.lock().expect("claim owner").retire();
                    *current = working.clone();
                }
                Some((record, error))
            } else {
                working.local = current.local.as_ref().map(|local| {
                    if working.local.as_ref().is_some_and(|old| old.origin == local.origin) {
                        working.local.clone().expect("matched local")
                    } else {
                        local.clone()
                    }
                });
                working.state.desktop = current.state.desktop.clone();
                // The public switches are not the account's: a read that
                // landed during this operation stays.
                working.state.sign_in = current.state.sign_in.clone();
                working.state.revision = current.state.revision + 1;
                if opened {
                    if let (Some(account), ClientTarget::Remote { instance_id, .. }) =
                        (&working.state.account.identity, &working.state.connection.committed)
                    {
                        working.recency.opened(&account.id, instance_id);
                        recency = Some(working.recency.clone());
                    }
                }
                refresh_display(working);
                order_catalog(working);
                // (2) The linearization point. A replacement account transaction may have
                // rotated the session without changing its subject or public generation.
                self.claims.lock().expect("claim owner").retire();
                *current = working.clone();
                None
            }
        };
        let mut previous = previous;
        if rollback_record.is_none() {
            // Another account's erase may take the same native store lock.
            drop(previous.take());
            if let Some(old) = retired_id {
                // (3) Still under credential_io: no sign-out, forget or other
                // persist can touch a key until this ends.
                let erased = store_call(|| self.credentials.erase(&old));
                match erased {
                    Ok(()) => {
                        owned.ids.remove(&old);
                    }
                    // The old key stays owned for a sign-out to erase. The
                    // error shows only while the committed account is still
                    // the one signed in; a sign-out in between has already
                    // replaced that state and must not inherit it.
                    Err(error) => {
                        let mut current = self.inner.lock().expect("client state");
                        let still_committed = current.state.account.status == AccountStatus::SignedIn
                            && current.state.account.identity.as_ref().map(|account| &account.id)
                                == committed_id.as_ref();
                        if still_committed {
                            current.state.enrollment.error_code = Some(error.code.clone());
                            current.state.revision += 1;
                        }
                    }
                }
            }
        }
        if let Some(recency) = recency {
            // Order is a local preference: a failed write keeps this run's
            // order in memory and never fails the committed selection.
            let _ = store_call(|| self.store.save_recency(&recency));
        }
        if let Some((record, error)) = rollback_record {
            // Keep credential_io through public commit or rollback. Escape
            // waits on this lock; cancellation cannot leave an unpublished
            // first credential or overwrite an existing committed jar.
            let store = self.store.clone();
            let erased = store_call(move || previous.map_or(Ok(()), |write| write.rollback()));
            // Restore metadata even when credential rollback fails.
            let rollback = store_call(|| store.save(&record)).and(erased);
            if let Err(error) = rollback {
                owned.cleanup_error = Some(error.clone());
                let state = {
                    let mut current = self.inner.lock().expect("client state");
                    current.state.enrollment.error_code = Some(error.code.clone());
                    current.state.revision += 1;
                    current.state.clone()
                };
                self.view.changed(&state);
                return Err(error);
            }
            return Err(error);
        }
        saved
    }
}

impl Coordinator {
    async fn recover_commit(&self, epoch: &Epoch, owner: u64, error: &ClientError) {
        let terminal = self.view.terminal_commit(epoch);
        let cleanup = self.view.abort_commit(epoch.clone()).await;
        let remember_cleanup = async {
            if let Err(cleanup) = cleanup {
                self.credential_io.lock().await.cleanup_error = Some(cleanup);
            }
        };
        if !terminal || self.presentation_epoch(owner).is_err() {
            remember_cleanup.await;
            return;
        }
        // Queue an abort error before the recovery's storage work, without
        // putting the local view behind the same credential lock.
        let ((), recovery) = tokio::join!(
            biased;
            remember_cleanup,
            self.escape_outcome(
                ClientAction::ReturnLocal,
                Some(epoch.value),
                Some(owner),
                Some(RestoreDestination::Local)
            ),
        );
        let Ok((recovery_owner, recovery)) = recovery else {
            return;
        };
        if self.presentation_epoch(recovery_owner).is_err() {
            return;
        }
        if let Err(recovery) = recovery {
            self.credential_io.lock().await.cleanup_error = Some(recovery);
        }
        {
            let mut inner = self.inner.lock().expect("client state");
            if self.action_generation.load(Ordering::SeqCst) != recovery_owner {
                return;
            }
            inner.state.enrollment.error_code = Some(error.code.clone());
            inner.state.revision += 1;
        }
        let _ = self.view.signout_failed(self.epoch()).await;
        self.view.changed(&self.state());
    }

    async fn escape(
        &self,
        action: ClientAction,
        expected: Option<u64>,
        native_owner: Option<u64>,
    ) -> Result<u64, ClientError> {
        let (owner, result) = self.escape_outcome(action, expected, native_owner, None).await?;
        result.map(|()| owner)
    }

    /// `landing`: the return to this computer is this coordinator's own, after
    /// an opening that failed past the point of going back or a sign-in that
    /// ended, and not someone leaving the instance: it lands there and forgets
    /// nothing (`remembered`).
    async fn escape_outcome(
        &self,
        action: ClientAction,
        expected: Option<u64>,
        native_owner: Option<u64>,
        landing: Option<RestoreDestination>,
    ) -> Result<(u64, Result<(), ClientError>), ClientError> {
        let signing_out = matches!(action, ClientAction::SignOut { .. });
        let signout_guard = SignoutGuard::acquire(&self.signing_out, signing_out)?;
        let (epoch, target, record, mut old_session, kept) = {
            let mut inner = self.inner.lock().expect("client state");
            // Acceptance and state mutation share one owner/critical section.
            // invalidate may call back or let a newer action run; it must not
            // leave an older escape able to overwrite that action afterward.
            let expected = if let Some(owner) = native_owner {
                // The received link already has action authority. Binding a
                // local Runtime before this task runs does not replace it.
                // Check both under the acceptance lock: never refresh the
                // owner, accept a future generation, or retry a failed escape.
                if self.action_generation.load(Ordering::SeqCst) != owner
                    || expected.is_none_or(|value| value > inner.state.generation)
                {
                    return Err(ClientError::new("stale_generation"));
                }
                None
            } else {
                expected
            };
            if matches!(action, ClientAction::ReturnHome)
                && (inner.state.account.status != AccountStatus::SignedIn
                    || inner.state.consent.is_some()
                    || inner.state.connection.pending.is_some()
                    || !matches!(
                        inner.state.connection.status,
                        ConnectionStatus::Local | ConnectionStatus::RemoteConnected
                    )
                    || matches!(
                        inner.state.enrollment.status,
                        EnrollmentStatus::Registering | EnrollmentStatus::Conflict | EnrollmentStatus::Failed
                    )
                    || inner.state.enrollment.error_code.is_some())
            {
                return Err(ClientError::new("invalid_action"));
            }
            let epoch = self.advance_locked(&mut inner, expected, false)?;
            self.supersede_binding();
            inner.selection = None;
            inner.state.consent = None;
            inner.state.connection.pending = None;
            inner.account.clear_transient();
            let old_session = inner.account.session.clone();
            // Under the same lock as acceptance: no opening can take one now.
            let kept = if signing_out {
                self.kept.lock().expect("kept sessions").take()
            } else {
                vec![]
            };
            if signing_out {
                inner.account = AccountFlow::new(self.transport.clone(), self.passkeys.supported());
                inner.state.account = AccountState {
                    status: AccountStatus::SignedOut,
                    identity: None,
                    email: None,
                    gate: None,
                    methods: vec![],
                    restoring: false,
                };
                inner.state.catalog = CatalogState {
                    status: CatalogStatus::Idle,
                    instances: vec![],
                };
                inner.record.account_id = None;
            } else if inner.state.account.status != AccountStatus::SignedIn {
                inner.account = AccountFlow::new(self.transport.clone(), self.passkeys.supported());
                inner.state.account = AccountState {
                    status: AccountStatus::SignedOut,
                    identity: None,
                    email: None,
                    gate: None,
                    methods: vec![],
                    restoring: false,
                };
            }
            if signing_out || matches!(action, ClientAction::ReturnLocal) {
                inner.update_session = None;
                inner.state.instance_update = None;
                inner.state.connection.committed = ClientTarget::Local {
                    name: inner.state.local.name.clone(),
                    instance_id: inner.state.local.instance_id.clone(),
                };
            }
            let target = inner.state.connection.committed.clone();
            inner.state.connection.status = if target.is_local() {
                ConnectionStatus::Local
            } else {
                ConnectionStatus::RemoteConnected
            };
            inner.state.remote_auxiliary = if target.is_local() {
                RemoteAuxiliary::Local
            } else {
                RemoteAuxiliary::DisabledIncomplete
            };
            // Signing out and someone's own return to this computer leave the
            // instance. A step back, the way home, and the return that follows
            // a failed opening do not.
            let left = signing_out || (matches!(action, ClientAction::ReturnLocal) && landing.is_none());
            inner.record.last_committed = remembered(&inner.record, &inner.state, true, left);
            refresh_display(&mut inner);
            (epoch, target, inner.record.clone(), old_session, kept)
        };
        self.view.invalidate(epoch.value);
        self.view.changed(&self.state());
        // Acceptance above is synchronous. Losing the invoking task from here on
        // cannot skip the queued erasure, release the sign-out fence early, or
        // leave a blocking store write running outside its credential owner.
        let io = self.credential_io.clone();
        let credentials = self.credentials.clone();
        let store = self.store.clone();
        let view = self.view.clone();
        let state_owner = self.inner.clone();
        let action_epoch = Epoch::new(self.action_generation.clone(), epoch.value);
        tokio::spawn(async move {
            let store_escape = async {
                let mut owned = io.clone().lock_owned().await;
                let write_epoch = action_epoch.clone();
                tokio::task::spawn_blocking(move || {
                    // Clearing restoration metadata comes first: an erasure error must
                    // never allow restart to revive a signed-out credential.
                    // A later local escape may supersede selection but never cancel
                    // erasure. New sign-in is blocked until this cleanup finishes.
                    let saved = if signing_out || write_epoch.check().is_ok() {
                        store_call(|| store.save(&record))
                    } else {
                        Ok(())
                    };
                    let erased = if signing_out {
                        let mut result = Ok(());
                        for id in &owned.ids {
                            if let Err(error) = store_call(|| credentials.erase(id)) {
                                result = Err(error);
                            }
                        }
                        result
                    } else {
                        owned.cleanup_error.clone().map_or(Ok(()), Err)
                    };
                    let cleanup = saved.and(erased);
                    if signing_out {
                        if cleanup.is_ok() {
                            owned.ids.clear();
                        }
                        owned.cleanup_error = cleanup.as_ref().err().cloned();
                    }
                    (signout_guard, cleanup)
                })
                .await
                .map_err(|_| ClientError::new("credentials_unavailable"))
            };
            // ReturnLocal already owns presentation of the trusted local
            // view. Join it independently of disk work without changing
            // credential serialization or sign-out's before-view ordering.
            let restore_local = async {
                if !matches!(action, ClientAction::ReturnLocal) {
                    return None;
                }
                Some(match action_epoch.check() {
                    Ok(()) => {
                        view.restore(
                            epoch.clone(),
                            target.clone(),
                            landing.unwrap_or(RestoreDestination::Local),
                        )
                        .await
                    }
                    Err(error) => Err(error),
                })
            };
            let (stored, local_view) = tokio::join!(store_escape, restore_local);
            let (_signout_guard, cleanup) = stored?;
            let view_result = if signing_out {
                view.signed_out(epoch.clone(), target, cleanup.is_err()).await
            } else {
                action_epoch.check()?;
                match local_view {
                    Some(result) => result,
                    None => {
                        view.restore(
                            epoch.clone(),
                            target,
                            match action {
                                ClientAction::ReturnHome => RestoreDestination::Home,
                                _ => RestoreDestination::Document,
                            },
                        )
                        .await
                    }
                }
            };
            if signing_out {
                // Device-local best effort revocation never delays local erasure.
                old_session.unfenced();
                tokio::spawn(async move {
                    let _ = old_session.request(Method::DELETE, "/api/mobile/session", None).await;
                });
                // So are the sign-ins this run opened on instances. Offline,
                // nothing of them is left here; the instances let them lapse.
                sign_out_sessions(kept);
            }
            let result = view_result.and(cleanup);
            if signing_out {
                // Native store retirement is part of the same cleanup obligation
                // as credential erasure. Only a successful sign-out retry clears
                // that obligation; no new account work can pass a failed owner.
                io.lock().await.cleanup_error = result.as_ref().err().cloned();
                if result.is_err() && action_epoch.check().is_ok() {
                    // A newly loaded receiver can immediately get_state. Store the
                    // error first; never rely on a later projection-only event.
                    let _ = view.signout_failed(epoch.clone()).await;
                }
            }
            let state = {
                let mut inner = state_owner.lock().expect("client state");
                if epoch.check().is_ok() {
                    inner.state.enrollment.error_code = result.as_ref().err().map(|error| error.code.clone());
                    inner.state.revision += 1;
                }
                inner.state.clone()
            };
            view.changed(&state);
            Ok((epoch.value, result))
        })
        .await
        .map_err(|_| ClientError::new("credentials_unavailable"))?
    }

    /// Called once at native initialization; cached URLs never authorize restore.
    pub async fn restore_account(&self) -> Result<(), ClientError> {
        if self.restore_started.swap(true, Ordering::SeqCst) {
            return Ok(());
        }
        let operation = self.show_operation(true, None);
        let restore = self.inner.lock().expect("client state").record.last_committed.clone();
        let result = loop {
            let result = self.restore_saved_account(&restore).await;
            // Only local_origin can invalidate an epoch without cancelling the
            // startup owner. User actions and cleanup failures never retry.
            if result.as_ref().is_err_and(|error| error.code == "stale_generation")
                && self.inner.lock().expect("client state").restore_allowed
            {
                continue;
            }
            break result;
        };
        let publish = {
            let mut inner = self.inner.lock().expect("client state");
            let mut changed = false;
            if inner.state.account.restoring {
                inner.state.account.restoring = false;
                changed = true;
            }
            if let Err(error) = &result {
                if error.code != "stale_generation" {
                    inner.state.enrollment.error_code = Some(error.code.clone());
                    changed = true;
                }
            }
            if changed {
                inner.state.revision += 1;
                Some(inner.state.clone())
            } else {
                None
            }
        };
        if let Some(state) = publish {
            self.view.changed(&state);
        }
        operation.settle(self.view.settle_retired().await.err());
        result
    }

    async fn restore_saved_account(&self, restore: &ClientTarget) -> Result<(), ClientError> {
        let _operation = self.operation.lock().await;
        {
            let inner = self.inner.lock().expect("client state");
            if !inner.restore_allowed {
                return Err(ClientError::new("stale_generation"));
            }
            self.supersede_binding();
            self.claims.lock().expect("claim owner").retire();
        }
        if let Some(error) = self.credential_io.lock().await.cleanup_error.clone() {
            return Err(error);
        }
        let epoch = self.advance(None, true)?;
        let mut working = self.inner.lock().expect("client state").clone();
        let Some(id) = working.record.account_id.clone() else {
            return Ok(());
        };
        let credentials = self.credentials.clone();
        let credential_id = id.clone();
        let bytes = tokio::task::spawn_blocking(move || credentials.read(&credential_id))
            .await
            .map_err(|_| ClientError::new("credentials_unavailable"))??
            .ok_or_else(|| ClientError::new("credentials_unavailable"))?;
        epoch.check()?;
        working.account.session = NativeSession::restore_account(self.transport.clone(), &bytes)?;
        working.account.resumes = Some(id.clone());
        working.account.fence(epoch.clone());
        if let Err(error) = working.account.discover(&mut working.state).await {
            if matches!(error.code.as_str(), "signed_out" | "account_changed") {
                self.escape(ClientAction::SignOut { intent_id: None }, None, None)
                    .await?;
            }
            return Err(error);
        }
        if working.state.account.status == AccountStatus::SignedIn
            && working
                .state
                .account
                .identity
                .as_ref()
                .is_none_or(|account| account.id != id)
        {
            self.escape(ClientAction::SignOut { intent_id: None }, None, None)
                .await?;
            return Err(ClientError::new("account_changed"));
        }
        self.persist(working, &epoch, None).await?;
        self.view.changed(&self.state());
        drop(_operation);
        if let ClientTarget::Remote {
            instance_id,
            canonical_origin,
            ..
        } = restore.clone()
        {
            let state = self.state();
            if state.account.status == AccountStatus::SignedIn
                && state.catalog.instances.iter().any(|instance| {
                    instance.id == instance_id
                        && instance_origin(instance)
                            .is_ok_and(|url| url.origin().ascii_serialization() == canonical_origin)
                })
            {
                let reply = self
                    .request_owned(
                        ClientRequest {
                            version: 1,
                            request_id: "native-restore".into(),
                            expected_generation: state.generation,
                            action: ClientAction::SelectInstance { instance_id },
                        },
                        true,
                    )
                    .await;
                if let Some(error) = reply.error {
                    return Err(error);
                }
            }
        }
        Ok(())
    }
}

struct SignoutGuard {
    flag: Arc<AtomicBool>,
    active: bool,
}
impl SignoutGuard {
    fn acquire(flag: &Arc<AtomicBool>, active: bool) -> Result<Self, ClientError> {
        if active && flag.swap(true, Ordering::SeqCst) {
            return Err(ClientError::new("busy"));
        }
        Ok(Self {
            flag: flag.clone(),
            active,
        })
    }
}
impl Drop for SignoutGuard {
    fn drop(&mut self) {
        if self.active {
            self.flag.store(false, Ordering::SeqCst);
        }
    }
}

/// Current remote first, then this account's instances opened on this device,
/// most recent first, then avibe.bot's order (pins, then newest).
fn order_catalog(inner: &mut Inner) {
    let current = match &inner.state.connection.committed {
        ClientTarget::Remote { instance_id, .. } => Some(instance_id.as_str()),
        ClientTarget::Local { .. } => None,
    };
    let recent = inner
        .state
        .account
        .identity
        .as_ref()
        .map_or(&[][..], |account| inner.recency.for_account(&account.id));
    let server = inner.account.server_order();
    let rank = |ids: &[String], id: &str| ids.iter().position(|item| item == id).unwrap_or(usize::MAX);
    inner.state.catalog.instances.sort_by_cached_key(|instance| {
        (
            current != Some(instance.id.as_str()),
            rank(recent, &instance.id),
            rank(server, &instance.id),
        )
    });
}

/// The instance the next launch opens again (`ConnectionRecord::last_committed`),
/// as a commit or an escape leaves it.
///
/// An instance that is open is the one remembered. With this computer open,
/// the instance remembered before stays remembered, so that a launch which
/// has restored the account and not yet opened the instance, an opening that
/// failed, or a launch that was cut short, is followed by another try at the
/// next launch. It is forgotten only when:
/// - someone left it (`left`: back to this computer, or signed out);
/// - the account is no longer the one it was opened under (`same_account`);
/// - the account's list, read while signed in, no longer has it at that
///   address (deleted, unbound, transferred or renamed). A list that could
///   not be read forgets nothing.
fn remembered(record: &ConnectionRecord, state: &ClientState, same_account: bool, left: bool) -> ClientTarget {
    let open = &state.connection.committed;
    let ClientTarget::Remote {
        instance_id,
        canonical_origin,
        ..
    } = &record.last_committed
    else {
        return open.clone();
    };
    if left || !same_account || !open.is_local() {
        return open.clone();
    }
    let read = state.account.status == AccountStatus::SignedIn && state.catalog.status == CatalogStatus::Ready;
    let listed = state.catalog.instances.iter().any(|instance| {
        instance.id == *instance_id
            && instance_origin(instance).is_ok_and(|url| url.origin().ascii_serialization() == *canonical_origin)
    });
    if read && !listed {
        return open.clone();
    }
    record.last_committed.clone()
}

fn committed_status(state: &ClientState) -> ConnectionStatus {
    if state.connection.committed.is_local() {
        ConnectionStatus::Local
    } else {
        ConnectionStatus::RemoteConnected
    }
}

/// Display metadata has no connection authority and is never persisted.
fn refresh_display(inner: &mut Inner) {
    let account = inner
        .state
        .account
        .identity
        .as_ref()
        .filter(|_| inner.state.account.status == AccountStatus::SignedIn)
        .map(|identity| identity.id.clone());
    inner.state.local.slug = account.as_ref().and_then(|_| {
        let id = inner.state.local.instance_id.as_ref()?;
        inner
            .state
            .catalog
            .instances
            .iter()
            .find(|instance| &instance.id == id)
            .map(|instance| instance.name.clone())
    });
    if account.is_none() || account != inner.display_account {
        inner.state.current_instance = None;
    }
    inner.display_account = account.clone();
    let ClientTarget::Remote {
        instance_id,
        canonical_origin,
        ..
    } = &inner.state.connection.committed
    else {
        inner.state.current_instance = None;
        return;
    };
    let matches = |instance: &Instance| {
        instance.id == *instance_id
            && instance_origin(instance).is_ok_and(|origin| origin.origin().ascii_serialization() == *canonical_origin)
    };
    if account.is_none() {
        return;
    }
    if let Some(instance) = inner
        .state
        .catalog
        .instances
        .iter()
        .find(|instance| instance.id == *instance_id)
    {
        inner.state.current_instance = matches(instance).then(|| instance.clone());
    } else if !inner.state.current_instance.as_ref().is_some_and(matches) {
        inner.state.current_instance = None;
    }
}

/// Signs each session that left the kept list (`kept.rs`) out of its
/// instance, as far as the instance can be reached. Nothing waits on it.
fn sign_out_sessions(sessions: Vec<Arc<CommittedUpdate>>) {
    for session in sessions {
        tokio::spawn(async move { session.sign_out().await });
    }
}
