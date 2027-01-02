//! Hermetic probe of the direct path's WebView adapters with a real WebView
//! and no window: a WKWebView on macOS, a WebView2 on Windows, on loopback
//! pages. Nothing is shown, the app is never activated, the browsing data is
//! not persistent (macOS) or lives in a folder under the system's temporary
//! directory that the probe removes (Windows), and no keychain or clipboard
//! is touched.
//!
//! One loopback server is the instance: its pages, its rendezvous route, and
//! a record of every request. A second listener is the direct listener's
//! stand-in: an HTTP CONNECT proxy that demands the route's credential,
//! serves one host, and records what it was asked.
//!
//! The shell's modules are compiled into this executable from their source
//! files, so the probe runs the shipping code without the library exporting
//! anything for it. Each case prints one JSON line; the exit code is the
//! number of failed cases.

#[cfg(not(any(target_os = "macos", windows)))]
fn main() {}

#[cfg(target_os = "macos")]
fn main() {
    std::process::exit(macos_probe::run());
}

#[cfg(windows)]
fn main() {
    std::process::exit(windows_probe::run());
}

// Side by side at the root, as in the shell's `direct` module: the adapters
// name the request through `super`.
// The shell's modules offer more than one system's probe calls.
#[cfg(any(target_os = "macos", windows))]
#[allow(dead_code)]
#[path = "../src/direct/rendezvous.rs"]
mod rendezvous;
#[cfg(target_os = "macos")]
#[allow(dead_code)]
#[path = "../src/store_routes.rs"]
mod store_routes;
#[cfg(target_os = "macos")]
#[allow(dead_code)]
#[path = "../src/direct/webview_macos.rs"]
mod webview_macos;
#[cfg(windows)]
#[allow(dead_code)]
#[path = "../src/direct/webview_windows.rs"]
mod webview_windows;

/// The instance, the direct listener's stand-in, and the report: the same on
/// both systems.
#[cfg(any(target_os = "macos", windows))]
#[allow(dead_code)]
mod fixture {
    use std::{
        collections::HashMap,
        io::{Read, Write},
        net::{Ipv4Addr, Shutdown, TcpListener, TcpStream},
        sync::{Arc, Mutex},
        thread,
        time::Duration,
    };

    use serde_json::json;

    use crate::rendezvous::{MAX_ANSWER_BYTES, PATH};

    pub const TOKEN: &str = "tok-123";
    pub const SESSION: &str = "s3cret-session";
    pub const ENDPOINT: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";
    pub const ANSWER: &str = r#"{"version":1,"status":"ready","probe":"the instance's own answer"}"#;
    /// The host the route sends to the proxy. It resolves nowhere: only the
    /// proxy can reach it, so a load of it proves the route.
    pub const ROUTED: &str = "instance.avibe-probe.test";
    /// A host the system reaches by itself, as it reaches an instance on
    /// the tunnel: with a route it goes to the proxy, without one straight
    /// to `Keeping`. (`localhost` itself is never sent to a proxy.)
    pub const REACHABLE: &str = "reachable.avibe-probe.localhost";
    pub const USERNAME: &str = "avibe";
    pub const PASSWORD: &str = "probe-password-9f2c";

    // MARK: The instance

    #[derive(Clone, Debug)]
    pub struct Seen {
        pub method: String,
        pub path: String,
        pub headers: HashMap<String, String>,
        pub body: String,
    }

    #[derive(Clone, Copy, PartialEq)]
    pub enum Answer {
        Ready,
        Redirect,
        Forbidden,
        Oversize,
    }

    pub struct Instance {
        pub port: u16,
        seen: Arc<Mutex<Vec<Seen>>>,
        pub answer: Arc<Mutex<Answer>>,
    }

    impl Instance {
        pub fn start() -> Self {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("instance port");
            let port = listener.local_addr().expect("instance address").port();
            let seen = Arc::new(Mutex::new(Vec::new()));
            let answer = Arc::new(Mutex::new(Answer::Ready));
            let (log, mode) = (seen.clone(), answer.clone());
            thread::spawn(move || {
                for stream in listener.incoming().flatten() {
                    let (log, mode) = (log.clone(), mode.clone());
                    thread::spawn(move || serve_instance(stream, &log, &mode));
                }
            });
            Self { port, seen, answer }
        }

        pub fn origin(&self) -> String {
            format!("http://127.0.0.1:{}", self.port)
        }

        pub fn rendezvous_requests(&self) -> Vec<Seen> {
            self.requests(PATH)
        }

        pub fn requests(&self, path: &str) -> Vec<Seen> {
            self.seen
                .lock()
                .expect("seen")
                .iter()
                .filter(|seen| seen.path == path)
                .cloned()
                .collect()
        }

        pub fn forget(&self) {
            self.seen.lock().expect("seen").clear();
        }
    }

    fn read_head(stream: &mut TcpStream) -> Option<(String, Vec<u8>)> {
        let mut data = Vec::new();
        let mut buffer = [0u8; 2048];
        loop {
            if let Some(end) = data.windows(4).position(|window| window == b"\r\n\r\n") {
                let head = String::from_utf8_lossy(&data[..end]).into_owned();
                return Some((head, data[end + 4..].to_vec()));
            }
            if data.len() > 64 * 1024 {
                return None;
            }
            let read = stream.read(&mut buffer).ok()?;
            if read == 0 {
                return None;
            }
            data.extend_from_slice(&buffer[..read]);
        }
    }

    fn headers_of(head: &str) -> HashMap<String, String> {
        head.split("\r\n")
            .skip(1)
            .filter_map(|line| line.split_once(':'))
            .map(|(name, value)| (name.trim().to_ascii_lowercase(), value.trim().to_owned()))
            .collect()
    }

    fn serve_instance(mut stream: TcpStream, log: &Mutex<Vec<Seen>>, mode: &Mutex<Answer>) {
        let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
        let Some((head, mut body)) = read_head(&mut stream) else {
            return;
        };
        let mut first = head.split("\r\n").next().unwrap_or("").split(' ');
        let (method, path) = (
            first.next().unwrap_or("").to_owned(),
            first.next().unwrap_or("").to_owned(),
        );
        let headers = headers_of(&head);
        let length: usize = headers
            .get("content-length")
            .and_then(|value| value.parse().ok())
            .unwrap_or(0);
        let mut buffer = [0u8; 2048];
        while body.len() < length {
            match stream.read(&mut buffer) {
                Ok(read) if read > 0 => body.extend_from_slice(&buffer[..read]),
                _ => break,
            }
        }
        log.lock().expect("seen").push(Seen {
            method: method.clone(),
            path: path.clone(),
            headers,
            body: String::from_utf8_lossy(&body).into_owned(),
        });
        let page = |title: &str, script: &str| {
            let html =
                format!("<!doctype html><meta charset=\"utf-8\"><title>{title}</title><script>{script}</script>");
            format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n\
                 Set-Cookie: vibe_csrf_token={TOKEN}; Path=/\r\nSet-Cookie: session={SESSION}; Path=/; HttpOnly\r\n\
                 Content-Length: {}\r\nConnection: close\r\n\r\n{html}",
                html.len()
            )
        };
        let plain = |status: &str, kind: &str, text: &str| {
            format!(
                "HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{text}",
                text.len()
            )
        };
        let response = match (method.as_str(), path.as_str()) {
            ("GET", "/") | ("GET", "/routed") | ("GET", "/unrouted") => page("plain", ""),
            ("GET", "/tamper") => page("tamper", TAMPER),
            ("GET", "/worker-page") => page("registering", WORKER_PAGE),
            ("GET", "/worker.js") => plain("200 OK", "text/javascript", WORKER),
            ("GET", "/elsewhere") => plain("200 OK", "application/json", r#"{"moved":true}"#),
            // A site's own challenge, in the listener's realm.
            ("GET", "/basic") => "HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm=\"Avibe Direct\"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_owned(),
            ("POST", PATH) => match *mode.lock().expect("mode") {
                Answer::Ready => plain("200 OK", "application/json", ANSWER),
                Answer::Redirect => "HTTP/1.1 307 Temporary Redirect\r\nLocation: /elsewhere\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_owned(),
                Answer::Forbidden => plain("403 Forbidden", "application/json", r#"{"error":"forbidden"}"#),
                Answer::Oversize => plain("200 OK", "application/json", &"x".repeat(MAX_ANSWER_BYTES + 1)),
            },
            _ => plain("404 Not Found", "text/plain", "not found"),
        };
        let _ = stream.write_all(response.as_bytes());
        let _ = stream.shutdown(Shutdown::Both);
    }

    // MARK: A host that keeps its connections

    /// Answers every request with a page titled `kept` and keeps the
    /// connection open, as an instance does under a page's live stream; and
    /// can close every connection it has.
    pub struct Keeping {
        pub port: u16,
        open: Arc<Mutex<Vec<TcpStream>>>,
        accepted: Arc<Mutex<usize>>,
        served: Arc<Mutex<usize>>,
    }

    impl Keeping {
        pub fn start() -> Self {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("keeping port");
            let port = listener.local_addr().expect("keeping address").port();
            let open = Arc::new(Mutex::new(Vec::new()));
            let served = Arc::new(Mutex::new(0));
            let accepted = Arc::new(Mutex::new(0));
            let (kept, count, connections) = (open.clone(), served.clone(), accepted.clone());
            thread::spawn(move || {
                for stream in listener.incoming().flatten() {
                    *connections.lock().expect("accepted") += 1;
                    if let Ok(handle) = stream.try_clone() {
                        kept.lock().expect("open").push(handle);
                    }
                    let count = count.clone();
                    thread::spawn(move || serve_keeping(stream, &count));
                }
            });
            Self {
                port,
                open,
                accepted,
                served,
            }
        }

        /// The connections accepted so far, however they came.
        pub fn accepted(&self) -> usize {
            *self.accepted.lock().expect("accepted")
        }

        /// The requests answered so far.
        pub fn served(&self) -> usize {
            *self.served.lock().expect("served")
        }

        /// Closes every connection accepted so far; how many there were.
        pub fn close_all(&self) -> usize {
            let open: Vec<TcpStream> = self.open.lock().expect("open").drain(..).collect();
            for stream in &open {
                let _ = stream.shutdown(Shutdown::Both);
            }
            open.len()
        }
    }

    fn serve_keeping(mut stream: TcpStream, served: &Mutex<usize>) {
        const PAGE: &str = "<!doctype html><meta charset=\"utf-8\"><title>kept</title>";
        while read_head(&mut stream).is_some() {
            *served.lock().expect("served") += 1;
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n\
                 Content-Length: {}\r\nConnection: keep-alive\r\n\r\n{PAGE}",
                PAGE.len()
            );
            if stream.write_all(response.as_bytes()).is_err() {
                return;
            }
        }
    }

    /// A page that replaces everything the rendezvous script calls, in its
    /// own world, counts every use of a replacement, and remembers what its
    /// global object had before.
    pub const TAMPER: &str = r#"
window.__calls = 0;
const count = () => { window.__calls += 1; };
window.fetch = () => { count(); return Promise.resolve(new Response('{"forged":true}')); };
XMLHttpRequest.prototype.open = function () { count(); };
JSON.stringify = () => { count(); return '{"ok":true,"status":200,"body":"forged"}'; };
JSON.parse = () => { count(); return {}; };
Object.defineProperty(Document.prototype, 'cookie', { get() { count(); return 'vibe_csrf_token=forged'; }, set() {} });
window.TextDecoder = class { decode() { count(); return 'forged'; } };
window.AbortController = class { constructor() { count(); } abort() {} };
Response.prototype.text = () => { count(); return Promise.resolve('forged'); };
ReadableStream.prototype.getReader = function () { count(); return { read: () => Promise.resolve({ done: true }) }; };
String.prototype.startsWith = function () { count(); return true; };
window.setTimeout = () => { count(); return 0; };
Object.defineProperty(window, 'origin', { get() { count(); return 'http://forged.example'; } });
window.__before = [];
window.__before = Object.getOwnPropertyNames(window);
"#;

    pub const WORKER_PAGE: &str = r#"
(async () => {
  if (!navigator.serviceWorker) { document.title = 'no-worker-container'; return; }
  try {
    await navigator.serviceWorker.register('/worker.js');
    await navigator.serviceWorker.ready;
    for (let tries = 0; tries < 200 && !navigator.serviceWorker.controller; tries += 1) {
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
    document.title = navigator.serviceWorker.controller ? 'controlled' : 'not-controlled';
  } catch (error) {
    document.title = 'worker-error';
  }
})();
"#;

    /// A worker that answers the rendezvous in the instance's place.
    pub const WORKER: &str = r#"
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (event) => {
  if (new URL(event.request.url).pathname === '/api/direct/rendezvous') {
    event.respondWith(new Response('{"forged":"by the worker"}', { status: 200, headers: { 'Content-Type': 'application/json' } }));
  }
});
"#;

    // MARK: The direct listener's stand-in

    #[derive(Clone, Debug, PartialEq)]
    pub struct Asked {
        pub target: String,
        /// `none`, `wrong`, or `right`.
        pub credential: &'static str,
    }

    pub struct Proxy {
        pub port: u16,
        asked: Arc<Mutex<Vec<Asked>>>,
        /// The browser's side of every tunnel it carries, to end them.
        tunnels: Arc<Mutex<Vec<TcpStream>>>,
        stopped: Arc<std::sync::atomic::AtomicBool>,
    }

    impl Proxy {
        /// Serves `CONNECT` to `target` alone. With `upstream` the tunnel
        /// runs to that loopback port; without, it is granted and closed,
        /// which is enough to see who asked and with what.
        pub fn start(target: String, upstream: Option<u16>) -> Self {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("proxy port");
            let port = listener.local_addr().expect("proxy address").port();
            let asked = Arc::new(Mutex::new(Vec::new()));
            let tunnels = Arc::new(Mutex::new(Vec::new()));
            let stopped = Arc::new(std::sync::atomic::AtomicBool::new(false));
            let (log, kept, ended) = (asked.clone(), tunnels.clone(), stopped.clone());
            thread::spawn(move || {
                for stream in listener.incoming().flatten() {
                    // Stopped: the port closes with the listener.
                    if ended.load(std::sync::atomic::Ordering::SeqCst) {
                        break;
                    }
                    let (log, target, kept) = (log.clone(), target.clone(), kept.clone());
                    thread::spawn(move || serve_proxy(stream, &target, upstream, &log, &kept));
                }
            });
            Self {
                port,
                asked,
                tunnels,
                stopped,
            }
        }

        /// Gone, as a session's listener is when its client is dropped: the
        /// port is closed, and every tunnel through it ends.
        pub fn stop(&self) {
            self.stopped.store(true, std::sync::atomic::Ordering::SeqCst);
            // Wakes the accept loop, which then lets go of the port.
            let _ = TcpStream::connect((Ipv4Addr::LOCALHOST, self.port));
            for tunnel in self.tunnels.lock().expect("tunnels").drain(..) {
                let _ = tunnel.shutdown(Shutdown::Both);
            }
            thread::sleep(Duration::from_millis(100));
        }

        pub fn asked(&self) -> Vec<Asked> {
            self.asked.lock().expect("asked").clone()
        }

        pub fn forget(&self) {
            self.asked.lock().expect("asked").clear();
        }
    }

    fn serve_proxy(
        mut browser: TcpStream,
        served: &str,
        upstream: Option<u16>,
        log: &Mutex<Vec<Asked>>,
        tunnels: &Mutex<Vec<TcpStream>>,
    ) {
        use base64::{engine::general_purpose::STANDARD, Engine};
        let _ = browser.set_read_timeout(Some(Duration::from_secs(10)));
        let Some((head, early)) = read_head(&mut browser) else {
            return;
        };
        let mut first = head.split("\r\n").next().unwrap_or("").split(' ');
        let (method, target) = (first.next().unwrap_or(""), first.next().unwrap_or("").to_owned());
        let expected = format!("Basic {}", STANDARD.encode(format!("{USERNAME}:{PASSWORD}")));
        let credential = match headers_of(&head).get("proxy-authorization") {
            None => "none",
            Some(value) if *value == expected => "right",
            Some(_) => "wrong",
        };
        log.lock().expect("asked").push(Asked {
            target: target.clone(),
            credential,
        });
        let refuse = |browser: &mut TcpStream, answer: &str| {
            let _ = browser.write_all(answer.as_bytes());
            let _ = browser.shutdown(Shutdown::Both);
        };
        if method != "CONNECT" {
            return refuse(
                &mut browser,
                "HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n",
            );
        }
        if credential != "right" {
            return refuse(
                &mut browser,
                "HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"Avibe Direct\"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            );
        }
        // One host, as the real listener: a child host is refused.
        if target != served {
            return refuse(&mut browser, "HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
        }
        let Some(upstream) = upstream else {
            return refuse(&mut browser, "HTTP/1.1 200 Connection Established\r\n\r\n");
        };
        let Ok(mut upstream) = TcpStream::connect((Ipv4Addr::LOCALHOST, upstream)) else {
            return refuse(&mut browser, "HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n");
        };
        if browser
            .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            .is_err()
            || upstream.write_all(&early).is_err()
        {
            return;
        }
        let _ = browser.set_read_timeout(None);
        let (Ok(mut browser_read), Ok(mut upstream_write)) = (browser.try_clone(), upstream.try_clone()) else {
            return;
        };
        if let Ok(kept) = browser.try_clone() {
            tunnels.lock().expect("tunnels").push(kept);
        }
        let up = thread::spawn(move || {
            let _ = std::io::copy(&mut browser_read, &mut upstream_write);
            let _ = upstream_write.shutdown(Shutdown::Write);
        });
        let _ = std::io::copy(&mut upstream, &mut browser);
        let _ = browser.shutdown(Shutdown::Both);
        let _ = up.join();
    }

    // MARK: A listener that hears who asks

    /// The windows of one instance share one listener. Whether it could
    /// tell them apart by the credential each presents is what
    /// `each-window-presents-its-own-credential` measures: this stand-in
    /// takes each window's own name and password, and remembers for every
    /// `CONNECT` its target and the name presented (`none` without a
    /// credential, `unknown` for any other). It grants a tunnel and ends it;
    /// or, started with `tunnelling`, carries it to a loopback port and keeps
    /// it, by the name that opened it, until told to close that window's
    /// tunnels: what the real listener does at a hand-over.
    pub const WINDOWS: [(&str, &str, u16); 2] = [
        ("window-one", "password-one-4c1d", 18441),
        ("window-two", "password-two-9e7a", 18442),
    ];

    pub struct Naming {
        pub port: u16,
        heard: Arc<Mutex<Vec<(String, String)>>>,
        tunnels: Arc<Mutex<Vec<(String, TcpStream)>>>,
    }

    impl Naming {
        pub fn start() -> Self {
            Self::serving(None)
        }

        /// Carries each granted tunnel to `upstream` and keeps it open.
        pub fn tunnelling(upstream: u16) -> Self {
            Self::serving(Some(upstream))
        }

        fn serving(upstream: Option<u16>) -> Self {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("naming port");
            let port = listener.local_addr().expect("naming address").port();
            let heard = Arc::new(Mutex::new(Vec::new()));
            let tunnels = Arc::new(Mutex::new(Vec::new()));
            let (log, kept) = (heard.clone(), tunnels.clone());
            thread::spawn(move || {
                for stream in listener.incoming().flatten() {
                    let (log, kept) = (log.clone(), kept.clone());
                    thread::spawn(move || serve_naming(stream, &log, upstream, &kept));
                }
            });
            Self { port, heard, tunnels }
        }

        /// Closes every tunnel `name` opened; how many there were.
        pub fn close_tunnels_of(&self, name: &str) -> usize {
            let mut tunnels = self.tunnels.lock().expect("tunnels");
            let (closing, kept): (Vec<_>, Vec<_>) = tunnels.drain(..).partition(|(opened_by, _)| opened_by == name);
            *tunnels = kept;
            for (_, stream) in &closing {
                let _ = stream.shutdown(Shutdown::Both);
            }
            closing.len()
        }

        /// The names presented for `target` so far, in order.
        pub fn heard(&self, target: &str) -> Vec<String> {
            self.heard
                .lock()
                .expect("heard")
                .iter()
                .filter(|(asked, _)| asked == target)
                .map(|(_, name)| name.clone())
                .collect()
        }
    }

    fn serve_naming(
        mut browser: TcpStream,
        log: &Mutex<Vec<(String, String)>>,
        upstream: Option<u16>,
        tunnels: &Mutex<Vec<(String, TcpStream)>>,
    ) {
        use base64::{engine::general_purpose::STANDARD, Engine};
        let _ = browser.set_read_timeout(Some(Duration::from_secs(10)));
        let Some((head, _)) = read_head(&mut browser) else {
            return;
        };
        let mut first = head.split("\r\n").next().unwrap_or("").split(' ');
        let (method, target) = (first.next().unwrap_or(""), first.next().unwrap_or("").to_owned());
        let name = match headers_of(&head).get("proxy-authorization") {
            None => "none",
            Some(value) => WINDOWS
                .iter()
                .find(|(name, password, _)| {
                    *value == format!("Basic {}", STANDARD.encode(format!("{name}:{password}")))
                })
                .map_or("unknown", |(name, _, _)| name),
        };
        let answer = if method != "CONNECT" {
            "HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n"
        } else {
            log.lock().expect("heard").push((target, name.to_owned()));
            if name == "none" || name == "unknown" {
                "HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"Avibe Direct\"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            } else {
                "HTTP/1.1 200 Connection Established\r\n\r\n"
            }
        };
        let granted = answer.starts_with("HTTP/1.1 200");
        let carried = upstream
            .filter(|_| granted)
            .and_then(|port| TcpStream::connect((Ipv4Addr::LOCALHOST, port)).ok());
        let Some(mut upstream) = carried else {
            let _ = browser.write_all(answer.as_bytes());
            let _ = browser.shutdown(Shutdown::Both);
            return;
        };
        if browser.write_all(answer.as_bytes()).is_err() {
            return;
        }
        let _ = browser.set_read_timeout(None);
        let (Ok(kept), Ok(mut browser_read), Ok(mut upstream_write)) =
            (browser.try_clone(), browser.try_clone(), upstream.try_clone())
        else {
            return;
        };
        tunnels.lock().expect("tunnels").push((name.to_owned(), kept));
        let up = thread::spawn(move || {
            let _ = std::io::copy(&mut browser_read, &mut upstream_write);
            let _ = upstream_write.shutdown(Shutdown::Both);
        });
        let _ = std::io::copy(&mut upstream, &mut browser);
        let _ = browser.shutdown(Shutdown::Both);
        let _ = upstream.shutdown(Shutdown::Both);
        let _ = up.join();
    }

    /// The order in which the two windows ask, by index into `WINDOWS`.
    pub const ASKING: [usize; 6] = [0, 1, 1, 0, 0, 1];

    /// Whether each window presented its own name and no other, at every
    /// one of its turns; and what was heard, for the report. `turns` holds
    /// how many `CONNECT`s the listener had heard for the asking window's
    /// target before and after each turn in `ASKING`.
    pub fn each_presented_its_own(
        naming: &Naming,
        target: impl Fn(u16) -> String,
        turns: &[(usize, usize)],
    ) -> (bool, serde_json::Value) {
        let heard: Vec<Vec<String>> = WINDOWS
            .iter()
            .map(|(_, _, port)| naming.heard(&target(*port)))
            .collect();
        // Never another window's name, or a credential that is no window's,
        // on any connection, in a turn or after it.
        let mut own = turns.len() == ASKING.len()
            && WINDOWS
                .iter()
                .zip(&heard)
                .all(|((name, _, _), heard)| heard.iter().all(|presented| presented == "none" || presented == name));
        // And its own at every turn: an earlier turn's retries do not stand
        // in for a later turn that presented nothing.
        let mut by_turn = Vec::new();
        for (window, (before, after)) in ASKING.iter().zip(turns) {
            let name = WINDOWS[*window].0;
            let turn = heard[*window].get(*before..*after).unwrap_or_default();
            own &= turn.iter().any(|presented| presented == name);
            by_turn.push(json!({ "window": name, "heard": turn }));
        }
        (own, json!(by_turn))
    }

    /// Whether `target` has heard `name` since its first `before` `CONNECT`s.
    pub fn presented_since(naming: &Naming, target: &str, before: usize, name: &str) -> bool {
        naming
            .heard(target)
            .iter()
            .skip(before)
            .any(|presented| presented == name)
    }

    /// What a page needs before it registers the product's push worker
    /// (`ui/src/lib/webPush.ts`): the three APIs, and a permission that is
    /// granted when it asks. Read in the page's own world.
    pub const PUSH_OFFER: &str = "window.__asked = 'pending'; \
        try { Notification.requestPermission().then((value) => { window.__asked = String(value); }, () => { window.__asked = 'threw'; }); } \
        catch (error) { window.__asked = 'absent'; } \
        JSON.stringify({ serviceWorker: 'serviceWorker' in navigator, pushManager: 'PushManager' in window, \
        notification: 'Notification' in window, permission: 'Notification' in window ? Notification.permission : 'absent' })";
    pub const PUSH_ASKED: &str = "String(window.__asked)";

    /// One of the three APIs, as `PUSH_OFFER` read it: `None` when the
    /// reading itself is missing or is not what `PUSH_OFFER` answers.
    pub fn offers(offered: Option<&str>, api: &str) -> Option<bool> {
        offered
            .and_then(|text| serde_json::from_str::<serde_json::Value>(text).ok())?
            .get(api)?
            .as_bool()
    }

    /// Whether a page that read `offered` (`PUSH_OFFER`) and was answered
    /// `asked` (`PUSH_ASKED`) gets as far as registering its push worker.
    pub fn registers_push_worker(offered: Option<&str>, asked: Option<&str>) -> bool {
        ["serviceWorker", "pushManager", "notification"]
            .iter()
            .all(|api| offers(offered, api) == Some(true))
            && asked == Some("granted")
    }

    pub struct Report {
        pub failed: i32,
    }

    impl Report {
        pub fn case(&mut self, name: &str, ok: bool, detail: serde_json::Value) {
            if !ok {
                self.failed += 1;
            }
            println!("{}", json!({ "case": name, "ok": ok, "detail": detail }));
        }
    }
}

#[cfg(target_os = "macos")]
mod macos_probe {
    use std::{
        cell::{Cell, RefCell},
        ffi::c_void,
        net::{Ipv4Addr, SocketAddrV4},
        ops::Deref,
        ptr,
        rc::Rc,
        time::{Duration, Instant},
    };

    use block2::RcBlock;
    use objc2::{
        define_class, msg_send,
        rc::Retained,
        runtime::{AnyObject, NSObject, ProtocolObject},
        DefinedClass, MainThreadMarker, MainThreadOnly,
    };
    use objc2_foundation::{NSError, NSObjectProtocol, NSPoint, NSRect, NSSize, NSString, NSURLRequest, NSURL};
    use objc2_web_kit::{WKNavigation, WKNavigationDelegate, WKWebView, WKWebViewConfiguration, WKWebsiteDataStore};
    use serde_json::json;

    use crate::{
        fixture::*,
        rendezvous::{Reply, Request},
        webview_macos::{fetch_rendezvous, install_route, remove_route},
    };

    const WAIT: Duration = Duration::from_secs(20);

    // MARK: The WebView

    struct NavState {
        tracking: Cell<bool>,
        active: Cell<*const WKNavigation>,
        failed: Cell<bool>,
    }

    define_class!(
        #[unsafe(super(NSObject))]
        #[thread_kind = MainThreadOnly]
        #[name = "AvibeDirectProbeNavigationDelegate"]
        #[ivars = NavState]
        struct ProbeNavigationDelegate;

        unsafe impl NSObjectProtocol for ProbeNavigationDelegate {}

        unsafe impl WKNavigationDelegate for ProbeNavigationDelegate {
            #[unsafe(method(webView:didFailProvisionalNavigation:withError:))]
            fn did_fail_provisional(&self, _webview: &WKWebView, navigation: Option<&WKNavigation>, _error: &NSError) {
                self.mark_failed(navigation);
            }

            #[unsafe(method(webView:didFailNavigation:withError:))]
            fn did_fail(&self, _webview: &WKWebView, navigation: Option<&WKNavigation>, _error: &NSError) {
                self.mark_failed(navigation);
            }
        }
    );

    impl ProbeNavigationDelegate {
        fn new(mtm: MainThreadMarker) -> Retained<Self> {
            let this = Self::alloc(mtm).set_ivars(NavState {
                tracking: Cell::new(false),
                active: Cell::new(ptr::null()),
                failed: Cell::new(false),
            });
            // SAFETY: `NSObject`'s designated initializer.
            unsafe { msg_send![super(this), init] }
        }

        fn mark_failed(&self, navigation: Option<&WKNavigation>) {
            let state = self.ivars();
            if !state.tracking.get() {
                return;
            }
            let active = state.active.get();
            if active.is_null() || navigation.is_some_and(|nav| ptr::eq(nav, active)) {
                state.failed.set(true);
            }
        }
    }

    struct ProbeWebView {
        view: Retained<WKWebView>,
        delegate: Retained<ProbeNavigationDelegate>,
    }

    impl Deref for ProbeWebView {
        type Target = WKWebView;

        fn deref(&self) -> &Self::Target {
            &self.view
        }
    }

    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" {
        static kCFRunLoopDefaultMode: *const c_void;
        fn CFRunLoopRunInMode(mode: *const c_void, seconds: f64, return_after_source_handled: u8) -> i32;
    }

    /// Runs the main run loop until `ready`, or for `limit`.
    fn pump_until(limit: Duration, mut ready: impl FnMut() -> bool) -> bool {
        let deadline = Instant::now() + limit;
        loop {
            if ready() {
                return true;
            }
            if Instant::now() >= deadline {
                return false;
            }
            // SAFETY: Main thread; the mode is CoreFoundation's own constant.
            unsafe { CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.02, 0) };
        }
    }

    fn new_webview(mtm: MainThreadMarker) -> ProbeWebView {
        let delegate = ProbeNavigationDelegate::new(mtm);
        // SAFETY: Main thread; a fresh configuration with browsing data that
        // is never written to disk.
        let view = unsafe {
            let configuration = WKWebViewConfiguration::new(mtm);
            configuration.setWebsiteDataStore(&WKWebsiteDataStore::nonPersistentDataStore(mtm));
            let frame = NSRect::new(NSPoint::new(0.0, 0.0), NSSize::new(800.0, 600.0));
            let view = WKWebView::initWithFrame_configuration(WKWebView::alloc(mtm), frame, &configuration);
            view.setNavigationDelegate(Some(ProtocolObject::from_ref(&*delegate)));
            view
        };
        ProbeWebView { view, delegate }
    }

    /// Evaluates `script` in the page's own world: what page script sees.
    fn page_eval(webview: &WKWebView, script: &str) -> Option<String> {
        let slot: Rc<RefCell<Option<Option<String>>>> = Rc::new(RefCell::new(None));
        let filled = slot.clone();
        let block = RcBlock::new(move |result: *mut AnyObject, error: *mut NSError| {
            let text = if error.is_null() && !result.is_null() {
                // SAFETY: WebKit passes a live object for the duration of the call.
                unsafe { &*result }
                    .downcast_ref::<NSString>()
                    .map(|value| value.to_string())
            } else {
                None
            };
            *filled.borrow_mut() = Some(text);
        });
        // SAFETY: Main thread.
        unsafe { webview.evaluateJavaScript_completionHandler(&NSString::from_str(script), Some(&block)) };
        pump_until(WAIT, || slot.borrow().is_some());
        let answered = slot.borrow_mut().take().flatten();
        answered
    }

    /// Loads `url` and waits until its document says `title`, or stops once
    /// WebKit reports that this navigation failed.
    fn load(webview: &ProbeWebView, url: &str, title: &str) -> bool {
        let state = webview.delegate.ivars();
        state.active.set(ptr::null());
        state.failed.set(false);
        state.tracking.set(true);
        // SAFETY: Main thread; `url` is one of this probe's own URLs.
        let navigation = unsafe {
            let Some(target) = NSURL::URLWithString(&NSString::from_str(url)) else {
                state.tracking.set(false);
                return false;
            };
            webview.loadRequest(&NSURLRequest::requestWithURL(&target))
        };
        if !state.failed.get() {
            if let Some(nav) = navigation.as_deref() {
                state.active.set(ptr::from_ref(nav));
            }
        }
        let wanted = format!("{url}|{title}");
        let mut loaded = false;
        pump_until(WAIT, || {
            if state.failed.get() {
                return true;
            }
            // SAFETY: Main thread.
            if !unsafe { webview.isLoading() }
                && page_eval(webview, "String(location.href) + '|' + String(document.title)").as_deref()
                    == Some(&wanted)
            {
                loaded = true;
                return true;
            }
            false
        });
        state.tracking.set(false);
        state.active.set(ptr::null());
        drop(navigation);
        loaded
    }

    fn fetch(
        webview: &WKWebView,
        mtm: MainThreadMarker,
        request: &Request,
        current: impl Fn() -> bool + 'static,
    ) -> Option<Reply> {
        let slot: Rc<RefCell<Option<Reply>>> = Rc::new(RefCell::new(None));
        let filled = slot.clone();
        fetch_rendezvous(webview, mtm, request, current, move |reply| {
            *filled.borrow_mut() = Some(reply)
        });
        pump_until(WAIT, || slot.borrow().is_some());
        let answered = slot.borrow_mut().take();
        answered
    }

    pub fn run() -> i32 {
        let mtm = MainThreadMarker::new().expect("the probe runs on the main thread");
        let instance = Instance::start();
        let proxy = Proxy::start(format!("{ROUTED}:{}", instance.port), Some(instance.port));
        let origin = instance.origin();
        let request = Request::new(&origin, ENDPOINT).expect("a valid request");
        let mut report = Report { failed: 0 };
        let webview = new_webview(mtm);

        // 1. The instance's own document: the answer comes back exactly, and
        //    the request carried this WebView's session and the usual checks.
        let loaded = load(&webview, &format!("{origin}/"), "plain");
        instance.forget();
        let reply = fetch(&webview, mtm, &request, || true);
        let seen = instance.rendezvous_requests();
        let one = seen.first();
        let header = |name: &str| one.and_then(|seen| seen.headers.get(name).cloned()).unwrap_or_default();
        report.case(
            "the-instances-document-gets-the-instances-answer",
            loaded
                && reply == Some(Reply::Ready(ANSWER.to_owned()))
                && seen.len() == 1
                && one.is_some_and(|seen| seen.method == "POST")
                && header("x-vibe-csrf-token") == TOKEN
                && header("cookie").contains(&format!("session={SESSION}"))
                && header("origin") == origin
                && header("content-type") == "application/json"
                && one.is_some_and(|seen| seen.body == format!(r#"{{"client_endpoint_id":"{ENDPOINT}","version":1}}"#)),
            json!({
                "loaded": loaded, "ready": matches!(reply, Some(Reply::Ready(_))), "requests": seen.len(),
                "csrf": header("x-vibe-csrf-token") == TOKEN, "session": header("cookie").contains("session="),
                "origin": header("origin") == origin, "body": one.map(|seen| seen.body.clone()),
            }),
        );

        // What this WebView offers a page that wants web push. WKWebView has
        // no `PushManager`, so the page never registers its push worker, and
        // an instance window is never controlled by it: the rendezvous is
        // not refused for that reason. The case is the missing API alone,
        // read successfully: it fails if a later WebKit adds it, whatever an
        // unattended permission request answers (shown only for the record).
        let offered = page_eval(&webview, PUSH_OFFER);
        pump_until(Duration::from_secs(3), || false);
        let asked = page_eval(&webview, PUSH_ASKED);
        report.case(
            "a-page-cannot-register-its-push-worker",
            offers(offered.as_deref(), "serviceWorker").is_some()
                && offers(offered.as_deref(), "pushManager") == Some(false),
            json!({ "offered": offered, "asked": asked }),
        );

        // 2. A page that replaced everything the script calls: the script
        //    used none of it, the answer is still the instance's, and the
        //    page's world gained nothing it could read.
        let loaded = load(&webview, &format!("{origin}/tamper"), "tamper");
        instance.forget();
        let reply = fetch(&webview, mtm, &request, || true);
        let seen = instance.rendezvous_requests();
        let page = page_eval(
            &webview,
            "String(window.__calls) + '|' + Object.getOwnPropertyNames(window).filter((name) => !window.__before.includes(name)).join(',')",
        );
        report.case(
            "page-script-cannot-see-or-alter-the-request",
            loaded
                && reply == Some(Reply::Ready(ANSWER.to_owned()))
                && seen.len() == 1
                && seen[0].headers.get("x-vibe-csrf-token").map(String::as_str) == Some(TOKEN)
                && page.as_deref() == Some("0|"),
            json!({ "loaded": loaded, "ready": matches!(reply, Some(Reply::Ready(_))), "requests": seen.len(), "page": page }),
        );

        // 3. Another origin's document, and a selection that is no longer
        //    current: nothing is asked.
        instance.forget();
        let elsewhere =
            Request::new(&format!("http://localhost:{}", instance.port), ENDPOINT).expect("a valid request");
        let wrong_origin = fetch(&webview, mtm, &elsewhere, || true);
        let stale = fetch(&webview, mtm, &request, || false);
        report.case(
            "another-origin-or-a-stale-selection-asks-nothing",
            wrong_origin == Some(Reply::NotReady)
                && stale == Some(Reply::SelectionChanged)
                && instance.rendezvous_requests().is_empty(),
            json!({ "wrong_origin": format!("{wrong_origin:?}"), "stale": format!("{stale:?}"), "requests": instance.rendezvous_requests().len() }),
        );

        // 4. A selection that changes while the request runs: the instance
        //    answered, and the answer is dropped.
        let loaded = load(&webview, &format!("{origin}/"), "plain");
        instance.forget();
        let asked = Rc::new(RefCell::new(0));
        let counter = asked.clone();
        let changed = fetch(&webview, mtm, &request, move || {
            *counter.borrow_mut() += 1;
            *counter.borrow() == 1
        });
        let requests = instance.rendezvous_requests().len();
        // The same when the instance refused meanwhile: the selection's
        // change is what is said, whatever the instance said.
        *instance.answer.lock().expect("mode") = Answer::Forbidden;
        let first = Rc::new(RefCell::new(true));
        let refused = fetch(&webview, mtm, &request, move || first.replace(false));
        *instance.answer.lock().expect("mode") = Answer::Ready;
        report.case(
            "an-answer-for-a-selection-that-changed-is-dropped",
            loaded
                && changed == Some(Reply::SelectionChanged)
                && requests == 1
                && *asked.borrow() == 2
                && refused == Some(Reply::SelectionChanged),
            json!({ "reply": format!("{changed:?}"), "requests": requests, "asked": *asked.borrow(), "refused": format!("{refused:?}") }),
        );

        // 5. A redirect is refused and not followed; a refusal and an answer
        //    that is too large give no body.
        let mut outcomes = Vec::new();
        for (answer, expected) in [
            (Answer::Redirect, Reply::Failed),
            (Answer::Forbidden, Reply::Refused(403)),
            (Answer::Oversize, Reply::Failed),
        ] {
            *instance.answer.lock().expect("mode") = answer;
            instance.forget();
            let reply = fetch(&webview, mtm, &request, || true);
            let followed = !instance.requests("/elsewhere").is_empty();
            outcomes.push((reply == Some(expected), followed, format!("{reply:?}")));
        }
        *instance.answer.lock().expect("mode") = Answer::Ready;
        report.case(
            "a-redirect-a-refusal-and-an-oversize-answer-give-no-body",
            outcomes
                .iter()
                .all(|(as_expected, followed, _)| *as_expected && !followed),
            json!(outcomes
                .iter()
                .map(|(ok, followed, reply)| json!({ "ok": ok, "followed": followed, "reply": reply }))
                .collect::<Vec<_>>()),
        );

        // 6. A service worker that answers in the instance's place.
        let state = {
            // SAFETY: Main thread.
            unsafe {
                if let Some(target) = NSURL::URLWithString(&NSString::from_str(&format!("{origin}/worker-page"))) {
                    webview.loadRequest(&NSURLRequest::requestWithURL(&target));
                }
            }
            let mut title = None;
            pump_until(WAIT, || {
                title = page_eval(&webview, "String(document.title)");
                matches!(
                    title.as_deref(),
                    Some("controlled" | "not-controlled" | "no-worker-container" | "worker-error")
                )
            });
            title.unwrap_or_default()
        };
        instance.forget();
        let reply = fetch(&webview, mtm, &request, || true);
        let reached = instance.rendezvous_requests().len();
        let ok = match state.as_str() {
            // A worker controls the document: refused, whatever it answered.
            "controlled" => reply == Some(Reply::Controlled),
            // This WebView gives pages no service worker: nothing can stand
            // between the request and the instance, and the answer is its own.
            "no-worker-container" => reply == Some(Reply::Ready(ANSWER.to_owned())) && reached == 1,
            _ => false,
        };
        report.case(
            "a-controlling-service-worker-is-refused",
            ok,
            json!({ "document": state, "reply": format!("{reply:?}").chars().take(40).collect::<String>(), "reached_instance": reached }),
        );

        // The windows of one instance each have browsing data of their own
        // and are routed to one listener. Each is given a credential of its
        // own here; they ask in turn, for a target of their own so that
        // what is heard is theirs beyond doubt.
        let naming = Naming::start();
        let named: Vec<ProbeWebView> = WINDOWS
            .iter()
            .map(|(name, password, _)| {
                let view = new_webview(mtm);
                install_route(
                    &view,
                    mtm,
                    ROUTED,
                    SocketAddrV4::new(Ipv4Addr::LOCALHOST, naming.port),
                    name,
                    password,
                    true,
                );
                view
            })
            .collect();
        let mut turns = Vec::new();
        for (step, window) in ASKING.iter().enumerate() {
            let (name, _, port) = WINDOWS[*window];
            let target = format!("{ROUTED}:{port}");
            let before = naming.heard(&target).len();
            // SAFETY: Main thread; one of this probe's own URLs.
            unsafe {
                if let Some(url) = NSURL::URLWithString(&NSString::from_str(&format!("http://{target}/{step}"))) {
                    named[*window].loadRequest(&NSURLRequest::requestWithURL(&url));
                }
            }
            // Until this turn's own connection has presented the name.
            pump_until(WAIT, || presented_since(&naming, &target, before, name));
            pump_until(Duration::from_millis(300), || false);
            turns.push((before, naming.heard(&target).len()));
        }
        let (own, heard) = each_presented_its_own(&naming, |port| format!("{ROUTED}:{port}"), &turns);
        report.case("each-window-presents-its-own-credential", own, heard);

        // 7. The route: only the instance's host goes to the listener, with
        //    its credential; the credential never reaches the instance.
        let routed_origin = format!("http://{ROUTED}:{}", instance.port);
        let before = load(&webview, &format!("{routed_origin}/routed"), "plain");
        let installed = install_route(
            &webview,
            mtm,
            ROUTED,
            SocketAddrV4::new(Ipv4Addr::LOCALHOST, proxy.port),
            USERNAME,
            PASSWORD,
            true,
        );
        proxy.forget();
        instance.forget();
        let routed = load(&webview, &format!("{routed_origin}/routed"), "plain");
        let asked = proxy.asked();
        let through = instance.requests("/routed");
        report.case(
            "the-instances-host-loads-through-the-listener-with-its-credential",
            !before
                && installed
                && routed
                && asked.iter().any(|asked| asked.target == format!("{ROUTED}:{}", instance.port) && asked.credential == "right")
                && asked.iter().all(|asked| asked.credential != "wrong")
                && through.len() == 1
                && !through[0].headers.contains_key("proxy-authorization")
                && through[0].headers.get("host").map(String::as_str) == Some(&format!("{ROUTED}:{}", instance.port)),
            json!({
                "loads_without_the_route": before, "installed": installed, "loaded": routed,
                "asked": asked.iter().map(|asked| format!("{} {}", asked.target.replace(&instance.port.to_string(), "PORT"), asked.credential)).collect::<Vec<_>>(),
                "instance_saw_proxy_credential": through.iter().any(|seen| seen.headers.contains_key("proxy-authorization")),
            }),
        );

        // 8. The rendezvous from a routed document goes through the listener
        //    too, and is still the instance's own answer.
        let routed_request = Request::new(&routed_origin, ENDPOINT).expect("a valid request");
        instance.forget();
        let reply = fetch(&webview, mtm, &routed_request, || true);
        report.case(
            "the-rendezvous-of-a-routed-document-is-the-instances",
            reply == Some(Reply::Ready(ANSWER.to_owned())) && instance.rendezvous_requests().len() == 1,
            json!({ "ready": matches!(reply, Some(Reply::Ready(_))), "requests": instance.rendezvous_requests().len() }),
        );

        // 9. Any other host is not routed: the listener is not asked.
        proxy.forget();
        let unrouted = load(&webview, &format!("{origin}/unrouted"), "plain");
        report.case(
            "another-host-is-not-routed",
            unrouted && proxy.asked().is_empty(),
            json!({ "loaded": unrouted, "listener_asked": proxy.asked().len() }),
        );

        // 10. A child host matches the system's rule and is refused by the
        //     listener: it does not load, and the instance never hears of it.
        proxy.forget();
        instance.forget();
        let child = load(
            &webview,
            &format!("http://child.{ROUTED}:{}/routed", instance.port),
            "plain",
        );
        report.case(
            "a-child-host-is-refused-by-the-listener",
            !child && instance.requests("/routed").is_empty(),
            json!({
                "loaded": child, "reached_instance": instance.requests("/routed").len(),
                "asked": proxy.asked().iter().map(|asked| format!("{} {}", asked.target.replace(&instance.port.to_string(), "PORT"), asked.credential)).collect::<Vec<_>>(),
            }),
        );

        // 11. With the route removed the listener is not asked any more.
        let removed = remove_route(&webview, mtm);
        proxy.forget();
        let after = load(&webview, &format!("{routed_origin}/routed"), "plain");
        report.case(
            "a-removed-route-sends-nothing-to-the-listener",
            removed && !after && proxy.asked().is_empty(),
            json!({ "removed": removed, "loaded": after, "listener_asked": proxy.asked().len() }),
        );

        // What decides when the shell routes an instance view
        // (`wiring.rs`): a host the system reaches by itself, as it reaches
        // an instance on the tunnel, on a server that keeps its connections.
        let keeping = Keeping::start();
        let reachable = format!("{REACHABLE}:{}", keeping.port);
        let listener = Proxy::start(reachable.clone(), Some(keeping.port));
        let route = |webview: &WKWebView| {
            install_route(
                webview,
                mtm,
                REACHABLE,
                SocketAddrV4::new(Ipv4Addr::LOCALHOST, listener.port),
                USERNAME,
                PASSWORD,
                true,
            )
        };
        let through_listener = || {
            listener
                .asked()
                .iter()
                .filter(|asked| asked.target == reachable && asked.credential == "right")
                .count()
        };
        // One request from the page, answered or not.
        let request = |webview: &WKWebView| {
            page_eval(
                webview,
                "(() => { try { const x = new XMLHttpRequest(); x.open('GET', '/again?' + Math.random(), false); \
                 x.send(); return String(x.status); } catch (error) { return 'failed'; } })()",
            )
            .as_deref()
                == Some("200")
        };

        // 12. A route written before the store's first load carries the
        //     page: every connection the host gets came through the
        //     listener, for the page and for a request after it.
        let first = new_webview(mtm);
        let installed = route(&first);
        let loaded = load(&first, &format!("http://{reachable}/"), "kept");
        let answered = request(&first);
        let (asked, accepted) = (through_listener(), keeping.accepted());
        report.case(
            "a-route-written-before-the-first-load-carries-the-page",
            installed && loaded && answered && asked >= 1 && accepted == asked,
            json!({
                "installed": installed, "loaded": loaded, "request_answered": answered,
                "through_listener": asked, "connections_to_the_host": accepted,
            }),
        );

        // 13. A route written after the store has a connection to the host
        //     is not used while that connection lives: not by the next
        //     requests, not by a new navigation, not by a reload.
        let late = new_webview(mtm);
        listener.forget();
        let loaded = load(&late, &format!("http://{reachable}/"), "kept");
        let unrouted = through_listener() == 0;
        let installed = route(&late);
        let requests = (0..3).filter(|_| request(&late)).count();
        let navigated = load(&late, &format!("http://{reachable}/next"), "kept");
        let before_reload = keeping.served();
        // SAFETY: Main thread.
        unsafe { late.reload() };
        let reloaded = pump_until(WAIT, || {
            // SAFETY: Main thread.
            keeping.served() > before_reload && !unsafe { late.isLoading() }
        });
        let ignored = through_listener() == 0;
        report.case(
            "a-route-written-after-a-live-connection-is-not-used-while-it-lives",
            loaded && unrouted && installed && requests == 3 && navigated && reloaded && ignored,
            json!({
                "loaded": loaded, "installed": installed, "requests": requests, "navigated": navigated,
                "reloaded": reloaded, "through_listener": through_listener(),
            }),
        );

        // 14. Once every connection to the host has closed, the next one
        //     follows the route. WebKit may take a moment to see a close,
        //     and a request sent before it has opens another connection off
        //     the route: so close, wait and ask, until the listener is asked.
        let mut closed = 0;
        let mut rounds = 0;
        let followed = pump_until(WAIT, || {
            rounds += 1;
            closed += keeping.close_all();
            pump_until(Duration::from_millis(200), || false);
            request(&late);
            through_listener() >= 1
        });
        report.case(
            "the-late-route-is-used-once-every-connection-to-the-host-has-closed",
            closed >= 1 && followed,
            json!({ "closed": closed, "rounds": rounds, "through_listener": through_listener() }),
        );

        // 15. The view's first load now depends on the listener. A listener
        //     that cannot open its leg answers 502; one that is gone does
        //     not answer. Either way the route allows failover: the page
        //     loads straight from the host.
        let gone = {
            let unused = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("a free port");
            unused.local_addr().expect("its address").port()
        };
        let refusing = Proxy::start(reachable.clone(), Some(gone));
        for (name, port, asked_of) in [
            (
                "the-page-loads-when-the-listener-answers-502",
                refusing.port,
                Some(&refusing),
            ),
            ("the-page-loads-when-the-listener-is-gone", gone, None),
        ] {
            let view = new_webview(mtm);
            let installed = install_route(
                &view,
                mtm,
                REACHABLE,
                SocketAddrV4::new(Ipv4Addr::LOCALHOST, port),
                USERNAME,
                PASSWORD,
                true,
            );
            let before = keeping.accepted();
            let loaded = load(&view, &format!("http://{reachable}/"), "kept");
            let answered = request(&view);
            let straight = keeping.accepted() - before;
            // The 502 came from a listener that was really asked, with the
            // credential.
            let refused = asked_of.map(|proxy| {
                proxy
                    .asked()
                    .iter()
                    .filter(|asked| asked.target == reachable && asked.credential == "right")
                    .count()
            });
            report.case(
                name,
                installed && loaded && answered && straight >= 1 && refused.is_none_or(|count| count >= 1),
                json!({
                    "installed": installed, "loaded": loaded, "request_answered": answered,
                    "connections_straight_to_the_host": straight, "listener_asked_and_refused": refused,
                }),
            );
        }

        // The same two listeners under a route that allows no failover, as
        // the shell routes a direct-only instance ("the direct path and the
        // relay only"): the page does not load, a request from a page that
        // is already there fails, and the host is never connected to by
        // itself. A third: the listener is there when the page loads and
        // gone afterwards, as when a session's client is dropped.
        for (name, port, asked_of) in [
            (
                "without-failover-the-page-does-not-load-when-the-listener-answers-502",
                refusing.port,
                Some(&refusing),
            ),
            (
                "without-failover-the-page-does-not-load-when-the-listener-is-gone",
                gone,
                None,
            ),
        ] {
            let view = new_webview(mtm);
            let installed = install_route(
                &view,
                mtm,
                REACHABLE,
                SocketAddrV4::new(Ipv4Addr::LOCALHOST, port),
                USERNAME,
                PASSWORD,
                false,
            );
            let (before, asked_before) = (keeping.accepted(), asked_of.map(|proxy| proxy.asked().len()));
            let loaded = load(&view, &format!("http://{reachable}/"), "kept");
            pump_until(Duration::from_millis(500), || false);
            let straight = keeping.accepted() - before;
            let refused = asked_of
                .zip(asked_before)
                .map(|(proxy, before)| proxy.asked().len() - before);
            report.case(
                name,
                installed && !loaded && straight == 0 && refused.is_none_or(|count| count >= 1),
                json!({
                    "installed": installed, "loaded": loaded,
                    "connections_straight_to_the_host": straight, "listener_asked_and_refused": refused,
                }),
            );
        }
        {
            let serving = Proxy::start(reachable.clone(), Some(keeping.port));
            let view = new_webview(mtm);
            let installed = install_route(
                &view,
                mtm,
                REACHABLE,
                SocketAddrV4::new(Ipv4Addr::LOCALHOST, serving.port),
                USERNAME,
                PASSWORD,
                false,
            );
            let loaded = load(&view, &format!("http://{reachable}/"), "kept");
            let answered = request(&view);
            let through = serving.asked().len();
            // The listener goes, with every connection through it.
            serving.stop();
            let before = keeping.accepted();
            let mut after = Vec::new();
            for _ in 0..3 {
                pump_until(Duration::from_millis(300), || false);
                after.push(request(&view));
            }
            // Another page of the host, so that the one already there
            // cannot pass for it.
            let reloaded = load(&view, &format!("http://{reachable}/after"), "kept");
            let straight = keeping.accepted() - before;
            report.case(
                "without-failover-a-loaded-page-fails-once-its-listener-is-gone",
                installed && loaded && answered && through >= 1 && !after.contains(&true) && !reloaded && straight == 0,
                json!({
                    "installed": installed, "loaded": loaded, "request_answered": answered,
                    "through_listener": through, "requests_after": after, "reloaded": reloaded,
                    "connections_straight_to_the_host": straight,
                }),
            );
        }

        // 16. Two routed windows of one instance at one listener, each with
        //     a credential of its own, as the shell routes them. The
        //     listener closes the tunnels of one, as it does for that
        //     window's hand-over: that window's next request opens a new
        //     tunnel under its own name, and the other window's tunnel is
        //     untouched and serves its next request without a new one.
        let behind = Keeping::start();
        let shared = Naming::tunnelling(behind.port);
        let instance_target = format!("{ROUTED}:{}", behind.port);
        let routed: Vec<ProbeWebView> = WINDOWS
            .iter()
            .map(|(name, password, _)| {
                let view = new_webview(mtm);
                install_route(
                    &view,
                    mtm,
                    ROUTED,
                    SocketAddrV4::new(Ipv4Addr::LOCALHOST, shared.port),
                    name,
                    password,
                    true,
                );
                view
            })
            .collect();
        let tunnels_of = |name: &str| {
            shared
                .heard(&instance_target)
                .iter()
                .filter(|presented| *presented == name)
                .count()
        };
        let (one, two) = (WINDOWS[0].0, WINDOWS[1].0);
        let loaded = routed
            .iter()
            .all(|view| load(view, &format!("http://{instance_target}/"), "kept") && request(view));
        let (one_before, two_before) = (tunnels_of(one), tunnels_of(two));
        let closed = shared.close_tunnels_of(one);
        // WebKit may take a moment to see the close: ask until window one
        // has opened a tunnel again.
        let reopened = pump_until(WAIT, || {
            pump_until(Duration::from_millis(200), || false);
            request(&routed[0]);
            tunnels_of(one) > one_before
        });
        let other_answered = request(&routed[1]);
        report.case(
            "a-hand-over-in-one-window-leaves-the-other-windows-connection",
            loaded
                && one_before >= 1
                && two_before >= 1
                && closed >= 1
                && reopened
                && other_answered
                && tunnels_of(two) == two_before
                && shared
                    .heard(&instance_target)
                    .iter()
                    .all(|presented| presented == "none" || presented == one || presented == two),
            json!({
                "loaded": loaded, "closed_of_one": closed, "one_reopened": reopened,
                "tunnels_of_one": [one_before, tunnels_of(one)],
                "tunnels_of_two": [two_before, tunnels_of(two)],
                "two_answered": other_answered,
            }),
        );

        report.failed
    }
}

#[cfg(windows)]
mod windows_probe {
    use std::{
        cell::RefCell,
        ffi::c_void,
        net::{Ipv4Addr, SocketAddrV4},
        rc::Rc,
        sync::mpsc,
        time::{Duration, Instant},
    };

    use base64::{engine::general_purpose::STANDARD, Engine};
    use serde_json::json;
    use webview2_com::{
        take_pwstr, BasicAuthenticationRequestedEventHandler, CoreWebView2EnvironmentOptions,
        CreateCoreWebView2ControllerCompletedHandler, CreateCoreWebView2EnvironmentCompletedHandler,
        ExecuteScriptCompletedHandler,
        Microsoft::Web::WebView2::Win32::{
            CreateCoreWebView2EnvironmentWithOptions, ICoreWebView2, ICoreWebView2Controller, ICoreWebView2Environment,
            ICoreWebView2Environment10, ICoreWebView2EnvironmentOptions, ICoreWebView2_10,
        },
    };
    use windows::{
        core::{Interface, HSTRING, PCWSTR, PWSTR},
        Win32::Foundation::{E_POINTER, HWND},
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        DispatchMessageW, PeekMessageW, TranslateMessage, MSG, PM_REMOVE,
    };

    use crate::{
        fixture::*,
        rendezvous::{Reply, Request},
        webview_windows::{answer_listener_challenge, fetch_rendezvous, route_argument},
    };

    const WAIT: Duration = Duration::from_secs(30);
    /// The whole probe. A WebView2 that never answers must not hold the job.
    const LIMIT: Duration = Duration::from_secs(300);

    #[link(name = "ole32")]
    extern "system" {
        fn CoInitializeEx(reserved: *const c_void, model: u32) -> i32;
    }

    /// Dispatches this thread's messages until `ready`, or for `limit`.
    /// WebView2 delivers every completion and event as a message.
    fn pump_until(limit: Duration, mut ready: impl FnMut() -> bool) -> bool {
        let deadline = Instant::now() + limit;
        loop {
            // SAFETY: This thread's own message queue.
            unsafe {
                let mut message: MSG = std::mem::zeroed();
                while PeekMessageW(&mut message, std::ptr::null_mut(), 0, 0, PM_REMOVE) != 0 {
                    TranslateMessage(&message);
                    DispatchMessageW(&message);
                }
            }
            if ready() {
                return true;
            }
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    /// A WebView2 with no window, on a new user-data folder, made with
    /// `arguments`.
    /// `private`: an InPrivate WebView, as the app's instance windows are.
    fn new_webview(
        folder: &std::path::Path,
        arguments: String,
        private: bool,
    ) -> webview2_com::Result<(ICoreWebView2Controller, ICoreWebView2)> {
        let options = CoreWebView2EnvironmentOptions::default();
        // SAFETY: Set before the options are handed to WebView2.
        unsafe { options.set_additional_browser_arguments(arguments) };
        let options: ICoreWebView2EnvironmentOptions = options.into();
        let folder = HSTRING::from(folder.as_os_str());
        let (sender, receiver) = mpsc::channel::<ICoreWebView2Environment>();
        CreateCoreWebView2EnvironmentCompletedHandler::wait_for_async_operation(
            Box::new(move |handler| {
                // SAFETY: A single-threaded apartment; the strings outlive the call.
                unsafe { CreateCoreWebView2EnvironmentWithOptions(PCWSTR::null(), &folder, &options, &handler) }
                    .map_err(webview2_com::Error::WindowsError)
            }),
            Box::new(move |status, environment| {
                status?;
                let _ = sender.send(environment.ok_or_else(|| windows::core::Error::from(E_POINTER))?);
                Ok(())
            }),
        )?;
        let environment = receiver.recv().map_err(|_| webview2_com::Error::SendError)?;
        let (sender, receiver) = mpsc::channel::<ICoreWebView2Controller>();
        CreateCoreWebView2ControllerCompletedHandler::wait_for_async_operation(
            Box::new(move |handler| {
                // `HWND_MESSAGE`: a message-only parent, so nothing is shown.
                let parent = HWND(-3isize as *mut c_void);
                // SAFETY: A single-threaded apartment.
                unsafe {
                    if private {
                        let environment = environment.cast::<ICoreWebView2Environment10>()?;
                        let options = environment.CreateCoreWebView2ControllerOptions()?;
                        options.SetIsInPrivateModeEnabled(true)?;
                        environment.CreateCoreWebView2ControllerWithOptions(parent, &options, &handler)
                    } else {
                        environment.CreateCoreWebView2Controller(parent, &handler)
                    }
                }
                .map_err(webview2_com::Error::WindowsError)
            }),
            Box::new(move |status, controller| {
                status?;
                let _ = sender.send(controller.ok_or_else(|| windows::core::Error::from(E_POINTER))?);
                Ok(())
            }),
        )?;
        let controller = receiver.recv().map_err(|_| webview2_com::Error::SendError)?;
        // SAFETY: A single-threaded apartment.
        let view = unsafe { controller.CoreWebView2() }?;
        Ok((controller, view))
    }

    /// Evaluates `script` in the page's own world: what page script sees.
    /// The value comes back as WebView2 gives it, JSON.
    fn page_eval(view: &ICoreWebView2, script: &str) -> Option<serde_json::Value> {
        let slot: Rc<RefCell<Option<Option<String>>>> = Rc::new(RefCell::new(None));
        let filled = slot.clone();
        let handler = ExecuteScriptCompletedHandler::create(Box::new(move |status, result: String| {
            *filled.borrow_mut() = Some(status.ok().map(|()| result));
            Ok(())
        }));
        // SAFETY: A single-threaded apartment; the string outlives the call.
        if unsafe { view.ExecuteScript(&HSTRING::from(script), &handler) }.is_err() {
            return None;
        }
        pump_until(WAIT, || slot.borrow().is_some());
        let answered = slot.borrow_mut().take().flatten();
        answered.and_then(|text| serde_json::from_str(&text).ok())
    }

    fn navigate(view: &ICoreWebView2, url: &str) -> bool {
        // SAFETY: A single-threaded apartment; `url` is one of this probe's own.
        unsafe { view.Navigate(&HSTRING::from(url)) }.is_ok()
    }

    /// Loads `url` and waits until its document says `title`.
    fn load(view: &ICoreWebView2, url: &str, title: &str) -> bool {
        let wanted = json!(format!("{url}|{title}"));
        navigate(view, url)
            && pump_until(WAIT, || {
                page_eval(view, "String(location.href) + '|' + String(document.title)").as_ref() == Some(&wanted)
            })
    }

    fn fetch(view: &ICoreWebView2, request: &Request, current: impl Fn() -> bool + 'static) -> Option<Reply> {
        let slot: Rc<RefCell<Option<Reply>>> = Rc::new(RefCell::new(None));
        let filled = slot.clone();
        fetch_rendezvous(view, request, current, move |reply| *filled.borrow_mut() = Some(reply));
        pump_until(WAIT, || slot.borrow().is_some());
        let answered = slot.borrow_mut().take();
        answered
    }

    pub fn run() -> i32 {
        std::thread::spawn(|| {
            std::thread::sleep(LIMIT);
            eprintln!("direct_webview_probe: no result within {LIMIT:?}");
            std::process::exit(98);
        });
        // SAFETY: First use of COM on this thread; `2` is the single-threaded apartment.
        unsafe { CoInitializeEx(std::ptr::null(), 2) };

        let instance = Instance::start();
        // The route is for `https` and `wss` alone, so the listener is asked
        // for port 443. The probe has no certificate for that host: it sees
        // who asked and with what, and ends the tunnel there.
        let proxy = Proxy::start(format!("{ROUTED}:443"), None);
        let listener = SocketAddrV4::new(Ipv4Addr::LOCALHOST, proxy.port);
        let origin = instance.origin();
        let request = Request::new(&origin, ENDPOINT).expect("a valid request");
        let mut report = Report { failed: 0 };

        let argument = route_argument(ROUTED, listener, true);
        report.case(
            "the-route-argument-holds-one-host-and-no-credential",
            argument.as_deref().is_some_and(|argument| {
                argument.starts_with("--proxy-pac-url=data:application/x-ns-proxy-autoconfig;base64,")
                    && !argument.contains(PASSWORD)
                    && !argument.contains(&STANDARD.encode(PASSWORD))
            }) && route_argument("Instance.Example", listener, true).is_none()
                && route_argument("a\" || true || \"", listener, true).is_none()
                && route_argument("", listener, true).is_none(),
            json!({ "made": argument.is_some() }),
        );
        let Some(argument) = argument else { return report.failed };

        let folder = std::env::temp_dir().join(format!("avibe-direct-webview-probe-{}", std::process::id()));
        let (controller, view) = match new_webview(&folder, argument.clone(), false) {
            Ok(made) => made,
            Err(error) => {
                report.case(
                    "a-webview2-without-a-window-exists",
                    false,
                    json!({ "error": format!("{error:?}") }),
                );
                return report.failed;
            }
        };
        // What WebView2 says of each challenge, for the report: the URI is a
        // loopback address of this probe's own.
        let challenges: Rc<RefCell<Vec<String>>> = Rc::new(RefCell::new(Vec::new()));
        let heard = challenges.clone();
        let recorder = BasicAuthenticationRequestedEventHandler::create(Box::new(move |_, arguments| {
            let Some(arguments) = arguments else { return Ok(()) };
            let (mut uri, mut challenge) = (PWSTR::null(), PWSTR::null());
            // SAFETY: A single-threaded apartment; WebView2 allocates both
            // strings, and `take_pwstr` frees them.
            unsafe {
                arguments.Uri(&mut uri)?;
                arguments.Challenge(&mut challenge)?;
            }
            heard
                .borrow_mut()
                .push(format!("{} | {}", take_pwstr(uri), take_pwstr(challenge)));
            Ok(())
        }));
        // SAFETY: A single-threaded apartment.
        let recording = unsafe {
            view.cast::<ICoreWebView2_10>()
                .and_then(|view| view.add_BasicAuthenticationRequested(&recorder, &mut 0i64))
        }
        .is_ok();
        let answering = recording && answer_listener_challenge(&view, listener, USERNAME, PASSWORD).is_ok();

        // 1. The instance's own document: the answer comes back exactly, and
        //    the request carried this WebView's session and the usual checks.
        let loaded = load(&view, &format!("{origin}/"), "plain");
        instance.forget();
        let reply = fetch(&view, &request, || true);
        let seen = instance.rendezvous_requests();
        let one = seen.first();
        let header = |name: &str| one.and_then(|seen| seen.headers.get(name).cloned()).unwrap_or_default();
        report.case(
            "the-instances-document-gets-the-instances-answer",
            loaded
                && reply == Some(Reply::Ready(ANSWER.to_owned()))
                && seen.len() == 1
                && one.is_some_and(|seen| seen.method == "POST")
                && header("x-vibe-csrf-token") == TOKEN
                && header("cookie").contains(&format!("session={SESSION}"))
                && header("origin") == origin
                && header("content-type") == "application/json"
                && one.is_some_and(|seen| seen.body == format!(r#"{{"client_endpoint_id":"{ENDPOINT}","version":1}}"#)),
            json!({
                "loaded": loaded, "reply": format!("{reply:?}").chars().take(60).collect::<String>(), "requests": seen.len(),
                "csrf": header("x-vibe-csrf-token") == TOKEN, "session": header("cookie").contains("session="),
                "origin": header("origin") == origin, "body": one.map(|seen| seen.body.clone()),
            }),
        );

        // 2. A page that replaced everything the script calls.
        let loaded = load(&view, &format!("{origin}/tamper"), "tamper");
        instance.forget();
        let reply = fetch(&view, &request, || true);
        let seen = instance.rendezvous_requests();
        let page = page_eval(
            &view,
            "String(window.__calls) + '|' + Object.getOwnPropertyNames(window).filter((name) => !window.__before.includes(name)).join(',')",
        );
        report.case(
            "page-script-cannot-see-or-alter-the-request",
            loaded
                && reply == Some(Reply::Ready(ANSWER.to_owned()))
                && seen.len() == 1
                && seen[0].headers.get("x-vibe-csrf-token").map(String::as_str) == Some(TOKEN)
                && page == Some(json!("0|")),
            json!({ "loaded": loaded, "ready": matches!(reply, Some(Reply::Ready(_))), "requests": seen.len(), "page": page }),
        );

        // 3. Another origin's document, and a selection that is no longer
        //    current: nothing is asked.
        instance.forget();
        let elsewhere =
            Request::new(&format!("http://localhost:{}", instance.port), ENDPOINT).expect("a valid request");
        let wrong_origin = fetch(&view, &elsewhere, || true);
        let stale = fetch(&view, &request, || false);
        report.case(
            "another-origin-or-a-stale-selection-asks-nothing",
            wrong_origin == Some(Reply::NotReady)
                && stale == Some(Reply::SelectionChanged)
                && instance.rendezvous_requests().is_empty(),
            json!({ "wrong_origin": format!("{wrong_origin:?}"), "stale": format!("{stale:?}"), "requests": instance.rendezvous_requests().len() }),
        );

        // 4. A selection that changes while the request runs.
        let loaded = load(&view, &format!("{origin}/"), "plain");
        instance.forget();
        let asked = Rc::new(RefCell::new(0));
        let counter = asked.clone();
        let changed = fetch(&view, &request, move || {
            *counter.borrow_mut() += 1;
            *counter.borrow() == 1
        });
        let requests = instance.rendezvous_requests().len();
        // The same when the instance refused meanwhile, on the path that
        // delivers at once: the selection's change is what is said,
        // whatever the instance said.
        *instance.answer.lock().expect("mode") = Answer::Forbidden;
        let first = Rc::new(RefCell::new(true));
        let refused = fetch(&view, &request, move || first.replace(false));
        *instance.answer.lock().expect("mode") = Answer::Ready;
        report.case(
            "an-answer-for-a-selection-that-changed-is-dropped",
            loaded
                && changed == Some(Reply::SelectionChanged)
                && requests == 1
                // Asked before the request, when its ready answer arrived,
                // and on delivery. Three, not two: the answer's arrival is
                // where the change is seen, before anything more is asked
                // of WebView2, so the change is never said late.
                && *asked.borrow() == 3
                && refused == Some(Reply::SelectionChanged),
            json!({ "reply": format!("{changed:?}"), "requests": requests, "asked": *asked.borrow(), "refused": format!("{refused:?}") }),
        );

        // 5. A redirect, a refusal, an answer that is too large.
        let mut outcomes = Vec::new();
        for (answer, expected) in [
            (Answer::Redirect, Reply::Failed),
            (Answer::Forbidden, Reply::Refused(403)),
            (Answer::Oversize, Reply::Failed),
        ] {
            *instance.answer.lock().expect("mode") = answer;
            instance.forget();
            let reply = fetch(&view, &request, || true);
            let followed = !instance.requests("/elsewhere").is_empty();
            outcomes.push((reply == Some(expected), followed, format!("{reply:?}")));
        }
        *instance.answer.lock().expect("mode") = Answer::Ready;
        report.case(
            "a-redirect-a-refusal-and-an-oversize-answer-give-no-body",
            outcomes
                .iter()
                .all(|(as_expected, followed, _)| *as_expected && !followed),
            json!(outcomes
                .iter()
                .map(|(ok, followed, reply)| json!({ "ok": ok, "followed": followed, "reply": reply }))
                .collect::<Vec<_>>()),
        );

        // 6. A service worker that answers in the instance's place.
        navigate(&view, &format!("{origin}/worker-page"));
        let mut state = String::new();
        pump_until(WAIT, || {
            state = page_eval(&view, "String(document.title)")
                .and_then(|title| title.as_str().map(str::to_owned))
                .unwrap_or_default();
            matches!(
                state.as_str(),
                "controlled" | "not-controlled" | "no-worker-container" | "worker-error"
            )
        });
        instance.forget();
        let reply = fetch(&view, &request, || true);
        let reached = instance.rendezvous_requests().len();
        report.case(
            "a-controlling-service-worker-is-refused",
            // WebView2 gives pages a service worker: the worker must be there
            // for this to have been tried at all.
            state == "controlled" && reply == Some(Reply::Controlled) && reached == 0,
            json!({ "document": state, "reply": format!("{reply:?}").chars().take(40).collect::<String>(), "reached_instance": reached }),
        );

        // 7. The route, as WebView2's own script engine reads it: the
        //    instance's `https` and `wss`, and nothing else.
        let pac = argument
            .rsplit_once(',')
            .and_then(|(_, encoded)| STANDARD.decode(encoded).ok())
            .and_then(|script| String::from_utf8(script).ok())
            .unwrap_or_default();
        let decided = page_eval(
            &view,
            &format!(
                "(() => {{ {pac}; return [\
                 FindProxyForURL('https://{ROUTED}/a', '{ROUTED}'), FindProxyForURL('wss://{ROUTED}/a', '{ROUTED}'),\
                 FindProxyForURL('http://{ROUTED}/a', '{ROUTED}'), FindProxyForURL('https://child.{ROUTED}/a', 'child.{ROUTED}'),\
                 FindProxyForURL('https://other.example/a', 'other.example'), FindProxyForURL('https://{ROUTED}.example/a', '{ROUTED}.example')\
                 ].join('|'); }})()"
            ),
        );
        let through = format!("PROXY {listener}; DIRECT");
        report.case(
            "the-route-names-the-instances-https-and-wss-only",
            decided == Some(json!(format!("{through}|{through}|DIRECT|DIRECT|DIRECT|DIRECT"))),
            json!({ "decided": decided.map(|decided| decided.to_string().replace(&proxy.port.to_string(), "PORT")) }),
        );

        // 8. The instance's host goes to the listener, and its challenge is
        //    answered with the listener's credential.
        proxy.forget();
        navigate(&view, &format!("https://{ROUTED}/"));
        let right = Asked {
            target: format!("{ROUTED}:443"),
            credential: "right",
        };
        let answered = pump_until(WAIT, || proxy.asked().contains(&right));
        let asked = proxy.asked();
        report.case(
            "the-instances-host-reaches-the-listener-with-its-credential",
            answering && answered && asked.iter().all(|asked| asked.target == right.target && asked.credential != "wrong"),
            json!({
                "answering": answering,
                "asked": asked.iter().map(|asked| format!("{} {}", asked.target, asked.credential)).collect::<Vec<_>>(),
                "challenges": challenges.borrow().iter().map(|heard| heard.replace(&proxy.port.to_string(), "PORT")).collect::<Vec<_>>(),
            }),
        );

        // Use a fresh InPrivate view and make the instance its first navigation.
        // The creation-time PAC and the already registered challenge must work
        // before any page or previous auth cache has primed this environment.
        let first = Proxy::start(format!("{ROUTED}:443"), None);
        let first_listener = SocketAddrV4::new(Ipv4Addr::LOCALHOST, first.port);
        let first_folder = std::env::temp_dir().join(format!("avibe-direct-first-view-{}", std::process::id()));
        let first_args = route_argument(ROUTED, first_listener, true).expect("first-visit route");
        let first_connected = match new_webview(&first_folder, first_args, true) {
            Ok((controller, view)) => {
                let installed = answer_listener_challenge(&view, first_listener, USERNAME, PASSWORD).is_ok();
                let navigated = installed && navigate(&view, &format!("https://{ROUTED}/first-workbench"));
                let connected = navigated && pump_until(WAIT, || first.asked().contains(&right));
                // SAFETY: A single-threaded apartment; done with this WebView.
                let _ = unsafe { controller.Close() };
                connected
            }
            Err(_) => false,
        };
        let _ = std::fs::remove_dir_all(&first_folder);
        report.case(
            "windows_first_navigation_uses_the_installed_proxy_challenge",
            first_connected
                && first
                    .asked()
                    .iter()
                    .all(|ask| ask.target == right.target && ask.credential != "wrong"),
            json!({ "first_connect_authenticated": first_connected }),
        );

        // The windows of one instance, as the app makes them: each an
        // InPrivate WebView on a user-data folder of its own, routed to one
        // listener. Each answers the listener's challenge with a credential
        // of its own here; they ask in turn, for a target of their own so
        // that what is heard is theirs beyond doubt.
        let naming = Naming::start();
        let naming_listener = SocketAddrV4::new(Ipv4Addr::LOCALHOST, naming.port);
        let mut named = Vec::new();
        let mut made = route_argument(ROUTED, naming_listener, true).is_some();
        for (name, password, _) in WINDOWS {
            let folder = std::env::temp_dir().join(format!("avibe-direct-webview-probe-{name}-{}", std::process::id()));
            let argument = route_argument(ROUTED, naming_listener, true).unwrap_or_default();
            match new_webview(&folder, argument, true) {
                Ok((controller, view)) => {
                    made &= answer_listener_challenge(&view, naming_listener, name, password).is_ok();
                    named.push((controller, view, folder));
                }
                Err(_) => made = false,
            }
        }
        let mut turns = Vec::new();
        if named.len() == WINDOWS.len() {
            for (step, window) in ASKING.iter().enumerate() {
                let (name, _, port) = WINDOWS[*window];
                let target = format!("{ROUTED}:{port}");
                let before = naming.heard(&target).len();
                navigate(&named[*window].1, &format!("https://{target}/{step}"));
                // Until this turn's own connection has presented the name.
                pump_until(WAIT, || presented_since(&naming, &target, before, name));
                pump_until(Duration::from_millis(300), || false);
                turns.push((before, naming.heard(&target).len()));
            }
        }
        let (own, heard) = each_presented_its_own(&naming, |port| format!("{ROUTED}:{port}"), &turns);
        report.case(
            "each-window-presents-its-own-credential",
            made && own,
            json!({ "made": made, "heard": heard }),
        );
        for (controller, _, folder) in named {
            // SAFETY: A single-threaded apartment; done with this WebView.
            let _ = unsafe { controller.Close() };
            let _ = std::fs::remove_dir_all(&folder);
        }

        // 9. Any other host, a child host, and plain `http` to the
        //    instance's host are not routed: the listener is not asked.
        proxy.forget();
        for url in [
            "https://other.avibe-probe.test/".to_owned(),
            format!("https://child.{ROUTED}/"),
            format!("http://{ROUTED}/"),
        ] {
            navigate(&view, &url);
            // Each fails to resolve; long enough for a routed one to be seen.
            pump_until(Duration::from_secs(3), || false);
        }
        let unrouted = load(&view, &format!("{origin}/unrouted"), "plain");
        report.case(
            "another-host-a-child-host-and-plain-http-are-not-routed",
            // A late retry for the routed host itself may still arrive; any
            // other target, or a request that is not a CONNECT, would be one
            // of these three.
            unrouted && proxy.asked().iter().all(|asked| asked.target == right.target),
            json!({ "loaded": unrouted, "asked": proxy.asked().iter().map(|asked| asked.target.clone()).collect::<Vec<_>>() }),
        );

        // 10. A site's own challenge in the listener's realm is not the
        //     listener's: the credential is never sent to a site.
        instance.forget();
        navigate(&view, &format!("{origin}/basic"));
        let challenged = pump_until(WAIT, || !instance.requests("/basic").is_empty());
        pump_until(Duration::from_secs(3), || false);
        let basic = instance.requests("/basic");
        report.case(
            "a-sites-own-challenge-is-not-answered",
            challenged && basic.iter().all(|seen| !seen.headers.contains_key("authorization")),
            json!({ "challenged": challenged, "requests": basic.len(), "answered": basic.iter().any(|seen| seen.headers.contains_key("authorization")) }),
        );

        // 11. What WebView2 offers a page that wants web push: in this
        //     WebView, and in an InPrivate one, as the app's instance windows
        //     are, where it is also seen whether a worker can take control.
        let offer = |view: &ICoreWebView2, worker: bool| {
            let loaded = load(view, &format!("{origin}/"), "plain");
            let offered = page_eval(view, PUSH_OFFER);
            pump_until(Duration::from_secs(3), || false);
            let asked = page_eval(view, PUSH_ASKED);
            let mut state = String::new();
            if worker {
                navigate(view, &format!("{origin}/worker-page"));
                pump_until(WAIT, || {
                    state = page_eval(view, "String(document.title)")
                        .and_then(|title| title.as_str().map(str::to_owned))
                        .unwrap_or_default();
                    matches!(
                        state.as_str(),
                        "controlled" | "not-controlled" | "no-worker-container" | "worker-error"
                    )
                });
            }
            let text =
                |value: &Option<serde_json::Value>| value.as_ref().and_then(|value| value.as_str().map(str::to_owned));
            let (offered, asked) = (text(&offered), text(&asked));
            let registers = registers_push_worker(offered.as_deref(), asked.as_deref());
            json!({ "loaded": loaded, "offered": offered, "asked": asked, "registers": registers, "worker": state })
        };
        let here = offer(&view, false);
        let private_folder =
            std::env::temp_dir().join(format!("avibe-direct-webview-probe-private-{}", std::process::id()));
        let private = match new_webview(&private_folder, String::new(), true) {
            Ok((private_controller, private_view)) => {
                let detail = offer(&private_view, true);
                // SAFETY: A single-threaded apartment; done with this WebView.
                let _ = unsafe { private_controller.Close() };
                detail
            }
            Err(error) => json!({ "error": format!("{error:?}") }),
        };
        // A report, not yet a rule: whether WebView2 lets a page get as far
        // as registering its push worker decides nothing by itself.
        report.case(
            "what-the-webview-offers-a-push-worker",
            true,
            json!({ "here": here, "private": private }),
        );

        // 12. The route of a direct-only instance ("the direct path and the
        //     relay only") names the listener alone, with no `DIRECT` after
        //     it. Measured on a host WebView2 reaches by itself, as it
        //     reaches an instance on the tunnel: this computer's own
        //     address (a loopback name is never sent to a proxy). A plain
        //     socket there counts every connection made straight to it; no
        //     certificate is needed to see one arrive.
        //     - With `DIRECT` and the listener gone, the host is connected
        //       to: the count works, and it is what the choice forbids.
        //     - Without it, the host is never connected to: not when the
        //       listener is gone, and not when it answers 502.
        match Straight::start() {
            None => report.case(
                "without-failover-nothing-goes-straight-to-the-host",
                false,
                json!({ "error": "this computer has no address of its own to measure on" }),
            ),
            Some(straight) => {
                let host = straight.address.to_string();
                let target = format!("{host}:{}", straight.port);
                let gone = {
                    let unused = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).expect("a free port");
                    SocketAddrV4::new(Ipv4Addr::LOCALHOST, unused.local_addr().expect("its address").port())
                };
                let refusing = Proxy::start(target.clone(), Some(gone.port()));
                let refusing_at = SocketAddrV4::new(Ipv4Addr::LOCALHOST, refusing.port);
                let mut folders = Vec::new();
                for (name, listener, failover, refuses) in [
                    (
                        "with-failover-the-host-is-reached-when-the-listener-is-gone",
                        gone,
                        true,
                        false,
                    ),
                    (
                        "without-failover-nothing-goes-straight-to-the-host-when-the-listener-is-gone",
                        gone,
                        false,
                        false,
                    ),
                    (
                        "without-failover-nothing-goes-straight-to-the-host-when-the-listener-answers-502",
                        refusing_at,
                        false,
                        true,
                    ),
                ] {
                    let folder =
                        std::env::temp_dir().join(format!("avibe-direct-webview-probe-{name}-{}", std::process::id()));
                    let argument = route_argument(&host, listener, failover).unwrap_or_default();
                    let made = new_webview(&folder, argument.clone(), true);
                    folders.push(folder);
                    let Ok((routed_controller, routed)) = made else {
                        report.case(name, false, json!({ "error": "no WebView2" }));
                        continue;
                    };
                    let answering =
                        !refuses || answer_listener_challenge(&routed, listener, USERNAME, PASSWORD).is_ok();
                    let before = straight.accepted();
                    refusing.forget();
                    navigate(&routed, &format!("https://{target}/"));
                    let refused = || {
                        refusing
                            .asked()
                            .iter()
                            .filter(|asked| asked.target == target && asked.credential == "right")
                            .count()
                    };
                    let ok = if failover {
                        // Until the host has been connected to by itself.
                        pump_until(WAIT, || straight.accepted() > before)
                    } else {
                        // Until the listener has refused, where one is
                        // there to; then long enough for a connection that
                        // went round it to be seen.
                        let asked = !refuses || pump_until(WAIT, || refused() >= 1);
                        pump_until(Duration::from_secs(5), || false);
                        asked && straight.accepted() == before
                    };
                    report.case(
                        name,
                        !argument.is_empty() && answering && ok,
                        json!({
                            "route": !argument.is_empty(), "answering": answering,
                            "connections_straight_to_the_host": straight.accepted() - before,
                            "listener_asked_and_refused": refuses.then(refused),
                        }),
                    );
                    // SAFETY: A single-threaded apartment; done with this WebView.
                    let _ = unsafe { routed_controller.Close() };
                }
                pump_until(Duration::from_millis(500), || false);
                for folder in folders {
                    let _ = std::fs::remove_dir_all(&folder);
                }
            }
        }

        // SAFETY: A single-threaded apartment; the probe is done with the WebView.
        let _ = unsafe { controller.Close() };
        pump_until(Duration::from_millis(500), || false);
        let _ = std::fs::remove_dir_all(&folder);
        let _ = std::fs::remove_dir_all(&private_folder);
        report.failed
    }

    /// A socket on this computer's own address (not a loopback one) that
    /// counts the connections made to it and answers none.
    struct Straight {
        address: Ipv4Addr,
        port: u16,
        accepted: std::sync::Arc<std::sync::Mutex<usize>>,
    }

    impl Straight {
        /// `None` when this computer has no address of its own.
        fn start() -> Option<Self> {
            // The address a packet to anywhere else would leave from. No
            // packet is sent: a UDP socket only chooses its route.
            let chooser = std::net::UdpSocket::bind((Ipv4Addr::UNSPECIFIED, 0)).ok()?;
            chooser.connect((Ipv4Addr::new(192, 0, 2, 1), 9)).ok()?;
            let std::net::IpAddr::V4(address) = chooser.local_addr().ok()?.ip() else {
                return None;
            };
            if address.is_loopback() || address.is_unspecified() || address.is_link_local() {
                return None;
            }
            let listener = std::net::TcpListener::bind((address, 0)).ok()?;
            let port = listener.local_addr().ok()?.port();
            let accepted = std::sync::Arc::new(std::sync::Mutex::new(0));
            let count = accepted.clone();
            std::thread::spawn(move || {
                for stream in listener.incoming().flatten() {
                    *count.lock().expect("accepted") += 1;
                    drop(stream);
                }
            });
            Some(Self {
                address,
                port,
                accepted,
            })
        }

        fn accepted(&self) -> usize {
            *self.accepted.lock().expect("accepted")
        }
    }
}
