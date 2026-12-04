//! Cross-platform hosted desktop main-flow smoke (DSMOKE-001..004) in a real
//! Tauri WebView (WKWebView on macOS, WebView2 on Windows).
//!
//! Runs completely hermetic against local 127.0.0.1 loopback peers with
//! disposable directories, in-memory credentials (no OS keychain), hidden
//! window (no desktop focus theft), no clipboard access, no production network,
//! and no update installation.
//!
//! Each check prints one JSON line with its named ID (`DSMOKE-001`..`DSMOKE-004`
//! and `-neg` negative controls). Exit code is 0 iff all 8 checks pass.

use async_trait::async_trait;
use avibe_desktop_lib::instance_client::{self, NativeClientConfig};
use avibe_runtime_host::{
    download::{self, Length},
    instance_client::{
        account::Passkeys,
        coordinator::Coordinator,
        protocol::{AccountStatus, ClientAction, ClientError, ClientReply, ClientRequest, ClientState},
        storage::{ConnectionStore, Credentials},
        transport::{Epoch, Request, Response, Transport},
    },
    is_shell_ui_url,
    update::{self, Channel, Manifest},
    update_status::{UpdateStatusPhase, UpdateStatusRecord, UpdateStatusStore, UPDATE_STATUS_FILE},
    BootstrapPhase, BootstrapStatus, BootstrapTrigger, HttpHealthProbe, LaunchError, LoopbackOrigin,
    ResolvedRuntimeLauncher, RuntimeHost, RuntimeHostSettings, RuntimeLauncher, StatusSink,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    io::{Read, Write},
    net::{Ipv4Addr, TcpListener, TcpStream},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime},
};
use tauri::{
    utils::config::AppDirectoriesOverride, AppHandle, Emitter, Listener, Manager, Webview, WebviewUrl,
    WebviewWindowBuilder,
};
use tokio::sync::{broadcast, oneshot};
use url::Url;

const STATUS_EVENT: &str = "bootstrap-status";
const MAIN_WINDOW: &str = "main";
const SMOKE_EMAIL: &str = "smoke@example.test";
const SMOKE_VALID_CODE: &str = "246810";
const SMOKE_INVALID_CODE: &str = "000000";
const SMOKE_TOKEN: &str = "dsmoke-session-token-9b2f";
const SERVER_SECRET: &str = "dsmoke-server-only-secret-7a4e";

#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
const CURRENT_TARGET: &str = "aarch64-apple-darwin";
#[cfg(all(target_os = "macos", target_arch = "x86_64"))]
const CURRENT_TARGET: &str = "x86_64-apple-darwin";
#[cfg(all(target_os = "windows", target_arch = "x86_64"))]
const CURRENT_TARGET: &str = "x86_64-pc-windows-msvc";
#[cfg(not(any(
    all(target_os = "macos", target_arch = "aarch64"),
    all(target_os = "macos", target_arch = "x86_64"),
    all(target_os = "windows", target_arch = "x86_64")
)))]
const CURRENT_TARGET: &str = "unsupported";

const OTHER_TARGET: &str = if cfg!(windows) {
    "aarch64-apple-darwin"
} else {
    "x86_64-pc-windows-msvc"
};

struct NoopLauncher;
impl RuntimeLauncher for NoopLauncher {
    fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
        Err(LaunchError::ExecutableNotFound)
    }
}

#[derive(Default)]
struct MemoryCredentials {
    entries: Mutex<HashMap<String, Vec<u8>>>,
}

impl MemoryCredentials {
    fn count(&self) -> usize {
        self.entries.lock().expect("memory credentials").len()
    }
}

impl Credentials for MemoryCredentials {
    fn read(&self, id: &str) -> Result<Option<Vec<u8>>, ClientError> {
        Ok(self.entries.lock().expect("memory credentials").get(id).cloned())
    }
    fn write(&self, id: &str, bytes: &[u8]) -> Result<(), ClientError> {
        self.entries
            .lock()
            .expect("memory credentials")
            .insert(id.to_owned(), bytes.to_vec());
        Ok(())
    }
    fn erase(&self, id: &str) -> Result<(), ClientError> {
        self.entries.lock().expect("memory credentials").remove(id);
        Ok(())
    }
}

struct NoSystemPasskey;
#[async_trait]
impl Passkeys for NoSystemPasskey {
    async fn assert(&self, _: Value, _: Epoch) -> Result<Value, ClientError> {
        Err(ClientError::new("dsmoke_passkey_unavailable"))
    }
    fn supported(&self) -> bool {
        false
    }
}

struct LoopbackTransport {
    client: reqwest::Client,
    auth_base: Url,
    local_base: Url,
}

#[async_trait]
impl Transport for LoopbackTransport {
    async fn send(&self, request: Request) -> Result<Response, ClientError> {
        let target = match request.url.host_str() {
            Some("avibe.bot") | Some("provider.fixture.test") => self.auth_base.clone(),
            _ if request.url.origin() == self.local_base.origin() => self.local_base.clone(),
            _ => return Err(ClientError::new("dsmoke_egress_denied")),
        };
        assert_eq!(target.scheme(), "http");
        assert_eq!(target.host_str(), Some("127.0.0.1"));
        let mut url = target;
        url.set_path(request.url.path());
        url.set_query(request.url.query());
        let mut headers = request.headers;
        headers.insert(
            "Host",
            request.url[url::Position::BeforeHost..url::Position::AfterPort]
                .parse()
                .expect("host header"),
        );
        let mut call = self.client.request(request.method, url).headers(headers);
        if let Some(body) = request.body {
            call = call.json(&body);
        }
        let response = call.send().await?;
        Ok(Response {
            status: response.status().as_u16(),
            headers: response.headers().clone(),
            body: response.bytes().await?.to_vec(),
        })
    }
}

struct SmokeBootstrap {
    host: Arc<RuntimeHost>,
    latest: Arc<Mutex<Option<BootstrapStatus>>>,
    active_origin: Arc<Mutex<Option<LoopbackOrigin>>>,
    coordinator: Arc<Coordinator>,
}

struct SmokeSink {
    app: AppHandle,
    latest: Arc<Mutex<Option<BootstrapStatus>>>,
}

impl StatusSink for SmokeSink {
    fn publish(&self, status: BootstrapStatus) {
        *self.latest.lock().expect("bootstrap latest") = Some(status.clone());
        let _ = self.app.emit(STATUS_EVENT, &status);
    }
}

fn ensure_bootstrap_caller(window: &Webview) -> Result<(), String> {
    match window.url() {
        Ok(url)
            if window.label() == MAIN_WINDOW
                && is_shell_ui_url(&url)
                && matches!(url.path(), "" | "/" | "/index.html") =>
        {
            Ok(())
        }
        _ => Err("This command is only available to the Avibe desktop shell.".to_owned()),
    }
}

#[tauri::command]
fn bootstrap_status(window: Webview, app: AppHandle) -> Result<Option<BootstrapStatus>, String> {
    ensure_bootstrap_caller(&window)?;
    Ok(app
        .state::<SmokeBootstrap>()
        .latest
        .lock()
        .expect("bootstrap latest")
        .clone())
}

#[tauri::command]
fn bootstrap_retry(window: Webview, app: AppHandle) -> Result<bool, String> {
    ensure_bootstrap_caller(&window)?;
    let state = app.state::<SmokeBootstrap>();
    let host = state.host.clone();
    let latest = state.latest.clone();
    let active_origin = state.active_origin.clone();
    let coordinator = state.coordinator.clone();
    let handle = app.clone();
    tauri::async_runtime::spawn(async move {
        let sink = SmokeSink {
            app: handle.clone(),
            latest,
        };
        let status = host.bootstrap(&sink, BootstrapTrigger::Retry).await;
        if status.phase == BootstrapPhase::Ready {
            if let Ok(origin) = LoopbackOrigin::parse(&status.origin) {
                *active_origin.lock().expect("active origin") = Some(origin.clone());
                coordinator.local_origin(Some(origin.clone()));
                if let Some(view) = instance_client::active_webview(&handle) {
                    let target: Url = format!("{}/", origin.as_str()).parse().expect("workbench url");
                    let _ = view.navigate(target);
                }
            }
        }
    });
    Ok(true)
}

#[tauri::command]
async fn desktop_client_request(
    window: Webview,
    app: AppHandle,
    request: ClientRequest,
) -> Result<ClientReply, String> {
    let action_name = format!("{:?}", request.action);
    let reply = instance_client::desktop_client_request(window, app.clone(), request).await;
    if let Some(hub) = app.try_state::<Arc<EventHub>>() {
        let err_code = match &reply {
            Ok(r) => r.error.as_ref().map(|e| e.code.clone()),
            Err(e) => Some(e.clone()),
        };
        let _ = hub.replies.send((action_name, err_code));
    }
    reply
}

struct EventHub {
    page_loads: broadcast::Sender<(String, String)>,
    replies: broadcast::Sender<(String, Option<String>)>,
    updates: broadcast::Sender<Value>,
    js_seq: AtomicU64,
    js_waiters: Mutex<HashMap<u64, oneshot::Sender<Value>>>,
}

impl EventHub {
    fn new() -> Self {
        let (page_loads, _) = broadcast::channel(64);
        let (replies, _) = broadcast::channel(64);
        let (updates, _) = broadcast::channel(64);
        Self {
            page_loads,
            replies,
            updates,
            js_seq: AtomicU64::new(1),
            js_waiters: Mutex::new(HashMap::new()),
        }
    }

    fn resolve_js(&self, seq: u64, value: Value) {
        if let Some(sender) = self.js_waiters.lock().expect("js waiters").remove(&seq) {
            let _ = sender.send(value);
        }
    }
}

async fn eval_js(app: &AppHandle, hub: &EventHub, body: &str) -> Result<Value, String> {
    let seq = hub.js_seq.fetch_add(1, Ordering::SeqCst);
    let (tx, rx) = oneshot::channel();
    hub.js_waiters.lock().expect("js waiters").insert(seq, tx);
    let view = instance_client::active_webview(app).ok_or_else(|| "no active webview".to_owned())?;
    let script = format!(
        "Promise.resolve().then(async () => {{ {body} }})\
         .then((v) => {{ window.location = 'avibe-dsmoke-result://probe?seq={seq}&value=' + encodeURIComponent(JSON.stringify(v === undefined ? null : v)); }})\
         .catch((e) => {{ window.location = 'avibe-dsmoke-result://probe?seq={seq}&value=' + encodeURIComponent(JSON.stringify({{ __js_error: String(e) }})); }});"
    );
    view.eval(&script).map_err(|e| format!("eval failed: {e}"))?;
    match tokio::time::timeout(Duration::from_secs(15), rx).await {
        Ok(Ok(val)) => Ok(val),
        Ok(Err(_)) => Err("js result channel dropped".to_owned()),
        Err(_) => {
            hub.js_waiters.lock().expect("js waiters").remove(&seq);
            Err("js evaluation timed out".to_owned())
        }
    }
}

async fn wait_for_load(
    rx: &mut broadcast::Receiver<(String, String)>,
    timeout: Duration,
    predicate: impl Fn(&str, &str) -> bool,
) -> Result<(String, String), String> {
    let deadline = Instant::now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err("page load timed out".to_owned());
        }
        match tokio::time::timeout(remaining, rx.recv()).await {
            Ok(Ok((label, url))) => {
                if predicate(&label, &url) {
                    return Ok((label, url));
                }
            }
            Ok(Err(broadcast::error::RecvError::Lagged(_))) => continue,
            Ok(Err(broadcast::error::RecvError::Closed)) => return Err("page load channel closed".to_owned()),
            Err(_) => return Err("page load timed out".to_owned()),
        }
    }
}

async fn poll_js_until(
    app: &AppHandle,
    hub: &EventHub,
    body: &str,
    timeout: Duration,
    predicate: impl Fn(&Value) -> bool,
) -> Result<Value, String> {
    let deadline = Instant::now() + timeout;
    let mut last = Value::Null;
    while Instant::now() < deadline {
        if let Ok(val) = eval_js(app, hub, body).await {
            if predicate(&val) {
                return Ok(val);
            }
            last = val;
        }
        tokio::time::sleep(Duration::from_millis(120)).await;
    }
    Err(format!("timed out waiting for DOM condition; last={last}"))
}

// ---------------------------------------------------------------------------
// Minimal loopback HTTP server helper
// ---------------------------------------------------------------------------

struct HttpReq {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    body: Vec<u8>,
}

fn read_http_request(stream: &mut TcpStream) -> Option<HttpReq> {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut buf = Vec::new();
    let header_end = loop {
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
        let mut chunk = [0u8; 4096];
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return None,
            Ok(n) => buf.extend_from_slice(&chunk[..n]),
        }
        if buf.len() > 256 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buf[..header_end - 4]);
    let mut lines = head.lines();
    let request_line = lines.next()?;
    let mut parts = request_line.split_whitespace();
    let method = parts.next()?.to_owned();
    let raw_target = parts.next()?;
    let path = raw_target.split('?').next().unwrap_or(raw_target).to_owned();
    let mut headers = HashMap::new();
    for line in lines {
        if let Some((k, v)) = line.split_once(':') {
            headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_owned());
        }
    }
    let content_len = headers
        .get("content-length")
        .and_then(|v| v.parse::<usize>().ok())
        .unwrap_or(0);
    let mut body = buf[header_end..].to_vec();
    while body.len() < content_len {
        let mut chunk = [0u8; 4096];
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(n) => body.extend_from_slice(&chunk[..n]),
        }
    }
    body.truncate(content_len);
    Some(HttpReq {
        method,
        path,
        headers,
        body,
    })
}

fn write_http_response(
    stream: &mut TcpStream,
    status: u16,
    reason: &str,
    content_type: &str,
    extra_headers: &[String],
    body: &[u8],
) {
    let mut head = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n",
        body.len()
    );
    for h in extra_headers {
        head.push_str(h);
        head.push_str("\r\n");
    }
    head.push_str("\r\n");
    let _ = stream.write_all(head.as_bytes());
    let _ = stream.write_all(body);
    let _ = stream.flush();
}

// ---------------------------------------------------------------------------
// 1. Controlled Local Runtime Server (DSMOKE-001 + DSMOKE-003)
// ---------------------------------------------------------------------------

struct RuntimeState {
    ready: AtomicBool,
    reject_messages: AtomicBool,
    ready_hits: AtomicUsize,
    workbench_hits: AtomicUsize,
    accepted_messages: Mutex<Vec<String>>,
    rejected_messages: AtomicUsize,
}

fn compute_non_echo_digest(nonce: &str) -> String {
    let digest = Sha256::digest(format!("avibe-dsmoke-v1:{SERVER_SECRET}:{nonce}").as_bytes());
    digest.iter().take(8).map(|b| format!("{b:02x}")).collect()
}

fn format_non_echo_reply(prompt: &str, nonce: &str) -> String {
    let digest = compute_non_echo_digest(nonce);
    let words = prompt.split_whitespace().count();
    format!("dsmoke-verified-reply[{nonce}] digest={digest} words={words}")
}

fn validate_non_echo_reply(prompt: &str, reply: &str, nonce: &str) -> bool {
    let expected_digest = compute_non_echo_digest(nonce);
    !reply.is_empty()
        && reply != prompt
        && !reply.contains(prompt)
        && reply.contains(&format!("digest={expected_digest}"))
        && reply.contains(&format!("dsmoke-verified-reply[{nonce}]"))
}

fn workbench_html() -> String {
    format!(
        r#"<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Avibe Smoke Workbench</title></head>
<body>
  <main id="workbench-root">
    <h1>Avibe Workbench</h1>
    <input id="composer-input" type="text" value="" />
    <button id="send-button" type="button">Send</button>
    <div id="assistant-reply" data-state="idle"></div>
    <div id="message-error" data-state="none"></div>
  </main>
  <script>
    const token = {token:?};
    document.getElementById('send-button').addEventListener('click', async () => {{
      const prompt = document.getElementById('composer-input').value;
      const replyEl = document.getElementById('assistant-reply');
      const errEl = document.getElementById('message-error');
      replyEl.textContent = '';
      replyEl.dataset.state = 'sending';
      errEl.textContent = '';
      errEl.dataset.state = 'none';
      try {{
        const res = await fetch('/api/smoke/messages', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json', 'X-Smoke-Token': token }},
          body: JSON.stringify({{ prompt }}),
        }});
        const data = await res.json().catch(() => ({{}}));
        if (!res.ok) {{
          replyEl.dataset.state = 'error';
          errEl.textContent = data.error || ('http_' + res.status);
          errEl.dataset.state = 'error';
          return;
        }}
        replyEl.textContent = data.reply || '';
        replyEl.dataset.state = 'done';
      }} catch (e) {{
        replyEl.dataset.state = 'error';
        errEl.textContent = String(e);
        errEl.dataset.state = 'error';
      }}
    }});
  </script>
</body>
</html>"#,
        token = SMOKE_TOKEN
    )
}

fn start_runtime_server(nonce: String) -> (Url, Arc<RuntimeState>) {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("bind runtime");
    let port = listener.local_addr().expect("runtime addr").port();
    let state = Arc::new(RuntimeState {
        ready: AtomicBool::new(false),
        reject_messages: AtomicBool::new(false),
        ready_hits: AtomicUsize::new(0),
        workbench_hits: AtomicUsize::new(0),
        accepted_messages: Mutex::new(Vec::new()),
        rejected_messages: AtomicUsize::new(0),
    });
    let shared = state.clone();
    std::thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            let shared = shared.clone();
            let nonce = nonce.clone();
            std::thread::spawn(move || {
                let Some(req) = read_http_request(&mut stream) else {
                    return;
                };
                match (req.method.as_str(), req.path.as_str()) {
                    ("GET", "/ready") => {
                        shared.ready_hits.fetch_add(1, Ordering::SeqCst);
                        if shared.ready.load(Ordering::SeqCst) {
                            let body = br#"{"schema_version":1,"product":"avibe","ready":true}"#;
                            write_http_response(&mut stream, 200, "OK", "application/json", &[], body);
                        } else {
                            let body = br#"{"schema_version":1,"product":"avibe","ready":false,"code":"controller_unavailable"}"#;
                            write_http_response(&mut stream, 503, "Service Unavailable", "application/json", &[], body);
                        }
                    }
                    ("GET", "/") => {
                        shared.workbench_hits.fetch_add(1, Ordering::SeqCst);
                        let html = workbench_html();
                        write_http_response(&mut stream, 200, "OK", "text/html; charset=utf-8", &[], html.as_bytes());
                    }
                    ("POST", "/api/smoke/messages") => {
                        let valid_token = req.headers.get("x-smoke-token").is_some_and(|v| v == SMOKE_TOKEN);
                        if !valid_token || shared.reject_messages.load(Ordering::SeqCst) {
                            shared.rejected_messages.fetch_add(1, Ordering::SeqCst);
                            write_http_response(
                                &mut stream,
                                401,
                                "Unauthorized",
                                "application/json",
                                &[],
                                br#"{"error":"unauthorized_smoke_message"}"#,
                            );
                            return;
                        }
                        let payload: Value = serde_json::from_slice(&req.body).unwrap_or(Value::Null);
                        let prompt = payload["prompt"].as_str().unwrap_or_default().to_owned();
                        shared
                            .accepted_messages
                            .lock()
                            .expect("accepted messages")
                            .push(prompt.clone());
                        let reply = format_non_echo_reply(&prompt, &nonce);
                        let body = serde_json::to_vec(&json!({"reply": reply})).expect("reply json");
                        write_http_response(&mut stream, 200, "OK", "application/json", &[], &body);
                    }
                    ("GET", "/api/desktop/local-instance") => {
                        let body = serde_json::to_vec(&json!({
                            "name": "Smoke Local",
                            "slug": null,
                            "instance_id": null,
                            "pairing": null,
                            "remote_access": { "requested": false, "status": "off", "url": null }
                        }))
                        .expect("local instance json");
                        write_http_response(&mut stream, 200, "OK", "application/json", &[], &body);
                    }
                    _ => {
                        write_http_response(
                            &mut stream,
                            404,
                            "Not Found",
                            "application/json",
                            &[],
                            br#"{"error":"not_found"}"#,
                        );
                    }
                }
            });
        }
    });
    let url = Url::parse(&format!("http://127.0.0.1:{port}")).expect("runtime url");
    (url, state)
}

// ---------------------------------------------------------------------------
// 2. Controlled Auth Control-Plane & Provider Server (DSMOKE-002)
// ---------------------------------------------------------------------------

struct AuthState {
    otp_requests: AtomicUsize,
    tx_counter: AtomicUsize,
    current_tx: Mutex<Option<(String, String)>>,
    rejected_codes: AtomicUsize,
    accepted_codes: AtomicUsize,
    session_reads: AtomicUsize,
}

fn start_auth_server() -> (Url, Arc<AuthState>) {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("bind auth");
    let port = listener.local_addr().expect("auth addr").port();
    let state = Arc::new(AuthState {
        otp_requests: AtomicUsize::new(0),
        tx_counter: AtomicUsize::new(0),
        current_tx: Mutex::new(None),
        rejected_codes: AtomicUsize::new(0),
        accepted_codes: AtomicUsize::new(0),
        session_reads: AtomicUsize::new(0),
    });
    let shared = state.clone();
    std::thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            let shared = shared.clone();
            std::thread::spawn(move || {
                let Some(req) = read_http_request(&mut stream) else {
                    return;
                };
                match (req.method.as_str(), req.path.as_str()) {
                    ("GET", "/api/config/auth") => {
                        let body = serde_json::to_vec(&json!({
                            "supabase_url": "https://provider.fixture.test/",
                            "supabase_anon_key": "dsmoke-anon-key",
                            "google_login_enabled": false,
                            "github_login_enabled": false,
                            "apple_login_enabled": false,
                            "passkey_login_enabled": false
                        }))
                        .expect("auth config json");
                        write_http_response(&mut stream, 200, "OK", "application/json", &[], &body);
                    }
                    ("POST", "/auth/v1/otp") => {
                        shared.otp_requests.fetch_add(1, Ordering::SeqCst);
                        write_http_response(&mut stream, 200, "OK", "application/json", &[], b"{}");
                    }
                    ("POST", "/api/auth/first-party/start") => {
                        let n = shared.tx_counter.fetch_add(1, Ordering::SeqCst) + 1;
                        let tx = format!("dsmoke_tx_0123456789abcdef0123456789ab{n:05}");
                        assert_eq!(tx.len(), 43);
                        let secret = format!("dsmoke_start_secret_{n}");
                        *shared.current_tx.lock().expect("current tx") = Some((tx.clone(), secret.clone()));
                        let cookie = format!(
                            "Set-Cookie: __Host-avibe-sign-in-start={secret}; Secure; HttpOnly; Path=/; SameSite=Lax; Max-Age=300"
                        );
                        let body = serde_json::to_vec(&json!({ "transaction": tx })).expect("tx json");
                        write_http_response(&mut stream, 200, "OK", "application/json", &[cookie], &body);
                    }
                    ("POST", "/api/auth/first-party/email-code") => {
                        let payload: Value = serde_json::from_slice(&req.body).unwrap_or(Value::Null);
                        let code = payload["code"].as_str().unwrap_or_default();
                        let tx = payload["transaction"].as_str().unwrap_or_default();
                        let expected = shared.current_tx.lock().expect("current tx").clone();
                        let cookie_header = req.headers.get("cookie").cloned().unwrap_or_default();
                        let tx_matches = expected.as_ref().is_some_and(|(etx, esec)| {
                            etx == tx && cookie_header.contains(&format!("__Host-avibe-sign-in-start={esec}"))
                        });
                        if !tx_matches {
                            write_http_response(
                                &mut stream,
                                403,
                                "Forbidden",
                                "application/json",
                                &[],
                                br#"{"error":"invalid_transaction"}"#,
                            );
                            return;
                        }
                        if code == SMOKE_VALID_CODE {
                            shared.accepted_codes.fetch_add(1, Ordering::SeqCst);
                            let headers = vec![
                                "Set-Cookie: __Host-avibe-sign-in-proof=dsmoke_proof_1; Secure; HttpOnly; Path=/; SameSite=Lax; Max-Age=300".to_owned(),
                                "Set-Cookie: __Host-avibe-session=dsmoke_session_1; Secure; HttpOnly; Path=/; SameSite=Lax; Max-Age=3600".to_owned(),
                            ];
                            write_http_response(
                                &mut stream,
                                200,
                                "OK",
                                "application/json",
                                &headers,
                                br#"{"bound":true}"#,
                            );
                        } else {
                            shared.rejected_codes.fetch_add(1, Ordering::SeqCst);
                            write_http_response(
                                &mut stream,
                                403,
                                "Forbidden",
                                "application/json",
                                &[],
                                br#"{"error":"verification_invalid"}"#,
                            );
                        }
                    }
                    ("GET", "/api/mobile/session") => {
                        let cookie_header = req.headers.get("cookie").cloned().unwrap_or_default();
                        if !cookie_header.contains("__Host-avibe-session=dsmoke_session_1") {
                            write_http_response(
                                &mut stream,
                                401,
                                "Unauthorized",
                                "application/json",
                                &[],
                                br#"{"error":"signed_out"}"#,
                            );
                            return;
                        }
                        shared.session_reads.fetch_add(1, Ordering::SeqCst);
                        let body = serde_json::to_vec(&json!({
                            "account": { "id": "acct-dsmoke-1", "email": SMOKE_EMAIL },
                            "instances": []
                        }))
                        .expect("session json");
                        write_http_response(&mut stream, 200, "OK", "application/json", &[], &body);
                    }
                    _ => {
                        write_http_response(
                            &mut stream,
                            404,
                            "Not Found",
                            "application/json",
                            &[],
                            br#"{"error":"not_found"}"#,
                        );
                    }
                }
            });
        }
    });
    let url = Url::parse(&format!("http://127.0.0.1:{port}")).expect("auth url");
    (url, state)
}

// ---------------------------------------------------------------------------
// 3. Controlled Update Mirror Server (DSMOKE-004, never installs!)
// ---------------------------------------------------------------------------

struct UpdateServerState {
    index_hits: AtomicUsize,
    manifest_hits: AtomicUsize,
    sig_hits: AtomicUsize,
    tampered_hits: AtomicUsize,
    error_hits: AtomicUsize,
    artifact_downloads: AtomicUsize,
}

fn start_update_server(fixtures_dir: &Path) -> Result<(Url, Arc<UpdateServerState>, String), String> {
    if CURRENT_TARGET == "unsupported" {
        return Err("unsupported host target for updater smoke".to_owned());
    }
    let public_key = std::fs::read_to_string(fixtures_dir.join("public-key.txt"))
        .map_err(|e| format!("read public-key.txt: {e}"))?;
    let manifest_raw = std::fs::read(fixtures_dir.join(format!("stable-{CURRENT_TARGET}.json")))
        .map_err(|e| format!("read stable-{CURRENT_TARGET}.json: {e}"))?;
    let sig_raw = std::fs::read(fixtures_dir.join(format!("stable-{CURRENT_TARGET}.json.sig")))
        .map_err(|e| format!("read stable-{CURRENT_TARGET}.json.sig: {e}"))?;
    let manifest_json: Value =
        serde_json::from_slice(&manifest_raw).map_err(|e| format!("parse fixture manifest: {e}"))?;
    let tag = manifest_json["tag"]
        .as_str()
        .ok_or("fixture manifest missing tag")?
        .to_owned();
    let commit = manifest_json["source_sha"]
        .as_str()
        .ok_or("fixture manifest missing source_sha")?
        .to_owned();
    let manifest_name = update::manifest_name(CURRENT_TARGET);
    let sig_name = format!("{manifest_name}.sig");
    let version = manifest_json["version"]
        .as_str()
        .ok_or("fixture manifest missing version")?
        .to_owned();
    let artifact_name = update::artifact_name(&version, CURRENT_TARGET)?;
    let index_bytes = serde_json::to_vec(&json!({
        "schema_version": 1,
        "repository": update::REPOSITORY,
        "releases": [{
            "tag": tag,
            "prerelease": false,
            "commit": commit,
            "assets": [
                { "name": manifest_name },
                { "name": sig_name },
                { "name": artifact_name }
            ]
        }]
    }))
    .map_err(|e| format!("serialize index: {e}"))?;
    let mut tampered_manifest = manifest_raw.clone();
    tampered_manifest[0] ^= 0x01;

    let manifest_path = format!("/releases/{tag}/{manifest_name}");
    let sig_path = format!("/releases/{tag}/{sig_name}");
    let artifact_path = format!("/releases/{tag}/{artifact_name}");
    let tampered_path = format!("/tampered/{manifest_name}");

    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).map_err(|e| format!("bind updater: {e}"))?;
    let port = listener.local_addr().map_err(|e| format!("updater addr: {e}"))?.port();
    let state = Arc::new(UpdateServerState {
        index_hits: AtomicUsize::new(0),
        manifest_hits: AtomicUsize::new(0),
        sig_hits: AtomicUsize::new(0),
        tampered_hits: AtomicUsize::new(0),
        error_hits: AtomicUsize::new(0),
        artifact_downloads: AtomicUsize::new(0),
    });
    let shared = state.clone();
    std::thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            let shared = shared.clone();
            let index_bytes = index_bytes.clone();
            let manifest_raw = manifest_raw.clone();
            let sig_raw = sig_raw.clone();
            let tampered_manifest = tampered_manifest.clone();
            let manifest_path = manifest_path.clone();
            let sig_path = sig_path.clone();
            let artifact_path = artifact_path.clone();
            let tampered_path = tampered_path.clone();
            std::thread::spawn(move || {
                let Some(req) = read_http_request(&mut stream) else {
                    return;
                };
                if req.method != "GET" {
                    write_http_response(&mut stream, 405, "Method Not Allowed", "text/plain", &[], b"method");
                    return;
                }
                if req.path == "/index/releases.json" {
                    shared.index_hits.fetch_add(1, Ordering::SeqCst);
                    write_http_response(&mut stream, 200, "OK", "application/json", &[], &index_bytes);
                } else if req.path == manifest_path {
                    shared.manifest_hits.fetch_add(1, Ordering::SeqCst);
                    write_http_response(&mut stream, 200, "OK", "application/json", &[], &manifest_raw);
                } else if req.path == sig_path {
                    shared.sig_hits.fetch_add(1, Ordering::SeqCst);
                    write_http_response(&mut stream, 200, "OK", "text/plain", &[], &sig_raw);
                } else if req.path == tampered_path {
                    shared.tampered_hits.fetch_add(1, Ordering::SeqCst);
                    write_http_response(&mut stream, 200, "OK", "application/json", &[], &tampered_manifest);
                } else if req.path == "/error/releases.json" {
                    shared.error_hits.fetch_add(1, Ordering::SeqCst);
                    write_http_response(&mut stream, 500, "Internal Server Error", "text/plain", &[], b"boom");
                } else if req.path == artifact_path {
                    shared.artifact_downloads.fetch_add(1, Ordering::SeqCst);
                    write_http_response(&mut stream, 403, "Forbidden", "text/plain", &[], b"no install in smoke");
                } else {
                    write_http_response(&mut stream, 404, "Not Found", "text/plain", &[], b"not found");
                }
            });
        }
    });
    let url = Url::parse(&format!("http://127.0.0.1:{port}")).map_err(|e| format!("updater url: {e}"))?;
    Ok((url, state, public_key))
}

fn emit_case(id: &str, ok: bool, detail: Value) {
    println!(
        "{}",
        json!({
            "id": id,
            "ok": ok,
            "os": std::env::consts::OS,
            "target": CURRENT_TARGET,
            "detail": detail,
        })
    );
}

#[allow(clippy::too_many_arguments)]
async fn run_all_cases(
    app: AppHandle,
    hub: Arc<EventHub>,
    root: PathBuf,
    bundle: Url,
    local_url: Url,
    runtime_state: Arc<RuntimeState>,
    auth_state: Arc<AuthState>,
    update_url: Url,
    update_state: Arc<UpdateServerState>,
    public_key: String,
    coordinator: Arc<Coordinator>,
    credentials: Arc<MemoryCredentials>,
    nonce: String,
    mut load_rx: broadcast::Receiver<(String, String)>,
    mut reply_rx: broadcast::Receiver<(String, Option<String>)>,
    mut update_rx: broadcast::Receiver<Value>,
) -> bool {
    let mut all_ok = true;
    let local_origin_str = local_url.origin().ascii_serialization();

    // -----------------------------------------------------------------------
    // DSMOKE-001-neg: Unready Runtime stays on bootstrap page in failed phase,
    // and foreign origin navigation is refused.
    // -----------------------------------------------------------------------
    let c001_neg: Result<Value, String> = async {
        // Wait for bundled bootstrap page (index.html) to finish loading.
        poll_js_until(
            &app,
            &hub,
            "return Boolean(document.querySelector('#retry'));",
            Duration::from_secs(20),
            |v| v.as_bool() == Some(true),
        )
        .await?;

        let boot = app.state::<SmokeBootstrap>();
        let sink = SmokeSink {
            app: app.clone(),
            latest: boot.latest.clone(),
        };
        let status = boot.host.bootstrap(&sink, BootstrapTrigger::Launch).await;
        if status.phase != BootstrapPhase::Failed {
            return Err(format!(
                "expected Failed phase while /ready is 503, got {:?}",
                status.phase
            ));
        }
        let dom = poll_js_until(
            &app,
            &hub,
            "const r = document.querySelector('#retry'); \
             return { phase: document.documentElement.dataset.phase || null, \
                      href: location.href, \
                      retryVisible: Boolean(r && !r.closest('[hidden]') && !r.disabled) };",
            Duration::from_secs(15),
            |v| v["phase"].as_str() == Some("failed") && v["retryVisible"].as_bool() == Some(true),
        )
        .await?;
        let foreign: Url = "https://untrusted.example.invalid/".parse().expect("foreign url");
        let foreign_allowed = is_shell_ui_url(&foreign)
            || LoopbackOrigin::parse(local_url.as_str())
                .expect("local origin")
                .matches_url_origin(&foreign);
        if foreign_allowed {
            return Err("foreign origin must be refused by shell navigation boundary".to_owned());
        }
        if runtime_state.workbench_hits.load(Ordering::SeqCst) != 0 {
            return Err("workbench was loaded despite failed startup".to_owned());
        }
        Ok(json!({
            "phase": dom["phase"],
            "ready_hits": runtime_state.ready_hits.load(Ordering::SeqCst),
            "workbench_hits": runtime_state.workbench_hits.load(Ordering::SeqCst),
            "foreign_allowed": foreign_allowed,
        }))
    }
    .await;
    match c001_neg {
        Ok(detail) => emit_case("DSMOKE-001-neg", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-001-neg", false, json!({ "error": err }));
        }
    }

    // -----------------------------------------------------------------------
    // DSMOKE-001: Real bootstrap retry via bundled index.html -> HttpHealthProbe
    // -> Ready -> real WebView navigation to adopted loopback Workbench, and
    // privileged bootstrap_status is refused from Workbench origin.
    // -----------------------------------------------------------------------
    let c001: Result<Value, String> = async {
        runtime_state.ready.store(true, Ordering::SeqCst);
        let clicked = eval_js(
            &app,
            &hub,
            "const r = document.querySelector('#retry'); if (!r) return false; r.click(); return true;",
        )
        .await?;
        if clicked.as_bool() != Some(true) {
            return Err(format!("could not click #retry: {clicked}"));
        }
        let (_, loaded_url) = wait_for_load(&mut load_rx, Duration::from_secs(20), |_, url| {
            url.starts_with(&local_origin_str)
        })
        .await?;
        let dom = poll_js_until(
            &app,
            &hub,
            "return { origin: location.origin, hasComposer: Boolean(document.querySelector('#composer-input')) };",
            Duration::from_secs(15),
            |v| v["origin"].as_str() == Some(local_origin_str.as_str()) && v["hasComposer"].as_bool() == Some(true),
        )
        .await?;
        let bootstrap_denied = eval_js(
            &app,
            &hub,
            "try { await window.__TAURI_INTERNALS__.invoke('bootstrap_status'); return false; } catch (_) { return true; }",
        )
        .await?;
        if bootstrap_denied.as_bool() != Some(true) {
            return Err("bootstrap_status was not refused from Workbench origin".to_owned());
        }
        Ok(json!({
            "loaded_url": loaded_url,
            "origin": dom["origin"],
            "ready_hits": runtime_state.ready_hits.load(Ordering::SeqCst),
            "workbench_hits": runtime_state.workbench_hits.load(Ordering::SeqCst),
            "bootstrap_denied_on_workbench": true,
        }))
    }
    .await;
    match c001 {
        Ok(detail) => emit_case("DSMOKE-001", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-001", false, json!({ "error": err }));
        }
    }

    // -----------------------------------------------------------------------
    // DSMOKE-002-neg: Open real bundled U1 login window, request OTP, submit
    // invalid 6-digit code -> rejected with 0 credentials stored, plus untrusted
    // navigation from account window is refused.
    // -----------------------------------------------------------------------
    let c002_neg: Result<Value, String> = async {
        if !instance_client::present(&app, "account") {
            return Err("instance_client::present(account) returned false".to_owned());
        }
        let (acct_label, acct_url) = wait_for_load(&mut load_rx, Duration::from_secs(20), |_, url| {
            url.contains("account/index.html")
        })
        .await?;
        // Account sign-in starts on the welcome screen (`SignInStart`) with a
        // primary "Continue with email" button before showing `EmailEntry`.
        poll_js_until(
            &app,
            &hub,
            "return Boolean(document.querySelector('[data-account-login] button') || document.querySelector('input[type=email]'));",
            Duration::from_secs(20),
            |v| v.as_bool() == Some(true),
        )
        .await?;
        let _ = eval_js(
            &app,
            &hub,
            "if (!document.querySelector('input[type=email]')) { \
               const btn = document.querySelector('[data-account-login] button'); \
               if (btn) btn.click(); \
             } \
             return true;",
        )
        .await?;
        poll_js_until(
            &app,
            &hub,
            "return Boolean(document.querySelector('input[type=email]'));",
            Duration::from_secs(20),
            |v| v.as_bool() == Some(true),
        )
        .await?;
        let foreign: Url = "https://untrusted-login.example.invalid/".parse().expect("foreign url");
        let nav_allowed = instance_client::navigation(&app, &acct_label, &foreign);
        if nav_allowed != Some(false) {
            return Err(format!("account navigation guard did not refuse foreign URL: {nav_allowed:?}"));
        }
        let submitted_email = eval_js(
            &app,
            &hub,
            &format!(
                "const input = document.querySelector('input[type=email]'); \
                 if (!input) return false; \
                 Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, {SMOKE_EMAIL:?}); \
                 input.dispatchEvent(new Event('input', {{ bubbles: true }})); \
                 await new Promise((r) => setTimeout(r, 0)); \
                 const form = document.querySelector('form'); \
                 if (!form) return false; \
                 form.requestSubmit(); \
                 return true;"
            ),
        )
        .await?;
        if submitted_email.as_bool() != Some(true) {
            return Err("failed to submit email form".to_owned());
        }
        let deadline = Instant::now() + Duration::from_secs(20);
        while coordinator.state().account.status != AccountStatus::Verifying {
            if Instant::now() >= deadline {
                return Err(format!(
                    "coordinator did not reach Verifying: {:?}",
                    coordinator.state().account.status
                ));
            }
            tokio::time::sleep(Duration::from_millis(80)).await;
        }
        // Wait for the 6-digit OTP input (`#mobile-login-code`) to mount and be enabled.
        poll_js_until(
            &app,
            &hub,
            "const i = document.querySelector('#mobile-login-code'); return Boolean(i && !i.disabled);",
            Duration::from_secs(15),
            |v| v.as_bool() == Some(true),
        )
        .await?;
        // Drain any earlier replies before submitting invalid code.
        while reply_rx.try_recv().is_ok() {}
        // Setting 6 digits into an empty #mobile-login-code triggers auto-verify
        // in `useSignInFlow` (`completesCode`).
        let submitted_bad = eval_js(
            &app,
            &hub,
            &format!(
                "const input = document.querySelector('#mobile-login-code'); \
                 if (!input) return false; \
                 Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, {SMOKE_INVALID_CODE:?}); \
                 input.dispatchEvent(new Event('input', {{ bubbles: true }})); \
                 return true;"
            ),
        )
        .await?;
        if submitted_bad.as_bool() != Some(true) {
            return Err("failed to submit invalid verification code".to_owned());
        }
        let bad_reply_err = {
            let deadline = Instant::now() + Duration::from_secs(15);
            loop {
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Err("timed out waiting for VerifyOtp invalid-code reply".to_owned());
                }
                match tokio::time::timeout(remaining, reply_rx.recv()).await {
                    Ok(Ok((action, err))) if action == "VerifyOtp" => break err,
                    Ok(Ok(_)) => continue,
                    Ok(Err(broadcast::error::RecvError::Lagged(_))) => continue,
                    Ok(Err(e)) => return Err(format!("reply channel error: {e}")),
                    Err(_) => return Err("timed out waiting for VerifyOtp invalid-code reply".to_owned()),
                }
            }
        };
        if bad_reply_err.as_deref() != Some("invalid_or_expired") {
            return Err(format!("expected invalid_or_expired for bad code, got {bad_reply_err:?}"));
        }
        let alert_text = poll_js_until(
            &app,
            &hub,
            "const a = document.querySelector('#mobile-login-code-feedback [role=alert]'); \
             const i = document.querySelector('#mobile-login-code'); \
             return { alert: a ? a.textContent : '', enabled: Boolean(i && !i.disabled) };",
            Duration::from_secs(15),
            |v| !v["alert"].as_str().unwrap_or_default().trim().is_empty() && v["enabled"].as_bool() == Some(true),
        )
        .await?;
        if coordinator.state().account.status == AccountStatus::SignedIn {
            return Err("invalid code unexpectedly signed in".to_owned());
        }
        if credentials.count() != 0 {
            return Err(format!("expected 0 stored credentials after bad code, got {}", credentials.count()));
        }
        Ok(json!({
            "account_url": acct_url,
            "account_label": acct_label,
            "error_code": bad_reply_err,
            "alert_shown": alert_text["alert"],
            "rejected_codes": auth_state.rejected_codes.load(Ordering::SeqCst),
            "credentials_stored": credentials.count(),
            "foreign_nav_allowed": nav_allowed,
        }))
    }
    .await;
    match c002_neg {
        Ok(detail) => emit_case("DSMOKE-002-neg", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-002-neg", false, json!({ "error": err }));
        }
    }

    // -----------------------------------------------------------------------
    // DSMOKE-002: Submit valid 6-digit code in real bundled U1 login window ->
    // Coordinator completes sign-in and writes isolated in-memory credential.
    // -----------------------------------------------------------------------
    let c002: Result<Value, String> = async {
        // Clear the previous rejected 6-digit code first so entering the valid
        // 6-digit code transitions `<6 -> 6` and triggers `completesCode`.
        let submitted_good = eval_js(
            &app,
            &hub,
            &format!(
                "const input = document.querySelector('#mobile-login-code'); \
                 if (!input) return false; \
                 const setVal = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set; \
                 setVal.call(input, ''); \
                 input.dispatchEvent(new Event('input', {{ bubbles: true }})); \
                 await new Promise((r) => setTimeout(r, 30)); \
                 setVal.call(input, {SMOKE_VALID_CODE:?}); \
                 input.dispatchEvent(new Event('input', {{ bubbles: true }})); \
                 return true;"
            ),
        )
        .await?;
        if submitted_good.as_bool() != Some(true) {
            return Err("failed to submit valid verification code".to_owned());
        }
        let deadline = Instant::now() + Duration::from_secs(20);
        while coordinator.state().account.status != AccountStatus::SignedIn {
            if Instant::now() >= deadline {
                return Err(format!(
                    "coordinator did not reach SignedIn: {:?}",
                    coordinator.state().account.status
                ));
            }
            tokio::time::sleep(Duration::from_millis(80)).await;
        }
        let state = coordinator.state();
        if state.account.email.as_deref() != Some(SMOKE_EMAIL) {
            return Err(format!("unexpected signed-in email: {:?}", state.account.email));
        }
        if credentials.count() != 1 {
            return Err(format!("expected 1 isolated credential, got {}", credentials.count()));
        }
        if auth_state.accepted_codes.load(Ordering::SeqCst) != 1 || auth_state.session_reads.load(Ordering::SeqCst) < 1
        {
            return Err("auth server did not record accepted code + session read".to_owned());
        }
        Ok(json!({
            "account_status": "signed_in",
            "email": state.account.email,
            "credentials_stored": credentials.count(),
            "accepted_codes": auth_state.accepted_codes.load(Ordering::SeqCst),
            "session_reads": auth_state.session_reads.load(Ordering::SeqCst),
        }))
    }
    .await;
    match c002 {
        Ok(detail) => emit_case("DSMOKE-002", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-002", false, json!({ "error": err }));
        }
    }

    // -----------------------------------------------------------------------
    // Return to adopted local Workbench via Coordinator ReturnLocal, then run
    // DSMOKE-003-neg and DSMOKE-003.
    // -----------------------------------------------------------------------
    let returned = coordinator
        .request(ClientRequest {
            version: 1,
            request_id: "dsmoke-return-local".to_owned(),
            expected_generation: coordinator.state().generation,
            action: ClientAction::ReturnLocal,
        })
        .await;
    let return_loaded = if returned.ok {
        poll_js_until(
            &app,
            &hub,
            "return { origin: location.origin, hasComposer: Boolean(document.querySelector('#composer-input')) };",
            Duration::from_secs(20),
            |v| v["origin"].as_str() == Some(local_origin_str.as_str()) && v["hasComposer"].as_bool() == Some(true),
        )
        .await
    } else {
        Err(format!("ReturnLocal failed: {:?}", returned.error))
    };

    let smoke_prompt = format!("Compute desktop smoke verification token for {nonce}");

    // DSMOKE-003-neg: server-rejected send renders error & keeps reply empty,
    // and echo detector rejects verbatim echo / wrong digest.
    let c003_neg: Result<Value, String> = async {
        return_loaded.as_ref().map_err(|e| e.clone())?;
        if validate_non_echo_reply(&smoke_prompt, &smoke_prompt, &nonce) {
            return Err("echo detector falsely accepted verbatim echo".to_owned());
        }
        if validate_non_echo_reply(
            &smoke_prompt,
            "dsmoke-verified-reply[wrong] digest=0000000000000000",
            &nonce,
        ) {
            return Err("echo detector falsely accepted wrong digest".to_owned());
        }
        runtime_state.reject_messages.store(true, Ordering::SeqCst);
        eval_js(
            &app,
            &hub,
            &format!(
                "document.querySelector('#composer-input').value = {smoke_prompt:?}; \
                 document.querySelector('#send-button').click(); \
                 return true;"
            ),
        )
        .await?;
        let dom = poll_js_until(
            &app,
            &hub,
            "return { \
                reply: document.querySelector('#assistant-reply').textContent, \
                replyState: document.querySelector('#assistant-reply').dataset.state, \
                err: document.querySelector('#message-error').textContent, \
                errState: document.querySelector('#message-error').dataset.state \
             };",
            Duration::from_secs(15),
            |v| v["errState"].as_str() == Some("error"),
        )
        .await?;
        if dom["reply"].as_str() != Some("") {
            return Err(format!("rejected send populated reply: {dom}"));
        }
        if runtime_state.rejected_messages.load(Ordering::SeqCst) < 1 {
            return Err("runtime server did not record rejected message".to_owned());
        }
        Ok(json!({
            "error_shown": dom["err"],
            "reply_empty": true,
            "rejected_messages": runtime_state.rejected_messages.load(Ordering::SeqCst),
            "echo_detector_rejected_echo": true,
        }))
    }
    .await;
    match c003_neg {
        Ok(detail) => emit_case("DSMOKE-003-neg", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-003-neg", false, json!({ "error": err }));
        }
    }

    // DSMOKE-003: Real WebView send -> loopback Runtime -> server-computed
    // non-echo reply rendered in DOM, while account bridge stays denied on Workbench.
    let c003: Result<Value, String> = async {
        return_loaded.as_ref().map_err(|e| e.clone())?;
        runtime_state.reject_messages.store(false, Ordering::SeqCst);
        eval_js(
            &app,
            &hub,
            &format!(
                "document.querySelector('#composer-input').value = {smoke_prompt:?}; \
                 document.querySelector('#send-button').click(); \
                 return true;"
            ),
        )
        .await?;
        let dom = poll_js_until(
            &app,
            &hub,
            "return { \
                reply: document.querySelector('#assistant-reply').textContent, \
                state: document.querySelector('#assistant-reply').dataset.state, \
                err: document.querySelector('#message-error').textContent \
             };",
            Duration::from_secs(15),
            |v| v["state"].as_str() == Some("done"),
        )
        .await?;
        let reply = dom["reply"].as_str().unwrap_or_default().to_owned();
        if !validate_non_echo_reply(&smoke_prompt, &reply, &nonce) {
            return Err(format!("reply failed non-echo digest validation: {reply:?}"));
        }
        let received = runtime_state.accepted_messages.lock().expect("accepted messages").clone();
        if !received.iter().any(|p| p == &smoke_prompt) {
            return Err("runtime server did not receive the exact submitted prompt".to_owned());
        }
        let account_bridge_denied = eval_js(
            &app,
            &hub,
            "try { \
               await window.__TAURI_INTERNALS__.invoke('desktop_client_request', { \
                 request: { version: 1, request_id: 'wb-denied', expected_generation: 0, action: { type: 'update_check' } } \
               }); \
               return false; \
             } catch (_) { return true; }",
        )
        .await?;
        if account_bridge_denied.as_bool() != Some(true) {
            return Err("desktop_client_request was not refused from Workbench WebView".to_owned());
        }
        Ok(json!({
            "reply": reply,
            "distinct_from_prompt": reply != smoke_prompt,
            "accepted_messages": received.len(),
            "account_bridge_denied_on_workbench": true,
        }))
    }
    .await;
    match c003 {
        Ok(detail) => emit_case("DSMOKE-003", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-003", false, json!({ "error": err }));
        }
    }

    // -----------------------------------------------------------------------
    // DSMOKE-004-neg: Tampered manifest signature rejected, wrong target/SHA
    // provenance rejected, HTTP 500 index rejected, and zero artifact downloads.
    // -----------------------------------------------------------------------
    let http_client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(10))
        .build()
        .expect("loopback http client");
    let manifest_name = update::manifest_name(CURRENT_TARGET);
    let sig_name = format!("{manifest_name}.sig");

    let c004_neg: Result<Value, String> = async {
        let tampered_url = format!("{}/tampered/{manifest_name}", update_url.as_str().trim_end_matches('/'));
        let sig_url = format!(
            "{}/releases/v3.1.2/{sig_name}",
            update_url.as_str().trim_end_matches('/')
        );
        let (tampered_bytes, _) = download::fetch(&http_client, &[tampered_url], 0, Length::AtMost(64 * 1024)).await?;
        let (sig_bytes, _) = download::fetch(&http_client, &[sig_url.clone()], 0, Length::AtMost(4096)).await?;
        let sig_text = std::str::from_utf8(&sig_bytes).map_err(|_| "invalid sig utf8".to_owned())?;
        let tampered_err = match Manifest::authenticated(&tampered_bytes, sig_text, &public_key) {
            Ok(_) => return Err("tampered manifest unexpectedly passed signature check".to_owned()),
            Err(e) => e,
        };
        let valid_url = format!(
            "{}/releases/v3.1.2/{manifest_name}",
            update_url.as_str().trim_end_matches('/')
        );
        let (valid_bytes, _) = download::fetch(&http_client, &[valid_url], 0, Length::AtMost(64 * 1024)).await?;
        let manifest = Manifest::authenticated(&valid_bytes, sig_text, &public_key)?;
        let wrong_target_err = match manifest.validate(Channel::Stable, "v3.1.2", &manifest.source_sha, OTHER_TARGET) {
            Ok(_) => return Err("mismatched target unexpectedly passed validate".to_owned()),
            Err(e) => e,
        };
        let error_index_url = format!("{}/error/releases.json", update_url.as_str().trim_end_matches('/'));
        let http500_err = match download::fetch(&http_client, &[error_index_url], 0, Length::AtMost(64 * 1024)).await {
            Ok(_) => return Err("HTTP 500 index unexpectedly succeeded".to_owned()),
            Err(e) => e,
        };
        if update_state.artifact_downloads.load(Ordering::SeqCst) != 0 {
            return Err("artifact download endpoint was unexpectedly hit".to_owned());
        }
        Ok(json!({
            "tampered_rejected": tampered_err,
            "wrong_target_rejected": wrong_target_err,
            "http500_rejected": http500_err,
            "artifact_downloads": 0,
        }))
    }
    .await;
    match c004_neg {
        Ok(detail) => emit_case("DSMOKE-004-neg", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-004-neg", false, json!({ "error": err }));
        }
    }

    // -----------------------------------------------------------------------
    // DSMOKE-004: Real signed manifest discovery & minisign verification over
    // loopback HTTP + isolated UpdateStatusStore persistence + real Tauri
    // updates panel `update_check` IPC (fails closed on unsigned debug build,
    // zero production network, zero install).
    // -----------------------------------------------------------------------
    let c004: Result<Value, String> = async {
        let index_url = format!("{}/index/releases.json", update_url.as_str().trim_end_matches('/'));
        let (index_bytes, _) = download::fetch(&http_client, &[index_url], 0, Length::AtMost(1024 * 1024)).await?;
        let releases = update::index_releases(&index_bytes)?;
        let (version, release) = Channel::Stable
            .latest_for_target(releases, CURRENT_TARGET)
            .ok_or_else(|| format!("no release found for {CURRENT_TARGET}"))?;
        let commit = release.commit.clone().ok_or("release missing commit")?;
        let manifest_url = format!(
            "{}/releases/{}/{manifest_name}",
            update_url.as_str().trim_end_matches('/'),
            release.tag
        );
        let sig_url = format!(
            "{}/releases/{}/{sig_name}",
            update_url.as_str().trim_end_matches('/'),
            release.tag
        );
        let (raw_manifest, _) = download::fetch(&http_client, &[manifest_url], 0, Length::AtMost(64 * 1024)).await?;
        let (raw_sig, _) = download::fetch(&http_client, &[sig_url], 0, Length::AtMost(4096)).await?;
        let sig_text = std::str::from_utf8(&raw_sig).map_err(|_| "invalid sig utf8".to_owned())?;
        let manifest = Manifest::authenticated(&raw_manifest, sig_text, &public_key)?;
        let artifact = manifest.validate(Channel::Stable, &release.tag, &commit, CURRENT_TARGET)?;
        if version.to_string() != "3.1.2" || artifact.size == 0 {
            return Err(format!("unexpected verified release version={version} size={}", artifact.size));
        }

        let store = UpdateStatusStore::new(root.join("verified-update-status").join(UPDATE_STATUS_FILE));
        let record = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            app.package_info().version.to_string(),
            Some(version.to_string()),
            Channel::Stable,
            SystemTime::now(),
        );
        store.write(&record).map_err(|e| format!("write status: {e}"))?;
        let reread = store
            .read()
            .map_err(|e| format!("read status: {e}"))?
            .ok_or("update status file missing after write")?;
        if reread.phase != UpdateStatusPhase::Available
            || !reread.has_update
            || reread.latest.as_deref() != Some("3.1.2")
        {
            return Err(format!("unexpected persisted update status: {reread:?}"));
        }

        // Exercise real Tauri updates panel IPC (`desktop_client_request` -> `updater::client_action`).
        if !instance_client::present(&app, "updates") {
            return Err("instance_client::present(updates) returned false".to_owned());
        }
        let (_, updates_url) = wait_for_load(&mut load_rx, Duration::from_secs(20), |_, url| {
            url.contains("account/index.html") && url.contains("view=updates")
        })
        .await?;
        poll_js_until(
            &app,
            &hub,
            "return Boolean(window.__TAURI_INTERNALS__ && document.querySelector('[data-update-panel]'));",
            Duration::from_secs(15),
            |v| v.as_bool() == Some(true),
        )
        .await?;
        while update_rx.try_recv().is_ok() {}
        let gen = coordinator.state().generation;
        let ipc_reply = eval_js(
            &app,
            &hub,
            &format!(
                "return await window.__TAURI_INTERNALS__.invoke('desktop_client_request', {{ \
                   request: {{ version: 1, request_id: 'dsmoke-upd-1', expected_generation: {gen}, action: {{ type: 'update_check' }} }} \
                 }});"
            ),
        )
        .await?;
        if ipc_reply["ok"].as_bool() != Some(true) {
            return Err(format!("updates panel update_check IPC failed: {ipc_reply}"));
        }
        let native_phase = match tokio::time::timeout(Duration::from_secs(5), update_rx.recv()).await {
            Ok(Ok(ev)) => ev["phase"].as_str().map(str::to_owned),
            _ => coordinator.state().desktop.update["phase"].as_str().map(str::to_owned),
        };
        if native_phase.as_deref() != Some("disabled") {
            return Err(format!(
                "unsigned debug build expected fail-closed disabled updater phase, got {native_phase:?}"
            ));
        }
        if update_state.artifact_downloads.load(Ordering::SeqCst) != 0 {
            return Err("artifact download endpoint was unexpectedly hit during check".to_owned());
        }
        Ok(json!({
            "verified_version": version.to_string(),
            "verified_target": CURRENT_TARGET,
            "persisted_has_update": reread.has_update,
            "updates_panel_url": updates_url,
            "native_debug_phase": native_phase,
            "index_hits": update_state.index_hits.load(Ordering::SeqCst),
            "manifest_hits": update_state.manifest_hits.load(Ordering::SeqCst),
            "sig_hits": update_state.sig_hits.load(Ordering::SeqCst),
            "artifact_downloads": 0,
            "bundle_origin": bundle.as_str(),
        }))
    }
    .await;
    match c004 {
        Ok(detail) => emit_case("DSMOKE-004", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-004", false, json!({ "error": err }));
        }
    }

    all_ok
}

fn main() {
    let root = PathBuf::from(
        std::env::var_os("AVIBE_DSMOKE_ROOT").expect("AVIBE_DSMOKE_ROOT must point to a disposable temp root"),
    );
    let fixtures_dir = PathBuf::from(
        std::env::var_os("AVIBE_DSMOKE_UPDATER_FIXTURES")
            .expect("AVIBE_DSMOKE_UPDATER_FIXTURES must point to updater fixtures"),
    );
    let data_dir = root.join("native-state");
    std::fs::create_dir_all(&data_dir).expect("create isolated native-state");
    let nonce = format!(
        "run-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .expect("clock")
            .as_millis()
    );

    let (local_url, runtime_state) = start_runtime_server(nonce.clone());
    let (auth_url, auth_state) = start_auth_server();
    let (update_url, update_state, public_key) =
        start_update_server(&fixtures_dir).expect("start local updater fixture server");

    let bundle: Url = if cfg!(windows) {
        "http://tauri.localhost/"
    } else {
        "tauri://localhost/"
    }
    .parse()
    .expect("bundle url");

    let hub = Arc::new(EventHub::new());
    let load_rx = hub.page_loads.subscribe();
    let reply_rx = hub.replies.subscribe();
    let update_rx = hub.updates.subscribe();

    let mut context = tauri::generate_context!();
    context.config_mut().build.dev_url = None;
    context.config_mut().app.app_directories_override = Some(AppDirectoriesOverride::Root(data_dir.clone()));

    let hub_nav = hub.clone();
    let hub_load = hub.clone();
    let hub_setup = hub.clone();
    let bundle_setup = bundle.clone();
    let local_setup = local_url.clone();
    let root_setup = root.clone();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .invoke_handler(tauri::generate_handler![
            bootstrap_status,
            bootstrap_retry,
            desktop_client_request
        ])
        .plugin(
            tauri::plugin::Builder::<_, ()>::new("desktop-main-flow-smoke")
                .on_page_load(move |view, payload| {
                    if payload.event() == tauri::webview::PageLoadEvent::Finished {
                        if view.window().label() == MAIN_WINDOW {
                            instance_client::page_loaded(view.app_handle());
                        }
                        let _ = hub_load
                            .page_loads
                            .send((view.label().to_owned(), payload.url().as_str().to_owned()));
                    }
                })
                .on_navigation(move |view, url| {
                    if url.scheme() == "avibe-dsmoke-result" {
                        let mut seq = None;
                        let mut value_raw = None;
                        for (k, v) in url.query_pairs() {
                            if k == "seq" {
                                seq = v.parse::<u64>().ok();
                            } else if k == "value" {
                                value_raw = Some(v.into_owned());
                            }
                        }
                        if let (Some(seq), Some(raw)) = (seq, value_raw) {
                            let val = serde_json::from_str::<Value>(&raw).unwrap_or(Value::String(raw));
                            hub_nav.resolve_js(seq, val);
                        }
                        return false;
                    }
                    if instance_client::presentation_request(view.app_handle(), view.label(), || view.url().ok(), url) {
                        return false;
                    }
                    instance_client::navigation(view.app_handle(), view.label(), url)
                        .unwrap_or_else(|| is_shell_ui_url(url) || url.host_str() == Some("127.0.0.1"))
                })
                .build(),
        )
        .setup(move |app| {
            let app_data = app.path().app_data_dir()?;
            let app_local = app.path().app_local_data_dir()?;
            std::fs::create_dir_all(&app_data)?;
            std::fs::create_dir_all(&app_local)?;
            let canonical_root = root_setup.canonicalize()?;
            assert!(
                app_data.canonicalize()?.starts_with(&canonical_root),
                "app_data_dir must stay inside disposable root"
            );
            assert!(
                app_local.canonicalize()?.starts_with(&canonical_root),
                "app_local_data_dir must stay inside disposable root"
            );

            avibe_desktop_lib::updater::init(app.handle())?;
            let hub_upd = hub_setup.clone();
            app.listen_any(avibe_desktop_lib::updater::STATE_EVENT, move |event| {
                if let Ok(val) = serde_json::from_str::<Value>(event.payload()) {
                    let _ = hub_upd.updates.send(val);
                }
            });

            // Verify both real bundled pages exist in the compiled asset table.
            assert!(
                app.asset_resolver().get("index.html".into()).is_some(),
                "bundled bootstrap index.html missing"
            );
            let acct_asset = app
                .asset_resolver()
                .get("account/index.html".into())
                .expect("bundled U1 account/index.html missing");
            assert!(
                std::str::from_utf8(acct_asset.bytes())
                    .unwrap_or_default()
                    .contains("avibe-desktop-client-version"),
                "bundled U1 account asset missing version marker"
            );

            let active_origin = Arc::new(Mutex::new(None::<LoopbackOrigin>));
            let store = ConnectionStore::new(app_local.join("connection.json"));
            let record = store.load("Smoke Local").map_err(|e| std::io::Error::other(e.code))?;
            let credentials = Arc::new(MemoryCredentials::default());
            let transport_client = reqwest::Client::builder()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .build()?;
            let coordinator = instance_client::attach(
                app.handle(),
                NativeClientConfig {
                    bundle: bundle_setup.clone(),
                    state: ClientState::new(
                        "Smoke Local".to_owned(),
                        app.package_info().version.to_string(),
                        json!({"phase":"idle","channel":"stable","prereleases":false,"interactive":false}),
                    ),
                    record,
                    store,
                    local_origin: active_origin.clone(),
                },
                Arc::new(LoopbackTransport {
                    client: transport_client,
                    auth_base: auth_url,
                    local_base: local_setup.clone(),
                }),
                credentials.clone(),
                Arc::new(NoSystemPasskey),
            );

            let probe = HttpHealthProbe::new(Duration::from_secs(2))?;
            let host = Arc::new(RuntimeHost::new(
                Arc::new(probe),
                Arc::new(NoopLauncher),
                RuntimeHostSettings {
                    origin_override: Some(local_setup.as_str().trim_end_matches('/').to_owned()),
                    poll_interval: Duration::from_millis(50),
                    ready_timeout: Duration::from_secs(2),
                    probe_timeout: Duration::from_secs(2),
                },
            ));
            app.manage(SmokeBootstrap {
                host,
                latest: Arc::new(Mutex::new(None)),
                active_origin,
                coordinator: coordinator.clone(),
            });
            app.manage(hub_setup.clone());

            let mut window_config = app.config().app.windows[0].clone();
            window_config.url = WebviewUrl::External(bundle_setup.clone());
            let document_window = instance_client::window_created(app.handle()).expect("window_created");
            WebviewWindowBuilder::from_config(app, &window_config)?
                .on_page_load(move |view, payload| {
                    if payload.event() == tauri::webview::PageLoadEvent::Started {
                        instance_client::document_started(view.app_handle(), document_window, payload.url());
                    }
                })
                .initialization_script("localStorage.setItem('i18nextLng', 'en');")
                .initialization_script(instance_client::initial_script(app.handle()).expect("initial_script"))
                .visible(false)
                .build()?;

            let handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                let all_ok = run_all_cases(
                    handle.clone(),
                    hub_setup,
                    root_setup,
                    bundle_setup,
                    local_setup,
                    runtime_state,
                    auth_state,
                    update_url,
                    update_state,
                    public_key,
                    coordinator,
                    credentials,
                    nonce,
                    load_rx,
                    reply_rx,
                    update_rx,
                )
                .await;
                println!("{}", json!({ "event": "summary", "all_ok": all_ok }));
                handle.exit(if all_ok { 0 } else { 1 });
            });
            Ok(())
        })
        .build(context)
        .expect("build desktop_main_flow_smoke");

    app.run(|app, event| {
        if let tauri::RunEvent::ExitRequested { api, code, .. } = event {
            if instance_client::replacing_window_exit(app, code) {
                api.prevent_exit();
            }
        }
    });
}
