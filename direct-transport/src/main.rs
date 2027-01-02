mod admission;
mod handshake_limit;
mod path_report;

use admission::Admissions;
use handshake_limit::{ExpectedCopies, HandshakeLimit, HandshakePermit};
use std::{net::SocketAddr, sync::Arc, time::Duration};

use iroh::{
    Endpoint, EndpointAddr, NetReportConfig, RelayMap, RelayMode, RelayUrl, Watcher,
    endpoint::{Incoming, IncomingAddr, PortmapperConfig, QuicTransportConfig, VarInt, presets},
};
use serde::{Deserialize, Serialize};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader},
    net::TcpStream,
    sync::{Mutex, Semaphore, watch},
    task::JoinSet,
    time::{self, Instant},
};

const ALPN: &str = "avibe-direct/1";
const MAX_CONTROL_LINE: usize = 4096;
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
const NO_STREAM_TIMEOUT: Duration = Duration::from_secs(5 * 60);
const TRANSPORT_IDLE_TIMEOUT_MS: u32 = 6_000;
const TRANSPORT_KEEP_ALIVE: Duration = Duration::from_millis(1_500);
const IO_TIMEOUT: Duration = Duration::from_secs(2);

fn close_code() -> VarInt {
    VarInt::from_u32(1)
}

#[derive(Clone)]
struct StopSignal(watch::Sender<bool>);

impl StopSignal {
    fn new() -> Self {
        Self(watch::channel(false).0)
    }
    fn stop(&self) {
        self.0.send_replace(true);
    }
    async fn wait(&self) {
        let mut receiver = self.0.subscribe();
        let _ = receiver.wait_for(|stopped| *stopped).await;
    }
}

#[derive(Debug, Clone, Copy)]
struct SidecarError(&'static str);
// PROBE ONLY, never merged: lines on stderr only when the probe's driver asks for them.
macro_rules! probe_line {
    ($($arg:tt)*) => {
        if std::env::var_os("AVIBE_PROBE_LINES").is_some() {
            eprintln!($($arg)*);
        }
    };
}

type Result<T> = std::result::Result<T, SidecarError>;

#[derive(Deserialize)]
#[serde(tag = "type", deny_unknown_fields)]
enum Command {
    #[serde(rename = "start")]
    Start {
        protocol: u32,
        alpn: String,
        stream_addr: String,
        token: String,
        max_connections: u32,
        max_streams_per_connection: u32,
        relay: Option<RelayOffer>,
    },
    #[serde(rename = "observe_paths_v1")]
    ObservePaths,
    #[serde(rename = "observe_paths_v2")]
    ObserveDevicePaths,
    #[serde(rename = "admission")]
    Admission {
        endpoint_id: String,
        ttl_seconds: u64,
        #[serde(default)]
        epoch: u64,
    },
    #[serde(rename = "stop")]
    Stop,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RelayOffer {
    policy: TrialPolicy,
}

#[derive(Deserialize)]
enum TrialPolicy {
    #[serde(rename = "public-trial-v1")]
    PublicTrialV1,
}

impl RelayOffer {
    fn map(self) -> RelayMap {
        match self.policy {
            TrialPolicy::PublicTrialV1 => iroh::defaults::prod::default_relay_map(),
        }
    }
}

struct StartConfig {
    relay: Option<RelayMap>,
    stream_addr: SocketAddr,
    token: String,
    max_connections: u32,
    max_streams_per_connection: u32,
}

#[derive(Serialize)]
#[serde(tag = "type")]
enum Message<'a> {
    #[serde(rename = "path_report")]
    PathReport {
        #[serde(flatten)]
        report: path_report::Report,
    },
    #[serde(rename = "ready")]
    Ready {
        path_reports_v1: bool,
        path_reports_v2: bool,
        protocol: u32,
        endpoint_id: String,
        addresses: Vec<String>,
    },
    #[serde(rename = "addresses")]
    Addresses { addresses: Vec<String> },
    #[serde(rename = "relay_status")]
    RelayStatus { url: Option<&'a str> },
    #[serde(rename = "peer_closed")]
    PeerClosed {
        endpoint_id: &'a str,
        reason: &'static str,
    },
    #[serde(rename = "fatal")]
    Fatal { error: &'static str },
}

#[derive(Clone)]
struct Control {
    observe: Arc<std::sync::atomic::AtomicU8>,
    stdout: Arc<Mutex<tokio::io::Stdout>>,
    admissions: Admissions,
    stop: StopSignal,
    failure: Arc<Mutex<Option<SidecarError>>>,
}

impl Control {
    fn new() -> Self {
        Self {
            observe: Default::default(),
            stdout: Arc::new(Mutex::new(tokio::io::stdout())),
            admissions: Admissions::new(),
            stop: StopSignal::new(),
            failure: Arc::new(Mutex::new(None)),
        }
    }

    async fn emit(&self, value: &Message<'_>) -> Result<()> {
        let mut line =
            serde_json::to_vec(value).map_err(|_| SidecarError("output_encode_failed"))?;
        line.push(b'\n');
        if line.len() > MAX_CONTROL_LINE {
            return Err(SidecarError("output_line_too_large"));
        }
        time::timeout(IO_TIMEOUT, async {
            let mut stdout = self.stdout.lock().await;
            stdout
                .write_all(&line)
                .await
                .map_err(|_| SidecarError("stdout_failed"))?;
            stdout
                .flush()
                .await
                .map_err(|_| SidecarError("stdout_failed"))
        })
        .await
        .map_err(|_| SidecarError("stdout_timeout"))?
    }

    async fn fail(&self, error: SidecarError) {
        self.failure.lock().await.get_or_insert(error);
        self.stop.stop();
    }

    async fn fatal(&self, error: SidecarError) {
        // End networking even if the instance has stopped reading stdout.
        self.fail(error).await;
        let _ = self.emit(&Message::Fatal { error: error.0 }).await;
    }

    async fn peer_closed(&self, endpoint_id: &str, reason: &'static str) {
        if let Err(error) = self
            .emit(&Message::PeerClosed {
                endpoint_id,
                reason,
            })
            .await
        {
            self.fail(error).await;
        }
    }
}

fn valid_endpoint_id(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn parse_start(command: Command) -> Result<StartConfig> {
    let Command::Start {
        protocol,
        alpn,
        stream_addr,
        token,
        max_connections,
        max_streams_per_connection,
        relay,
    } = command
    else {
        return Err(SidecarError("start_required"));
    };
    if protocol != 1 || alpn != ALPN {
        return Err(SidecarError("invalid_start"));
    }
    let stream_addr = stream_addr
        .parse::<SocketAddr>()
        .map_err(|_| SidecarError("invalid_stream_addr"))?;
    if !stream_addr.ip().is_loopback() || stream_addr.port() == 0 {
        return Err(SidecarError("invalid_stream_addr"));
    }
    if token.len() != 64 || !token.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(SidecarError("invalid_token"));
    }
    if !(1..=64).contains(&max_connections) || !(1..=64).contains(&max_streams_per_connection) {
        return Err(SidecarError("invalid_limits"));
    }
    Ok(StartConfig {
        relay: relay.map(RelayOffer::map),
        stream_addr,
        token: token.to_ascii_lowercase(),
        max_connections,
        max_streams_per_connection,
    })
}

async fn read_command<R: AsyncRead + Unpin>(reader: &mut R) -> Result<Option<Command>> {
    // The cap includes LF. Never use unbounded read_line/lines on this boundary.
    let mut line = Vec::with_capacity(MAX_CONTROL_LINE);
    for _ in 0..MAX_CONTROL_LINE {
        let byte = match reader.read_u8().await {
            Ok(byte) => byte,
            Err(error) if error.kind() == std::io::ErrorKind::UnexpectedEof => {
                return if line.is_empty() {
                    Ok(None)
                } else {
                    Err(SidecarError("control_unterminated"))
                };
            }
            Err(_) => return Err(SidecarError("control_read_failed")),
        };
        if byte == b'\n' {
            return serde_json::from_slice(&line)
                .map(Some)
                .map_err(|_| SidecarError("control_invalid_json"));
        }
        line.push(byte);
    }
    Err(SidecarError("control_line_too_large"))
}

async fn run_control_reader<R: AsyncRead + Unpin>(mut reader: R, control: Control) {
    loop {
        match read_command(&mut reader).await {
            Ok(Some(Command::Admission {
                endpoint_id,
                ttl_seconds,
                epoch,
            })) => {
                if !valid_endpoint_id(&endpoint_id) {
                    control.fail(SidecarError("invalid_endpoint_id")).await;
                    return;
                }
                control.admissions.update(endpoint_id, ttl_seconds, epoch);
            }
            Ok(Some(Command::ObservePaths)) => control
                .observe
                .store(1, std::sync::atomic::Ordering::Relaxed),
            Ok(Some(Command::ObserveDevicePaths)) => control
                .observe
                .store(2, std::sync::atomic::Ordering::Relaxed),
            Ok(None) | Ok(Some(Command::Stop)) => {
                control.stop.stop();
                return;
            }
            Ok(Some(Command::Start { .. })) => {
                control.fail(SidecarError("start_must_be_first")).await;
                return;
            }
            Err(error) => {
                control.fail(error).await;
                return;
            }
        }
    }
}

fn endpoint_addresses(address: &EndpointAddr) -> Vec<String> {
    address.ip_addrs().map(ToString::to_string).collect()
}

async fn watch_addresses<W: Watcher<Value = EndpointAddr> + Send + 'static>(
    mut watcher: W,
    mut previous: EndpointAddr,
    control: Control,
) {
    loop {
        tokio::select! {
            _ = control.stop.wait() => return,
            updated = watcher.updated() => {
                let Ok(address) = updated else {
                    control.fail(SidecarError("address_watcher_closed")).await;
                    return;
                };
                if address == previous { continue; }
                previous = address.clone();
                if let Err(error) = control.emit(&Message::Addresses { addresses: endpoint_addresses(&address) }).await {
                    control.fail(error).await;
                    return;
                }
            }
        }
    }
}

async fn copy_half<R: AsyncRead + Unpin, W: AsyncWrite + Unpin>(
    reader: &mut R,
    writer: &mut W,
) -> Result<()> {
    // Tokio copy has a fixed 8 KiB buffer and awaits the destination's capacity.
    tokio::io::copy(reader, writer)
        .await
        .map_err(|_| SidecarError("stream_copy_failed"))?;
    writer
        .shutdown()
        .await
        .map_err(|_| SidecarError("stream_copy_failed"))
}

fn reset_stream(send: &mut iroh::endpoint::SendStream, recv: &mut iroh::endpoint::RecvStream) {
    let _ = send.reset(close_code());
    let _ = recv.stop(close_code());
}

async fn forward_stream(
    mut send: iroh::endpoint::SendStream,
    mut recv: iroh::endpoint::RecvStream,
    config: Arc<StartConfig>,
    endpoint_id: String,
    _permit: tokio::sync::OwnedSemaphorePermit,
) -> Result<()> {
    let mut tcp = match time::timeout(IO_TIMEOUT, TcpStream::connect(config.stream_addr)).await {
        Ok(Ok(tcp)) => tcp,
        _ => {
            reset_stream(&mut send, &mut recv);
            return Err(SidecarError("stream_connect_failed"));
        }
    };
    let header = format!("AVDT1 {} {endpoint_id}\n", config.token);
    if !matches!(
        time::timeout(IO_TIMEOUT, tcp.write_all(header.as_bytes())).await,
        Ok(Ok(()))
    ) {
        reset_stream(&mut send, &mut recv);
        let _ = tcp.set_zero_linger();
        return Err(SidecarError("stream_write_failed"));
    }
    let result = {
        let (mut tcp_reader, mut tcp_writer) = tcp.split();
        tokio::try_join!(
            copy_half(&mut recv, &mut tcp_writer),
            copy_half(&mut tcp_reader, &mut send)
        )
        .map(|_| ())
    };
    if result.is_err() {
        // SendStream's Drop implicitly finishes; preserve errors as resets instead.
        reset_stream(&mut send, &mut recv);
        let _ = tcp.set_zero_linger();
    }
    result
}

async fn handle_connection(
    incoming: Incoming,
    handshake_permit: HandshakePermit,
    control: Control,
    reports: tokio::sync::mpsc::Sender<path_report::Queued>,
    _connection_permit: tokio::sync::OwnedSemaphorePermit,
    config: Arc<StartConfig>,
    by_address: Option<ExpectedCopies>,
) {
    let probe_started = Instant::now();
    let connection = match time::timeout(HANDSHAKE_TIMEOUT, incoming).await {
        Ok(Ok(connection)) => connection,
        _ => {
            probe_line!("PROBE hs_unfinished after_ms={}", probe_started.elapsed().as_millis());
            return;
        }
    };
    probe_line!("PROBE hs_done after_ms={}", probe_started.elapsed().as_millis());
    drop(handshake_permit);
    let endpoint_id = connection.remote_id().to_string();
    let Some(epoch) = control.admissions.connection_epoch(&connection) else {
        connection.close(close_code(), b"admission ended");
        control.peer_closed(&endpoint_id, "admission_ended").await;
        return;
    };
    if let Some(expected_copies) = by_address {
        expected_copies.note(*connection.remote_id().as_bytes());
    }
    connection.set_max_concurrent_bi_streams(VarInt::from_u32(config.max_streams_per_connection));
    let stream_permits = Arc::new(Semaphore::new(config.max_streams_per_connection as usize));
    let mut stream_tasks = JoinSet::new();
    let no_stream = time::sleep(NO_STREAM_TIMEOUT);
    tokio::pin!(no_stream);
    let mode = control.observe.load(std::sync::atomic::Ordering::Relaxed);
    let mut output = path_report::Output::default();
    let mut observer =
        (mode != 0).then(|| path_report::Observer::new(&connection, (mode == 2).then_some(epoch)));
    let mut changed = false;
    let mut last_report = Instant::now();
    if let Some(obs) = &mut observer {
        obs.report(&connection, "open", &reports, &mut output);
    }
    let mut reason = "connection_closed";
    loop {
        tokio::select! {
            _ = control.stop.wait() => { reason = "stopped"; break; }
            _ = &mut no_stream, if stream_tasks.is_empty() => { reason = "idle_timeout"; break; }
            event = async { match &mut observer { Some(obs) => obs.next().await, None => std::future::pending().await } } => {
                if let Some(event) = event {
                    let obs = observer.as_mut().unwrap();
                    obs.update(event);
                    changed = true;
                } else { break; }
            }
            _ = time::sleep_until(last_report + Duration::from_secs(if changed { 1 } else { 5 })),
                if observer.is_some() && (changed || mode == 2) => {
                if let Some(obs) = &mut observer { obs.report(&connection, "change", &reports, &mut output); }
                changed = false;
                last_report = Instant::now();
            }
            incoming_stream = connection.accept_bi() => {
                let Ok((mut send, mut recv)) = incoming_stream else { break; };
                if control.admissions.connection_epoch(&connection).is_none() {
                    reset_stream(&mut send, &mut recv);
                    reason = "admission_ended";
                    break;
                }
                let Ok(permit) = stream_permits.clone().try_acquire_owned() else {
                    reset_stream(&mut send, &mut recv);
                    continue;
                };
                let config = Arc::clone(&config);
                let peer = endpoint_id.clone();
                stream_tasks.spawn(async move { let _ = forward_stream(send, recv, config, peer, permit).await; });
            }
            _ = stream_tasks.join_next(), if !stream_tasks.is_empty() => {
                if stream_tasks.is_empty() { no_stream.as_mut().reset(Instant::now() + NO_STREAM_TIMEOUT); }
            }
        }
    }
    if reason == "connection_closed" && control.admissions.connection_epoch(&connection).is_none() {
        reason = "admission_ended";
    }
    connection.close(close_code(), reason.as_bytes());
    stream_tasks.abort_all();
    while stream_tasks.join_next().await.is_some() {}
    if let Some(obs) = observer {
        output.finish(obs.finish().await);
    }
    control.peer_closed(&endpoint_id, reason).await;
}

/// What the accept loop does with a connection's first packet.
#[derive(Debug, PartialEq, Eq)]
enum FirstPacket {
    /// Stateless: the sender is asked to come again with a token.
    Retry,
    /// No answer.
    Ignore,
    /// A handshake may start, accounted to this source (`None`: the relay's one budget).
    Handshake(Option<std::net::IpAddr>),
}

/// An IP source first shows with a stateless Retry that it can be reached where
/// its packet claims to come from; only then can it consume a source bucket or
/// hold a pending-handshake slot. A relay source has no such address to show:
/// the relay has checked the sender's key, and a packet is taken only from the
/// relay this sidecar was given and only for a key that is admitted now. So it
/// is not asked to come again, which would cost one more round trip through
/// the relay; every other relay source gets no answer at all. Neither does a
/// relay arrival while a copy of that key's first packet is expected, because
/// the key has just connected by an address (`ExpectedCopies`; an estimate,
/// which can also hold back a real dial for up to three seconds). The relay's
/// word for the sender is used for this choice and for accounting only: the
/// handshake itself proves the key.
fn first_packet(
    validated: bool,
    source: &IncomingAddr,
    relay: Option<&RelayMap>,
    admitted: impl Fn(&str) -> bool,
    copy_expected: impl Fn(&[u8; 32]) -> bool,
) -> FirstPacket {
    match source {
        IncomingAddr::Ip(_) if !validated => FirstPacket::Retry,
        IncomingAddr::Ip(source) => FirstPacket::Handshake(Some(source.ip())),
        IncomingAddr::Relay { url, endpoint_id }
            if relay.is_some_and(|map| map.contains(url)) && admitted(&endpoint_id.to_string()) =>
        {
            if copy_expected(endpoint_id.as_bytes()) {
                FirstPacket::Ignore
            } else {
                FirstPacket::Handshake(None)
            }
        }
        _ => FirstPacket::Ignore,
    }
}

fn endpoint_builder(relay: Option<&RelayMap>, admissions: Admissions) -> iroh::endpoint::Builder {
    let transport_config = QuicTransportConfig::builder()
        .max_concurrent_bidi_streams(VarInt::from_u32(0))
        .max_concurrent_uni_streams(VarInt::from_u32(0))
        .stream_receive_window(VarInt::from_u32(64 * 1024))
        .receive_window(VarInt::from_u32(4 * 1024 * 1024))
        .send_window(4 * 1024 * 1024)
        .datagram_receive_buffer_size(None)
        // Negotiate the idle timeout with an unmodified client. These are
        // failure-detection/tolerance settings, not the no-open-stream policy.
        .max_idle_timeout(Some(VarInt::from_u32(TRANSPORT_IDLE_TIMEOUT_MS).into()))
        .keep_alive_interval(TRANSPORT_KEEP_ALIVE)
        .default_path_keep_alive_interval(TRANSPORT_KEEP_ALIVE)
        // Stock iroh ignores values below eight: zero does NOT disable it.
        .send_observed_address_reports(false)
        .receive_observed_address_reports(false)
        .max_remote_nat_traversal_addresses(8)
        .build();
    let mut report = NetReportConfig::minimal();
    report.https_probes = relay.is_some();
    Endpoint::builder(presets::Minimal)
        .relay_mode(match relay {
            None => RelayMode::Disabled,
            Some(map) => RelayMode::Custom(map.clone()),
        })
        .net_report_config(report)
        .portmapper_config(PortmapperConfig::Disabled)
        .transport_config(transport_config)
        .hooks(admissions)
        .alpns(vec![ALPN.as_bytes().to_vec()])
}

async fn relay_updates(
    initial: Option<RelayUrl>,
    mut next: impl AsyncFnMut() -> Result<Option<RelayUrl>>,
    mut emit: impl AsyncFnMut(Option<RelayUrl>) -> Result<()>,
) -> Result<()> {
    let mut previous = None;
    let mut observed = initial;
    loop {
        if observed != previous {
            emit(observed.clone()).await?;
            previous = observed;
        }
        observed = next().await?;
    }
}

#[cfg(test)]
type TestRelay = (
    RelayMap,
    fn(iroh::endpoint::Builder) -> iroh::endpoint::Builder,
);

async fn run(control: &Control, #[cfg(test)] fixture: Option<TestRelay>) -> Result<()> {
    let mut stdin = BufReader::new(tokio::io::stdin());
    let first = read_command(&mut stdin)
        .await?
        .ok_or(SidecarError("start_required"))?;
    let config = parse_start(first)?;
    #[cfg(test)]
    let config = match (&fixture, config.relay.is_some()) {
        (Some((map, _)), true) => StartConfig {
            relay: Some(map.clone()),
            ..config
        },
        (Some(_), false) => return Err(SidecarError("trial_required")),
        (None, _) => config,
    };
    let config = Arc::new(config);
    let builder = endpoint_builder(config.relay.as_ref(), control.admissions.clone());
    #[cfg(test)]
    let builder = match fixture {
        Some((_, trust)) => trust(builder),
        None => builder,
    };
    let endpoint = builder
        .bind()
        .await
        .map_err(|_| SidecarError("endpoint_bind_failed"))?;

    let mut endpoint_watcher = endpoint.watch_addr();
    let ready_address = endpoint_watcher.get();
    if let Err(error) = control
        .emit(&Message::Ready {
            path_reports_v1: true,
            path_reports_v2: true,
            protocol: 1,
            endpoint_id: endpoint.id().to_string(),
            addresses: endpoint_addresses(&ready_address),
        })
        .await
    {
        let _ = time::timeout(IO_TIMEOUT, endpoint.close()).await;
        return Err(error);
    }
    // Endpoint readiness does not imply a connected home relay.
    let relay_events = async {
        let Some(map) = config.relay.clone() else {
            return std::future::pending::<()>().await;
        };
        let mut status = endpoint.home_relay_status().map(move |snapshot| {
            snapshot
                .iter()
                .filter(|r| r.is_connected() && map.contains(r.url()))
                .map(|r| r.url().clone())
                .min()
        });
        let updates = relay_updates(
            status.get(),
            async || {
                status
                    .updated()
                    .await
                    .map_err(|_| SidecarError("relay_watcher_closed"))
            },
            async |url| {
                control
                    .emit(&Message::RelayStatus {
                        url: url.as_ref().map(|url| url.as_str()),
                    })
                    .await
            },
        );
        if let Err(error) = updates.await {
            control.fail(error).await;
        }
    };
    tokio::pin!(relay_events);
    let address_task = tokio::spawn(watch_addresses(
        endpoint_watcher,
        ready_address,
        control.clone(),
    ));
    let admissions = control.admissions.clone();
    let expiry_stop = control.stop.clone();
    let expiry_task = tokio::spawn(async move { admissions.run_expiration(expiry_stop).await });
    let control_task = tokio::spawn(run_control_reader(stdin, control.clone()));
    let handshake_limit = HandshakeLimit::new();
    let expected_copies = ExpectedCopies::default();
    let connection_limit = Arc::new(Semaphore::new(config.max_connections as usize));
    let (report_tx, mut report_rx) = path_report::queue(config.max_connections as usize);
    let report_writer = tokio::spawn(async move {
        let mut sink = tokio::io::stderr();
        while let Some(queued) = report_rx.recv().await {
            let report = queued.take();
            let mut line =
                serde_json::to_vec(&Message::PathReport { report }).expect("numeric report");
            line.push(b'\n');
            if sink.write_all(&line).await.is_err() || sink.flush().await.is_err() {
                break;
            }
        }
    });
    let mut connection_tasks = JoinSet::new();
    loop {
        tokio::select! {
            biased;
            _ = control.stop.wait() => break,
            _ = &mut relay_events => break,
            // Drain finished tasks before more arrivals, so an inbound flood
            // cannot retain an unbounded backlog of completed JoinSet entries.
            _ = connection_tasks.join_next(), if !connection_tasks.is_empty() => {},
            incoming = endpoint.accept() => {
                let Some(incoming) = incoming else {
                    control.fail(SidecarError("endpoint_closed")).await;
                    break;
                };
                // PROBE ONLY, never merged: the answer of before, for the number of before.
                if std::env::var_os("AVIBE_PROBE_OLD_RETRY").is_some() && !incoming.remote_addr_validated() {
                    let _ = incoming.retry();
                    continue;
                }
                let source = match first_packet(
                    incoming.remote_addr_validated(),
                    &incoming.remote_addr(),
                    config.relay.as_ref(),
                    |id| control.admissions.contains(id),
                    |key| {
                        let taken = std::env::var_os("AVIBE_PROBE_NO_DEDUP").is_none() && expected_copies.take(key);
                        if taken { probe_line!("PROBE copy_unanswered"); }
                        taken
                    },
                ) {
                    FirstPacket::Retry => { let _ = incoming.retry(); continue; }
                    FirstPacket::Ignore => { incoming.ignore(); continue; }
                    FirstPacket::Handshake(source) => source,
                };
                let Ok(permit) = connection_limit.clone().try_acquire_owned() else { incoming.ignore(); continue; };
                let Some(handshake_permit) = handshake_limit.acquire_source(source) else {
                    probe_line!("PROBE hs_refused src={}", if source.is_none() { "relay" } else { "ip" });
                    incoming.ignore(); continue;
                };
                probe_line!("PROBE hs_start src={}", if source.is_none() { "relay" } else { "ip" });
                connection_tasks.spawn(handle_connection(incoming, handshake_permit, control.clone(), report_tx.clone(), permit, Arc::clone(&config), source.map(|_| expected_copies.clone())));
            }
        }
    }
    control.stop.stop();
    // Let each handler close QUIC before dropping its streams; only unresponsive
    // handlers are aborted, rather than turning truncated streams into FINs.
    let _ = time::timeout(IO_TIMEOUT, async {
        while connection_tasks.join_next().await.is_some() {}
    })
    .await;
    connection_tasks.abort_all();
    while connection_tasks.join_next().await.is_some() {}
    drop(report_tx);
    let mut writer = report_writer;
    if time::timeout(IO_TIMEOUT, &mut writer).await.is_err() {
        writer.abort();
    }
    let _ = time::timeout(IO_TIMEOUT, endpoint.close()).await;
    address_task.abort();
    expiry_task.abort();
    control_task.abort();
    let _ = address_task.await;
    let _ = expiry_task.await;
    let _ = control_task.await;
    match *control.failure.lock().await {
        Some(error) => Err(error),
        None => Ok(()),
    }
}

#[cfg(test)]
mod relay_tests {
    use super::*;

    #[tokio::test]
    async fn delivered_withdrawal_precedes_reconnect_to_same_relay() {
        let a: RelayUrl = "https://relay.invalid/".parse().unwrap();
        let mut delivered = [None, Some(a.clone())].into_iter();
        let mut emitted = Vec::new();
        let result = relay_updates(
            Some(a.clone()),
            async || delivered.next().ok_or(SidecarError("done")),
            async |url| {
                emitted.push(url);
                Ok(())
            },
        )
        .await;
        assert_eq!(result.unwrap_err().0, "done");
        assert_eq!(emitted, [Some(a.clone()), None, Some(a)]);
    }

    #[test]
    fn a_first_packet_is_retried_only_from_an_ip_source() {
        let ours: RelayUrl = "https://relay.invalid/".parse().unwrap();
        let other: RelayUrl = "https://other.invalid/".parse().unwrap();
        let map = RelayMap::from(ours.clone());
        let key = iroh::SecretKey::generate().public();
        let stranger = iroh::SecretKey::generate().public();
        let admitted = |id: &str| id == key.to_string();
        let nobody = |_: &[u8; 32]| false;
        let ip: SocketAddr = "192.0.2.7:4433".parse().unwrap();
        let by_relay = |url: &RelayUrl, endpoint_id| IncomingAddr::Relay {
            url: url.clone(),
            endpoint_id,
        };

        // The local way is as before: a Retry first, then the source's own budget.
        for relay in [None, Some(&map)] {
            assert_eq!(
                first_packet(false, &IncomingAddr::Ip(ip), relay, admitted, nobody),
                FirstPacket::Retry
            );
            assert_eq!(
                first_packet(true, &IncomingAddr::Ip(ip), relay, admitted, nobody),
                FirstPacket::Handshake(Some(ip.ip()))
            );
        }
        // An admitted key by the given relay starts its handshake at once, token or not.
        for validated in [false, true] {
            assert_eq!(
                first_packet(
                    validated,
                    &by_relay(&ours, key),
                    Some(&map),
                    admitted,
                    nobody
                ),
                FirstPacket::Handshake(None)
            );
            // A relay arrival that is taken for the copy of its dial by an address gets no answer.
            assert_eq!(
                first_packet(
                    validated,
                    &by_relay(&ours, key),
                    Some(&map),
                    admitted,
                    |id| id == key.as_bytes()
                ),
                FirstPacket::Ignore
            );
            assert_eq!(
                first_packet(
                    validated,
                    &by_relay(&ours, key),
                    Some(&map),
                    admitted,
                    |id| id == stranger.as_bytes()
                ),
                FirstPacket::Handshake(None)
            );
            // Every other relay source gets no answer: not even the Retry it got before.
            assert_eq!(
                first_packet(
                    validated,
                    &by_relay(&ours, stranger),
                    Some(&map),
                    admitted,
                    nobody
                ),
                FirstPacket::Ignore
            );
            assert_eq!(
                first_packet(
                    validated,
                    &by_relay(&other, key),
                    Some(&map),
                    admitted,
                    nobody
                ),
                FirstPacket::Ignore
            );
            assert_eq!(
                first_packet(validated, &by_relay(&ours, key), None, admitted, nobody),
                FirstPacket::Ignore
            );
        }
    }

    #[tokio::test]
    async fn only_the_pinned_trial_policy_selects_relays() {
        let offer: RelayOffer = serde_json::from_str(r#"{"policy":"public-trial-v1"}"#).unwrap();
        let map = offer.map();
        let dns_socket = tokio::net::UdpSocket::bind("127.0.0.1:0").await.unwrap();
        let endpoint = endpoint_builder(Some(&map), Admissions::new())
            .dns_resolver(iroh::dns::DnsResolver::with_nameserver(
                dns_socket.local_addr().unwrap(),
            ))
            .bind()
            .await
            .unwrap();
        assert!(endpoint.address_lookup().unwrap().is_empty());
        let urls: Vec<RelayUrl> = map.urls();
        assert_eq!(urls.len(), 4);
        for region in ["use1", "usw1", "euc1", "aps1"] {
            assert!(
                urls.iter()
                    .any(|url| url.as_str() == format!("https://{region}-1.relay.n0.iroh.link./"))
            );
        }
        for url in urls {
            assert!(endpoint.remove_relay(&url).await.is_some());
        }
        endpoint.close().await;
        for invalid in [
            r#"{"policy":"unknown"}"#,
            r#"{"url":"https://other.invalid"}"#,
            r#"{"policy":"public-trial-v1","url":"https://other.invalid"}"#,
        ] {
            assert!(serde_json::from_str::<RelayOffer>(invalid).is_err());
        }
    }
}

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() {
    let control = Control::new();
    let status = match run(
        &control,
        #[cfg(test)]
        None,
    )
    .await
    {
        Ok(()) => 0,
        Err(error) => {
            // Fatal is already reported on stdout. Stderr may be a full,
            // undrained diagnostics pipe; do not write to it on the exit path.
            control.fatal(error).await;
            1
        }
    };
    // Tokio stdio uses uncancellable blocking I/O. Explicit exit after bounded
    // endpoint cleanup prevents still-open stdin/stdout from hanging shutdown.
    std::process::exit(status);
}
