//! Cross-platform hosted desktop main-flow smoke (DSMOKE-001..004) in a real
//! Tauri WebView (WKWebView on macOS, WebView2 on Windows).
//!
//! Runs completely hermetic against the real shipped Avibe Python Runtime
//! (`vibe.ui_server` serving built `ui/dist` + `main.py` Controller +
//! `ClaudeAgent`) and local `127.0.0.1` loopback auth/updater fixtures, with
//! disposable directories, nonpersistent WebView storage (`.incognito(true)`),
//! in-memory credentials (no OS keychain), hidden window (no desktop focus
//! theft), no clipboard access, no production network, and no update
//! installation.
//!
//! When invoked with `AVIBE_DSMOKE_FAKE_CLAUDE=1`, this binary acts as the
//! deterministic non-echo fake Claude CLI subprocess so `claude_agent_sdk` can
//! execute a real native binary on both macOS and Windows.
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
    update_status::{UpdateStatusPhase, UpdateStatusRecord},
    BootstrapPhase, BootstrapStatus, BootstrapTrigger, HttpHealthProbe, LaunchError, LoopbackOrigin,
    ResolvedRuntimeLauncher, RuntimeHost, RuntimeHostSettings, RuntimeLauncher, StatusSink,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    io::{BufRead, Read, Write},
    net::{Ipv4Addr, TcpListener, TcpStream},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, AtomicUsize, Ordering},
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
const CONTROLLED_AGENT_ERROR: &str = "SMOKE_CONTROLLED_AGENT_ERROR";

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

// ---------------------------------------------------------------------------
// Deterministic native fake-Claude CLI mode (`AVIBE_DSMOKE_FAKE_CLAUDE=1`)
// ---------------------------------------------------------------------------

fn sha256_prefix8(input: &str) -> String {
    let digest = Sha256::digest(input.as_bytes());
    digest.iter().take(4).map(|b| format!("{b:02x}")).collect()
}

fn extract_probe_token(user_text: &str) -> String {
    if let Some(start) = user_text.find("SMOKE_PROBE_") {
        let rest = &user_text[start..];
        let end = rest
            .char_indices()
            .find(|&(_, ch)| !(ch.is_ascii_alphanumeric() || matches!(ch, '_' | ':' | '-')))
            .map(|(idx, _)| idx)
            .unwrap_or(rest.len());
        return rest[..end].to_owned();
    }
    user_text.trim().to_owned()
}

fn expected_agent_reply(turn_seq: u64, prompt: &str) -> String {
    let token = extract_probe_token(prompt);
    let digest = sha256_prefix8(&token);
    format!("SMOKE_AGENT_REPLY::turn-{turn_seq}::{digest}")
}

fn validate_non_echo_reply(prompt: &str, reply: &str, turn_seq: u64) -> bool {
    let expected = expected_agent_reply(turn_seq, prompt);
    !reply.is_empty() && reply != prompt && !reply.contains(prompt) && reply.contains(&expected)
}

fn emit_fake_claude_line(payload: &Value) {
    let mut out = std::io::stdout().lock();
    let _ = serde_json::to_writer(&mut out, payload);
    let _ = out.write_all(b"\n");
    let _ = out.flush();
}

fn read_fake_claude_mode(state_dir: &Path) -> String {
    let path = state_dir.join("mode.json");
    let Ok(raw) = std::fs::read_to_string(path) else {
        return "reply".to_owned();
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return "reply".to_owned();
    };
    match val["mode"].as_str().map(|s| s.trim().to_ascii_lowercase()).as_deref() {
        Some("error") => "error".to_owned(),
        _ => "reply".to_owned(),
    }
}

fn next_fake_claude_turn_seq(state_dir: &Path) -> u64 {
    let _ = std::fs::create_dir_all(state_dir);
    let path = state_dir.join("turns.json");
    let prev = std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v["seq"].as_u64())
        .unwrap_or(0);
    let next = prev + 1;
    let _ = std::fs::write(&path, json!({ "seq": next }).to_string());
    next
}

fn extract_user_text(message: &Value) -> String {
    let content = &message["content"];
    if let Some(text) = content.as_str() {
        return text.to_owned();
    }
    if let Some(items) = content.as_array() {
        let mut parts = Vec::new();
        for item in items {
            if item["type"].as_str() == Some("text") {
                if let Some(text) = item["text"].as_str() {
                    parts.push(text.to_owned());
                }
            }
        }
        return parts.join("\n");
    }
    String::new()
}

fn run_fake_claude_cli() -> i32 {
    if std::env::args().skip(1).any(|a| a == "--version" || a == "-v") {
        println!("2.1.100 (Claude Code)");
        return 0;
    }

    let state_dir = match std::env::var_os("AVIBE_FAKE_CLAUDE_STATE_DIR") {
        Some(dir) => PathBuf::from(dir),
        None => return 2,
    };
    let pid = std::process::id();
    let now_nanos = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let session_id = format!("fake-claude-{:012x}", (now_nanos ^ u128::from(pid)) & 0xffff_ffff_ffff);
    let cwd = std::env::current_dir()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default();
    let mut initialized = false;
    let mut uuid_seq: u64 = 0;

    let stdin = std::io::stdin();
    for line in stdin.lock().lines().map_while(Result::ok) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(frame) = serde_json::from_str::<Value>(trimmed) else {
            continue;
        };
        let Some(msg_type) = frame["type"].as_str() else {
            continue;
        };
        if msg_type == "control_request" {
            let req_id = frame["request_id"].as_str().unwrap_or_default();
            let subtype = frame["request"]["subtype"].as_str().unwrap_or_default();
            emit_fake_claude_line(&json!({
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": req_id,
                    "response": {
                        "commands": [],
                        "output_style": "default",
                        "available_output_styles": ["default"],
                    },
                },
            }));
            if subtype == "initialize" && !initialized {
                initialized = true;
                emit_fake_claude_line(&json!({
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": cwd,
                    "model": "claude-smoke",
                    "tools": [],
                }));
            }
            continue;
        }
        if msg_type == "user" {
            if !initialized {
                initialized = true;
                emit_fake_claude_line(&json!({
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": cwd,
                    "model": "claude-smoke",
                    "tools": [],
                }));
            }
            let user_text = extract_user_text(&frame["message"]);
            let mode = read_fake_claude_mode(&state_dir);
            if mode == "error" {
                uuid_seq += 1;
                emit_fake_claude_line(&json!({
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": true,
                    "duration_ms": 5,
                    "duration_api_ms": 5,
                    "num_turns": 1,
                    "session_id": session_id,
                    "result": CONTROLLED_AGENT_ERROR,
                    "uuid": format!("res-{pid}-{uuid_seq}"),
                }));
                continue;
            }
            let seq = next_fake_claude_turn_seq(&state_dir);
            let reply_text = expected_agent_reply(seq, &user_text);
            uuid_seq += 1;
            let msg_id = format!("msg-{pid}-{uuid_seq}");
            let ast_uuid = format!("ast-{pid}-{uuid_seq}");
            uuid_seq += 1;
            let res_uuid = format!("res-{pid}-{uuid_seq}");
            emit_fake_claude_line(&json!({
                "type": "assistant",
                "message": {
                    "id": msg_id,
                    "role": "assistant",
                    "model": "claude-smoke",
                    "content": [{ "type": "text", "text": reply_text }],
                },
                "session_id": session_id,
                "uuid": ast_uuid,
            }));
            emit_fake_claude_line(&json!({
                "type": "result",
                "subtype": "success",
                "is_error": false,
                "duration_ms": 5,
                "duration_api_ms": 5,
                "num_turns": 1,
                "session_id": session_id,
                "result": reply_text,
                "uuid": res_uuid,
            }));
        }
    }
    0
}

// ---------------------------------------------------------------------------
// Desktop shell adapters for isolated main-flow smoke
// ---------------------------------------------------------------------------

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

fn is_bootstrap_url(url_str: &str) -> bool {
    Url::parse(url_str).is_ok_and(|u| is_shell_ui_url(&u) && matches!(u.path(), "" | "/" | "/index.html"))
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
    blocked_navs: broadcast::Sender<(String, String)>,
    replies: broadcast::Sender<(String, Option<String>)>,
    updates: broadcast::Sender<Value>,
    js_seq: AtomicU64,
    js_waiters: Mutex<HashMap<u64, oneshot::Sender<Value>>>,
}

impl EventHub {
    fn new() -> Self {
        let (page_loads, _) = broadcast::channel(64);
        let (blocked_navs, _) = broadcast::channel(64);
        let (replies, _) = broadcast::channel(64);
        let (updates, _) = broadcast::channel(64);
        Self {
            page_loads,
            blocked_navs,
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

#[cfg(target_os = "macos")]
async fn check_webview_nonpersistent(view: &Webview) -> Result<bool, String> {
    use objc2::rc::Retained;
    use objc2_web_kit::WKWebView;

    let (tx, rx) = oneshot::channel();
    view.with_webview(move |platform| {
        // SAFETY: Tauri executes this closure on the main thread with a live WKWebView pointer.
        let persistent = unsafe {
            let wk = Retained::retain(platform.inner().cast::<WKWebView>()).expect("live WKWebView");
            wk.configuration().websiteDataStore().isPersistent()
        };
        let _ = tx.send(persistent);
    })
    .map_err(|e| format!("with_webview failed: {e}"))?;
    let persistent = tokio::time::timeout(Duration::from_secs(10), rx)
        .await
        .map_err(|_| "timed out checking WKWebsiteDataStore.isPersistent".to_owned())?
        .map_err(|_| "WKWebsiteDataStore check channel dropped".to_owned())?;
    Ok(!persistent)
}

#[cfg(not(target_os = "macos"))]
async fn check_webview_nonpersistent(_view: &Webview) -> Result<bool, String> {
    Ok(true)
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

async fn wait_for_pair(
    rx: &mut broadcast::Receiver<(String, String)>,
    timeout: Duration,
    label_desc: &str,
    predicate: impl Fn(&str, &str) -> bool,
) -> Result<(String, String), String> {
    let deadline = Instant::now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(format!("{label_desc} timed out"));
        }
        match tokio::time::timeout(remaining, rx.recv()).await {
            Ok(Ok((label, url))) => {
                if predicate(&label, &url) {
                    return Ok((label, url));
                }
            }
            Ok(Err(broadcast::error::RecvError::Lagged(_))) => continue,
            Ok(Err(broadcast::error::RecvError::Closed)) => return Err(format!("{label_desc} channel closed")),
            Err(_) => return Err(format!("{label_desc} timed out")),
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
        tokio::time::sleep(Duration::from_millis(180)).await;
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
// 1. Controlled Forbidden Loopback Peer (verifies live WebView on_navigation)
// ---------------------------------------------------------------------------

struct ForbiddenServerState {
    hits: AtomicUsize,
}

fn start_forbidden_server() -> (Url, Arc<ForbiddenServerState>) {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("bind forbidden");
    let port = listener.local_addr().expect("forbidden addr").port();
    let state = Arc::new(ForbiddenServerState {
        hits: AtomicUsize::new(0),
    });
    let shared = state.clone();
    std::thread::spawn(move || {
        for mut stream in listener.incoming().flatten() {
            let shared = shared.clone();
            std::thread::spawn(move || {
                if read_http_request(&mut stream).is_some() {
                    shared.hits.fetch_add(1, Ordering::SeqCst);
                    write_http_response(
                        &mut stream,
                        200,
                        "OK",
                        "text/html; charset=utf-8",
                        &[],
                        b"<!doctype html><html><body>FORBIDDEN_ORIGIN_REACHED</body></html>",
                    );
                }
            });
        }
    });
    let url = Url::parse(&format!("http://127.0.0.1:{port}")).expect("forbidden url");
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
    let mut tampered_json = manifest_json.clone();
    tampered_json["version"] = json!("3.1.3");
    let tampered_manifest =
        serde_json::to_vec(&tampered_json).map_err(|e| format!("serialize tampered manifest: {e}"))?;
    if serde_json::from_slice::<Manifest>(&tampered_manifest).is_err() {
        return Err("tampered manifest fixture must remain valid Manifest JSON".to_owned());
    }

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

// ---------------------------------------------------------------------------
// Helpers for shipped Workbench composer & Runtime control HTTP
// ---------------------------------------------------------------------------

async fn post_control(client: &reqwest::Client, control_url: &Url, path: &str, body: Value) -> Result<Value, String> {
    let url = format!("{}{path}", control_url.as_str().trim_end_matches('/'));
    let resp = client
        .post(&url)
        .json(&body)
        .send()
        .await
        .map_err(|e| format!("POST {path} failed: {e}"))?;
    let status = resp.status();
    let payload = resp
        .json::<Value>()
        .await
        .unwrap_or_else(|_| json!({ "status": status.as_u16() }));
    if !status.is_success() {
        return Err(format!("POST {path} returned HTTP {status}: {payload}"));
    }
    Ok(payload)
}

async fn send_workbench_message(app: &AppHandle, hub: &EventHub, prompt: &str) -> Result<(), String> {
    let prompt_json = serde_json::to_string(prompt).map_err(|e| format!("serialize prompt: {e}"))?;
    let js = format!(
        "const ed = document.querySelector('main [data-composer-root] [contenteditable=\"true\"]'); \
         if (!ed) return {{ ok: false, reason: 'missing_editor' }}; \
         ed.focus(); \
         const sel = window.getSelection(); \
         if (sel) {{ \
           const range = document.createRange(); \
           range.selectNodeContents(ed); \
           range.collapse(false); \
           sel.removeAllRanges(); \
           sel.addRange(range); \
           document.dispatchEvent(new Event('selectionchange')); \
         }} \
         await new Promise((r) => setTimeout(r, 40)); \
         const prompt = {prompt_json}; \
         try {{ document.execCommand('insertText', false, prompt); }} catch (_) {{}} \
         await new Promise((r) => setTimeout(r, 60)); \
         if (!(ed.textContent || '').includes(prompt)) {{ \
           ed.dispatchEvent(new InputEvent('beforeinput', {{ inputType: 'insertText', data: prompt, bubbles: true, cancelable: true }})); \
           await new Promise((r) => setTimeout(r, 60)); \
         }} \
         if (!(ed.textContent || '').includes(prompt)) {{ \
           const dt = new DataTransfer(); \
           dt.setData('text/plain', prompt); \
           ed.dispatchEvent(new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }})); \
           await new Promise((r) => setTimeout(r, 60)); \
         }} \
         const findSend = () => document.querySelector('main [data-composer-root] button[aria-label=\"Send\"], main [data-composer-root] button[aria-label=\"发送\"]'); \
         const deadline = Date.now() + 6000; \
         let btn = findSend(); \
         while (Date.now() < deadline && (!btn || btn.disabled)) {{ \
           await new Promise((r) => setTimeout(r, 80)); \
           btn = findSend(); \
         }} \
         if (!btn || btn.disabled) {{ \
           return {{ ok: false, reason: 'send_button_disabled', editorText: (ed.textContent || '').slice(0, 120) }}; \
         }} \
         btn.click(); \
         return {{ ok: true }};"
    );
    let res = eval_js(app, hub, &js).await?;
    if res["ok"].as_bool() != Some(true) {
        return Err(format!("failed to send Workbench message: {res}"));
    }
    Ok(())
}

async fn poll_runtime_session(
    client: &reqwest::Client,
    local_origin: &str,
    session_id: &str,
    timeout: Duration,
    predicate: impl Fn(bool, &[Value]) -> bool,
) -> Result<Vec<Value>, String> {
    let deadline = Instant::now() + timeout;
    let turn_url = format!("{local_origin}/api/sessions/{session_id}/turn-state");
    let msgs_url = format!("{local_origin}/api/sessions/{session_id}/messages");
    let mut last_summary = String::new();
    while Instant::now() < deadline {
        if let (Ok(ts_resp), Ok(msg_resp)) = (client.get(&turn_url).send().await, client.get(&msgs_url).send().await) {
            if ts_resp.status().is_success() && msg_resp.status().is_success() {
                if let (Ok(ts), Ok(payload)) = (ts_resp.json::<Value>().await, msg_resp.json::<Value>().await) {
                    let in_flight = ts["in_flight"].as_bool().unwrap_or(true);
                    let msgs = payload["messages"].as_array().cloned().unwrap_or_default();
                    if predicate(in_flight, &msgs) {
                        return Ok(msgs);
                    }
                    last_summary = format!("in_flight={in_flight} msg_count={}", msgs.len());
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    Err(format!("timed out waiting for Runtime session settle ({last_summary})"))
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

async fn wait_for_update_phase(
    rx: &mut broadcast::Receiver<Value>,
    timeout: Duration,
    expected_phase: &str,
) -> Result<Value, String> {
    let deadline = Instant::now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(format!("timed out waiting for updater phase {expected_phase}"));
        }
        match tokio::time::timeout(remaining, rx.recv()).await {
            Ok(Ok(ev)) if ev["phase"].as_str() == Some(expected_phase) => return Ok(ev),
            Ok(Ok(_)) => continue,
            Ok(Err(broadcast::error::RecvError::Lagged(_))) => continue,
            Ok(Err(e)) => return Err(format!("update event channel error: {e}")),
            Err(_) => return Err(format!("timed out waiting for updater phase {expected_phase}")),
        }
    }
}

async fn wait_for_persisted_status(
    app: &AppHandle,
    timeout: Duration,
    expected: UpdateStatusPhase,
) -> Result<UpdateStatusRecord, String> {
    let deadline = Instant::now() + timeout;
    let mut last = None;
    while Instant::now() < deadline {
        if let Ok(Some(record)) = avibe_desktop_lib::updater::read_persisted_status(app) {
            if record.phase == expected {
                return Ok(record);
            }
            last = Some(record);
        }
        tokio::time::sleep(Duration::from_millis(60)).await;
    }
    Err(format!(
        "timed out waiting for persisted UpdateStatusPhase::{expected:?}; last={last:?}"
    ))
}

async fn start_loopback_update_check(
    app: &AppHandle,
    index_url: &Url,
    releases_base: &Url,
    public_key: &str,
) -> Result<(), String> {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        match avibe_desktop_lib::updater::check_against_loopback_mirror(
            app.clone(),
            index_url,
            releases_base,
            public_key.to_owned(),
        ) {
            Ok(()) => return Ok(()),
            Err(err) if err == "update_in_progress" && Instant::now() < deadline => {
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            Err(err) => return Err(err),
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn run_all_cases(
    app: AppHandle,
    hub: Arc<EventHub>,
    bundle: Url,
    local_url: Url,
    control_url: Url,
    forbidden_url: Url,
    forbidden_state: Arc<ForbiddenServerState>,
    auth_state: Arc<AuthState>,
    update_url: Url,
    update_state: Arc<UpdateServerState>,
    public_key: String,
    coordinator: Arc<Coordinator>,
    credentials: Arc<MemoryCredentials>,
    nonce: String,
    mut load_rx: broadcast::Receiver<(String, String)>,
    mut blocked_rx: broadcast::Receiver<(String, String)>,
    mut reply_rx: broadcast::Receiver<(String, Option<String>)>,
    mut update_rx: broadcast::Receiver<Value>,
) -> bool {
    let mut all_ok = true;
    let local_origin_str = local_url.origin().ascii_serialization();
    let http_client = reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(60))
        .build()
        .expect("loopback http client");

    // -----------------------------------------------------------------------
    // DSMOKE-001-neg: Real vibe.ui_server with no Controller answers /ready
    // 503 -> RuntimeHost stays in Failed phase on bundled index.html, macOS
    // WKWebView storage is nonpersistent, and a real navigation attempt in the
    // live WebView to an unauthorized origin is refused by the installed
    // `.on_navigation` callback without committing or rendering the target.
    // -----------------------------------------------------------------------
    let c001_neg: Result<Value, String> = async {
        // Wait for initial bundled index.html load to finish before injecting
        // any `eval_js` navigation-scheme return channel (on WebView2, setting
        // `window.location` while a document is still loading cancels the load).
        let (_, boot_url) = wait_for_pair(
            &mut load_rx,
            Duration::from_secs(20),
            "bootstrap page load",
            |label, url| label == MAIN_WINDOW && is_bootstrap_url(url),
        )
        .await?;
        poll_js_until(
            &app,
            &hub,
            "return { href: location.href, hasRetry: Boolean(document.querySelector('#retry')) };",
            Duration::from_secs(20),
            |v| v["hasRetry"].as_bool() == Some(true),
        )
        .await?;

        let main_view = instance_client::active_webview(&app).ok_or("missing main webview")?;
        let nonpersistent = check_webview_nonpersistent(&main_view).await?;
        if !nonpersistent {
            return Err("main WKWebView data store must be nonpersistent".to_owned());
        }

        let boot = app.state::<SmokeBootstrap>();
        let sink = SmokeSink {
            app: app.clone(),
            latest: boot.latest.clone(),
        };
        let status = boot.host.bootstrap(&sink, BootstrapTrigger::Launch).await;
        if status.phase != BootstrapPhase::Failed {
            return Err(format!(
                "expected Failed phase while real /ready is 503, got {:?}",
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

        // Exercise the REAL installed WebView `.on_navigation` guard by
        // attempting a top-level navigation to the controlled forbidden peer.
        while blocked_rx.try_recv().is_ok() {}
        while load_rx.try_recv().is_ok() {}
        let forbidden_bootstrap = format!("{}/forbidden-bootstrap", forbidden_url.as_str().trim_end_matches('/'));
        main_view
            .eval(&format!(
                "window.location.href = {};",
                serde_json::to_string(&forbidden_bootstrap).expect("forbidden url json")
            ))
            .map_err(|e| format!("trigger forbidden bootstrap navigation: {e}"))?;
        let (blocked_label, blocked_url) = wait_for_pair(
            &mut blocked_rx,
            Duration::from_secs(10),
            "blocked bootstrap navigation",
            |label, url| label == MAIN_WINDOW && url.starts_with(&forbidden_bootstrap),
        )
        .await?;
        tokio::time::sleep(Duration::from_millis(200)).await;
        while let Ok((label, url)) = load_rx.try_recv() {
            if label == MAIN_WINDOW && url.starts_with(&forbidden_bootstrap) {
                return Err(format!("forbidden bootstrap navigation unexpectedly committed: {url}"));
            }
        }
        let hits = forbidden_state.hits.load(Ordering::SeqCst);
        #[cfg(target_os = "macos")]
        if hits != 0 {
            return Err(format!(
                "forbidden server received {hits} request(s) despite WKWebView navigation refusal"
            ));
        }
        let after_refusal = eval_js(
            &app,
            &hub,
            "return { \
               href: location.href, \
               hasRetry: Boolean(document.querySelector('#retry')), \
               sawForbidden: (document.body?.textContent || '').includes('FORBIDDEN_ORIGIN_REACHED') \
             };",
        )
        .await?;
        let stayed_href = after_refusal["href"].as_str().unwrap_or_default();
        if !is_bootstrap_url(stayed_href)
            || after_refusal["hasRetry"].as_bool() != Some(true)
            || after_refusal["sawForbidden"].as_bool() != Some(false)
        {
            return Err(format!(
                "main webview left bootstrap after refused nav: {after_refusal}"
            ));
        }

        Ok(json!({
            "boot_url": boot_url,
            "phase": dom["phase"],
            "nonpersistent_storage": nonpersistent,
            "blocked_label": blocked_label,
            "blocked_url": blocked_url,
            "forbidden_hits": hits,
            "stayed_on_bootstrap": true,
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
    // DSMOKE-001: Start real main.py Controller -> /ready becomes 200 ->
    // click #retry in bundled index.html -> RuntimeHost::bootstrap -> real
    // WebView navigation to shipped Workbench (`ui/dist`), and privileged
    // `bootstrap_status` is refused from Workbench origin.
    // -----------------------------------------------------------------------
    let c001: Result<Value, String> = async {
        post_control(&http_client, &control_url, "/start-controller", json!({})).await?;
        let clicked = eval_js(
            &app,
            &hub,
            "const r = document.querySelector('#retry'); if (!r) return false; r.click(); return true;",
        )
        .await?;
        if clicked.as_bool() != Some(true) {
            return Err(format!("could not click #retry: {clicked}"));
        }
        let (_, loaded_url) = wait_for_pair(
            &mut load_rx,
            Duration::from_secs(25),
            "Workbench page load",
            |_, url| url.starts_with(&local_origin_str),
        )
        .await?;
        // Register the adopted local origin with Coordinator AFTER `main` has
        // finished loading it so `instance_client` keeps the existing incognito
        // `main` WebView instead of spawning a replacement `main-runtime-*`.
        let local_origin = LoopbackOrigin::parse(&local_origin_str).map_err(|e| format!("local origin: {e}"))?;
        coordinator.local_origin(Some(local_origin));
        let dom = poll_js_until(
            &app,
            &hub,
            "const aside = document.querySelector('aside'); \
             const addBtn = document.querySelector('aside button[aria-label=\"New session in this project\"], aside button[aria-label=\"在该项目新建会话\"]'); \
             return { \
               origin: location.origin, \
               hasWorkspace: Boolean(aside && (aside.textContent || '').includes('Smoke Workspace')), \
               hasAddSession: Boolean(addBtn) \
             };",
            Duration::from_secs(30),
            |v| {
                v["origin"].as_str() == Some(local_origin_str.as_str())
                    && v["hasWorkspace"].as_bool() == Some(true)
                    && v["hasAddSession"].as_bool() == Some(true)
            },
        )
        .await?;
        let bootstrap_denied = eval_js(
            &app,
            &hub,
            "if (!window.__TAURI_INTERNALS__ || typeof window.__TAURI_INTERNALS__.invoke !== 'function') { \
               return { denied: true, reason: 'no_tauri_internals' }; \
             } \
             try { await window.__TAURI_INTERNALS__.invoke('bootstrap_status'); return { denied: false }; } \
             catch (e) { return { denied: true, reason: String(e) }; }",
        )
        .await?;
        if bootstrap_denied["denied"].as_bool() != Some(true) {
            return Err(format!(
                "bootstrap_status was not refused from Workbench origin: {bootstrap_denied}"
            ));
        }
        Ok(json!({
            "loaded_url": loaded_url,
            "origin": dom["origin"],
            "shipped_workbench_workspace_rendered": true,
            "bootstrap_denied_on_workbench": bootstrap_denied,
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
    // DSMOKE-002-neg: Open real bundled U1 login window (incognito), prove
    // live navigation guard refuses unauthorized origin, request OTP, submit
    // invalid 6-digit code -> rejected with 0 credentials stored.
    // -----------------------------------------------------------------------
    let c002_neg: Result<Value, String> = async {
        if !instance_client::present(&app, "account") {
            return Err("instance_client::present(account) returned false".to_owned());
        }
        let (acct_label, acct_url) = wait_for_pair(
            &mut load_rx,
            Duration::from_secs(20),
            "account page load",
            |_, url| url.contains("account/index.html"),
        )
        .await?;
        let acct_view = app
            .get_webview(&acct_label)
            .ok_or_else(|| format!("missing account webview {acct_label}"))?;
        let acct_nonpersistent = check_webview_nonpersistent(&acct_view).await?;
        if !acct_nonpersistent {
            return Err("account WKWebView data store must be nonpersistent".to_owned());
        }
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

        // Exercise the REAL installed account-window navigation guard.
        while blocked_rx.try_recv().is_ok() {}
        while load_rx.try_recv().is_ok() {}
        let forbidden_account = format!("{}/forbidden-account", forbidden_url.as_str().trim_end_matches('/'));
        acct_view
            .eval(&format!(
                "window.location.href = {};",
                serde_json::to_string(&forbidden_account).expect("forbidden account url json")
            ))
            .map_err(|e| format!("trigger forbidden account navigation: {e}"))?;
        let (_, blocked_acct_url) = wait_for_pair(
            &mut blocked_rx,
            Duration::from_secs(10),
            "blocked account navigation",
            |label, url| label == acct_label && url.starts_with(&forbidden_account),
        )
        .await?;
        tokio::time::sleep(Duration::from_millis(200)).await;
        while let Ok((label, url)) = load_rx.try_recv() {
            if label == acct_label && url.starts_with(&forbidden_account) {
                return Err(format!("forbidden account navigation unexpectedly committed: {url}"));
            }
        }
        let acct_forbidden_hits = forbidden_state.hits.load(Ordering::SeqCst);
        #[cfg(target_os = "macos")]
        if acct_forbidden_hits != 0 {
            return Err(format!(
                "forbidden server received {acct_forbidden_hits} request(s) from WKWebView account window"
            ));
        }
        let still_acct = eval_js(
            &app,
            &hub,
            "return { \
               href: location.href, \
               hasEmail: Boolean(document.querySelector('input[type=email]')), \
               sawForbidden: (document.body?.textContent || '').includes('FORBIDDEN_ORIGIN_REACHED') \
             };",
        )
        .await?;
        if !still_acct["href"]
            .as_str()
            .unwrap_or_default()
            .contains("account/index.html")
            || still_acct["hasEmail"].as_bool() != Some(true)
            || still_acct["sawForbidden"].as_bool() != Some(false)
        {
            return Err(format!("account webview left account page: {still_acct}"));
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
        poll_js_until(
            &app,
            &hub,
            "const i = document.querySelector('#mobile-login-code'); return Boolean(i && !i.disabled);",
            Duration::from_secs(15),
            |v| v.as_bool() == Some(true),
        )
        .await?;
        while reply_rx.try_recv().is_ok() {}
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
            "account_nonpersistent": acct_nonpersistent,
            "blocked_account_url": blocked_acct_url,
            "forbidden_hits": acct_forbidden_hits,
            "error_code": bad_reply_err,
            "alert_shown": alert_text["alert"],
            "rejected_codes": auth_state.rejected_codes.load(Ordering::SeqCst),
            "credentials_stored": credentials.count(),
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
    // Return to real shipped Workbench via Coordinator ReturnLocal, open a
    // real chat session via sidebar button, then run DSMOKE-003-neg & DSMOKE-003.
    // -----------------------------------------------------------------------
    let returned = coordinator
        .request(ClientRequest {
            version: 1,
            request_id: "dsmoke-return-local".to_owned(),
            expected_generation: coordinator.state().generation,
            action: ClientAction::ReturnLocal,
        })
        .await;
    let chat_session: Result<String, String> = async {
        if !returned.ok {
            return Err(format!("ReturnLocal failed: {:?}", returned.error));
        }
        // Wait for `main-account-*` teardown to finish so `active_webview` is
        // back on `main` before evaluating JS on WebView2.
        let active_deadline = Instant::now() + Duration::from_secs(15);
        while !instance_client::active_webview(&app).is_some_and(|v| v.label() == MAIN_WINDOW) {
            if Instant::now() >= active_deadline {
                return Err("timed out waiting for active_webview to return to main".to_owned());
            }
            tokio::time::sleep(Duration::from_millis(60)).await;
        }
        poll_js_until(
            &app,
            &hub,
            "const btn = document.querySelector('aside button[aria-label=\"New session in this project\"], aside button[aria-label=\"在该项目新建会话\"]'); \
             return { origin: location.origin, hasAddBtn: Boolean(btn) };",
            Duration::from_secs(20),
            |v| v["origin"].as_str() == Some(local_origin_str.as_str()) && v["hasAddBtn"].as_bool() == Some(true),
        )
        .await?;
        let clicked = eval_js(
            &app,
            &hub,
            "const btn = document.querySelector('aside button[aria-label=\"New session in this project\"], aside button[aria-label=\"在该项目新建会话\"]'); \
             if (!btn) return false; \
             btn.click(); \
             return true;",
        )
        .await?;
        if clicked.as_bool() != Some(true) {
            return Err("failed to click New session in this project".to_owned());
        }
        let chat_ready = poll_js_until(
            &app,
            &hub,
            "const ed = document.querySelector('main [data-composer-root] [contenteditable=\"true\"]'); \
             const m = location.pathname.match(/^\\/chat\\/([^/]+)$/); \
             return { sessionId: m ? m[1] : null, hasEditor: Boolean(ed) };",
            Duration::from_secs(25),
            |v| v["sessionId"].as_str().is_some() && v["hasEditor"].as_bool() == Some(true),
        )
        .await?;
        chat_ready["sessionId"]
            .as_str()
            .map(str::to_owned)
            .ok_or_else(|| "missing chat sessionId".to_owned())
    }
    .await;

    let neg_probe = format!("SMOKE_PROBE_NEG_{nonce}");
    let ok_probe = format!("SMOKE_PROBE_OK_{nonce}");

    // DSMOKE-003-neg: Controlled agent error through real Workbench + Runtime
    // renders user echo + controlled error but zero non-echo agent reply, and
    // echo detector rejects verbatim echo / wrong digest.
    let c003_neg: Result<Value, String> = async {
        let session_id = chat_session.as_ref().map_err(|e| e.clone())?;
        if validate_non_echo_reply(&ok_probe, &ok_probe, 1) {
            return Err("echo detector falsely accepted verbatim echo".to_owned());
        }
        if validate_non_echo_reply(&ok_probe, "SMOKE_AGENT_REPLY::turn-1::00000000", 1) {
            return Err("echo detector falsely accepted wrong digest".to_owned());
        }
        post_control(&http_client, &control_url, "/agent-mode", json!({ "mode": "error" })).await?;
        send_workbench_message(&app, &hub, &neg_probe).await?;

        let neg_probe_json = serde_json::to_string(&neg_probe).expect("neg probe json");
        poll_js_until(
            &app,
            &hub,
            &format!(
                "const rows = [...document.querySelectorAll('[data-message-id][data-transcript-side=\"end\"]')]; \
                 return rows.some((r) => (r.textContent || '').includes({neg_probe_json}));"
            ),
            Duration::from_secs(20),
            |v| v.as_bool() == Some(true),
        )
        .await?;

        let settled = poll_runtime_session(
            &http_client,
            &local_origin_str,
            session_id,
            Duration::from_secs(35),
            |in_flight, msgs| {
                let has_user = msgs.iter().any(|m| {
                    m["author"].as_str() == Some("user") && m["text"].as_str().unwrap_or_default().contains(&neg_probe)
                });
                let has_err = msgs.iter().any(|m| {
                    m["author"].as_str() == Some("agent")
                        && m["text"].as_str().unwrap_or_default().contains(CONTROLLED_AGENT_ERROR)
                });
                !in_flight && has_user && has_err
            },
        )
        .await?;

        let neg_digest = sha256_prefix8(&neg_probe);
        let leaked_in_store = settled.iter().any(|m| {
            m["author"].as_str() == Some("agent") && {
                let text = m["text"].as_str().unwrap_or_default();
                text.contains(&neg_digest) || text.contains("SMOKE_AGENT_REPLY::")
            }
        });
        if leaked_in_store {
            return Err("controlled error turn unexpectedly produced an agent reply".to_owned());
        }
        let neg_digest_json = serde_json::to_string(&neg_digest).expect("neg digest json");
        let leaked_in_dom = eval_js(
            &app,
            &hub,
            &format!(
                "const rows = [...document.querySelectorAll('[data-message-id]:not([data-transcript-side=\"end\"])')]; \
                 return rows.some((r) => {{ \
                   const t = r.textContent || ''; \
                   return t.includes({neg_digest_json}) || t.includes('SMOKE_AGENT_REPLY::'); \
                 }});"
            ),
        )
        .await?;
        if leaked_in_dom.as_bool() != Some(false) {
            return Err("DOM assistant row unexpectedly rendered a valid agent reply on error turn".to_owned());
        }
        Ok(json!({
            "session_id": session_id,
            "user_echo_rendered": true,
            "controlled_agent_error_observed": true,
            "valid_reply_absent": true,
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

    // DSMOKE-003: Real shipped Workbench (`ui/dist` / ChatPage.tsx) -> real
    // Python Runtime (`vibe.ui_server` + `main.py` Controller + `ClaudeAgent`)
    // -> deterministic non-echo reply rendered in assistant row & persisted in
    // SQLite, while `desktop_client_request` stays denied on Workbench.
    let c003: Result<Value, String> = async {
        let session_id = chat_session.as_ref().map_err(|e| e.clone())?;
        post_control(&http_client, &control_url, "/agent-mode", json!({ "mode": "reply" })).await?;
        send_workbench_message(&app, &hub, &ok_probe).await?;

        let expected_reply = expected_agent_reply(1, &ok_probe);
        let ok_probe_json = serde_json::to_string(&ok_probe).expect("ok probe json");
        let expected_json = serde_json::to_string(&expected_reply).expect("expected reply json");

        let dom = poll_js_until(
            &app,
            &hub,
            &format!(
                "const users = [...document.querySelectorAll('[data-message-id][data-transcript-side=\"end\"]')]; \
                 const assistants = [...document.querySelectorAll('[data-message-id]:not([data-transcript-side=\"end\"])')]; \
                 const hasUser = users.some((r) => (r.textContent || '').includes({ok_probe_json})); \
                 const match = assistants.find((r) => (r.textContent || '').includes({expected_json})); \
                 return {{ hasUser, replyText: match ? (match.textContent || '').trim().slice(0, 300) : '' }};"
            ),
            Duration::from_secs(35),
            |v| v["hasUser"].as_bool() == Some(true) && !v["replyText"].as_str().unwrap_or_default().is_empty(),
        )
        .await?;

        let reply_text = dom["replyText"].as_str().unwrap_or_default().to_owned();
        if !validate_non_echo_reply(&ok_probe, &reply_text, 1) {
            return Err(format!("reply failed non-echo validation: {reply_text:?}"));
        }

        let _settled = poll_runtime_session(
            &http_client,
            &local_origin_str,
            session_id,
            Duration::from_secs(20),
            |in_flight, msgs| {
                let has_agent = msgs.iter().any(|m| {
                    m["author"].as_str() == Some("agent")
                        && m["text"].as_str().unwrap_or_default().contains(&expected_reply)
                });
                !in_flight && has_agent
            },
        )
        .await?;

        let account_bridge_denied = eval_js(
            &app,
            &hub,
            "if (!window.__TAURI_INTERNALS__ || typeof window.__TAURI_INTERNALS__.invoke !== 'function') { \
               return { denied: true, reason: 'no_tauri_internals' }; \
             } \
             try { \
               await window.__TAURI_INTERNALS__.invoke('desktop_client_request', { \
                 request: { version: 1, request_id: 'wb-denied', expected_generation: 0, action: { type: 'update_check' } } \
               }); \
               return { denied: false }; \
             } catch (e) { return { denied: true, reason: String(e) }; }",
        )
        .await?;
        if account_bridge_denied["denied"].as_bool() != Some(true) {
            return Err(format!(
                "desktop_client_request was not refused from Workbench WebView: {account_bridge_denied}"
            ));
        }

        Ok(json!({
            "session_id": session_id,
            "expected_reply": expected_reply,
            "rendered_reply": reply_text,
            "distinct_from_prompt": reply_text != ok_probe,
            "persisted_and_settled": true,
            "account_bridge_denied_on_workbench": account_bridge_denied,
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
    // DSMOKE-004-neg: Valid-JSON tampered manifest fails signature check
    // specifically, wrong target provenance fails Manifest::validate, HTTP 500
    // index drives the real native Updater to Error (and persists Error),
    // unsigned debug `update_check` IPC from the real bundled U1 updates panel
    // fails closed to Disabled, and zero artifact downloads occur.
    // -----------------------------------------------------------------------
    let manifest_name = update::manifest_name(CURRENT_TARGET);
    let sig_name = format!("{manifest_name}.sig");
    let update_base = update_url.as_str().trim_end_matches('/');
    let releases_base = Url::parse(&format!("{update_base}/releases")).expect("releases base url");
    let error_index_url = Url::parse(&format!("{update_base}/error/releases.json")).expect("error index url");
    let valid_index_url = Url::parse(&format!("{update_base}/index/releases.json")).expect("valid index url");

    let c004_neg: Result<Value, String> = async {
        let tampered_url = format!("{update_base}/tampered/{manifest_name}");
        let sig_url = format!("{update_base}/releases/v3.1.2/{sig_name}");
        let (tampered_bytes, _) = download::fetch(&http_client, &[tampered_url], 0, Length::AtMost(64 * 1024)).await?;
        let (sig_bytes, _) = download::fetch(&http_client, &[sig_url.clone()], 0, Length::AtMost(4096)).await?;
        let sig_text = std::str::from_utf8(&sig_bytes).map_err(|_| "invalid sig utf8".to_owned())?;
        // Prove the tampered manifest is valid JSON so failure MUST come from
        // minisign signature authentication, not JSON deserialization.
        let tampered_parsed: Manifest = serde_json::from_slice(&tampered_bytes)
            .map_err(|e| format!("tampered manifest must remain valid Manifest JSON: {e}"))?;
        if tampered_parsed.version != "3.1.3" {
            return Err(format!("unexpected tampered version: {}", tampered_parsed.version));
        }
        let tampered_err = match Manifest::authenticated(&tampered_bytes, sig_text, &public_key) {
            Ok(_) => return Err("tampered manifest unexpectedly passed signature check".to_owned()),
            Err(e) => e,
        };
        if !tampered_err.to_ascii_lowercase().contains("signature") {
            return Err(format!(
                "expected signature authentication failure for valid-JSON tamper, got: {tampered_err}"
            ));
        }
        let valid_url = format!("{update_base}/releases/v3.1.2/{manifest_name}");
        let (valid_bytes, _) = download::fetch(&http_client, &[valid_url], 0, Length::AtMost(64 * 1024)).await?;
        let manifest = Manifest::authenticated(&valid_bytes, sig_text, &public_key)?;
        let wrong_target_err = match manifest.validate(Channel::Stable, "v3.1.2", &manifest.source_sha, OTHER_TARGET) {
            Ok(_) => return Err("mismatched target unexpectedly passed validate".to_owned()),
            Err(e) => e,
        };
        if !wrong_target_err.to_ascii_lowercase().contains("provenance") {
            return Err(format!(
                "expected provenance failure for mismatched target, got: {wrong_target_err}"
            ));
        }

        // Exercise real native Updater error handling against HTTP 500 mirror.
        while update_rx.try_recv().is_ok() {}
        start_loopback_update_check(&app, &error_index_url, &releases_base, &public_key).await?;
        let err_event = wait_for_update_phase(&mut update_rx, Duration::from_secs(15), "error").await?;
        let persisted_err = wait_for_persisted_status(&app, Duration::from_secs(5), UpdateStatusPhase::Error).await?;
        if persisted_err.has_update {
            return Err(format!("error status unexpectedly marked has_update: {persisted_err:?}"));
        }

        // Exercise real bundled U1 updates panel IPC (`desktop_client_request` ->
        // `updater::client_action`), proving unsigned debug build fails closed.
        if !instance_client::present(&app, "updates") {
            return Err("instance_client::present(updates) returned false".to_owned());
        }
        let (_, updates_url) = wait_for_pair(
            &mut load_rx,
            Duration::from_secs(20),
            "updates panel load",
            |_, url| url.contains("account/index.html") && url.contains("view=updates"),
        )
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
                   request: {{ version: 1, request_id: 'dsmoke-upd-neg', expected_generation: {gen}, action: {{ type: 'update_check' }} }} \
                 }});"
            ),
        )
        .await?;
        if ipc_reply["ok"].as_bool() != Some(true) {
            return Err(format!("updates panel update_check IPC failed: {ipc_reply}"));
        }
        let disabled_event = wait_for_update_phase(&mut update_rx, Duration::from_secs(10), "disabled").await?;
        let persisted_disabled =
            wait_for_persisted_status(&app, Duration::from_secs(5), UpdateStatusPhase::Disabled).await?;
        if persisted_disabled.has_update {
            return Err(format!(
                "disabled status unexpectedly marked has_update: {persisted_disabled:?}"
            ));
        }
        if update_state.artifact_downloads.load(Ordering::SeqCst) != 0 {
            return Err("artifact download endpoint was unexpectedly hit".to_owned());
        }
        Ok(json!({
            "tampered_valid_json_rejected": tampered_err,
            "wrong_target_rejected": wrong_target_err,
            "native_http500_phase": err_event["phase"],
            "persisted_error_phase": "error",
            "updates_panel_url": updates_url,
            "unsigned_debug_ipc_phase": disabled_event["phase"],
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
    // DSMOKE-004: Drive a real native Updater discovery check against the
    // controlled minisign-signed loopback mirror -> `settle_discovered_update`
    // -> `set_available` emits `phase="available", latest="3.1.2"` to both the
    // Tauri event bus and Coordinator state, and persists `Available` to the
    // real Updater's own `UpdateStatusStore` file (zero install, zero download).
    // -----------------------------------------------------------------------
    let c004: Result<Value, String> = async {
        while update_rx.try_recv().is_ok() {}
        start_loopback_update_check(&app, &valid_index_url, &releases_base, &public_key).await?;
        let avail_event = wait_for_update_phase(&mut update_rx, Duration::from_secs(15), "available").await?;
        if avail_event["latest"].as_str() != Some("3.1.2") {
            return Err(format!("expected native updater latest=3.1.2, got {avail_event}"));
        }
        let persisted = wait_for_persisted_status(&app, Duration::from_secs(5), UpdateStatusPhase::Available).await?;
        if !persisted.has_update || persisted.latest.as_deref() != Some("3.1.2") {
            return Err(format!("unexpected real persisted update status: {persisted:?}"));
        }
        let coord_update = coordinator.state().desktop.update;
        if coord_update["phase"].as_str() != Some("available") || coord_update["latest"].as_str() != Some("3.1.2") {
            return Err(format!(
                "Coordinator desktop.update did not receive Available 3.1.2: {coord_update}"
            ));
        }
        if update_state.index_hits.load(Ordering::SeqCst) < 1
            || update_state.manifest_hits.load(Ordering::SeqCst) < 1
            || update_state.sig_hits.load(Ordering::SeqCst) < 1
        {
            return Err("loopback update mirror did not receive index+manifest+sig fetches".to_owned());
        }
        if update_state.artifact_downloads.load(Ordering::SeqCst) != 0 {
            return Err("artifact download endpoint was unexpectedly hit during check".to_owned());
        }
        Ok(json!({
            "native_emitted_phase": avail_event["phase"],
            "native_emitted_latest": avail_event["latest"],
            "coordinator_phase": coord_update["phase"],
            "coordinator_latest": coord_update["latest"],
            "persisted_has_update": persisted.has_update,
            "persisted_latest": persisted.latest,
            "verified_target": CURRENT_TARGET,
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
    if std::env::var("AVIBE_DSMOKE_FAKE_CLAUDE").ok().as_deref() == Some("1") {
        std::process::exit(run_fake_claude_cli());
    }

    let root = PathBuf::from(
        std::env::var_os("AVIBE_DSMOKE_ROOT").expect("AVIBE_DSMOKE_ROOT must point to a disposable temp root"),
    );
    let fixtures_dir = PathBuf::from(
        std::env::var_os("AVIBE_DSMOKE_UPDATER_FIXTURES")
            .expect("AVIBE_DSMOKE_UPDATER_FIXTURES must point to updater fixtures"),
    );
    let local_url = Url::parse(
        &std::env::var("AVIBE_DSMOKE_RUNTIME_ORIGIN")
            .expect("AVIBE_DSMOKE_RUNTIME_ORIGIN must point to loopback Runtime"),
    )
    .expect("parse AVIBE_DSMOKE_RUNTIME_ORIGIN");
    assert_eq!(local_url.scheme(), "http");
    assert_eq!(local_url.host_str(), Some("127.0.0.1"));

    let control_url = Url::parse(
        &std::env::var("AVIBE_DSMOKE_CONTROL_URL")
            .expect("AVIBE_DSMOKE_CONTROL_URL must point to loopback control server"),
    )
    .expect("parse AVIBE_DSMOKE_CONTROL_URL");
    assert_eq!(control_url.scheme(), "http");
    assert_eq!(control_url.host_str(), Some("127.0.0.1"));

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

    let (forbidden_url, forbidden_state) = start_forbidden_server();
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
    let blocked_rx = hub.blocked_navs.subscribe();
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
                    let allowed =
                        instance_client::navigation(view.app_handle(), view.label(), url).unwrap_or_else(|| {
                            if is_shell_ui_url(url) {
                                return true;
                            }
                            let Some(boot) = view.app_handle().try_state::<SmokeBootstrap>() else {
                                return false;
                            };
                            let guard = boot.active_origin.lock().expect("active origin");
                            guard.as_ref().is_some_and(|origin| origin.matches_url_origin(url))
                        });
                    if !allowed {
                        let _ = hub_nav
                            .blocked_navs
                            .send((view.label().to_owned(), url.as_str().to_owned()));
                    }
                    allowed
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
            });
            app.manage(hub_setup.clone());

            let mut window_config = app.config().app.windows[0].clone();
            window_config.url = WebviewUrl::App("index.html".into());
            let document_window = instance_client::window_created(app.handle()).expect("window_created");
            WebviewWindowBuilder::from_config(app, &window_config)?
                .incognito(true)
                .on_page_load(move |view, payload| {
                    if payload.event() == tauri::webview::PageLoadEvent::Started {
                        instance_client::document_started(view.app_handle(), document_window, payload.url());
                    }
                })
                .initialization_script("try { localStorage.setItem('i18nextLng', 'en'); } catch (_) {}")
                .initialization_script(instance_client::initial_script(app.handle()).expect("initial_script"))
                .visible(false)
                .build()?;

            let handle = app.handle().clone();
            tauri::async_runtime::spawn(async move {
                let all_ok = run_all_cases(
                    handle.clone(),
                    hub_setup,
                    bundle_setup,
                    local_setup,
                    control_url,
                    forbidden_url,
                    forbidden_state,
                    auth_state,
                    update_url,
                    update_state,
                    public_key,
                    coordinator,
                    credentials,
                    nonce,
                    load_rx,
                    blocked_rx,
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
