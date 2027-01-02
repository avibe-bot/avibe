//! Cross-platform hosted desktop main-flow smoke (DSMOKE-001..005) in a real
//! Tauri WebView (WKWebView on macOS, WebView2 on Windows).
//!
//! Mounted exclusively inside the ephemeral test-only assembly created by
//! `run_desktop_main_flow_smoke.py` so it runs on the process main thread and
//! drives the shipped `Shell`, `bootstrap_status`, `bootstrap_retry`,
//! `spawn_bootstrap`, `open_workbench`, `shell_navigation`,
//! `instance_client`, and `updater` internals directly without adding any
//! test-only exports to production `desktop/src-tauri/src/`. Every navigation
//! goes through the shell's own rule, `shell_navigation`.
//!
//! Runs hermetic against the real shipped Avibe Python Runtime
//! (`vibe.ui_server` serving built `ui/dist` + `main.py` Controller +
//! `ClaudeAgent`) and local `127.0.0.1` loopback auth/updater fixtures, with
//! disposable directories, nonpersistent WebView storage (`.incognito(true)`),
//! in-memory credentials (no OS keychain), hidden window (no desktop focus
//! theft), no clipboard access, and no update installation. The one
//! production read is DSMOKE-005's (macOS only): the Workbench fetches the
//! public pinned Vault sandbox release from `https://sandbox.avibe.bot`, as it
//! does for every user, without credentials and without creating a passkey.
//! The case also asks that origin for the release's frame document once,
//! itself, so a failure says whether the origin answered.
//!
//! Each check prints one JSON line with its named ID (`DSMOKE-001`..`DSMOKE-005`
//! and `-neg` negative controls). Exit code is 0 iff every check passes: 8 on
//! Windows, 10 on macOS.

use crate::{
    desktop_context,
    instance_client::{self, NativeClientConfig},
    notifications::Notifications,
    spawn_bootstrap, updater, DeepLinks, Shell, ACTIVITY_IDLE, ACTIVITY_MONITOR,
};
use async_trait::async_trait;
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
    BootstrapLog, BootstrapTrigger, HttpHealthProbe, LaunchError, ResolvedRuntimeLauncher, RuntimeHost,
    RuntimeHostSettings, RuntimeLauncher,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::HashMap,
    io::{Read, Write},
    net::{Ipv4Addr, TcpListener, TcpStream},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime},
};
use tauri::{
    utils::config::AppDirectoriesOverride, AppHandle, Listener, Manager, Webview, WebviewUrl, WebviewWindowBuilder,
};
use tokio::sync::{broadcast, oneshot};
use url::Url;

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
// Deterministic non-echo reply digest contract shared with `dsmoke_fake_claude`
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

fn is_bootstrap_url(url_str: &str) -> bool {
    Url::parse(url_str).is_ok_and(|u| is_shell_ui_url(&u) && matches!(u.path(), "" | "/" | "/index.html"))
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

async fn eval_js_with_timeout(app: &AppHandle, hub: &EventHub, body: &str, timeout: Duration) -> Result<Value, String> {
    let seq = hub.js_seq.fetch_add(1, Ordering::SeqCst);
    let (tx, rx) = oneshot::channel();
    hub.js_waiters.lock().expect("js waiters").insert(seq, tx);
    let view = instance_client::active_webview(app).ok_or_else(|| "no active webview".to_owned())?;
    let script = format!(
        "Promise.resolve().then(async () => {{ \
           if (document.readyState !== 'complete') {{ \
             await new Promise((r) => window.addEventListener('load', r, {{ once: true }})); \
           }} \
           {body} \
         }})\
         .then((v) => {{ window.location = 'avibe-dsmoke-result://probe?seq={seq}&value=' + encodeURIComponent(JSON.stringify(v === undefined ? null : v)); }})\
         .catch((e) => {{ window.location = 'avibe-dsmoke-result://probe?seq={seq}&value=' + encodeURIComponent(JSON.stringify({{ __js_error: String(e) }})); }});"
    );
    view.eval(&script).map_err(|e| format!("eval failed: {e}"))?;
    match tokio::time::timeout(timeout, rx).await {
        Ok(Ok(val)) => Ok(val),
        Ok(Err(_)) => Err("js result channel dropped".to_owned()),
        Err(_) => {
            hub.js_waiters.lock().expect("js waiters").remove(&seq);
            Err("js evaluation timed out".to_owned())
        }
    }
}

async fn eval_js(app: &AppHandle, hub: &EventHub, body: &str) -> Result<Value, String> {
    eval_js_with_timeout(app, hub, body, Duration::from_secs(15)).await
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

async fn wait_for_verify_otp_reply(
    rx: &mut broadcast::Receiver<(String, Option<String>)>,
    timeout: Duration,
    label_desc: &str,
) -> Result<Option<String>, String> {
    let deadline = Instant::now() + timeout;
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(format!("timed out waiting for VerifyOtp {label_desc} reply"));
        }
        match tokio::time::timeout(remaining, rx.recv()).await {
            Ok(Ok((action, err))) if action == "VerifyOtp" => return Ok(err),
            Ok(Ok(_)) => continue,
            Ok(Err(broadcast::error::RecvError::Lagged(_))) => continue,
            Ok(Err(e)) => return Err(format!("reply channel error: {e}")),
            Err(_) => return Err(format!("timed out waiting for VerifyOtp {label_desc} reply")),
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
        let attempt_timeout = deadline
            .saturating_duration_since(Instant::now())
            .min(Duration::from_secs(4));
        if let Ok(val) = eval_js_with_timeout(app, hub, body, attempt_timeout).await {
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
        if let Ok(Some(record)) = updater::read_persisted_status(app) {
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
        match updater::check_against_loopback_mirror(app.clone(), index_url, releases_base, public_key.to_owned()) {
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

        if !spawn_bootstrap(app.clone(), BootstrapTrigger::Launch) {
            return Err("shipped spawn_bootstrap(Launch) did not start".to_owned());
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
        let idle_deadline = Instant::now() + Duration::from_secs(5);
        while !app
            .try_state::<Shell>()
            .is_some_and(|shell| shell.activity.load(Ordering::SeqCst) == ACTIVITY_IDLE)
        {
            if Instant::now() >= idle_deadline {
                return Err("shipped Shell did not return to idle after Failed bootstrap".to_owned());
            }
            tokio::time::sleep(Duration::from_millis(40)).await;
        }
        let ipc_status = eval_js(
            &app,
            &hub,
            "return await window.__TAURI_INTERNALS__.invoke('bootstrap_status');",
        )
        .await?;
        if ipc_status["phase"].as_str() != Some("failed") {
            return Err(format!(
                "shipped bootstrap_status IPC did not report failed phase: {ipc_status}"
            ));
        }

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
    // click #retry in bundled index.html -> shipped lib.rs `bootstrap_retry` ->
    // `spawn_bootstrap` -> `open_workbench` -> `set_active_origin` -> real
    // WebView navigation to shipped Workbench (`ui/dist`) + `start_runtime_monitor`,
    // and privileged `bootstrap_status` is refused from Workbench origin.
    // -----------------------------------------------------------------------
    let c001: Result<Value, String> = async {
        post_control(&http_client, &control_url, "/start-controller", json!({})).await?;
        let clicked = eval_js(
            &app,
            &hub,
            "const r = document.querySelector('#retry'); if (!r) return false; setTimeout(() => r.click(), 30); return true;",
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
        let monitor_deadline = Instant::now() + Duration::from_secs(5);
        while !app
            .try_state::<Shell>()
            .is_some_and(|shell| shell.activity.load(Ordering::SeqCst) == ACTIVITY_MONITOR)
        {
            if Instant::now() >= monitor_deadline {
                return Err("shipped open_workbench did not transition Shell to monitoring".to_owned());
            }
            tokio::time::sleep(Duration::from_millis(40)).await;
        }
        let recorded_origin = app.try_state::<Shell>().and_then(|shell| {
            shell
                .active_origin
                .lock()
                .ok()
                .and_then(|origin| origin.as_ref().map(|value| value.as_str().to_owned()))
        });
        if recorded_origin.as_deref() != Some(local_origin_str.as_str()) {
            return Err(format!(
                "shipped set_active_origin recorded {recorded_origin:?}, expected {local_origin_str:?}"
            ));
        }
        let dom = poll_js_until(
            &app,
            &hub,
            "const aside = document.querySelector('aside'); \
             const addBtn = document.querySelector('aside button[aria-label=\"New in Smoke Workspace\"], aside button[aria-label=\"在 Smoke Workspace 里新开\"]'); \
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
        let runtime_deadline = Instant::now() + Duration::from_secs(10);
        while !instance_client::active_webview(&app).is_some_and(|v| instance_client::is_current_runtime(&v)) {
            if Instant::now() >= runtime_deadline {
                return Err("timed out waiting for current runtime webview before bootstrap_status check".to_owned());
            }
            tokio::time::sleep(Duration::from_millis(40)).await;
        }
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
            "shipped_shell_monitoring": true,
            "shell_active_origin": recorded_origin,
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

    // Mark the pre-sign-in Workbench document before opening the account view
    // so the post-sign-in ReturnHome wait can verify a new document actually
    // loaded rather than clicking `+` inside the unloading old document.
    let pre_signin_doc_marked = if instance_client::active_webview(&app)
        .is_some_and(|v| instance_client::is_current_runtime(&v))
    {
        eval_js(
            &app,
            &hub,
            "window.__dsmokePreSignInDoc = true; return window.__dsmokePreSignInDoc === true;",
        )
        .await
        .ok()
        .and_then(|v| v.as_bool())
            == Some(true)
    } else {
        false
    };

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

        let submit_email_js = format!(
            "const input = document.querySelector('input[type=email]'); \
             if (!input) return false; \
             Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, {SMOKE_EMAIL:?}); \
             input.dispatchEvent(new Event('input', {{ bubbles: true }})); \
             const form = document.querySelector('form'); \
             if (!form) return false; \
             const waitBtn = Date.now() + 3000; \
             while (Date.now() < waitBtn) {{ \
               const submit = form.querySelector('button[type=submit]'); \
               if (!submit || !submit.disabled) break; \
               await new Promise((r) => setTimeout(r, 40)); \
             }} \
             await new Promise((r) => setTimeout(r, 60)); \
             form.requestSubmit(); \
             return true;"
        );
        let deadline = Instant::now() + Duration::from_secs(20);
        let mut next_submit = Instant::now();
        let mut attempts = 0u32;
        while coordinator.state().account.status != AccountStatus::Verifying {
            if Instant::now() >= deadline {
                return Err(format!(
                    "coordinator did not reach Verifying after {attempts} attempt(s): {:?}",
                    coordinator.state().account.status
                ));
            }
            if Instant::now() >= next_submit && attempts < 3 {
                attempts += 1;
                let submitted = eval_js(&app, &hub, &submit_email_js).await?;
                if submitted.as_bool() != Some(true) && coordinator.state().account.status != AccountStatus::Verifying {
                    return Err("failed to submit email form".to_owned());
                }
                next_submit = Instant::now() + Duration::from_secs(3);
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
        let bad_reply_err = wait_for_verify_otp_reply(&mut reply_rx, Duration::from_secs(15), "invalid-code").await?;
        // Wait for the account UI to finish settling (alert rendered and input re-enabled)
        // on any VerifyOtp error reply before returning, so an unexpected error such as
        // `busy` does not leave the code input locked when DSMOKE-002 runs next.
        let settled_alert = if bad_reply_err.is_some() {
            let settle_timeout = if bad_reply_err.as_deref() == Some("invalid_or_expired") {
                Duration::from_secs(15)
            } else {
                Duration::from_secs(5)
            };
            Some(
                poll_js_until(
                    &app,
                    &hub,
                    "const a = document.querySelector('#mobile-login-code-feedback [role=alert]'); \
                     const i = document.querySelector('#mobile-login-code'); \
                     return { \
                       present: Boolean(i), \
                       alert: a ? a.textContent : '', \
                       enabled: Boolean(i && !i.disabled) \
                     };",
                    settle_timeout,
                    |v| {
                        if v["present"].as_bool() == Some(false) {
                            return true;
                        }
                        !v["alert"].as_str().unwrap_or_default().trim().is_empty()
                            && v["enabled"].as_bool() == Some(true)
                    },
                )
                .await,
            )
        } else {
            None
        };
        if bad_reply_err.as_deref() != Some("invalid_or_expired") {
            return Err(format!("expected invalid_or_expired for bad code, got {bad_reply_err:?}"));
        }
        let alert_text = settled_alert.expect("settled_alert polled for invalid_or_expired")?;
        if alert_text["present"].as_bool() != Some(true) {
            return Err(format!("code input disappeared after invalid code: {alert_text}"));
        }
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
        poll_js_until(
            &app,
            &hub,
            "const i = document.querySelector('#mobile-login-code'); return Boolean(i && !i.disabled);",
            Duration::from_secs(15),
            |v| v.as_bool() == Some(true),
        )
        .await?;
        while load_rx.try_recv().is_ok() {}
        while reply_rx.try_recv().is_ok() {}
        let submitted_good = eval_js(
            &app,
            &hub,
            &format!(
                "const input = document.querySelector('#mobile-login-code'); \
                 if (!input || input.disabled) return false; \
                 const setVal = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set; \
                 setVal.call(input, {SMOKE_VALID_CODE:?}); \
                 input.dispatchEvent(new Event('input', {{ bubbles: true }})); \
                 return true;"
            ),
        )
        .await?;
        if submitted_good.as_bool() != Some(true) {
            return Err("failed to submit valid verification code".to_owned());
        }
        let good_reply_err = wait_for_verify_otp_reply(&mut reply_rx, Duration::from_secs(20), "valid-code").await?;
        if let Some(err_code) = good_reply_err {
            return Err(format!(
                "VerifyOtp valid-code reply failed with error {err_code:?} (coordinator status: {:?})",
                coordinator.state().account.status
            ));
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
    // Return to real shipped Workbench (wait for AccountApp's automatic
    // post-sign-in ReturnHome + Workbench reload first, falling back to
    // Coordinator ReturnLocal only if still on the account view), open a
    // real chat session via sidebar button, then run DSMOKE-003-neg & DSMOKE-003.
    // -----------------------------------------------------------------------
    let auto_return_deadline = Instant::now() + Duration::from_secs(10);
    let mut auto_returned = false;
    while Instant::now() < auto_return_deadline {
        if instance_client::active_webview(&app).is_some_and(|v| instance_client::is_current_runtime(&v)) {
            auto_returned = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(60)).await;
    }
    let returned = if auto_returned {
        None
    } else {
        let deadline = Instant::now() + Duration::from_secs(5);
        let mut attempt = 0u32;
        Some(loop {
            attempt += 1;
            let reply = coordinator
                .request(ClientRequest {
                    version: 1,
                    request_id: format!("dsmoke-return-local-{attempt}"),
                    expected_generation: coordinator.state().generation,
                    action: ClientAction::ReturnLocal,
                })
                .await;
            if reply.ok
                || reply.error.as_ref().map(|e| e.code.as_str()) != Some("stale_generation")
                || Instant::now() >= deadline
            {
                break reply;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        })
    };
    let chat_session: Result<String, String> = async {
        if let Some(reply) = returned {
            if !reply.ok {
                return Err(format!("ReturnLocal failed: {:?}", reply.error));
            }
        }
        // Wait for `main-account-*` teardown to finish so `active_webview` is
        // back on the active local Runtime WebView (`main` or `main-runtime-*`)
        // before evaluating JS on WebView2.
        let active_deadline = Instant::now() + Duration::from_secs(15);
        while !instance_client::active_webview(&app).is_some_and(|v| instance_client::is_current_runtime(&v)) {
            if Instant::now() >= active_deadline {
                return Err("timed out waiting for active_webview to return to current runtime".to_owned());
            }
            tokio::time::sleep(Duration::from_millis(60)).await;
        }
        if auto_returned {
            if !pre_signin_doc_marked {
                return Err("pre-sign-in home document mark was not set before opening account view".to_owned());
            }
            // AccountApp's ReturnHome navigates the runtime WebView back to
            // the local Workbench root. Wait passively for that load first so
            // eval_js (which routes through window.location) does not race an
            // in-flight navigation, then confirm the pre-sign-in document mark
            // is gone before clicking `+`. Never reload the page in the test.
            let reload_deadline = Instant::now() + Duration::from_secs(30);
            if let Err(err) = wait_for_pair(
                &mut load_rx,
                Duration::from_secs(30),
                "Workbench home reload after sign-in",
                |label, url| {
                    instance_client::active_webview(&app).is_some_and(|v| v.label() == label)
                        && url.starts_with(&local_origin_str)
                },
            )
            .await
            {
                eprintln!("dsmoke: post-sign-in home reload wait did not settle: {err}");
            }
            let remaining = reload_deadline.saturating_duration_since(Instant::now());
            if poll_js_until(
                &app,
                &hub,
                "return { \
                   origin: location.origin, \
                   preSignInMark: Boolean(window.__dsmokePreSignInDoc) \
                 };",
                remaining.max(Duration::from_secs(3)),
                |v| {
                    v["origin"].as_str() == Some(local_origin_str.as_str())
                        && v["preSignInMark"].as_bool() == Some(false)
                },
            )
            .await
            .is_err()
            {
                return Err("the home did not load again after the sign-in".to_owned());
            }
        }
        // On Windows, a replacement `main-runtime-*` child created while the
        // physical window was hidden can inherit collapsed bounds so Workbench
        // stays below the `md` desktop sidebar breakpoint (`useIsDesktop()`).
        if let Some(win) = app.get_window(MAIN_WINDOW) {
            let _ = win.set_size(tauri::LogicalSize::new(1200.0, 800.0));
        }
        if let Some(view) = instance_client::active_webview(&app) {
            if view.label() != MAIN_WINDOW {
                let _ = view.set_position(tauri::LogicalPosition::new(0.0, 0.0));
                let _ = view.set_size(tauri::LogicalSize::new(1200.0, 800.0));
            }
        }
        poll_js_until(
            &app,
            &hub,
            "const btn = document.querySelector('aside button[aria-label=\"New in Smoke Workspace\"], aside button[aria-label=\"在 Smoke Workspace 里新开\"]'); \
             return { \
               origin: location.origin, \
               pathname: location.pathname, \
               innerWidth: window.innerWidth, \
               innerHeight: window.innerHeight, \
               hasAside: Boolean(document.querySelector('aside')), \
               hasAddBtn: Boolean(btn), \
               text: (document.body?.innerText || '').slice(0, 140) \
             };",
            Duration::from_secs(20),
            |v| v["origin"].as_str() == Some(local_origin_str.as_str()) && v["hasAddBtn"].as_bool() == Some(true),
        )
        .await?;
        let clicked = eval_js(
            &app,
            &hub,
            "const btn = document.querySelector('aside button[aria-label=\"New in Smoke Workspace\"], aside button[aria-label=\"在 Smoke Workspace 里新开\"]'); \
             if (!btn) return false; \
             btn.click(); \
             return true;",
        )
        .await?;
        if clicked.as_bool() != Some(true) {
            return Err("failed to click New in Smoke Workspace".to_owned());
        }
        // With Topics always on and a partner bot present, `+` opens NewTopicPicker;
        // pick the Temporary Agent entry (`data-new-topic-with=""`) so the session uses
        // the seeded default Claude backend (`dsmoke_fake_claude`). If no partner exists,
        // `+` navigates directly to `/chat/...`.
        let picker_state = poll_js_until(
            &app,
            &hub,
            "const tempBtn = document.querySelector('[data-new-topic-picker] button[data-new-topic-with=\"\"]'); \
             const onChat = /^\\/chat\\/[^/]+$/.test(location.pathname); \
             return { hasTempBtn: Boolean(tempBtn), onChat };",
            Duration::from_secs(15),
            |v| v["hasTempBtn"].as_bool() == Some(true) || v["onChat"].as_bool() == Some(true),
        )
        .await?;
        if picker_state["hasTempBtn"].as_bool() == Some(true) {
            let picked = eval_js(
                &app,
                &hub,
                "const btn = document.querySelector('[data-new-topic-picker] button[data-new-topic-with=\"\"]'); \
                 if (!btn) return false; \
                 btn.click(); \
                 return true;",
            )
            .await?;
            if picked.as_bool() != Some(true) {
                return Err("failed to pick Temporary Agent in NewTopicPicker".to_owned());
            }
        }
        // `#6659` opens `/chat/__new_<n>` immediately while `POST /api/sessions` runs in flight;
        // wait until the URL settles onto the persisted session id before polling runtime state.
        let chat_ready = poll_js_until(
            &app,
            &hub,
            "const root = document.querySelector('main [data-composer-root]'); \
             const ed = root ? root.querySelector('[contenteditable=\"true\"]') : null; \
             const textarea = root ? root.querySelector('textarea') : null; \
             const alert = document.querySelector('main [role=\"alert\"]'); \
             const m = location.pathname.match(/^\\/chat\\/([^/]+)$/); \
             const sid = m && !m[1].startsWith('__new_') ? m[1] : null; \
             return { \
               sessionId: sid, \
               pathname: location.pathname, \
               hasEditor: Boolean(ed), \
               hasComposerRoot: Boolean(root), \
               hasTextarea: Boolean(textarea), \
               hasAlert: Boolean(alert), \
               text: (document.querySelector('main')?.innerText || document.body?.innerText || '').trim().slice(0, 200) \
             };",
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

    // DSMOKE-005 and -neg (macOS) run while the local Workbench is the current
    // view; the updater cases below put the account view in front of it.
    #[cfg(target_os = "macos")]
    if !vault_sandbox_cases(&app, &hub, &local_url, &mut load_rx).await {
        all_ok = false;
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
        let ipc_reply = {
            let deadline = Instant::now() + Duration::from_secs(5);
            let mut attempt = 0u32;
            loop {
                attempt += 1;
                let gen = coordinator.state().generation;
                let reply = eval_js(
                    &app,
                    &hub,
                    &format!(
                        "return await window.__TAURI_INTERNALS__.invoke('desktop_client_request', {{ \
                           request: {{ version: 1, request_id: 'dsmoke-upd-neg-{attempt}', expected_generation: {gen}, action: {{ type: 'update_check' }} }} \
                         }});"
                    ),
                )
                .await?;
                if reply["ok"].as_bool() == Some(true)
                    || reply["error"]["code"].as_str() != Some("stale_generation")
                    || Instant::now() >= deadline
                {
                    break reply;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        };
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

/// The pinned Vault sandbox origin, written out here rather than taken from
/// the shell, so the cases check the shell against the origin the Workbench
/// really loads.
#[cfg(target_os = "macos")]
const SANDBOX_ORIGIN: &str = "https://sandbox.avibe.bot/";

/// Installs the in-app Vault support on a Workbench web view as the signed
/// shell does on macOS 26 for each one (`open_workbench`, `build_main_child`):
/// the shell's native navigation policy, then the sandbox support with the
/// shipping origin. The shell's own admission (`macos_vault_window::install`)
/// also requires the sandbox's associated domain in the app's code signature,
/// which a CI build does not carry, so the case enters one step below it, as
/// the Vault window probe does.
#[cfg(target_os = "macos")]
async fn install_vault_support(view: &Webview) -> Result<(), String> {
    crate::macos_new_context::install(view);
    crate::vault_page::install(view);
    crate::macos_vault_window::install_with(
        view,
        crate::macos_vault_window::Policy {
            origin: crate::macos_vault_window::Origin {
                scheme: "https".to_owned(),
                host: "sandbox.avibe.bot".to_owned(),
                port: None,
            },
            reserve_deadline: Duration::from_secs(60),
        },
    );
    // Both install on the main thread; wait until they have.
    let (tx, rx) = oneshot::channel();
    view.with_webview(move |_| {
        let _ = tx.send(());
    })
    .map_err(|e| format!("with_webview failed: {e}"))?;
    tokio::time::timeout(Duration::from_secs(10), rx)
        .await
        .map_err(|_| "timed out installing the Vault support".to_owned())?
        .map_err(|_| "Vault support install channel dropped".to_owned())
}

/// Asks the production origin for the pinned release's frame document
/// directly, outside the WebView, so a failed DSMOKE-005 says whether the
/// origin answered. The pinned path is read from the Workbench's own
/// `frame-src`, which the Runtime derives from the same pin as the UI.
#[cfg(target_os = "macos")]
async fn probe_pinned_release(local_url: &Url) -> Value {
    let client = match reqwest::Client::builder()
        .no_proxy()
        .redirect(reqwest::redirect::Policy::none())
        .timeout(Duration::from_secs(15))
        .build()
    {
        Ok(client) => client,
        Err(err) => return json!({ "error": format!("probe client: {err}") }),
    };
    let vaults = match local_url.join("/vaults") {
        Ok(url) => url,
        Err(err) => return json!({ "error": format!("Vaults URL: {err}") }),
    };
    let policy = match client.get(vaults).send().await {
        Ok(response) => response
            .headers()
            .get("content-security-policy")
            .and_then(|value| value.to_str().ok())
            .map(str::to_owned),
        Err(err) => return json!({ "error": format!("local Vaults page: {err}") }),
    };
    let Some(source) = policy.as_deref().and_then(|policy| {
        policy
            .split(|c: char| c == ';' || c.is_whitespace())
            .find(|token| token.starts_with(SANDBOX_ORIGIN) && token.ends_with('/'))
            .map(str::to_owned)
    }) else {
        return json!({ "error": "the Workbench's frame-src names no pinned sandbox release" });
    };
    let url = format!("{source}index.html");
    match client.get(&url).send().await {
        Ok(response) => json!({ "url": url, "status": response.status().as_u16() }),
        Err(err) => json!({ "url": url, "error": err.to_string() }),
    }
}

/// DSMOKE-005 and DSMOKE-005-neg: the in-app Vault on macOS, under the shell's
/// own navigation rule.
///
/// The Workbench loads the pinned sandbox release in a hidden frame and waits
/// for it to announce itself before the protected panel leaves "Checking". The
/// frame has the real pinned address and comes out of the shell
/// (`vault_page`): the shell decides on that exact URL, and the Workbench's own
/// integrity check proves that the release it was given is the pinned one.
/// Nothing is set up, unlocked or signed, and no passkey is asked for: the
/// panel stops at its setup offer.
#[cfg(target_os = "macos")]
async fn vault_sandbox_cases(
    app: &AppHandle,
    hub: &EventHub,
    local_url: &Url,
    load_rx: &mut broadcast::Receiver<(String, String)>,
) -> bool {
    let mut all_ok = true;
    let local_origin = local_url.origin().ascii_serialization();
    let mut blocked_rx = hub.blocked_navs.subscribe();
    let mut pinned_url: Option<String> = None;

    // DSMOKE-005: the protected panel on the local Workbench's Vaults page
    // comes ready, its sandbox frame loaded under the shell's rule.
    // What a failure is read by: the panel's own error and the sandbox
    // navigations the shell refused. The runner names the cause from these.
    let mut panel_error = Value::Null;
    let mut refused: Vec<Value> = Vec::new();
    let c005: Result<Value, String> = async {
        let deadline = Instant::now() + Duration::from_secs(15);
        let view = loop {
            if let Some(view) = instance_client::active_webview(app).filter(|v| instance_client::is_current_runtime(v))
            {
                break view;
            }
            if Instant::now() >= deadline {
                return Err("no current Workbench web view".to_owned());
            }
            tokio::time::sleep(Duration::from_millis(60)).await;
        };
        install_vault_support(&view).await?;
        while load_rx.try_recv().is_ok() {}
        let vaults = format!("{local_origin}/vaults?add=protected");
        view.eval(&format!(
            "window.location.href = {};",
            serde_json::to_string(&vaults).expect("vaults url json")
        ))
        .map_err(|e| format!("navigate to Vaults: {e}"))?;
        let vaults_prefix = format!("{local_origin}/vaults");
        wait_for_pair(load_rx, Duration::from_secs(30), "Vaults page load", |label, url| {
            label == view.label() && url.starts_with(&vaults_prefix)
        })
        .await?;
        let started = Instant::now();
        let script = format!(
            "const text = document.body ? document.body.innerText : ''; \
             const frame = document.querySelector('iframe[src^=\"{SANDBOX_ORIGIN}\"]'); \
             const failed = text.indexOf(\"Couldn't reach your protected vault\"); \
             return {{ \
               href: location.href, \
               shell_marker: window.__AVIBE_DESKTOP_SHELL__ === true, \
               passkey_marker: window.__AVIBE_DESKTOP_VAULT_PASSKEY__ === true, \
               pages: window.__AVIBE_DESKTOP_VAULT_PAGES__ || null, \
               checking: text.includes('Checking your protected vault'), \
               ready: text.includes('Set up protected secrets') || text.includes('Unlock to continue'), \
               error: failed >= 0 ? text.slice(failed, failed + 240) : null, \
               frame: frame ? frame.src : null \
             }};"
        );
        // The Workbench allows 60 s to fetch the release and 15 s for the frame.
        // The panel offers setup on its first paint, before it starts
        // checking; only with the frame in place has the check answered.
        let answered = |v: &Value| v["ready"].as_bool() == Some(true) && v["frame"].is_string();
        let dom = poll_js_until(app, hub, &script, Duration::from_secs(100), |v| {
            answered(v) || v["error"].is_string()
        })
        .await;
        while let Ok((label, url)) = blocked_rx.try_recv() {
            if url.starts_with(SANDBOX_ORIGIN) {
                pinned_url.get_or_insert_with(|| url.clone());
                refused.push(json!({ "label": label, "url": url }));
            }
        }
        let dom = dom.map_err(|err| format!("{err}; sandbox navigations refused: {refused:?}"))?;
        panel_error = dom["error"].clone();
        if let Some(frame) = dom["frame"].as_str() {
            pinned_url.get_or_insert_with(|| frame.to_owned());
        }
        if dom["passkey_marker"].as_bool() != Some(true) {
            return Err(format!(
                "the Vault support marker is missing, so this is not the in-app path: {dom}"
            ));
        }
        let carried = dom["frame"].as_str().is_some_and(|frame| {
            dom["pages"].as_array().is_some_and(|pages| {
                pages
                    .iter()
                    .filter_map(Value::as_str)
                    .any(|build| frame.starts_with(&format!("{SANDBOX_ORIGIN}v/{build}/")))
            })
        });
        if answered(&dom) && !carried {
            return Err(format!("the shell does not carry the release the Workbench asks for: {dom}"));
        }
        if !answered(&dom) || !refused.is_empty() {
            return Err(format!(
                "protected panel did not come ready: {dom}; sandbox navigations refused: {refused:?}"
            ));
        }
        Ok(json!({
            "view": view.label(),
            "panel": dom,
            "seconds_to_ready": started.elapsed().as_secs_f64(),
            "sandbox_navigations_refused": refused,
        }))
    }
    .await;
    // Run on success too, so every green run shows the probe reads the pin.
    let origin_probe = probe_pinned_release(local_url).await;
    match c005 {
        Ok(mut detail) => {
            detail["origin_probe"] = origin_probe;
            emit_case("DSMOKE-005", true, detail)
        }
        Err(err) => {
            all_ok = false;
            emit_case(
                "DSMOKE-005",
                false,
                json!({
                    "error": err,
                    "panel_error": panel_error,
                    "sandbox_navigations_refused": refused,
                    "origin_probe": origin_probe,
                }),
            );
        }
    }

    // DSMOKE-005-neg: the same release as the Workbench's own page is refused
    // by the shell's rule and never commits.
    let c005_neg: Result<Value, String> = async {
        let view = instance_client::active_webview(app)
            .filter(|v| instance_client::is_current_runtime(v))
            .ok_or("no current Workbench web view")?;
        let target = pinned_url.clone().unwrap_or_else(|| SANDBOX_ORIGIN.to_owned());
        while blocked_rx.try_recv().is_ok() {}
        while load_rx.try_recv().is_ok() {}
        view.eval(&format!(
            "window.location.href = {};",
            serde_json::to_string(&target).expect("sandbox url json")
        ))
        .map_err(|e| format!("navigate the Workbench to the sandbox: {e}"))?;
        let (refused_label, refused_url) = wait_for_pair(
            &mut blocked_rx,
            Duration::from_secs(10),
            "refused top-level sandbox navigation",
            |label, url| label == view.label() && url.starts_with(SANDBOX_ORIGIN),
        )
        .await?;
        tokio::time::sleep(Duration::from_millis(300)).await;
        while let Ok((label, url)) = load_rx.try_recv() {
            if label == view.label() && url.starts_with(SANDBOX_ORIGIN) {
                return Err(format!("the sandbox committed as the Workbench's page: {url}"));
            }
        }
        let after = eval_js(app, hub, "return { origin: location.origin };").await?;
        if after["origin"].as_str() != Some(local_origin.as_str()) {
            return Err(format!("the Workbench left its origin: {after}"));
        }
        Ok(json!({
            "refused_label": refused_label,
            "refused_url": refused_url,
            "stayed_on": after["origin"],
        }))
    }
    .await;
    match c005_neg {
        Ok(detail) => emit_case("DSMOKE-005-neg", true, detail),
        Err(err) => {
            all_ok = false;
            emit_case("DSMOKE-005-neg", false, json!({ "error": err }));
        }
    }
    all_ok
}

pub(crate) fn run() {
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

    let mut context = desktop_context();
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
            super::bootstrap_status,
            super::bootstrap_retry,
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
                    // The shell's own navigation rule, as its plugin runs it.
                    let allowed = super::shell_navigation(view, url);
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

            updater::init(app.handle())?;
            let hub_upd = hub_setup.clone();
            app.listen_any(updater::STATE_EVENT, move |event| {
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

            let notifications_pref = app_local.join("notifications.json");
            std::fs::write(&notifications_pref, br#"{"enabled":false}"#)?;
            let probe = HttpHealthProbe::new(Duration::from_secs(2))?;
            let host = RuntimeHost::new(
                Arc::new(probe),
                Arc::new(NoopLauncher),
                RuntimeHostSettings {
                    origin_override: Some(local_setup.as_str().trim_end_matches('/').to_owned()),
                    poll_interval: Duration::from_millis(50),
                    ready_timeout: Duration::from_secs(2),
                    probe_timeout: Duration::from_secs(2),
                },
            );
            app.manage(Mutex::new(DeepLinks::default()));
            let shell = Shell::new(host, BootstrapLog::disabled());
            assert!(
                shell.set_bootstrap_url(bundle_setup.clone()),
                "smoke shell bootstrap URL must be stored"
            );
            let active_origin = shell.active_origin.clone();
            app.manage(shell);
            app.manage(Notifications::new(notifications_pref));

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
                    local_origin: active_origin,
                },
                Arc::new(LoopbackTransport {
                    client: transport_client,
                    auth_base: auth_url,
                    local_base: local_setup.clone(),
                }),
                credentials.clone(),
                Arc::new(NoSystemPasskey),
            );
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
