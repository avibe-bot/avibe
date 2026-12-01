//! Three independent CI processes exercise the production Show launch path on a
//! hosted macOS desktop. The parent and child load loopback fixtures, and the
//! remote cases inject a disposable Runtime role and a per-launch test cookie.
//! The native observer counts completed Tao redraws without requesting one.

use crate::{
    app_windows,
    instance_client::{self, NativeClientConfig},
};
use async_trait::async_trait;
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

const WORKBENCH: &str = "<!doctype html><title>Workbench</title><script>addEventListener('load',()=>fetch('/parent-ready',{method:'POST'}));window.addEventListener('avibe:app-launch-result',e=>fetch('/launch-result',{method:'POST',body:JSON.stringify(e.detail)}));</script>";
const SHOW_HTML: &str = "<!doctype html><title>Fixture Show</title><p>Fixture Show</p><script>addEventListener('load',()=>fetch('/show-loaded',{method:'POST',body:JSON.stringify(window.__AVIBE_APP_LAUNCH__)}));</script>";
extern "C" {
    fn watchShowWindow(window: *mut std::ffi::c_void) -> i32;
    fn readShowWindow(window: *mut std::ffi::c_void, draws: *mut u32, buttons: *mut u32) -> i32;
}
enum ServerEvent {
    ParentReady,
    FirstRequest(String, String),
    LaunchResult(Value),
    ShowLoaded(Value),
}

fn handle_connection(mut stream: TcpStream, tx: &mpsc::Sender<ServerEvent>) {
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
        ("GET", "/" | "/workbench") => {
            eprintln!("probe server: serving {path}");
            respond(&mut stream, "200 OK", "text/html; charset=utf-8", WORKBENCH);
        }
        ("POST", "/parent-ready") => {
            let _ = tx.send(ServerEvent::ParentReady);
            respond(&mut stream, "204 No Content", "text/plain", "");
        }
        ("GET", p) if p.starts_with("/apps/show/") => {
            let cookie = headers
                .lines()
                .filter_map(|line| line.split_once(':'))
                .find(|(name, _)| name.eq_ignore_ascii_case("cookie"))
                .map(|(_, value)| value.trim())
                .unwrap_or_default();
            let _ = tx.send(ServerEvent::FirstRequest(raw_target.to_owned(), cookie.to_owned()));
            respond(&mut stream, "200 OK", "text/html; charset=utf-8", SHOW_HTML);
        }
        ("POST", "/launch-result") => {
            let value = serde_json::from_slice(body).unwrap_or(Value::Null);
            eprintln!("probe server: launch-result={value}");
            let _ = tx.send(ServerEvent::LaunchResult(value));
            respond(&mut stream, "204 No Content", "text/plain", "");
        }
        ("POST", "/show-loaded") => {
            let value = serde_json::from_slice(body).unwrap_or(Value::Null);
            eprintln!("probe server: show-loaded={value}");
            let _ = tx.send(ServerEvent::ShowLoaded(value));
            respond(&mut stream, "204 No Content", "text/plain", "");
        }
        _ => {
            eprintln!("probe server: 404 {method} {raw_target}");
            respond(&mut stream, "404 Not Found", "text/plain", "not found");
        }
    }
}

pub(crate) fn run() {
    let root = PathBuf::from(
        std::env::var_os("AVIBE_COOKIE_PROBE_ROOT")
            .expect("AVIBE_COOKIE_PROBE_ROOT must be set by run_cookie_probe.py"),
    );
    let home = PathBuf::from(std::env::var_os("HOME").expect("HOME"));
    assert!(home.starts_with(&root), "HOME must be inside disposable probe root");

    let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
    let port = listener.local_addr().expect("local addr").port();
    std::panic::set_hook(Box::new(|info| {
        eprintln!("acceptance failed: {info}");
        std::process::exit(1);
    }));
    assert_eq!(std::env::var("AVIBE_GUI_RUNNER").as_deref(), Ok("isolated"));
    assert!(include_str!("../../Cargo.lock").contains("name = \"tao\"\nversion = \"0.37.3\""));
    let kind = std::env::var("AVIBE_SHOW_STYLE").unwrap();
    let remote = kind != "local";
    let host = if remote { "localhost" } else { "127.0.0.1" };
    let origin = format!("http://{host}:{port}");
    let local_origin_url = format!("http://127.0.0.1:{port}");
    let (event_tx, event_rx) = mpsc::channel::<ServerEvent>();
    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let tx = event_tx.clone();
            std::thread::spawn(move || handle_connection(stream, &tx));
        }
    });

    let mut context = crate::desktop_context();
    context.config_mut().build.dev_url = None;

    let origin_for_setup = origin.clone();

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(
            tauri::plugin::Builder::<_, ()>::new("show-window-probe")
                .on_webview_ready(move |view| {
                    if view.label().starts_with("avibe-app-show-") {
                        let window = view.window();
                        assert_eq!(unsafe { watchShowWindow(window.ns_window().unwrap()) }, 1, "Show must initially be hidden in the native window observer");
                    }
                })
                .on_navigation(|webview, url| {
                    if let Some(allowed) = app_windows::navigation(webview, url) {
                        return allowed;
                    }
                    if app_windows::is_app_window(webview.label()) {
                        return app_windows::child_navigation(webview, url);
                    }
                    url.as_str() == "about:blank" || url.scheme() == "tauri" || matches!(url.host_str(),Some("127.0.0.1" | "localhost"))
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
            let local = LoopbackOrigin::parse(&local_origin_url)?;
            let local_origin = Arc::new(Mutex::new(Some(local)));
            let _coordinator = instance_client::attach(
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

            let mut window_config = app.config().app.windows[0].clone();
            window_config.url = WebviewUrl::External(format!("{origin_for_setup}/workbench").parse()?);
            window_config.visible = false;

            let app_document = app_windows::document(app.handle(), crate::MAIN_WINDOW);
            let nav_document = app_document.clone();
            let nav_app = app.handle().clone();
            let document_window = instance_client::window_created(app.handle()).expect("main window id");

            if remote { instance_client::probe_remote_origin(app.handle(), origin_for_setup.parse()?); }
            let parent = WebviewWindowBuilder::from_config(app, &window_config)?
                .initialization_script(app_windows::PROTOCOL_SCRIPT)
                .on_navigation(move |url| app_windows::navigation_for(&nav_app, crate::MAIN_WINDOW, &nav_document, url))
                .on_page_load(move |view, payload| {
                    let started = payload.event() == tauri::webview::PageLoadEvent::Started;
                    app_windows::document_load(view.as_ref(), &app_document, started);
                    if started {
                        instance_client::document_started(view.app_handle(), document_window, payload.url());
                    }
                })
                .incognito(true)
                .visible(true)
                .focused(true)
                .build()?;

            let handle = app.handle().clone();
            std::thread::spawn(move || {
                assert!(matches!(event_rx.recv_timeout(TIMEOUT), Ok(ServerEvent::ParentReady)));
                for index in 0..9 {
                    eprintln!("starting {kind} launch {} of 9", index + 1);
                    let session = format!("ses-fixture-{index}");
                    let id = format!("launch-{index}");
                    let label = format!("avibe-app-show-{}", hex_encode(session.as_bytes()));
                    let path = format!("/apps/show/{session}?standalone=1");
                    let value = format!("fixture-{kind}-{index}");
                    if remote {
                        parent.set_cookie(tauri::webview::Cookie::build(("window_probe", value.clone())).domain("localhost").path("/").http_only(true).build()).unwrap();
                        assert!(parent.cookies_for_url(format!("{origin_for_setup}{path}").parse().unwrap()).unwrap().iter().any(|c| c.name()=="window_probe" && c.value()==value));
                    }
                    let request = json!({"appId":"showpage","sessionId":session,"title":"Show","newWindow":false,"source":"dock","mode":"activate","origin":origin_for_setup,"requestId":id});
                    let deadline = std::time::Instant::now() + TIMEOUT;
                    parent.eval(format!("(() => {{ const a = document.createElement('a'); a.href = 'avibe-app://launch?request=' + encodeURIComponent(JSON.stringify({request})); document.body.append(a); a.click(); a.remove(); }})()")).unwrap();
                    let mut opened = false;
                    let mut loaded = false;
                    let mut first_cookie: Option<String> = None;
                    while !(opened && loaded && first_cookie.is_some()) {
                        match event_rx.recv_timeout(deadline.saturating_duration_since(std::time::Instant::now())).expect("window launch timed out") {
                            ServerEvent::LaunchResult(result) => { assert_eq!(result["requestId"], id); assert_eq!(result["status"], "opened"); opened=true; }
                            ServerEvent::ShowLoaded(snap) => { assert_eq!(snap["sessionId"],session); loaded=true; }
                            ServerEvent::FirstRequest(url,cookie) => { assert!(first_cookie.is_none()); assert_eq!(url,path); if remote {assert!(cookie.split(';').any(|v| v.trim() == format!("window_probe={value}")),"first navigation missing this launch's cookie");} first_cookie=Some(cookie); }
                            ServerEvent::ParentReady => panic!("unexpected parent navigation"),
                        }
                    }
                    let window = handle.get_webview_window(&label).unwrap();
                    let mut heartbeats = 0;
                    loop {
                        let (sender, receiver) = mpsc::channel();
                        let window = window.clone();
                        handle.run_on_main_thread(move || {
                            let mut draws = 0; let mut buttons = 0;
                            let active = unsafe { readShowWindow(window.ns_window().unwrap(), &mut draws, &mut buttons) };
                            sender.send((active,draws,buttons)).unwrap();
                        }).unwrap();
                        let (active,draws,buttons) = receiver.recv_timeout(deadline.saturating_duration_since(std::time::Instant::now())).expect("main heartbeat timed out");
                        heartbeats += 1;
                        if active == 1 && draws>0 && heartbeats>=2 {
                            assert_eq!(buttons, if kind=="remote-plain" {0} else {4});
                            println!("{}",json!({"style":kind,"launch":index+1,"pid":std::process::id(),"nativeDrawsCompleted":draws,"mainHeartbeats":heartbeats,"hiddenThenVisibleAndKey":true,"nativeButtons":buttons,"firstRequest":path,"cookieVerified":remote,"firstRequestCookie":first_cookie,"expectedCookie":remote.then(|| format!("window_probe={value}"))}));
                            break;
                        }
                        assert!(std::time::Instant::now()<deadline,"draw/key order timed out");
                        std::thread::sleep(Duration::from_millis(20));
                    }
                    app_windows::close_all(&handle);
                    tauri::async_runtime::block_on(app_windows::settle_retired(&handle)).unwrap();
                    assert!(handle.get_webview_window(&label).is_none());
                }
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
