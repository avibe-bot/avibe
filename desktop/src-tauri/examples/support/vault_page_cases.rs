//! The Vault page out of the app itself, with a real WKWebView under the real
//! name, and no network.
//!
//! The Workbench stand-in is a loopback page. Its data store starts with a
//! proxy for everything, which is this probe's own: it refuses each CONNECT and
//! writes down where it was to go. So whatever the store does not send to the
//! app's listener is seen here, and none of it leaves the computer.
//!
//! `AVIBE_VAULT_WINDOW_PROBE_PAGE=carried` runs the shell's own install.
//! `=none` runs it in an app that cannot serve the page.

use std::{
    io::{Read, Write},
    net::{SocketAddr, SocketAddrV4, TcpListener},
    sync::{
        mpsc::{self, Receiver},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

use objc2::{rc::Retained, MainThreadMarker};
use objc2_app_kit::{NSApplication, NSView};
use objc2_web_kit::WKWebView;
use serde_json::{json, Value};
use tauri::{webview::NewWindowResponse, AppHandle, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

use crate::{macos_vault_window, store_routes, vault_page};

const PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>workbench</title><script>
const seen = [];
addEventListener('message', (e) => seen.push({ from: e.origin, type: e.data && e.data.type, build: e.data && e.data.build && e.data.build.buildHash }));
const report = (name, value) => fetch('/report', { method: 'POST', body: JSON.stringify({ name, value }) });
const pause = (ms) => new Promise((ok) => setTimeout(ok, ms));
async function read(url) {
  try {
    const response = await fetch(url, { cache: 'no-store', mode: 'cors', credentials: 'omit', redirect: 'manual' });
    const sum = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
    return { status: response.status, type: response.type, same: response.url === url, sum: 'sha256-' + btoa(String.fromCharCode(...new Uint8Array(sum))) };
  } catch (error) { return String(error); }
}
async function frame(url, ms) {
  const from = seen.length, element = document.createElement('iframe');
  element.src = url; document.body.append(element);
  for (let i = 0; i < ms / 100 && seen.length === from; i++) await pause(100);
  element.remove();
  return seen.slice(from);
}
</script><body>workbench"#;

fn serve(listener: TcpListener, reports: mpsc::Sender<Value>) {
    for stream in listener.incoming() {
        let Ok(mut stream) = stream else { continue };
        let reports = reports.clone();
        std::thread::spawn(move || {
            let (mut request, mut piece) = (Vec::new(), [0; 4096]);
            let end = loop {
                match stream.read(&mut piece) {
                    Ok(read) if read > 0 => request.extend_from_slice(&piece[..read]),
                    _ => return,
                }
                if let Some(end) = request.windows(4).position(|four| four == b"\r\n\r\n") {
                    break end + 4;
                }
            };
            let head = String::from_utf8_lossy(&request[..end]).to_ascii_lowercase();
            let length = head
                .lines()
                .find_map(|line| line.strip_prefix("content-length:"))
                .and_then(|length| length.trim().parse::<usize>().ok())
                .unwrap_or(0);
            while request.len() < end + length {
                match stream.read(&mut piece) {
                    Ok(read) if read > 0 => request.extend_from_slice(&piece[..read]),
                    _ => return,
                }
            }
            let body = if head.starts_with("post /report ") {
                let _ = reports.send(serde_json::from_slice(&request[end..]).expect("a report"));
                ""
            } else {
                PAGE
            };
            let _ = write!(
                stream,
                "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
        });
    }
}

/// Refuses every CONNECT and writes its target down.
fn elsewhere(listener: TcpListener, asked: Arc<Mutex<Vec<String>>>) {
    for stream in listener.incoming() {
        let Ok(mut stream) = stream else { continue };
        let asked = asked.clone();
        std::thread::spawn(move || {
            let mut piece = [0; 4096];
            let read = stream.read(&mut piece).unwrap_or(0);
            let line = String::from_utf8_lossy(&piece[..read]);
            asked.lock().unwrap().push(line.lines().next().unwrap_or("").to_owned());
            let _ = stream.write_all(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n");
        });
    }
}

/// A listener for the name that speaks TLS with a certificate of its own.
fn impostor() -> SocketAddrV4 {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio_rustls::rustls;
    let made = rcgen::generate_simple_self_signed([vault_page::HOST.to_owned()]).unwrap();
    let key = rustls::pki_types::PrivatePkcs8KeyDer::from(made.signing_key.serialize_der());
    let config = rustls::ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(vec![made.cert.der().clone()], key.into())
        .unwrap();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(config));
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let SocketAddr::V4(address) = listener.local_addr().unwrap() else {
        unreachable!("bound to an IPv4 address")
    };
    tauri::async_runtime::spawn(async move {
        let listener = tokio::net::TcpListener::from_std(listener).unwrap();
        while let Ok((mut stream, _)) = listener.accept().await {
            let acceptor = acceptor.clone();
            tokio::spawn(async move {
                let mut head = [0; 2048];
                let _ = stream.read(&mut head).await;
                let _ = stream.write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n").await;
                if let Ok(mut stream) = acceptor.accept(stream).await {
                    let _ = stream.read(&mut head).await;
                    let _ = stream
                        .write_all(b"HTTP/1.1 200 OK\r\nAccess-Control-Allow-Origin: *\r\nContent-Length: 8\r\nConnection: close\r\n\r\nimpostor")
                        .await;
                }
            });
        }
    });
    address
}

pub fn run(carried: bool) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let workbench = format!("http://{}/", listener.local_addr().unwrap());
    let (tell, reports) = mpsc::channel();
    std::thread::spawn(move || serve(listener, tell));
    let proxy = TcpListener::bind("127.0.0.1:0").unwrap();
    let proxy_address = proxy.local_addr().unwrap();
    let asked = Arc::new(Mutex::new(Vec::new()));
    let noted = asked.clone();
    std::thread::spawn(move || elsewhere(proxy, noted));

    let app = tauri::Builder::default().build(tauri::generate_context!()).unwrap();
    let mut once = Some(reports);
    app.run(move |app, event| {
        if let tauri::RunEvent::ExitRequested { api, code: None, .. } = &event {
            api.prevent_exit();
        }
        let tauri::RunEvent::Ready = event else { return };
        let Some(reports) = once.take() else { return };
        let window = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(workbench.parse().unwrap()))
            .incognito(true)
            .proxy_url(format!("http://{proxy_address}").parse().unwrap())
            .on_new_window(|_, _| NewWindowResponse::Deny)
            .build()
            .unwrap();
        let cases = Cases {
            app: app.clone(),
            window,
            reports,
            asked: asked.clone(),
        };
        std::thread::spawn(move || {
            let failed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| cases.run(carried))).is_err();
            println!(
                "vault page cases ({}): {}",
                if carried { "carried" } else { "none" },
                if failed { "FAILED" } else { "passed" }
            );
            std::process::exit(i32::from(failed));
        });
    });
}

struct Cases {
    app: AppHandle,
    window: WebviewWindow,
    reports: Receiver<Value>,
    asked: Arc<Mutex<Vec<String>>>,
}

impl Cases {
    /// Runs `script` in the Workbench stand-in and returns what it evaluates to.
    fn ask(&self, name: &str, script: &str) -> Value {
        self.window
            .eval(format!(
                "(async () => report({name:?}, await (async () => {{ {script} }})()))()"
            ))
            .unwrap();
        let end = Instant::now() + Duration::from_secs(30);
        while let Ok(report) = self.reports.recv_timeout(end.saturating_duration_since(Instant::now())) {
            if report["name"] == name {
                let value = report.get("value").cloned().unwrap_or(Value::Null);
                println!("{name}: {value}");
                return value;
            }
        }
        panic!("no answer: {name}");
    }

    fn on_main<T: Send + 'static>(&self, then: impl FnOnce(&WKWebView, MainThreadMarker) -> T + Send + 'static) -> T {
        let (tell, told) = mpsc::channel();
        self.window
            .with_webview(move |platform| {
                let mtm = MainThreadMarker::new().unwrap();
                // SAFETY: Tauri hands out the live WKWebView, on the main thread.
                let webview = unsafe { Retained::retain(platform.inner().cast::<WKWebView>()) }.unwrap();
                let _ = tell.send(then(&webview, mtm));
            })
            .unwrap();
        told.recv_timeout(Duration::from_secs(10)).expect("the main thread")
    }

    /// Where the store wanted to go for the page's name since the last call,
    /// past the app's listener.
    fn strayed(&self) -> usize {
        std::thread::sleep(Duration::from_millis(300));
        self.asked
            .lock()
            .unwrap()
            .drain(..)
            .filter(|line| line.contains(vault_page::HOST))
            .inspect(|line| println!("  elsewhere: {line}"))
            .count()
    }

    fn reload(&self) {
        self.window.eval("location.reload()").unwrap();
        std::thread::sleep(Duration::from_millis(1500));
    }

    /// The title of the document in the sandbox's own window, if there is one.
    fn child_title(&self) -> Option<String> {
        self.on_main(|_, mtm| {
            NSApplication::sharedApplication(mtm)
                .windows()
                .iter()
                .filter_map(|window| window.contentView())
                .flat_map(|content| content.subviews().to_vec())
                .find_map(|view: Retained<NSView>| {
                    let webview = view.downcast::<WKWebView>().ok()?;
                    let name = webview.class().name().to_string_lossy().into_owned();
                    // SAFETY: Main thread; reading a live web view.
                    name.contains("AvibeVaultSandboxWebView")
                        .then(|| unsafe { webview.title() })
                })
                .map(|title| title.map(|title| title.to_string()).unwrap_or_default())
        })
    }

    fn run(mut self, carried: bool) {
        let release: Value =
            serde_json::from_str(include_str!("../../../../vibe/data/vault_sandbox_release.json")).unwrap();
        let build = release["buildHash"].as_str().unwrap();
        let origin = release["sandboxOrigin"].as_str().unwrap();
        let page = format!("{origin}/v/{build}/index.html");
        std::thread::sleep(Duration::from_millis(1500));

        // The control: what the count below means.
        let before = self.ask("before", &format!("return read({page:?})"));
        assert!(before.is_string(), "the page must not come from anywhere yet: {before}");
        assert!(self.strayed() > 0, "the probe must see where the store goes");

        if !carried {
            assert!(vault_page::ANSWERER.set(None).is_ok());
        }
        vault_page::install(self.window.as_ref());
        macos_vault_window::install_with(
            self.window.as_ref(),
            macos_vault_window::Policy {
                origin: macos_vault_window::Origin {
                    scheme: "https".into(),
                    host: vault_page::HOST.into(),
                    port: None,
                },
                reserve_deadline: Duration::from_secs(20),
            },
        );
        assert_eq!(self.on_main(|_, _| vault_page::ready()), carried);
        self.reload();

        let builds = self.ask("releases", "return window.__AVIBE_DESKTOP_VAULT_PAGES__");
        if !carried {
            assert_eq!(builds, json!([]), "the Workbench must learn that there is no page");
            assert!(self.ask("lookup", &format!("return read({page:?})")).is_string());
            assert_eq!(
                self.ask(
                    "window",
                    "const w = window.open('about:blank', '_blank', 'popup,width=400,height=500'); return w === null"
                ),
                json!(true)
            );
            assert_eq!(
                self.strayed(),
                0,
                "an app without the page must not look for it elsewhere"
            );
            return;
        }
        assert_eq!(builds[0], build);
        assert_eq!(builds.as_array().map(Vec::len), Some(5));

        // Every file, as the Workbench reads it before it opens anything.
        for (path, sum) in release["resources"].as_object().unwrap() {
            let read = self.ask("file", &format!("return read({:?})", format!("{origin}{path}")));
            assert_eq!(
                read,
                json!({ "status": 200, "type": "cors", "same": true, "sum": sum }),
                "{path}"
            );
        }

        // The frame: the page runs there and speaks with its parent.
        let frame = self.ask("frame", &format!("return frame({page:?}, 15000)"));
        assert_eq!(frame[0], json!({ "from": origin, "type": "ready", "build": build }));

        // The window of its own.
        let opened = self.ask(
            "window",
            &format!("window.child = window.open('about:blank', '_blank', 'popup,width=400,height=500'); child.location.href = {page:?} + '#mode=authorize&id=probe'; await pause(3000); return child !== null && !child.closed"),
        );
        assert_eq!(opened, json!(true));
        assert_eq!(self.child_title().as_deref(), Some("Avibe Vault Sandbox"));
        self.ask("closed", "child.close(); return true");

        // Plain http, another port and a child host have nobody here.
        for url in [
            format!("http://{}/v/{build}/index.html", vault_page::HOST),
            format!("{origin}:8443/v/{build}/index.html"),
            format!("https://a.{}/v/{build}/index.html", vault_page::HOST),
        ] {
            assert!(
                self.ask("refused", &format!("return read({url:?})")).is_string(),
                "{url}"
            );
        }
        assert_eq!(self.strayed(), 0, "nothing may ask for the name elsewhere");

        // The direct path to an instance comes and goes; the page stays.
        let listener = impostor();
        assert!(self.on_main(move |webview, mtm| store_routes::set(
            webview,
            mtm,
            Some(&store_routes::Route {
                host: "desk-app.avibe.bot",
                listener,
                login: Some(("window", "secret")),
                failover: true,
            })
        )));
        assert_eq!(
            self.ask("with a direct path", &format!("return (await read({page:?})).status")),
            200
        );
        assert!(self.on_main(|webview, mtm| store_routes::set(webview, mtm, None)));
        assert_eq!(
            self.ask("without it again", &format!("return (await read({page:?})).status")),
            200
        );

        // Somebody else answers for the name with a certificate of their own, in
        // a store of its own that has no route but to them.
        let (tell, told) = mpsc::channel();
        let (app, page_address) = (self.app.clone(), self.window.url().unwrap());
        self.app
            .run_on_main_thread(move || {
                let window = WebviewWindowBuilder::new(&app, "other", WebviewUrl::External(page_address))
                    .incognito(true)
                    .build()
                    .unwrap();
                let _ = tell.send(window);
            })
            .unwrap();
        self.window = told.recv_timeout(Duration::from_secs(10)).expect("another window");
        assert!(self.on_main(move |webview, mtm| store_routes::set(
            webview,
            mtm,
            Some(&store_routes::Route {
                host: vault_page::HOST,
                listener,
                login: None,
                failover: false,
            })
        )));
        std::thread::sleep(Duration::from_millis(1500));
        assert!(self
            .ask("another certificate", &format!("return read({page:?})"))
            .is_string());
    }
}
