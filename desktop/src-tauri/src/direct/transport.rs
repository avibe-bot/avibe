//! QUIC authenticates the endpoint named in the offer; the WebView still
//! negotiates its own TLS with the instance and supplies its own HTTP auth.
use super::{
    clock::Clock,
    connect::Authority,
    offer::{Offer, Verdict, ALPN},
    path::{self, AddressClass, SelectedPath, TrialRelay},
    selection::Selection,
};
use futures_util::{FutureExt, StreamExt};
use iroh::{
    endpoint::{presets, Connection, PathEvent, PathEventStream, PortmapperConfig, QuicTransportConfig, VarInt},
    Endpoint, NetReportConfig, TransportAddr,
};
use std::{
    cell::RefCell,
    future::Future,
    io,
    net::IpAddr,
    pin::Pin,
    sync::{Arc, Mutex},
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    time::{timeout_at, Instant},
};

/// Bounded diagnostic data only; never carry protocol text or endpoint identities.
#[derive(Clone, Copy, Debug, Eq, PartialEq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Stage {
    Rendezvous,
    Dial,
    Open,
    Connect,
    Handover,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq, serde::Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum FaultCode {
    Timeout,
    Refused,
    Denied,
    Status,
    ClosedByPeer,
    Expired,
    Other,
    InvalidOffer,
    ListenerClosed,
    Superseded,
    NotReady,
    ConnectionEnded,
    InvalidHead,
    // The instance answered that it has nothing to dial ("unavailable"), by
    // the family of the reason it gave. Not a malformed offer.
    NotReadyCertificate,
    NotReadyOwnerRequired,
    NotReadyNotRunning,
    NotReadyPermission,
    NotReadyTransport,
    NotReadyDisabled,
    NotReadyNoAddress,
    NotReadyOther,
    // No permitted path is selected: the connection has no selected path
    // at all; or its selected path's address is one the grant does not
    // permit, by the class of that address (`AddressClass`). A class, never
    // an address.
    PathUnselected,
    PathRefusedRelay,
    PathRefusedPrivate,
    PathRefusedCgnat,
    PathRefusedUla,
    PathRefusedLinklocal,
    PathRefusedLoopback,
    PathRefusedPublic,
    PathRefusedGlobal,
    PathRefusedNat64,
    PathRefusedMapped,
    PathRefusedOther,
}
impl FaultCode {
    /// The selected path's address is one the grant does not permit.
    pub(super) fn refused(class: AddressClass) -> Self {
        match class {
            AddressClass::Relay => Self::PathRefusedRelay,
            AddressClass::Private => Self::PathRefusedPrivate,
            AddressClass::Cgnat => Self::PathRefusedCgnat,
            AddressClass::Ula => Self::PathRefusedUla,
            AddressClass::Linklocal => Self::PathRefusedLinklocal,
            AddressClass::Loopback => Self::PathRefusedLoopback,
            AddressClass::Public => Self::PathRefusedPublic,
            AddressClass::Global => Self::PathRefusedGlobal,
            AddressClass::Nat64 => Self::PathRefusedNat64,
            AddressClass::Mapped => Self::PathRefusedMapped,
            AddressClass::Other => Self::PathRefusedOther,
        }
    }
}
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Fault(pub(super) Stage, pub(super) FaultCode);
/// A fault, and how long the stage it names had run when it ended there:
/// that stage alone, not what came before it or the clean-up after.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct Timed(pub(super) Fault, pub(super) Duration);
/// The stage a probe is in, and when it entered it on the link's clock.
struct Step {
    stage: Stage,
    since: Duration,
}

pub(super) trait Duplex: AsyncRead + AsyncWrite + Unpin + Send {}
impl<T: AsyncRead + AsyncWrite + Unpin + Send> Duplex for T {}
pub(super) type Stream = Box<dyn Duplex>;

// The idle monitor may not yet have run after resume. Enforce admission
// before polling an existing direct stream, not just before opening a new one.
struct AdmittedStream<S> {
    inner: S,
    link: Arc<Link>,
    // Split readers and writers can have different wakers.
    retry: [Option<Pin<Box<tokio::time::Sleep>>>; 2],
}
impl<S> AdmittedStream<S> {
    // Keep bytes with their original request. Do not poll QUIC for page I/O
    // until there is an allowed selection again. No replay or cross-leg copy.
    fn ready(&mut self, cx: &mut Context<'_>, writing: bool) -> Poll<io::Result<()>> {
        let retry = &mut self.retry[usize::from(writing)];
        loop {
            match self.link.path_state() {
                Ok(Some(_)) => {
                    *retry = None;
                    return Poll::Ready(Ok(()));
                }
                Ok(None) => {
                    let delay = retry.get_or_insert_with(|| Box::pin(tokio::time::sleep(Duration::from_millis(50))));
                    std::task::ready!(delay.as_mut().poll(cx));
                    *retry = None;
                }
                Err(_) => return Poll::Ready(Err(io::ErrorKind::ConnectionAborted.into())),
            }
        }
    }
}
impl<S: AsyncRead + Unpin> AsyncRead for AdmittedStream<S> {
    fn poll_read(mut self: Pin<&mut Self>, cx: &mut Context<'_>, buf: &mut ReadBuf<'_>) -> Poll<io::Result<()>> {
        std::task::ready!(self.ready(cx, false))?;
        Pin::new(&mut self.inner).poll_read(cx, buf)
    }
}
impl<S: AsyncWrite + Unpin> AsyncWrite for AdmittedStream<S> {
    fn poll_write(mut self: Pin<&mut Self>, cx: &mut Context<'_>, buf: &[u8]) -> Poll<io::Result<usize>> {
        std::task::ready!(self.ready(cx, true))?;
        Pin::new(&mut self.inner).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        std::task::ready!(self.ready(cx, true))?;
        Pin::new(&mut self.inner).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.inner).poll_shutdown(cx)
    }
}

pub(super) fn endpoint_builder(key: iroh::SecretKey, relay: Option<&TrialRelay>) -> iroh::endpoint::Builder {
    let keep_alive = Duration::from_millis(1500);
    let config = QuicTransportConfig::builder()
        .max_concurrent_bidi_streams(VarInt::from_u32(0))
        .max_concurrent_uni_streams(VarInt::from_u32(0))
        .stream_receive_window(VarInt::from_u32(65536))
        .receive_window(VarInt::from_u32(4 << 20))
        .send_window(4 << 20)
        .datagram_receive_buffer_size(None)
        .max_idle_timeout(Some(VarInt::from_u32(6000).into()))
        .keep_alive_interval(keep_alive)
        .default_path_keep_alive_interval(keep_alive)
        .send_observed_address_reports(false)
        .max_remote_nat_traversal_addresses(8)
        .receive_observed_address_reports(false)
        .build();
    let mut report = NetReportConfig::minimal();
    report.https_probes = relay.is_some();
    Endpoint::builder(presets::Minimal)
        .secret_key(key)
        .relay_mode(TrialRelay::mode(relay))
        .clear_address_lookup()
        .portmapper_config(PortmapperConfig::Disabled)
        .net_report_config(report)
        .transport_config(config)
}

#[derive(Default)]
struct Commits {
    live: usize,
    lost: bool,
    retired: bool,
}
pub(super) struct Committed(Arc<Link>);
impl Drop for Committed {
    fn drop(&mut self) {
        let mut c = self.0.commits.lock().unwrap();
        c.live -= 1;
        // I/O can observe loss before the path monitor gets scheduled.
        c.lost |= self.0.path_state().is_err();
    }
}

/// Held links have no payload authority. A terminal observation cannot be undone.
#[derive(Default)]
pub(super) struct Reselection {
    until: Option<Duration>,
    terminal: Option<FaultCode>,
}
impl Reselection {
    pub(super) fn observe(
        &mut self,
        now: Duration,
        path: Result<SelectedPath, FaultCode>,
    ) -> Result<Option<SelectedPath>, FaultCode> {
        if let Some(code) = self.terminal {
            return Err(code);
        }
        let error = path
            .err()
            .filter(|code| *code != FaultCode::PathUnselected)
            .or_else(|| {
                self.until
                    .filter(|until| now >= *until)
                    .map(|_| FaultCode::PathUnselected)
            });
        if let Some(code) = error {
            self.terminal = Some(code);
            return Err(code);
        }
        match path {
            Ok(p) => {
                self.until = None;
                Ok(Some(p))
            }
            Err(_) => {
                self.until.get_or_insert(now.saturating_add(Duration::from_secs(3)));
                Ok(None)
            }
        }
    }
}

/// A snapshot is current only if no queued transition follows the read.
/// A close can invalidate the selected path without emitting a new Selected.
/// Do not decide from a replacement event either: sample the live path again.
fn confirmed<T>(
    mut snapshot: impl FnMut() -> Result<T, FaultCode>,
    mut changed: impl FnMut() -> Result<bool, FaultCode>,
) -> Result<T, FaultCode> {
    for _ in 0..=32 {
        let value = snapshot()?;
        if !changed()? {
            return Ok(value);
        }
    }
    Err(FaultCode::ConnectionEnded)
}

#[cfg(test)]
#[test]
fn consumed_close_requires_a_new_snapshot_but_only_the_selected_close_removes_eligibility() {
    use std::cell::Cell;
    for closed in [1, 2] {
        let selected = Cell::new(Some(1));
        let mut pending = Some(closed);
        let verdict = confirmed(
            || Ok(selected.get()),
            || {
                let Some(id) = pending.take() else {
                    return Ok(false);
                };
                if selected.get() == Some(id) {
                    selected.set(None);
                }
                Ok(true)
            },
        );
        assert_eq!(verdict, Ok(if closed == 1 { None } else { Some(1) }));
    }
    assert_eq!(confirmed(|| Ok(1), || Ok(true)), Err(FaultCode::ConnectionEnded));
}

/// Pure in-memory cache of the host's local interface snapshot and the on-link
/// classification for the currently selected remote IP. `observe_locked` only
/// reads this cache; OS interface enumeration runs off-lock in the monitor task.
#[derive(Default)]
struct OnLinkCache {
    interfaces: Arc<[path::LocalInterface]>,
    last_ip: Option<IpAddr>,
    cached: Option<(IpAddr, bool)>,
    selection_gen: u64,
}
impl OnLinkCache {
    fn set_interfaces(&mut self, interfaces: Vec<path::LocalInterface>) {
        self.interfaces = Arc::from(interfaces);
        self.cached = None;
    }
    fn note_selected_event(&mut self) {
        self.cached = None;
        self.selection_gen = self.selection_gen.wrapping_add(1);
    }
    fn note_unselected(&mut self) {
        self.cached = None;
        if self.last_ip.take().is_some() {
            self.selection_gen = self.selection_gen.wrapping_add(1);
        }
    }
    fn note_addr(&mut self, addr: &TransportAddr) {
        let remote_ip = match addr {
            TransportAddr::Ip(a) => Some(a.ip()),
            _ => None,
        };
        if self.last_ip != remote_ip {
            self.last_ip = remote_ip;
            self.cached = None;
            self.selection_gen = self.selection_gen.wrapping_add(1);
        }
    }
    fn check(&mut self, ip: IpAddr, eval: impl FnOnce(IpAddr, &[path::LocalInterface]) -> bool) -> bool {
        if let Some((cached_ip, cached)) = self.cached {
            if cached_ip == ip {
                return cached;
            }
        }
        let local = eval(ip, &self.interfaces);
        self.cached = Some((ip, local));
        local
    }
}

#[cfg(test)]
#[test]
fn on_link_cache_hits_same_ip_and_clears_on_snapshot_selected_absence_and_ip_change() {
    use std::cell::Cell;

    let mut cache = OnLinkCache::default();
    let ip_a: IpAddr = "2408:8207:1980:abcd::20".parse().unwrap();
    let ip_b: IpAddr = "2408:8207:1980:ffff::20".parse().unwrap();
    let addr_a = TransportAddr::Ip(std::net::SocketAddr::new(ip_a, 4433));
    let addr_b = TransportAddr::Ip(std::net::SocketAddr::new(ip_b, 4433));
    let relay = TransportAddr::Relay("https://aps1-1.relay.n0.iroh.link./".parse().unwrap());
    let evals = Cell::new(0usize);
    let eval = |ip: IpAddr, ifaces: &[path::LocalInterface]| {
        evals.set(evals.get() + 1);
        path::is_on_link(ip, ifaces)
    };

    // Initial global IP advances selection_gen; repeated reads hit the cache.
    cache.note_addr(&addr_a);
    let gen1 = cache.selection_gen;
    assert_eq!(gen1, 1);
    assert!(!cache.check(ip_a, eval));
    assert!(!cache.check(ip_a, eval));
    assert_eq!(evals.get(), 1);

    // Installing a fresh interface snapshot clears the cached verdict without bumping selection_gen.
    cache.set_interfaces(vec![path::LocalInterface {
        name: "en0".into(),
        addr: "2408:8207:1980:abcd::10".parse().unwrap(),
        prefix_len: 64,
        up: true,
        running: true,
        loopback: false,
        point_to_point: false,
    }]);
    assert_eq!(cache.selection_gen, gen1);
    assert!(cache.check(ip_a, eval));
    assert!(cache.check(ip_a, eval));
    assert_eq!(evals.get(), 2);

    // PathEvent::Selected clears the cached verdict and advances selection_gen.
    cache.note_selected_event();
    assert_eq!(cache.selection_gen, gen1 + 1);
    assert!(cache.check(ip_a, eval));
    assert_eq!(evals.get(), 3);

    // Path absence clears the cached verdict and advances selection_gen.
    let gen_before_absence = cache.selection_gen;
    cache.note_unselected();
    assert_eq!(cache.selection_gen, gen_before_absence + 1);
    cache.note_addr(&addr_a);
    assert_eq!(cache.selection_gen, gen_before_absence + 2);
    assert!(cache.check(ip_a, eval));
    assert_eq!(evals.get(), 4);

    // Switching through Relay and back to ip_a clears the cache and advances selection_gen.
    let gen_before_relay = cache.selection_gen;
    cache.note_addr(&relay);
    assert_eq!(cache.selection_gen, gen_before_relay + 1);
    cache.note_addr(&addr_a);
    assert_eq!(cache.selection_gen, gen_before_relay + 2);
    assert!(cache.check(ip_a, eval));
    assert_eq!(evals.get(), 5);

    // Switching to another IP clears the cache and advances selection_gen.
    let gen_before_ip_b = cache.selection_gen;
    cache.note_addr(&addr_b);
    assert_eq!(cache.selection_gen, gen_before_ip_b + 1);
    assert!(!cache.check(ip_b, eval));
    assert_eq!(evals.get(), 6);
}

struct Observation {
    events: PathEventStream,
    state: Reselection,
    on_link: OnLinkCache,
    #[cfg(test)]
    fixture_snapshot: Option<Option<TransportAddr>>,
}

pub(super) struct Link {
    pub conn: Connection,
    #[cfg(test)]
    pub(super) fixture_endpoint: Endpoint,
    pub offer: Offer,
    pub plan: Selection,
    commits: Mutex<Commits>,
    observation: Mutex<Observation>,
    recovered: tokio::sync::watch::Sender<()>,
    /// Last published permitted path, retained solely to attribute withdrawal.
    accepted: Mutex<Option<SelectedPath>>,
    pub(super) clock: Clock,
    deadline: tokio::sync::watch::Sender<Duration>,
}
impl Drop for Link {
    fn drop(&mut self) {
        self.retire()
    }
}
impl Link {
    pub(super) fn retire(&self) {
        let mut observation = self.observation.lock().unwrap();
        observation.state.terminal.get_or_insert(FaultCode::Superseded);
        self.deadline.send_replace(Duration::ZERO);
        drop(observation);
        self.conn.close(0u32.into(), b"retired")
    }
    pub(super) fn remaining(&self) -> Duration {
        self.deadline.borrow().saturating_sub(self.clock.now())
    }
    pub(super) fn deadlines(&self) -> tokio::sync::watch::Receiver<Duration> {
        self.deadline.subscribe()
    }
    pub(super) fn renew(&self, next: &Offer) -> bool {
        let mut observation = self.observation.lock().unwrap();
        if self.offer.id != next.id
            || self.offer.generation != next.generation
            || self.offer.relay != next.relay
            || self.offer.candidates != next.candidates
            || self.clock.now() >= next.until
            || self.observe_locked(&mut observation).is_err()
        {
            return false;
        }
        self.deadline.send_replace(next.until);
        true
    }
    pub(super) fn commit_stream(self: &Arc<Self>) -> Option<Committed> {
        let mut c = self.commits.lock().unwrap();
        if c.retired || !self.usable() {
            return None;
        }
        c.live += 1;
        Some(Committed(self.clone()))
    }
    pub(super) fn claim_loss(&self) -> bool {
        let mut c = self.commits.lock().unwrap();
        let closed = !c.retired && (c.live > 0 || c.lost);
        c.retired = true;
        closed
    }
    pub(super) fn has_stream(&self) -> bool {
        self.commits.lock().unwrap().live > 0
    }
    pub(super) fn retainable(&self) -> bool {
        self.path_state().is_ok()
    }
    pub(super) fn usable(&self) -> bool {
        self.selected_path().is_some()
    }
    pub(super) fn recovered(&self) -> tokio::sync::watch::Receiver<()> {
        self.recovered.subscribe()
    }
    pub(super) fn path_state(&self) -> Result<Option<SelectedPath>, FaultCode> {
        self.authorized_path().map(|p| p.map(|(_, path)| path))
    }
    pub(super) fn authorized_path(&self) -> Result<Option<(TransportAddr, SelectedPath)>, FaultCode> {
        self.observe_locked(&mut self.observation.lock().unwrap())
            .map(|observed| observed.map(|(addr, path, _)| (addr, path)))
    }
    pub(super) fn monitor_path(&self) -> Result<Option<(TransportAddr, SelectedPath, u64)>, FaultCode> {
        self.observe_locked(&mut self.observation.lock().unwrap())
    }
    /// Installs a freshly enumerated host interface snapshot taken off-lock by
    /// the monitor task and invalidates the cached classification so the next
    /// observation reflects it.
    pub(super) fn set_interfaces(&self, interfaces: Vec<path::LocalInterface>) {
        self.observation.lock().unwrap().on_link.set_interfaces(interfaces);
    }
    #[cfg(test)]
    pub(super) fn fixture_snapshot(&self, path: Option<TransportAddr>) {
        let mut observation = self.observation.lock().unwrap();
        observation.fixture_snapshot = Some(path);
        observation.on_link.note_selected_event();
    }
    fn observe_locked(
        &self,
        observation: &mut Observation,
    ) -> Result<Option<(TransportAddr, SelectedPath, u64)>, FaultCode> {
        if let Some(code) = observation.state.terminal {
            return Err(code);
        }
        let state = &mut observation.state;
        let events = &mut observation.events;
        let on_link = RefCell::new(&mut observation.on_link);
        let mut was_held = state.until.is_some();
        let confirmed = confirmed(
            || {
                let observed_at = self.clock.now();
                let addr = self
                    .conn
                    .paths()
                    .iter()
                    .find(|p| p.is_selected())
                    .map(|p| p.remote_addr().clone());
                #[cfg(test)]
                let addr = observation.fixture_snapshot.clone().unwrap_or(addr);
                let Some(addr) = addr else {
                    on_link.borrow_mut().note_unselected();
                    // Remember the first empty read even if more events follow. Only
                    // the final confirmed positive can end an existing hold.
                    let _ = state.observe(observed_at, Err(FaultCode::PathUnselected))?;
                    was_held = true;
                    return Ok(None);
                };
                on_link.borrow_mut().note_addr(&addr);
                match self.offer.judge(self.conn.remote_id(), [(true, addr.clone())], |ip| {
                    on_link.borrow_mut().check(ip, path::is_on_link)
                }) {
                    Verdict::Accepted(path) => Ok(Some((addr, path, on_link.borrow().selection_gen))),
                    Verdict::Refused(class) => Err(FaultCode::refused(class)),
                    Verdict::Unselected => Err(FaultCode::ConnectionEnded), // not a complete observation
                }
            },
            || match tokio::task::unconstrained(events.next()).now_or_never() {
                None => Ok(false),
                Some(Some(PathEvent::Selected { remote_addr, .. })) => {
                    on_link.borrow_mut().note_selected_event();
                    // Acceptance vs refusal does not depend on local interfaces.
                    match self
                        .offer
                        .judge(self.conn.remote_id(), [(true, remote_addr)], |_| false)
                    {
                        Verdict::Refused(class) => Err(FaultCode::refused(class)),
                        _ => Ok(true),
                    }
                }
                Some(Some(PathEvent::Lagged { .. })) | Some(None) => Err(FaultCode::ConnectionEnded),
                Some(Some(_)) => Ok(true),
            },
        );
        let now = self.clock.now();
        let seen = match &confirmed {
            Err(code) => Err(*code),
            _ if now >= *self.deadline.borrow() => Err(FaultCode::Expired),
            _ if self.conn.close_reason().is_some() => Err(FaultCode::ConnectionEnded),
            Ok(Some((_, path, _))) => Ok(*path),
            Ok(None) => Err(FaultCode::PathUnselected),
        };
        let outcome = state.observe(now, seen)?;
        if was_held && outcome.is_some() {
            self.recovered.send_replace(());
        }
        confirmed
    }
    pub(super) fn selected_path(&self) -> Option<SelectedPath> {
        self.path_state().ok().flatten()
    }
    /// Only the publication and then the link's monitor call this, so the
    /// paths are remembered in the order they were observed. Any other
    /// read of the paths is of a snapshot that may be older than the
    /// monitor's, and remembers nothing.
    pub(super) fn remember(&self, path: SelectedPath) {
        *self.accepted.lock().unwrap() = Some(path);
    }
    /// The kind of path this link was last on, whether or not it still is.
    pub(super) fn last_path(&self) -> Option<SelectedPath> {
        *self.accepted.lock().unwrap()
    }
    pub(super) fn check_path(&self, stage: Stage) -> Result<(), Fault> {
        self.path_state()
            .and_then(|p| p.ok_or(FaultCode::PathUnselected))
            .map(|_| ())
            .map_err(|code| Fault(stage, code))
    }
    #[cfg(test)]
    pub(super) async fn dial(ep: &Endpoint, offer: Offer, host: &Authority, clock: Clock) -> Option<Arc<Self>> {
        Self::dial_detailed(ep, offer, host, clock, None).await.ok()
    }
    pub(super) async fn dial_detailed(
        ep: &Endpoint,
        offer: Offer,
        host: &Authority,
        clock: Clock,
        lan: Option<iroh::EndpointAddr>,
    ) -> Result<Arc<Self>, Timed> {
        let lan_only = lan.is_some();
        let addr = lan.unwrap_or_else(|| offer.bootstrap());
        let begun = clock.now();
        let remaining = offer.until.saturating_sub(begun);
        if remaining.is_zero() {
            return Err(Timed(Fault(Stage::Dial, FaultCode::Expired), Duration::ZERO));
        }
        let until = Instant::now() + remaining.min(Duration::from_secs(5));
        let conn = match timeout_at(until, ep.connect(addr, ALPN)).await {
            Ok(Ok(conn)) => conn,
            failed => {
                let code = if failed.is_err() {
                    FaultCode::Timeout
                } else {
                    FaultCode::Other
                };
                return Err(Timed(Fault(Stage::Dial, code), clock.now().saturating_sub(begun)));
            }
        };
        let events = conn.path_events();
        let link = Arc::new(Self {
            clock,
            deadline: tokio::sync::watch::channel(offer.until).0,
            conn,
            #[cfg(test)]
            fixture_endpoint: ep.clone(),
            offer,
            plan: Selection::default(),
            commits: Mutex::default(),
            observation: Mutex::new(Observation {
                events,
                state: Reselection::default(),
                on_link: OnLinkCache::default(),
                #[cfg(test)]
                fixture_snapshot: None,
            }),
            recovered: tokio::sync::watch::channel(()).0,
            accepted: Mutex::default(),
        });
        if lan_only {
            // The relay may finish its transport handshake first. Wait for a
            // selected LAN path before opening even the health CONNECT.
            let ready = timeout_at(until, async {
                let mut paths = link.conn.paths_stream();
                while !matches!(link.selected_path(), Some(SelectedPath::Lan(_))) {
                    if paths.next().await.is_none() || link.conn.close_reason().is_some() {
                        return false;
                    }
                }
                true
            })
            .await;
            if !matches!(ready, Ok(true)) {
                return Err(Timed(
                    Fault(Stage::Dial, FaultCode::PathUnselected),
                    link.clock.now().saturating_sub(begun),
                ));
            }
        }
        let mut at = Step {
            stage: Stage::Open,
            since: link.clock.now(),
        };
        let fault = match timeout_at(until, link.open_stage(host, &mut at)).await {
            Ok(Ok(_probe)) => return Ok(link),
            Ok(Err(fault)) => fault,
            Err(_) => Fault(at.stage, FaultCode::Timeout),
        };
        Err(Timed(fault, link.clock.now().saturating_sub(at.since)))
    }
    pub(super) async fn open(self: &Arc<Self>, host: &Authority) -> Option<Stream> {
        self.open_detailed(host).await.ok()
    }
    pub(super) async fn open_detailed(self: &Arc<Self>, host: &Authority) -> Result<Stream, Fault> {
        let mut at = Step {
            stage: Stage::Open,
            since: self.clock.now(),
        };
        self.open_stage(host, &mut at).await
    }
    async fn open_stage(self: &Arc<Self>, host: &Authority, at: &mut Step) -> Result<Stream, Fault> {
        let stage = &mut at.stage;
        self.check_path(*stage)?;
        let (mut send, mut recv) = self
            .conn
            .open_bi()
            .await
            .map_err(|_| Fault(*stage, FaultCode::ConnectionEnded))?;
        self.check_path(*stage)?;
        *stage = Stage::Connect;
        at.since = self.clock.now();
        // AVDT1 is private to sidecar→ingress. Never include browser proxy
        // headers, a local admission token or any application-layer credentials.
        send.write_all(&host.direct_head())
            .await
            .map_err(|_| Fault(*stage, FaultCode::Other))?;
        let mut head = Vec::with_capacity(128);
        loop {
            let mut buf = [0; 512];
            let n = recv
                .read(&mut buf)
                .await
                .map_err(|_| Fault(*stage, FaultCode::Other))?
                .ok_or(Fault(*stage, FaultCode::ClosedByPeer))?;
            if n == 0 {
                return Err(Fault(*stage, FaultCode::ClosedByPeer));
            }
            head.extend_from_slice(&buf[..n]);
            if let Some(end) = head.windows(4).position(|s| s == b"\r\n\r\n") {
                // The browser has not sent ClientHello yet; unsolicited bytes
                // after the answer are not a valid TLS server response.
                if end > 4096 || end + 4 != head.len() {
                    return Err(Fault(*stage, FaultCode::InvalidHead));
                }
                self.check_path(*stage)?;
                let line = head.split(|b| *b == b'\r').next().unwrap_or_default();
                if line != b"HTTP/1.1 200" && !line.starts_with(b"HTTP/1.1 200 ") {
                    return Err(Fault(*stage, FaultCode::Status));
                }
                return Ok(Box::new(AdmittedStream {
                    inner: tokio::io::join(recv, send),
                    link: self.clone(),
                    retry: [None, None],
                }));
            }
            if head.len() > 4099 {
                return Err(Fault(*stage, FaultCode::InvalidHead));
            }
        }
    }
}
