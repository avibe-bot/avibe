//! Hermetic native WebView probe for opening a Show page window through the
//! shell's own launch path (`avibe-app://launch` -> `app_windows::navigation`
//! -> `launch_owned`), for CI only. It launches a regular app, which macOS
//! activates and which takes focus: do not run it on a live desktop.
//!
//! `tests/run_cookie_probe.py` supplies a disposable `HOME`, `XDG_*`, `TMPDIR`,
//! and `AVIBE_COOKIE_PROBE_ROOT`. No real Runtime, keychain, or external
//! network is used.
//!
//! What this probe proves:
//! - The shell's real Workbench-to-Show launch path creates the Show
//!   `WebviewWindow` (`avibe-app-show-<hex>`) hidden (`.visible(false)`),
//!   navigates it to `/apps/show/<session>?standalone=1`, activates it visible,
//!   delivers `avibe:app-launch-result` (`status: "opened"`), injects native
//!   Show launch state into the loaded Show document, and retires the window
//!   cleanly.
//!
//! What this probe does not prove:
//! - Visual pixel rendering of the Show page or its React bundle.
//! - Real Runtime HTTP/SSE/backend behavior or user interaction after open.

#[cfg(not(target_os = "macos"))]
fn main() {}

#[cfg(target_os = "macos")]
fn main() {
    probe::run();
}

#[cfg(target_os = "macos")]
mod probe {
    use async_trait::async_trait;
    use avibe_desktop_lib::{
        app_windows,
        instance_client::{self, NativeClientConfig},
    };
    use avibe_runtime_host::{
        instance_client::{
            account::Passkeys,
            protocol::{ClientError, ClientState},
            storage::{ConnectionStore, Credentials},
            transport::{Epoch, Request, Response, Transport},
        },
        LoopbackOrigin,
    };
    use serde_json::{json, Value};
    use std::{
        collections::HashMap,
        io::{Read, Write},
        net::{TcpListener, TcpStream},
        path::PathBuf,
        sync::{mpsc, Arc, Mutex},
        time::Duration,
    };
    use tauri::{Manager, WebviewUrl, WebviewWindowBuilder};
    use url::Url;

    const SESSION_ID: &str = "ses-probe-1";
    const REQUEST_ID: &str = "probe-show-1";
    const TIMEOUT: Duration = Duration::from_secs(30);

    struct NoEgress;
    #[async_trait]
    impl Transport for NoEgress {
        async fn send(&self, _request: Request) -> Result<Response, ClientError> {
            Err(ClientError::new("probe_egress_denied"))
        }
    }

    #[derive(Default)]
    struct MemoryCredentials(Mutex<HashMap<String, Vec<u8>>>);
    impl Credentials for MemoryCredentials {
        fn read(&self, id: &str) -> Result<Option<Vec<u8>>, ClientError> {
            Ok(self.0.lock().unwrap().get(id).cloned())
        }
        fn write(&self, id: &str, bytes: &[u8]) -> Result<(), ClientError> {
            self.0.lock().unwrap().insert(id.into(), bytes.into());
            Ok(())
        }
        fn erase(&self, id: &str) -> Result<(), ClientError> {
            self.0.lock().unwrap().remove(id);
            Ok(())
        }
    }

    struct NoPasskeys;
    #[async_trait]
    impl Passkeys for NoPasskeys {
        async fn assert(&self, _: Value, _: Epoch) -> Result<Value, ClientError> {
            Err(ClientError::new("probe_passkey_unavailable"))
        }
    }

    fn hex_encode(bytes: &[u8]) -> String {
        bytes.iter().map(|b| format!("{b:02x}")).collect()
    }

    fn check(name: &str, ok: bool, detail: Value) {
        println!("{}", json!({ "check": name, "ok": ok, "detail": detail }));
        if !ok {
            std::process::exit(1);
        }
    }

    fn workbench_html(origin: &str) -> String {
        let request = json!({
            "appId": "showpage",
            "sessionId": SESSION_ID,
            "title": "Initial Show Title",
            "newWindow": false,
            "source": "dock",
            "mode": "activate",
            "origin": origin,
            "requestId": REQUEST_ID,
        });
        let request_json = serde_json::to_string(&request).expect("launch request JSON");
        format!(
            r#"<!doctype html><meta charset="utf-8"><title>Workbench Probe</title>
<script>
const request = {request_json};
window.addEventListener('avibe:app-launch-result', (event) => {{
  fetch('/launch-result', {{
    method: 'POST',
    headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify(event.detail ?? null),
  }}).catch(() => {{}});
}});
window.addEventListener('load', () => {{
  const link = document.createElement('a');
  link.href = 'avibe-app://launch?request=' + encodeURIComponent(JSON.stringify(request));
  document.body.append(link);
  try {{ link.click(); }} finally {{ link.remove(); }}
}});
</script>"#
        )
    }

    const SHOW_HTML: &str = r#"<!doctype html><meta charset="utf-8"><title>Probe Show</title>
<body><p>Probe Show</p>
<script>
window.addEventListener('load', () => {
  fetch('/show-loaded', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      href: window.location.href,
      nativeAppWindow: window.__AVIBE_NATIVE_APP_WINDOW__ ?? null,
      launchProtocol: window.__AVIBE_APP_LAUNCH_PROTOCOL__ ?? null,
      launch: window.__AVIBE_APP_LAUNCH__ ?? null,
      title: document.title,
    }),
  }).catch(() => {});
});
</script></body>"#;

    enum ServerEvent {
        LaunchResult(Value),
        ShowLoaded(Value),
    }

    fn handle_connection(mut stream: TcpStream, origin: &str, tx: &mpsc::Sender<ServerEvent>) {
        let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
        let mut buf = Vec::new();
        let mut header_end = None;
        while header_end.is_none() {
            let mut chunk = [0u8; 2048];
            match stream.read(&mut chunk) {
                Ok(0) | Err(_) => return,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
            if buf.len() > 65536 {
                return;
            }
            header_end = buf.windows(4).position(|w| w == b"\r\n\r\n").map(|pos| pos + 4);
        }
        let header_end = header_end.unwrap();
        let headers = String::from_utf8_lossy(&buf[..header_end]).into_owned();
        let content_length = headers
            .lines()
            .find_map(|line| {
                let (name, value) = line.split_once(':')?;
                name.eq_ignore_ascii_case("content-length")
                    .then(|| value.trim().parse::<usize>().ok())
                    .flatten()
            })
            .unwrap_or(0)
            .min(65536);
        while buf.len() < header_end + content_length {
            let mut chunk = [0u8; 2048];
            match stream.read(&mut chunk) {
                Ok(0) | Err(_) => break,
                Ok(n) => buf.extend_from_slice(&chunk[..n]),
            }
        }
        let body = &buf[header_end..buf.len().min(header_end + content_length)];
        let request_line = headers.lines().next().unwrap_or("");
        let mut parts = request_line.split_whitespace();
        let method = parts.next().unwrap_or("");
        let raw_target = parts.next().unwrap_or("/");
        let path = raw_target.split('?').next().unwrap_or("/");

        let respond = |stream: &mut TcpStream, status: &str, content_type: &str, body: &str| {
            let response = format!(
                "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            let _ = stream.write_all(response.as_bytes());
        };

        match (method, path) {
            ("GET", "/workbench") => {
                let html = workbench_html(origin);
                respond(&mut stream, "200 OK", "text/html; charset=utf-8", &html);
            }
            ("GET", p) if p == format!("/apps/show/{SESSION_ID}") => {
                respond(&mut stream, "200 OK", "text/html; charset=utf-8", SHOW_HTML);
            }
            ("POST", "/launch-result") => {
                let value = serde_json::from_slice(body).unwrap_or(Value::Null);
                let _ = tx.send(ServerEvent::LaunchResult(value));
                respond(&mut stream, "204 No Content", "text/plain", "");
            }
            ("POST", "/show-loaded") => {
                let value = serde_json::from_slice(body).unwrap_or(Value::Null);
                let _ = tx.send(ServerEvent::ShowLoaded(value));
                respond(&mut stream, "204 No Content", "text/plain", "");
            }
            _ => respond(&mut stream, "404 Not Found", "text/plain", "not found"),
        }
    }

    pub fn run() {
        let root = PathBuf::from(
            std::env::var_os("AVIBE_COOKIE_PROBE_ROOT")
                .expect("AVIBE_COOKIE_PROBE_ROOT must be set by run_cookie_probe.py"),
        );
        let home = PathBuf::from(std::env::var_os("HOME").expect("HOME"));
        assert!(home.starts_with(&root), "HOME must be inside disposable probe root");

        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let port = listener.local_addr().expect("local addr").port();
        let origin = format!("http://127.0.0.1:{port}");
        let expected_label = format!("avibe-app-show-{}", hex_encode(SESSION_ID.as_bytes()));
        let expected_url = format!("{origin}/apps/show/{SESSION_ID}?standalone=1");

        let (event_tx, event_rx) = mpsc::channel::<ServerEvent>();
        let server_origin = origin.clone();
        std::thread::spawn(move || {
            for stream in listener.incoming().flatten() {
                let origin = server_origin.clone();
                let tx = event_tx.clone();
                std::thread::spawn(move || handle_connection(stream, &origin, &tx));
            }
        });

        let created_visible = Arc::new(Mutex::new(None::<bool>));
        let created_visible_hook = created_visible.clone();
        let expected_label_hook = expected_label.clone();

        let mut context = tauri::generate_context!();
        context.config_mut().build.dev_url = None;

        let origin_for_setup = origin.clone();
        let expected_label_for_setup = expected_label.clone();
        let expected_url_for_setup = expected_url.clone();

        let app = tauri::Builder::default()
            .plugin(tauri_plugin_dialog::init())
            .plugin(
                tauri::plugin::Builder::<_, ()>::new("show-window-probe")
                    .on_webview_ready(move |view| {
                        if view.label() == expected_label_hook {
                            let visible = view.window().is_visible().unwrap_or(true);
                            *created_visible_hook.lock().unwrap() = Some(visible);
                        }
                    })
                    .on_navigation(|webview, url| {
                        if let Some(allowed) = app_windows::navigation(webview, url) {
                            return allowed;
                        }
                        if app_windows::is_app_window(webview.label()) {
                            return app_windows::child_navigation(webview, url);
                        }
                        url.as_str() == "about:blank" || url.scheme() == "tauri" || url.host_str() == Some("127.0.0.1")
                    })
                    .build(),
            )
            .setup(move |app| {
                assert!(app.path().app_local_data_dir()?.starts_with(&root));
                assert!(app.path().app_data_dir()?.starts_with(&root));

                let bundle: Url = "tauri://localhost/".parse()?;
                let store = ConnectionStore::new(root.join("connection.json"));
                let record = store
                    .load("Probe Mac")
                    .map_err(|error| std::io::Error::other(error.code))?;
                let local = LoopbackOrigin::parse(&origin_for_setup)?;
                let local_origin = Arc::new(Mutex::new(Some(local.clone())));
                let coordinator = instance_client::attach(
                    app.handle(),
                    NativeClientConfig {
                        bundle,
                        state: ClientState::new(
                            "Probe Mac".into(),
                            "0.1.0".into(),
                            json!({"phase":"idle","channel":"stable","prereleases":false,"interactive":false}),
                        ),
                        record,
                        store,
                        local_origin,
                    },
                    Arc::new(NoEgress),
                    Arc::new(MemoryCredentials::default()),
                    Arc::new(NoPasskeys),
                );
                coordinator.local_origin(Some(local));

                let mut window_config = app.config().app.windows[0].clone();
                window_config.url = WebviewUrl::External(format!("{origin_for_setup}/workbench").parse()?);
                window_config.visible = false;

                let app_document = app_windows::document(app.handle(), "main");
                let nav_document = app_document.clone();
                let nav_app = app.handle().clone();
                let document_window = instance_client::window_created(app.handle()).expect("main window id");

                WebviewWindowBuilder::from_config(app, &window_config)?
                    .initialization_script(app_windows::PROTOCOL_SCRIPT)
                    .on_navigation(move |url| app_windows::navigation_for(&nav_app, "main", &nav_document, url))
                    .on_page_load(move |view, payload| {
                        let started = payload.event() == tauri::webview::PageLoadEvent::Started;
                        app_windows::document_load(view.as_ref(), &app_document, started);
                        if started {
                            instance_client::document_started(view.app_handle(), document_window, payload.url());
                        }
                    })
                    .visible(false)
                    .focused(false)
                    .build()?;

                let handle = app.handle().clone();
                std::thread::spawn(move || {
                    let mut launch_result = None;
                    let mut show_loaded = None;
                    let deadline = std::time::Instant::now() + TIMEOUT;
                    while launch_result.is_none() || show_loaded.is_none() {
                        let remaining = deadline.saturating_duration_since(std::time::Instant::now());
                        if remaining.is_zero() {
                            break;
                        }
                        match event_rx.recv_timeout(remaining) {
                            Ok(ServerEvent::LaunchResult(value)) => launch_result = Some(value),
                            Ok(ServerEvent::ShowLoaded(value)) => show_loaded = Some(value),
                            Err(_) => break,
                        }
                    }

                    let launch_result = launch_result.unwrap_or(Value::Null);
                    check(
                        "launch-result-opened",
                        launch_result["requestId"] == REQUEST_ID && launch_result["status"] == "opened",
                        launch_result,
                    );

                    let initial_visible = *created_visible.lock().unwrap();
                    check(
                        "window-created-hidden",
                        initial_visible == Some(false),
                        json!({ "initialVisible": initial_visible }),
                    );

                    let show_window = handle.get_webview_window(&expected_label_for_setup);
                    check(
                        "show-window-exists",
                        show_window.is_some(),
                        json!({ "label": expected_label_for_setup }),
                    );
                    let show_window = show_window.unwrap();

                    let visible = show_window.is_visible().unwrap_or(false);
                    check(
                        "show-window-visible-after-activate",
                        visible,
                        json!({ "visible": visible }),
                    );

                    let actual_url = show_window.url().ok().map(|url| url.to_string());
                    check(
                        "show-window-url-matches",
                        actual_url.as_deref() == Some(expected_url_for_setup.as_str()),
                        json!({ "actual": actual_url, "expected": expected_url_for_setup }),
                    );

                    let show_loaded = show_loaded.unwrap_or(Value::Null);
                    check(
                        "show-page-loaded-with-launch-context",
                        show_loaded["href"] == expected_url_for_setup
                            && show_loaded["nativeAppWindow"] == true
                            && show_loaded["launchProtocol"] == 1
                            && show_loaded["launch"]["appId"] == "showpage"
                            && show_loaded["launch"]["sessionId"] == SESSION_ID
                            && show_loaded["launch"]["windowId"] == expected_label_for_setup,
                        show_loaded,
                    );

                    app_windows::close_all(&handle);
                    let retired = tauri::async_runtime::block_on(app_windows::settle_retired(&handle));
                    let gone = handle.get_webview_window(&expected_label_for_setup).is_none();
                    check(
                        "show-window-retires-cleanly",
                        retired.is_ok() && gone,
                        json!({ "retired": retired.is_ok(), "error": retired.as_ref().err(), "gone": gone }),
                    );

                    println!("{}", json!({ "done": true }));
                    handle.exit(0);
                });

                Ok(())
            })
            .build(context)
            .expect("build tauri app");

        app.run(|_app, event| {
            if let tauri::RunEvent::ExitRequested { api, code: None, .. } = event {
                api.prevent_exit();
            }
        });
    }
}
