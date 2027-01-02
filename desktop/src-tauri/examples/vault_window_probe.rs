//! Hermetic probe of the Vault sandbox window boundary with real WebKit windows.
//!
//! A loopback server plays both sides: `http://127.0.0.1:<port>` is the
//! Workbench (and "elsewhere"), `http://localhost:<port>` is the sandbox, which
//! makes them different sites as the real ones are. No passkey, keychain or
//! system browser is involved, and nothing outside the test root is written.
//! Run it through `tests/run_cookie_probe.py`.
//!
//! There are three runs. By default the app is never activated, so the probe
//! does not take the keyboard on a desktop in use; the shell then closes a
//! sandbox window instead of showing it, and that is what this run checks.
//! `AVIBE_VAULT_WINDOW_PROBE_FOCUS=1` activates the app and checks everything a
//! window on screen must satisfy, including which window is key.
//!
//! The shell's module is compiled into this executable from its source file, so
//! the probe runs the shipping code without the library exporting anything for
//! it. The shell installs the window only for a build whose signature carries
//! an Apple-issued entitlement, which no test executable can have, and only for
//! `https://sandbox.avibe.bot`, which no test can serve. The probe therefore
//! enters one step below that admission and names a loopback origin.
//!
//! `AVIBE_VAULT_WINDOW_PROBE_SHIPPING=1` runs the shell's own install, admission
//! included. This executable is signed ad hoc, as a development build is, so it
//! must come out exactly as a shell without the feature.
//!
//! `AVIBE_VAULT_WINDOW_PROBE_PAGE` runs other cases: the real name, with the
//! page out of the app (`support/vault_page_cases.rs`).

#[cfg(not(target_os = "macos"))]
fn main() {}

#[cfg(target_os = "macos")]
fn main() {
    macos_vault_window::app_lock_did_unlock();
    if let Some(page) = std::env::var_os("AVIBE_VAULT_WINDOW_PROBE_PAGE") {
        vault_page_cases::run(&page.to_string_lossy());
        return;
    }
    probe::run();
}

/// The macro may stand only once in a program: it embeds `Info.plist`.
#[cfg(target_os = "macos")]
fn context() -> tauri::Context {
    tauri::generate_context!()
}

#[cfg(any(target_os = "macos", test))]
#[path = "support/main_thread_diag.rs"]
mod main_thread_diag;

#[cfg(target_os = "macos")]
#[path = "../src/macos_vault_window.rs"]
mod macos_vault_window;
#[cfg(acceptance_web_inspector)]
#[path = "../src/macos_web_inspector.rs"]
mod macos_web_inspector;
#[cfg(target_os = "macos")]
#[path = "../src/passkey_question.rs"]
mod passkey_question;
#[cfg(target_os = "macos")]
#[path = "../src/store_routes.rs"]
mod store_routes;
#[cfg(target_os = "macos")]
#[path = "../src/vault_page.rs"]
mod vault_page;
#[cfg(target_os = "macos")]
#[path = "support/vault_page_cases.rs"]
mod vault_page_cases;

// This standalone Vault boundary probe has no App Lock owner. Temporary
// concealment is never authorized here; every hidden view follows retirement.
#[cfg(target_os = "macos")]
mod app_lock {
    pub(crate) fn protects_view(_: &objc2_app_kit::NSView) -> bool {
        false
    }
}

#[cfg(target_os = "macos")]
mod probe {
    use std::{
        io::{Read, Write},
        net::TcpListener,
        path::PathBuf,
        sync::mpsc::{self, Receiver, Sender},
        time::{Duration, Instant},
    };

    use objc2::{
        rc::{Retained, Weak},
        runtime::{AnyClass, AnyObject},
        MainThreadMarker,
    };
    use objc2_app_kit::{NSApplication, NSWindow};
    use objc2_foundation::NSObjectProtocol;
    use objc2_web_kit::WKWebView;
    use serde_json::{json, Value};
    use tauri::{webview::NewWindowResponse, AppHandle, WebviewUrl, WebviewWindow, WebviewWindowBuilder};

    use crate::macos_vault_window;

    /// How long a window may stay hidden or empty here; the shell's own value
    /// is 60 s. It is long enough that a case which expects a window to be
    /// displayed is not undone by a slow moment on the runner: on hosted
    /// runners the probe has stood still for a little over five seconds at a
    /// time, and with a deadline of five seconds that closed windows the
    /// cases were still waiting for. The cases that test the deadline itself
    /// wait this long.
    const RESERVE_DEADLINE: Duration = Duration::from_secs(15);
    /// How much later than the deadline a window may be found closed.
    const DEADLINE_SLACK: Duration = Duration::from_secs(15);
    /// How long, in ms, an opener may take to see `closed` on its handle once
    /// the native window is gone: the handle turns when the child's page is
    /// destroyed, a moment after its window closed.
    const OPENER_SEES_CLOSED_MS: u64 = 5000;
    const CHILD_CLASS: &std::ffi::CStr = c"AvibeVaultSandboxWebView";
    /// Stands in for the shell's own init scripts: it must run once per
    /// Workbench document and never in a child.
    const SHELL_SCRIPT: &str = "window.__PROBE_SHELL__ = (window.__PROBE_SHELL__ || 0) + 1;";

    const WORKBENCH_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>workbench</title>
<iframe id="sandbox" src="http://localhost:PORT/frame"></iframe>
<script>
const report = (data) => fetch('/report', { method: 'POST', body: JSON.stringify(data) });
window.probe = { report, windows: {} };
addEventListener('message', (event) => report({ case: 'workbench-message', data: event.data, origin: event.origin }));
document.getElementById('sandbox').addEventListener('load', () => report({
  case: 'workbench-ready',
  marker: window.__AVIBE_DESKTOP_VAULT_PASSKEY__ === true,
  shell: window.__PROBE_SHELL__,
  handler: typeof (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.ipc),
}));
</script>"#;

    const FRAME_PAGE: &str = r#"<!doctype html><meta charset="utf-8">
<script>
const report = (data) => fetch('/report', { method: 'POST', body: JSON.stringify(data) });
let own = null;
addEventListener('message', (event) => {
  if (event.data === 'open-own') {
    own = window.open('/window#case=own', 'avibe-vault-setup', 'popup,width=440,height=620');
    report({ case: 'frame-opened', opened: !!own });
    const poll = setInterval(() => {
      if (own && own.closed) { clearInterval(poll); report({ case: 'frame-saw-closed' }); }
    }, 100);
  } else if (event.data && event.data.type === 'child-ready') {
    report({ case: 'frame-message', from: event.data.name, origin: event.origin, opened: event.source === own });
    event.source.postMessage({ type: 'frame-reply' }, event.origin);
  }
});
report({
  case: 'frame-ready',
  marker: typeof window.__AVIBE_DESKTOP_VAULT_PASSKEY__,
  shell: typeof window.__PROBE_SHELL__,
});
</script>"#;

    const WINDOW_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>a title the page chose</title><body>
<script>
const name = location.hash.replace('#case=', '');
const report = (data) => fetch('/report', { method: 'POST', body: JSON.stringify({ window: name, ...data }) });
const settle = (request) => request.then(() => 'loaded', () => 'failed');
const image = (source) => new Promise((resolve) => {
  const element = new Image();
  element.onload = () => resolve('loaded');
  element.onerror = () => resolve('failed');
  element.src = source;
});
addEventListener('message', (event) => {
  if (event.data === 'close') window.close();
  if (event.data === 'focus') report({ case: 'child-focus', focused: document.hasFocus() });
  if (event.data === 'where') {
    report({ case: 'child-where', initialName: name, currentHash: location.hash, href: location.href });
  }
  if (event.data && event.data.type === 'frame-reply') report({ case: 'child-reply', origin: event.origin });
});
(async () => {
  await report({
    case: 'child',
    opener: !!window.opener,
    frames: window.opener ? window.opener.frames.length : -1,
    shell: typeof window.__PROBE_SHELL__,
    marker: typeof window.__AVIBE_DESKTOP_VAULT_PASSKEY__,
    tauri: typeof window.__TAURI_INTERNALS__,
    ipc: typeof window.ipc,
    handler: typeof (window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.ipc),
    ipcFetch: await settle(fetch('ipc://localhost/probe', { method: 'POST', body: '{}' })),
    tauriFetch: await settle(fetch('tauri://localhost/index.html')),
    tauriImage: await image('tauri://localhost/favicon.ico'),
    fullscreen: document.fullscreenEnabled === true || document.webkitFullscreenEnabled === true,
    pictureInPicture: document.pictureInPictureEnabled === true,
  });
  if (window.opener) {
    const targets = [window.opener];
    for (let index = 0; index < window.opener.frames.length; index += 1) targets.push(window.opener.frames[index]);
    for (const target of targets) target.postMessage({ type: 'child-ready', name }, location.origin);
  }
  if (name === 'escape') {
    const nested = window.open('/window#case=nested');
    const web = window.open('https://example.com/from-child');
    const link = document.createElement('a');
    link.href = 'https://example.com/link-from-child';
    link.target = '_blank';
    document.body.appendChild(link);
    link.click();
    location.href = 'http://127.0.0.1:PORT/elsewhere';
    setTimeout(() => report({ case: 'escape-result', href: location.href, nested: !!nested, web: !!web }), 1000);
  }
})();
</script>"#;

    /// A sandbox page that cannot paint until its stylesheet arrives, which the
    /// server holds back. Its own colour is green.
    const SLOW_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>slow</title>
<link rel="stylesheet" href="/slow.css"><body>
<script>fetch('/report', { method: 'POST', body: JSON.stringify({ case: 'slow-loaded' }) });</script>"#;
    const SLOW_STYLE: &str = "html, body { margin: 0; height: 100%; background: #00ff00; }";
    const STYLE_HOLD: Duration = Duration::from_secs(2);
    /// The same page with a stylesheet that outlasts the shell's deadline.
    const STUCK_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>stuck</title>
<link rel="stylesheet" href="/never.css"><body>"#;
    const STUCK_HOLD: Duration = Duration::from_secs(RESERVE_DEADLINE.as_secs() + 10);

    /// A sandbox page that behaves as the sandbox's card does where it matters
    /// here: it arms itself half a second after it starts running, whether or
    /// not anyone can see it. It logs every click and key it receives and
    /// reports the log when its opener asks. With `#slow` it cannot paint
    /// until the server releases its stylesheet, two seconds later.
    const CARD_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>card</title>
<script>
const log = { case: 'card-log', loadedAt: Date.now(), armedAt: null, clicks: [], keys: [], commands: [] };
setTimeout(() => { log.armedAt = Date.now(); }, 500);
addEventListener('click', (event) => log.clicks.push([Date.now(), event.clientX, event.clientY]), true);
addEventListener('keydown', (event) => { (event.metaKey ? log.commands : log.keys).push([Date.now(), event.key, event.code]); event.preventDefault(); }, true);
addEventListener('keyup', (event) => event.preventDefault(), true);
addEventListener('message', (event) => {
  if (event.data === 'log') fetch('/report', { method: 'POST', body: JSON.stringify(log) });
  // For when the opener will not be there to ask.
  if (event.data === 'log-later') setTimeout(() => fetch('/report', { method: 'POST', body: JSON.stringify(log) }), 3000);
});
if (location.hash === '#slow') document.write('<link rel="stylesheet" href="/slow.css">');
if (location.hash.startsWith('#cookies')) {
  setInterval(() => {
    // The value is when the write was made, on this machine's clock.
    document.cookie = 'probe=' + Date.now() + '; path=/';
    try { localStorage.setItem('probe', String(Date.now())); } catch (error) {}
  }, 20);
  // And a sign of life the probe's server sees whatever becomes of the store.
  setInterval(() => fetch('/alive/' + location.hash.slice(9), { method: 'POST', cache: 'no-store' }).catch(() => {}), 50);
}
</script>
<body style="margin:0"><button style="position:fixed;inset:0;width:100%;height:100%">Confirm</button>"#;

    /// A sandbox page that reports nothing, for windows the shell must close.
    /// A page of the sandbox origin that says what its store holds for it.
    const STORAGE_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>storage</title>
<script>
let stored = null;
try { stored = localStorage.getItem('probe'); } catch (error) { stored = 'error: ' + error; }
fetch('/report', { method: 'POST', body: JSON.stringify({ case: 'storage', stored, cookie: document.cookie }) });
</script>"#;
    const QUIET_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>quiet</title><p>sandbox</p>"#;

    const ELSEWHERE_PAGE: &str = r#"<!doctype html><meta charset="utf-8"><title>elsewhere</title>
<script>fetch('/report', { method: 'POST', body: JSON.stringify({ case: 'elsewhere', top: window.self === window.top }) });</script>"#;

    /// One native child window, as AppKit and WebKit describe it.
    #[derive(Debug, Clone)]
    struct Seen {
        /// The native window is on screen.
        visible: bool,
        /// Its webview is drawn.
        revealed: bool,
        /// Clicks on it would fall through to what is underneath.
        passes_clicks: bool,
        /// AppKit says no part of it can be seen.
        occluded: bool,
        /// Its window number.
        number: isize,
        key: bool,
        attached: bool,
        title: String,
        url: String,
        width: f64,
        height: f64,
        shares_store: bool,
        persistent: bool,
        own_controller: bool,
        scripts: usize,
        own_preferences: bool,
        fullscreen: bool,
        inspectable: bool,
    }

    impl Seen {
        /// On screen and showing its page.
        fn shown(&self) -> bool {
            self.visible && self.revealed && !self.passes_clicks
        }
    }

    pub fn run() {
        let root = PathBuf::from(std::env::var_os("AVIBE_VAULT_WINDOW_PROBE_ROOT").expect("explicit test root"));
        assert!(root.is_dir());
        let home = PathBuf::from(std::env::var_os("HOME").expect("test HOME"));
        assert!(home.starts_with(&root), "HOME must be inside the test root");
        let focus = std::env::var_os("AVIBE_VAULT_WINDOW_PROBE_FOCUS").is_some();
        let shipping = std::env::var_os("AVIBE_VAULT_WINDOW_PROBE_SHIPPING").is_some();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let (report_tx, report_rx) = mpsc::channel();
        std::thread::spawn(move || serve(listener, port, report_tx));

        let mut app = tauri::Builder::default().build(crate::context()).unwrap();
        if !focus {
            // The event loop activates the app at launch unless it cannot be.
            app.set_activation_policy(tauri::ActivationPolicy::Prohibited);
        }
        let handle = app.handle().clone();
        let mut report_rx = Some(report_rx);
        app.run(move |app, event| {
            // The probe ends itself; closing the main window must not.
            if let tauri::RunEvent::ExitRequested { api, code: None, .. } = &event {
                api.prevent_exit();
            }
            // As in the shell, the user closing the main window hides it.
            if let tauri::RunEvent::WindowEvent {
                event: tauri::WindowEvent::CloseRequested { api, .. },
                ..
            } = &event
            {
                api.prevent_close();
            }
            if let tauri::RunEvent::Ready = event {
                let (browser_tx, browser_rx) = mpsc::channel();
                let main = WebviewWindowBuilder::new(app, "main", WebviewUrl::External("about:blank".parse().unwrap()))
                    .visible(true)
                    .incognito(true)
                    .devtools(false)
                    .data_directory(root.join("webview"))
                    .initialization_script(SHELL_SCRIPT)
                    // The shell's handler would open the system browser here.
                    .on_new_window(move |url, _features| {
                        let _ = browser_tx.send(url.to_string());
                        NewWindowResponse::Deny
                    })
                    .on_page_load(|window, payload| {
                        if payload.event() == tauri::webview::PageLoadEvent::Started {
                            macos_vault_window::opener_navigated(window.as_ref());
                        }
                    })
                    .build()
                    .unwrap();
                #[cfg(acceptance_web_inspector)]
                crate::macos_web_inspector::enable_workbench(main.as_ref());
                if shipping {
                    macos_vault_window::install(main.as_ref());
                } else {
                    macos_vault_window::install_with(
                        main.as_ref(),
                        macos_vault_window::Policy {
                            origin: macos_vault_window::Origin {
                                scheme: "http".to_owned(),
                                host: "localhost".to_owned(),
                                port: Some(port),
                            },
                            reserve_deadline: RESERVE_DEADLINE,
                        },
                    );
                }
                let handle = handle.clone();
                let reports = report_rx.take().unwrap();
                std::thread::spawn(move || {
                    let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        let probe = Probe {
                            app: handle.clone(),
                            main,
                            port,
                            focus,
                            reports,
                            backlog: Vec::new(),
                            browser: browser_rx,
                        };
                        assert_eq!(
                            probe.on_main_window("workbench.inspectable", |_, webview| is_inspectable(webview)),
                            inspection_expected(),
                            "Workbench Web Inspector",
                        );
                        if shipping {
                            probe.run_without_the_signed_association();
                        } else if focus {
                            probe.run_active();
                        } else {
                            probe.run_inactive();
                        }
                    }));
                    if outcome.is_err() {
                        println!(
                            "vault window probe: the last requests for a window and the sandbox windows that \
                             closed, with where each close came from:\n{}",
                            trace::seen_at_exit()
                        );
                    }
                    handle.exit(if outcome.is_ok() { 0 } else { 1 });
                });
            }
        });
    }

    struct Probe {
        app: AppHandle,
        main: WebviewWindow,
        port: u16,
        focus: bool,
        reports: Receiver<Value>,
        backlog: Vec<Value>,
        browser: Receiver<String>,
    }

    impl Probe {
        /// The app is active and its main window is on screen, as when the user
        /// has just clicked in the Workbench: sandbox windows may appear.
        fn run_active(mut self) {
            let sandbox = format!("http://localhost:{}", self.port);
            let workbench = format!("http://127.0.0.1:{}", self.port);
            if self.focus {
                self.activate();
            }
            self.open_workbench();
            self.on_main_window("main_window.make_first_responder", |window, webview| {
                let responder: &objc2_app_kit::NSResponder = webview;
                window.makeFirstResponder(Some(responder));
            });
            self.on_main_window("trace.arm", |_, workbench| trace::arm(workbench));
            trace::watch_the_main_thread(self.app.clone());
            self.reserve_and_draw();

            // Pointed at the sandbox, the reserved window appears once that
            // document has been presented, linked to its opener both ways.
            self.eval(&format!(
                "probe.windows.reserved.location.replace('{sandbox}/window#case=reserved')"
            ));
            self.a_window_opened_by_the_workbench_loaded("reserved");
            let shown = self.wait_children("the committed sandbox window", |children| {
                children.len() == 1 && children[0].shown()
            });
            assert!(shown[0].attached, "{shown:?}");
            assert_eq!(shown[0].title, format!("localhost:{}", self.port));
            assert_eq!(shown[0].url, format!("{sandbox}/window#case=reserved"));
            assert_requested_size(&shown[0], 520.0, 760.0);
            assert_no_shell_state(&shown[0]);
            if self.focus {
                // A passkey ceremony needs the keyboard in the sandbox document.
                self.wait_children("the shown window to be key", |children| children[0].key);
                self.the_key_windows_document_has_the_keyboard("reserved");
            }

            // The opener can no longer read or replace what is on screen.
            self.eval(&format!(
                r#"(() => {{
                    const child = probe.windows.reserved;
                    let readable;
                    try {{ readable = !!child.document; }} catch (error) {{ readable = false; }}
                    child.location.replace('{workbench}/elsewhere');
                    setTimeout(() => {{ child.location = 'about:blank'; }}, 300);
                    setTimeout(() => probe.report({{ case: 'opener-view', readable, closed: child.closed }}), 900);
                }})()"#
            ));
            let view = self.report("opener-view");
            assert_eq!(view["readable"], false, "{view}");
            assert_eq!(view["closed"], false, "{view}");
            let still = self.children();
            assert_eq!(still.len(), 1, "{still:?}");
            assert!(still[0].shown(), "{still:?}");
            assert_eq!(still[0].url, format!("{sandbox}/window#case=reserved"));

            // One sandbox window on screen at a time: a second one is closed,
            // not shown beside or after the first.
            self.eval(&format!("probe.windows.second = window.open('{sandbox}/quiet')"));
            self.never_on_screen("a second sandbox window", "second", 1);

            // `window.close()` closes the native window, and the opener's own
            // script and message handler are untouched.
            self.eval("probe.windows.reserved.postMessage('close', '*')");
            self.wait_children("window.close() to close the native window", |children| {
                children.is_empty()
            });
            self.eval(
                r#"setTimeout(() => probe.report({
                    case: 'after-close',
                    closed: probe.windows.reserved.closed,
                    shell: window.__PROBE_SHELL__,
                    handler: typeof window.webkit.messageHandlers.ipc,
                }), 300)"#,
            );
            let after = self.report("after-close");
            assert_eq!(after["closed"], true, "{after}");
            assert_eq!(after["shell"], 1, "{after}");
            assert_eq!(after["handler"], "object", "{after}");
            if self.focus {
                let deadline = Instant::now() + Duration::from_secs(10);
                while !self.on_main_window("main_window.is_key", |window, _| window.isKeyWindow()) {
                    assert!(Instant::now() < deadline, "focus did not return to the main window");
                    std::thread::sleep(Duration::from_millis(100));
                }
            }

            // A page keeps a window in reserve and points it at the sandbox
            // the moment the one on screen closes. The second window appears;
            // what protects a click meant for the first is that no window
            // takes input when it has only just appeared (see "input" below).
            self.eval(&format!(
                "probe.windows.first = window.open('{sandbox}/window#case=first'); probe.windows.next = window.open('about:blank')"
            ));
            self.a_window_opened_by_the_workbench_loaded("first");
            self.wait_children("the first window and the one in reserve", |children| {
                children.len() == 2 && children.iter().filter(|child| child.shown()).count() == 1
            });
            self.eval(&format!(
                "probe.windows.first.close(); probe.windows.next.location.replace('{sandbox}/quiet')"
            ));
            self.wait_children("the window in reserve to take the first one's place", |children| {
                children.len() == 1 && children[0].shown() && children[0].url.ends_with("/quiet")
            });
            self.eval("probe.windows.next.close()");
            self.wait_children("the second window to close", |children| children.is_empty());

            self.step3_close_and_reopen_replaces_committed_window();

            // The sandbox iframe opens its own window. The request comes from a
            // message handler, without a user gesture: on macOS WebKit lets
            // scripts open windows by default, so nothing here may rely on one.
            self.eval("document.getElementById('sandbox').contentWindow.postMessage('open-own', '*')");
            let opened = self.report("frame-opened");
            assert_eq!(opened["opened"], true, "{opened}");
            let child = self.report("child");
            assert_child_page(&child, "own", 0);
            let heard = self.report("frame-message");
            assert_eq!(heard["from"], "own", "{heard}");
            assert_eq!(heard["opened"], true, "the frame hears its own window: {heard}");
            let shown = self.wait_children("the frame's own window", |children| {
                children.len() == 1 && children[0].shown()
            });
            assert_requested_size(&shown[0], 440.0, 620.0);
            assert_no_shell_state(&shown[0]);
            // The user closes it; the page that opened it sees a closed popup.
            self.close_child_as_the_user();
            self.report("frame-saw-closed");
            assert!(self.children().is_empty());

            self.a_redirect_never_shows();

            // The sandbox page itself cannot leave, open a window, or reach
            // the browser. The size it is given stays within fixed bounds.
            self.eval(&format!(
                "probe.windows.escape = window.open('{sandbox}/window#case=escape', '_blank', 'popup,width=5000,height=5000')"
            ));
            self.a_window_opened_by_the_workbench_loaded("escape");
            let escape = self.report("escape-result");
            assert_eq!(escape["href"], format!("{sandbox}/window#case=escape"), "{escape}");
            assert_eq!(escape["nested"], false, "{escape}");
            assert_eq!(escape["web"], false, "{escape}");
            let stays = self.wait_children("the page that tried to leave", |children| {
                children.len() == 1 && children[0].shown()
            });
            assert_eq!(stays[0].url, format!("{sandbox}/window#case=escape"));
            assert_eq!(stays[0].width, 900.0, "{stays:?}");
            assert!(stays[0].height <= 1000.0, "{stays:?}");
            assert!(
                self.browser.try_recv().is_err(),
                "a child reached the new-window handler"
            );

            // Reloading the Workbench closes its children; the new document
            // has one copy of the shell's script, the marker and the handler.
            self.eval("location.reload()");
            let ready = self.report("workbench-ready");
            assert_eq!(ready["marker"], true, "{ready}");
            assert_eq!(ready["shell"], 1, "{ready}");
            assert_eq!(ready["handler"], "object", "{ready}");
            self.report("frame-ready");
            assert!(self.children().is_empty(), "a reload closes the children");

            // What the opener drew in the reserved page is never displayed, not
            // even between the sandbox document's commit and its first paint.
            // The opener paints the page magenta. The sandbox page is green and
            // cannot paint until the server releases its stylesheet.
            self.eval(
                r#"(() => {
                    const child = probe.windows.painted = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    child.document.write('<body style="margin:0;background:#ff00ff"><div style="height:3000px"></div>');
                })()"#,
            );
            std::thread::sleep(Duration::from_millis(1500));
            self.eval(&format!(
                "probe.windows.painted.location.replace('{sandbox}/slow-window')"
            ));
            let started = Instant::now();
            let (mut before_release, mut after_release) = (0usize, 0usize);
            let mut released = false;
            loop {
                released = released || self.arrived("style-released");
                if let Some(colours) = self.child_pixels() {
                    assert!(
                        !colours.iter().any(|colour| is_magenta(*colour)),
                        "the opener's page was displayed {:?} after the navigation: {colours:?}",
                        started.elapsed()
                    );
                    if released {
                        after_release += 1;
                        if colours.iter().all(|colour| is_green(*colour)) {
                            break;
                        }
                    } else {
                        before_release += 1;
                    }
                }
                assert!(
                    started.elapsed() < Duration::from_secs(15),
                    "the sandbox page was never displayed ({before_release} + {after_release} samples; \
                     the window now: {:?}; read from it: {:?})",
                    self.children(),
                    self.child_pixels().map(|colours| colours[..3].to_vec())
                );
                std::thread::sleep(Duration::from_millis(20));
            }
            // The window was on screen, and was looked at, while the sandbox
            // page could not paint.
            assert!(
                before_release >= 10,
                "only {before_release} samples before the first paint"
            );
            let painted = self.children();
            assert!(painted.len() == 1 && painted[0].shown(), "{painted:?}");
            self.eval("probe.windows.painted.close()");
            self.wait_children("the painted window to close", |children| children.is_empty());

            // A sandbox page that never paints: the window stays empty, takes
            // neither clicks nor keys, never shows what the opener drew, and is
            // closed at the deadline.
            self.eval(&format!(
                r#"(() => {{
                    const child = probe.windows.stuck = window.open('about:blank');
                    child.document.write('<body style="margin:0;background:#ff00ff">');
                    setTimeout(() => child.location.replace('{sandbox}/stuck-window'), 500);
                }})()"#
            ));
            self.wait_children("the stuck window to come on screen", |children| {
                children.len() == 1 && children[0].visible
            });
            let mut samples = 0usize;
            loop {
                let children = self.children();
                if children.is_empty() {
                    break;
                }
                assert!(
                    !children[0].revealed && !children[0].key && !children[0].passes_clicks,
                    "an empty window is key, or lets clicks through: {children:?}"
                );
                if let Some(colours) = self.child_pixels() {
                    samples += 1;
                    assert!(
                        !colours.iter().any(|colour| is_magenta(*colour)),
                        "the opener's page was displayed: {colours:?}"
                    );
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            assert!(samples >= 10, "only {samples} samples of the stuck window");
            let stuck = self.opener_sees_closed("stuck-closed", "probe.windows.stuck", OPENER_SEES_CLOSED_MS);
            assert_eq!(stuck["closed"], true, "{stuck}");

            // While the main window is hidden, nothing appears; the window is
            // closed, not kept for later.
            self.hide_the_main_window();
            self.eval(&format!("probe.windows.unseen = window.open('{sandbox}/quiet')"));
            self.never_on_screen("a sandbox window over a hidden main window", "unseen", 0);

            self.main.show().unwrap();
            if self.focus {
                self.activate();
            }

            self.a_card_takes_no_input_until_it_has_been_seen();
            self.an_event_is_judged_at_the_time_it_was_made();

            self.other_requests_keep_their_handler();
            self.another_window_going_away_closes_nothing(10);
            self.reservations_are_bounded();

            // No child outlives the main window: not when the user closes it,
            // which the shell answers by hiding it, and not when it is destroyed.
            self.eval(&format!(
                "window.open('about:blank'); window.open('{sandbox}/window#case=closed')"
            ));
            self.a_window_opened_by_the_workbench_loaded("closed");
            self.wait_children("a shown and a reserved window", |children| {
                children.len() == 2 && children.iter().filter(|child| child.shown()).count() == 1
            });
            self.main.close().unwrap();
            self.wait_children("the closed main window to take its children along", |children| {
                children.is_empty()
            });

            self.replacement_workbenches();

            // No child outlives the main window when it is destroyed.
            self.eval(&format!(
                "window.open('about:blank'); window.open('{sandbox}/window#case=destroyed')"
            ));
            self.a_window_opened_by_the_workbench_loaded("destroyed");
            self.wait_children("a shown and a reserved window", |children| {
                children.len() == 2 && children.iter().filter(|child| child.shown()).count() == 1
            });
            self.the_main_window_takes_its_children_along();

            println!(
                "vault window probe (app active{}): marker scope, hidden reservation, reveal only after the \
                 sandbox document is presented, opener link, empty content controller and own preferences, \
                 URL scheme guard, navigation refusals, one window at a time, hidden main window, hidden \
                 and covered Workbench, no input before a card has been seen, a displayed card in front and \
                 key, replacement Workbenches retired, hidden and closed with a card up, size bounds, close \
                 paths, \
                 deadline, cap, reload and main-window teardown passed",
                if self.focus { ", with focus" } else { "" }
            );
        }

        /// The app is not the active one, as when the user has gone elsewhere:
        /// a sandbox window is closed instead of appearing. Nothing here takes
        /// the keyboard, so this run is safe on a desktop in use.
        fn run_inactive(mut self) {
            let sandbox = format!("http://localhost:{}", self.port);
            assert!(
                !self.on_main("nsapp.is_active", |mtm| NSApplication::sharedApplication(mtm)
                    .isActive()),
                "this run needs the app not to be active"
            );
            assert!(self.on_main_window("main_window.is_visible", |window, _| window.isVisible()));
            self.open_workbench();
            self.on_main_window("main_window.make_first_responder", |window, webview| {
                let responder: &objc2_app_kit::NSResponder = webview;
                window.makeFirstResponder(Some(responder));
            });
            self.on_main_window("trace.arm", |_, workbench| trace::arm(workbench));
            trace::watch_the_main_thread(self.app.clone());
            self.reserve_and_draw();

            self.eval(&format!("probe.windows.reserved.location.replace('{sandbox}/quiet')"));
            self.never_on_screen("a sandbox window while the app is not active", "reserved", 0);

            self.step3_inactive_refusal_keeps_opener_unfocused();

            self.a_redirect_never_shows();
            self.other_requests_keep_their_handler();
            self.another_window_going_away_closes_nothing(10);
            self.reservations_are_bounded();

            self.eval("window.open('about:blank'); window.open('about:blank')");
            self.wait_children("two reserved windows", |children| children.len() == 2);
            self.main.close().unwrap();
            self.wait_children("the closed main window to take its children along", |children| {
                children.is_empty()
            });
            self.eval("window.open('about:blank')");
            self.wait_children("a reserved window", |children| children.len() == 1);
            self.the_main_window_takes_its_children_along();

            println!(
                "vault window probe (app not active): marker scope, hidden reservation, URL scheme guard, no \
                 window while the app is not active, redirect refusal, deadline, cap and main-window teardown \
                 passed"
            );
        }

        /// The sandbox page in `probe.windows[name]` ran: it has nothing of the
        /// shell, reaches the sandbox iframe through its opener, and hears back.
        fn a_window_opened_by_the_workbench_loaded(&mut self, name: &str) {
            let sandbox = format!("http://localhost:{}", self.port);
            let child = self.report("child");
            assert_child_page(&child, name, 1);
            let heard = self.report("frame-message");
            assert_eq!(heard["from"], name, "{heard}");
            assert_eq!(heard["origin"], sandbox, "{heard}");
            let reply = self.report("child-reply");
            assert_eq!(reply["origin"], sandbox, "{reply}");
        }

        /// After the user closes a sandbox window over an active Workbench,
        /// focus returns to the main window and its document sees
        /// `document.hasFocus() === true`.
        fn wait_for_workbench_focus(&mut self, case: &str) -> u128 {
            let deadline = Instant::now() + Duration::from_secs(10);
            while !self.on_main_window("main_window.is_key", |window, _| window.isKeyWindow()) {
                assert!(
                    Instant::now() < deadline,
                    "{case}: focus did not return to the main window"
                );
                std::thread::sleep(Duration::from_millis(50));
            }
            let started = Instant::now();
            loop {
                self.eval(&format!(
                    "probe.report({{ case: '{case}', focused: document.hasFocus() }})"
                ));
                let focus = self.report(case);
                if focus["focused"] == true {
                    return started.elapsed().as_millis();
                }
                assert!(
                    Instant::now() < deadline,
                    "{case}: main window is key, but Workbench document.hasFocus() stayed false: {focus}"
                );
                std::thread::sleep(Duration::from_millis(50));
            }
        }

        /// A committed sandbox window refuses `about:blank`, so reusing it with
        /// `about:blank` + a fragment-only `location.replace` mutates the hash
        /// in place without reloading the document. Starting a fresh step must
        /// close the committed window and open a fresh `about:blank` child:
        /// checked both after waiting for `closed === true` (Case A) and with
        /// zero pause in the same JS turn (Case B).
        fn step3_close_and_reopen_replaces_committed_window(&mut self) {
            let sandbox = format!("http://localhost:{}", self.port);
            if self.focus {
                self.wait_for_workbench_focus("step1-before-open-focus");
            }

            // Negative proof (existing rule intact): attempting `about:blank` +
            // fragment-only `location.replace` on a committed child does NOT
            // reload the document.
            self.eval(&format!(
                r#"(() => {{
                    const step1 = probe.windows.step1 = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    step1.location.replace('{sandbox}/window#case=step1-a');
                }})()"#
            ));
            self.a_window_opened_by_the_workbench_loaded("step1-a");
            let step1_shown = self.wait_children("step1-a committed sandbox window", |children| {
                children.len() == 1 && children[0].shown()
            });
            assert_eq!(step1_shown[0].url, format!("{sandbox}/window#case=step1-a"));
            let step1_number = step1_shown[0].number;
            if self.focus {
                self.wait_children("step1-a to be key", |children| children.len() == 1 && children[0].key);
                self.the_key_windows_document_has_the_keyboard("step1");
            }

            self.eval("probe.windows.step1.location.replace('about:blank')");
            std::thread::sleep(Duration::from_secs(2));
            let after_blank = self.children();
            assert_eq!(after_blank.len(), 1, "{after_blank:?}");
            assert!(after_blank[0].shown(), "{after_blank:?}");
            assert_eq!(after_blank[0].number, step1_number, "{after_blank:?}");
            assert_eq!(after_blank[0].url, format!("{sandbox}/window#case=step1-a"));
            self.eval(
                r#"(() => {
                    const step1 = probe.windows.step1;
                    let aboutBlank = false;
                    try { aboutBlank = step1.location.href === 'about:blank'; } catch (_) { aboutBlank = false; }
                    probe.report({ case: 'step1-after-blank', aboutBlank, closed: step1.closed });
                })()"#,
            );
            let after_blank_js = self.report("step1-after-blank");
            assert_eq!(after_blank_js["aboutBlank"], false, "{after_blank_js}");
            assert_eq!(after_blank_js["closed"], false, "{after_blank_js}");

            self.eval(&format!(
                "probe.windows.step1.location.replace('{sandbox}/window#case=step1-b')"
            ));
            let quiet_deadline = Instant::now() + Duration::from_secs(2);
            while Instant::now() < quiet_deadline {
                let remaining = quiet_deadline.saturating_duration_since(Instant::now());
                match self.reports.recv_timeout(remaining) {
                    Ok(report) => {
                        assert_ne!(
                            report["case"], "elsewhere",
                            "a page outside the sandbox loaded: {report}"
                        );
                        assert_ne!(
                            report["case"], "child",
                            "fragment-only location.replace after refused about:blank unexpectedly reloaded: {report}"
                        );
                        self.backlog.push(report);
                    }
                    Err(mpsc::RecvTimeoutError::Timeout) => break,
                    Err(mpsc::RecvTimeoutError::Disconnected) => break,
                }
            }
            assert!(
                !self.arrived("child"),
                "fragment-only location.replace after refused about:blank unexpectedly queued a child report"
            );
            self.eval("probe.windows.step1.postMessage('where', '*')");
            let child_where = self.report("child-where");
            assert_eq!(child_where["initialName"], "step1-a", "{child_where}");
            assert_eq!(child_where["currentHash"], "#case=step1-b", "{child_where}");
            let still_step1 = self.children();
            assert_eq!(still_step1.len(), 1, "{still_step1:?}");
            assert!(still_step1[0].shown(), "{still_step1:?}");
            assert_eq!(still_step1[0].number, step1_number, "{still_step1:?}");

            // Positive proof Case A (wait for `step1.closed === true`, then
            // immediately open a fresh `about:blank` child and navigate it).
            self.eval("probe.windows.step1.close()");
            let step1_closed = self.opener_sees_closed(
                "step1-closed-before-step3",
                "probe.windows.step1",
                OPENER_SEES_CLOSED_MS,
            );
            assert_eq!(step1_closed["closed"], true, "{step1_closed}");
            self.eval(&format!(
                r#"(() => {{
                    const step3 = probe.windows.step3 = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    probe.report({{ case: 'step3-fresh-opened', opened: !!step3 }});
                    if (step3) step3.location.replace('{sandbox}/window#case=step3-fresh');
                }})()"#
            ));
            let step3_opened = self.report("step3-fresh-opened");
            assert_eq!(step3_opened["opened"], true, "{step3_opened}");
            self.a_window_opened_by_the_workbench_loaded("step3-fresh");
            let step3_shown = self.wait_children("step3-fresh committed sandbox window", |children| {
                children.len() == 1 && children[0].shown()
            });
            assert_eq!(step3_shown[0].url, format!("{sandbox}/window#case=step3-fresh"));
            assert_ne!(step3_shown[0].number, step1_number, "{step3_shown:?}");
            assert_requested_size(&step3_shown[0], 520.0, 760.0);
            assert_no_shell_state(&step3_shown[0]);
            if self.focus {
                self.wait_children("step3-fresh to be key", |children| {
                    children.len() == 1 && children[0].key
                });
                self.the_key_windows_document_has_the_keyboard("step3");
            }
            self.close_child_as_the_user();
            self.wait_children("step3-fresh to close after user close", |children| children.is_empty());
            let step3_closed =
                self.opener_sees_closed("step3-fresh-closed", "probe.windows.step3", OPENER_SEES_CLOSED_MS);
            assert_eq!(step3_closed["closed"], true, "{step3_closed}");
            let focus_back_ms = if self.focus {
                Some(self.wait_for_workbench_focus("step3-fresh-user-close-focus"))
            } else {
                None
            };

            // Positive proof Case B (close + immediate open with ZERO pause in
            // the same JS turn).
            self.eval(&format!(
                r#"(() => {{
                    const first2 = probe.windows.first2 = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    first2.location.replace('{sandbox}/window#case=step2-b');
                }})()"#
            ));
            self.a_window_opened_by_the_workbench_loaded("step2-b");
            let first2_shown = self.wait_children("step2-b committed sandbox window", |children| {
                children.len() == 1 && children[0].shown()
            });
            let first2_number = first2_shown[0].number;
            self.eval(&format!(
                r#"(() => {{
                    const first2 = probe.windows.first2;
                    const beforeClose = first2.closed;
                    first2.close();
                    const afterCloseSync = first2.closed;
                    const next2 = probe.windows.next2 = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    const next2Opened = !!next2;
                    if (next2) next2.location.replace('{sandbox}/window#case=step3-immediate');
                    probe.report({{
                        case: 'step3-immediate-start',
                        beforeClose,
                        afterCloseSync,
                        next2Opened,
                        next2ClosedSync: next2 ? next2.closed : true,
                    }});
                }})()"#
            ));
            let immediate_start = self.report("step3-immediate-start");
            assert_eq!(immediate_start["beforeClose"], false, "{immediate_start}");
            assert_eq!(immediate_start["next2Opened"], true, "{immediate_start}");
            self.a_window_opened_by_the_workbench_loaded("step3-immediate");
            let immediate_shown = self.wait_children("step3-immediate committed sandbox window", |children| {
                children.len() == 1 && children[0].shown()
            });
            assert_eq!(immediate_shown[0].url, format!("{sandbox}/window#case=step3-immediate"));
            assert_ne!(immediate_shown[0].number, first2_number, "{immediate_shown:?}");
            assert_requested_size(&immediate_shown[0], 520.0, 760.0);
            assert_no_shell_state(&immediate_shown[0]);
            if self.focus {
                self.wait_children("step3-immediate to be key", |children| {
                    children.len() == 1 && children[0].key
                });
                self.the_key_windows_document_has_the_keyboard("next2");
            }
            let first2_closed = self.opener_sees_closed("first2-closed", "probe.windows.first2", OPENER_SEES_CLOSED_MS);
            assert_eq!(first2_closed["closed"], true, "{first2_closed}");
            self.eval("probe.windows.next2.close()");
            self.wait_children("step3-immediate to close", |children| children.is_empty());

            println!(
                "vault window probe: committed child refused about:blank and kept step1-a alive across \
                 fragment-only step1-b; Case A (wait for step1.closed={} after {} ms -> fresh step3-fresh) \
                 loaded and returned Workbench document.hasFocus()=true after {:?} ms on user close; Case B \
                 (same-turn close+open: start={immediate_start}) loaded fresh step3-immediate cleanly",
                step1_closed["closed"], step1_closed["after"], focus_back_ms
            );
        }

        /// While the app is not active, opening a fresh Step-3 window is closed
        /// by the shell without ever appearing on screen, the opener observes
        /// `child.closed === true` promptly, and `document.hasFocus()` stays
        /// `false`, distinguishing an inactive-app refusal from a user closing
        /// a window over an active Workbench.
        fn step3_inactive_refusal_keeps_opener_unfocused(&mut self) {
            let sandbox = format!("http://localhost:{}", self.port);
            self.eval(&format!(
                r#"(() => {{
                    const child = probe.windows.step3Inactive = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    const hasFocusBefore = document.hasFocus();
                    const started = performance.now();
                    probe.report({{ case: 'step3-inactive-opened', opened: !!child, hasFocusBefore }});
                    if (!child) return;
                    child.location.replace('{sandbox}/window#case=step3-inactive');
                    const poll = setInterval(() => {{
                        const elapsed = Math.round(performance.now() - started);
                        if (child.closed || elapsed >= {OPENER_SEES_CLOSED_MS}) {{
                            clearInterval(poll);
                            probe.report({{
                                case: 'step3-inactive-closed',
                                closed: child.closed,
                                after: elapsed,
                                hasFocusAfter: document.hasFocus(),
                            }});
                        }}
                    }}, 25);
                }})()"#
            ));
            let opened = self.report("step3-inactive-opened");
            assert_eq!(opened["opened"], true, "{opened}");
            assert_eq!(opened["hasFocusBefore"], false, "{opened}");
            self.never_on_screen(
                "a fresh Step-3 sandbox window while the app is not active",
                "step3Inactive",
                0,
            );
            let closed = self.report("step3-inactive-closed");
            assert_eq!(closed["closed"], true, "{closed}");
            assert!(
                closed["after"]
                    .as_u64()
                    .is_some_and(|after| after <= OPENER_SEES_CLOSED_MS),
                "{closed}"
            );
            assert_eq!(closed["hasFocusAfter"], false, "{closed}");
            println!(
                "vault window probe: inactive Step-3 reopen refused without showing; opener saw closed={} after \
                 {} ms with document.hasFocus() before={} after={}",
                closed["closed"], closed["after"], opened["hasFocusBefore"], closed["hasFocusAfter"]
            );
        }

        /// After the user switches instance the shell shows the Workbench in a
        /// replacement web view inside the same native window, with a data
        /// store of its own, and later retires it. Such a Workbench opens the
        /// sandbox's window as the first one does, and however it goes (retired
        /// as the shell retires one, hidden, or closed without being hidden)
        /// its card is closed at that moment and WebKit is asked to end the
        /// card's page.
        ///
        /// The page's own process hears of that a moment later and can write
        /// once more, also while the store is being erased or after; and the
        /// Workbench's own page and its sandbox frame run through the erase by
        /// design. So an empty store after the erase is not what is promised.
        /// What is: a retired Workbench's disposable (not persistent) data is
        /// destroyed as a whole with its web view, and the next Workbench
        /// gets a store of its own. Checked here: the store is not
        /// persistent; the card's page gives no sign of life later than two
        /// seconds after the hide; once the web view is closed the app has
        /// released the store, the web view and the card's web view; and the
        /// next web view has a different store and finds nothing in it. A
        /// late write is counted and said, not failed.
        fn replacement_workbenches(&mut self) {
            let sandbox = format!("http://localhost:{}", self.port);
            // The shell hides the Workbench it replaces.
            let first: &tauri::Webview = self.main.as_ref();
            first.hide().unwrap();
            let mut hides: Vec<(&str, f64)> = Vec::new();
            for ending in ["retired", "hidden", "closed"] {
                let port = self.port;
                let view = self
                    .main
                    .as_ref()
                    .window()
                    .add_child(
                        tauri::webview::WebviewBuilder::new(
                            format!("replacement-{ending}"),
                            WebviewUrl::External("about:blank".parse().unwrap()),
                        )
                        .incognito(true)
                        .initialization_script(SHELL_SCRIPT)
                        .on_new_window(|_url, _features| NewWindowResponse::Deny)
                        .on_page_load(|view, payload| {
                            if payload.event() == tauri::webview::PageLoadEvent::Started {
                                macos_vault_window::opener_navigated(&view);
                            }
                        }),
                        tauri::LogicalPosition::new(0., 0.),
                        tauri::LogicalSize::new(4000., 4000.),
                    )
                    .unwrap();
                macos_vault_window::install_with(
                    &view,
                    macos_vault_window::Policy {
                        origin: macos_vault_window::Origin {
                            scheme: "http".to_owned(),
                            host: "localhost".to_owned(),
                            port: Some(port),
                        },
                        reserve_deadline: RESERVE_DEADLINE,
                    },
                );
                self.on_main("drain_main_thread", |_| ());
                view.navigate(format!("http://127.0.0.1:{port}/workbench").parse().unwrap())
                    .unwrap();
                let ready = self.report("workbench-ready");
                assert_eq!(ready["marker"], true, "a replacement Workbench is told too: {ready}");
                assert_eq!(ready["shell"], 1, "{ready}");
                self.report("frame-ready");

                // Its card keeps writing to the data store it shares with it.
                view.eval(format!(
                    "probe.windows.card = window.open('{sandbox}/card#cookies-{ending}')"
                ))
                .unwrap();
                self.wait_children("a replacement Workbench's card", |children| {
                    children.len() == 1 && children[0].shown()
                });
                let (shared, persistent) = self.keep_the_card_of(&view);
                assert!(shared, "the card does not share its replacement Workbench's data store");
                assert!(
                    !persistent,
                    "a replacement Workbench's disposable data store is persistent"
                );
                // The card's page is running before it is retired: its server
                // has heard from it, and its first write is in the store.
                // Without this a card displayed within 50 ms of its script
                // starting could be retired before it ever said anything.
                let started = Instant::now();
                while last_sign_of(ending).is_none() || !store_cookies(&view).iter().any(|(name, _)| name == "probe") {
                    assert!(
                        started.elapsed() < Duration::from_secs(10),
                        "the card of a {ending} Workbench never called the server or wrote to its store"
                    );
                    std::thread::sleep(Duration::from_millis(20));
                }

                // A retirement begins by hiding the web view.
                let hidden = now_ms();
                match ending {
                    "closed" => view.close().unwrap(),
                    _ => view.hide().unwrap(),
                }
                // Asked on the main thread right behind the hide or the close.
                let (windows, destroyed) = self.on_main("child_windows_and_kept_card_destroyed", |mtm| {
                    (child_windows(mtm).len(), kept_card_is_destroyed())
                });
                assert_eq!(windows, 0, "a card outlived its {ending} Workbench");
                assert_ne!(
                    destroyed,
                    Some(false),
                    "the card's page outlived its {ending} Workbench"
                );
                let said = match ending {
                    // The rest of a retirement, in the order of the shell's
                    // `instance_store::retire`: erase the store, read its
                    // cookies back, close the web view. The probe does not
                    // link the library, so the steps are made here.
                    "retired" => {
                        let erased = self.erase_the_store_of(&view);
                        // As the shell reads them, and again after time for a
                        // page that was still alive to write once more.
                        let mut left = store_cookies(&view);
                        std::thread::sleep(Duration::from_millis(200));
                        left.extend(store_cookies(&view));
                        // The card's last write may have landed while the
                        // erase ran, or after it: counted and said. (The
                        // same name each time, so at most one is there.)
                        let mut latest: Option<f64> = None;
                        for (name, value) in &left {
                            let written = value.parse::<f64>().ok().filter(|_| name == "probe");
                            let written = written.unwrap_or_else(|| {
                                panic!("something other than the card wrote to the retired store: {left:?}")
                            });
                            latest = Some(latest.map_or(written, |latest| latest.max(written)));
                        }
                        view.close().unwrap();
                        self.on_main("drain_main_thread", |_| ());
                        match latest {
                            None => "; late writes left in the erased store: 0".to_owned(),
                            Some(written) => format!(
                                "; late writes left in the erased store: 1, made by the card's page {:.0} ms after \
                                 the hide, {:.0} ms {} the erase completed",
                                written - hidden,
                                (erased - written).abs(),
                                if written <= erased { "before" } else { "after" }
                            ),
                        }
                    }
                    "hidden" => {
                        // The card's page stops. It writes every 20 ms: three
                        // looks 40 ms apart that find the same value say so.
                        let written = |view: &tauri::Webview| {
                            store_cookies(view)
                                .into_iter()
                                .find(|(name, _)| name == "probe")
                                .and_then(|(_, value)| value.parse::<f64>().ok())
                        };
                        let (mut last, mut same) = (written(&view), 0);
                        while same < 3 {
                            std::thread::sleep(Duration::from_millis(40));
                            let now = written(&view);
                            if now == last {
                                same += 1;
                            } else {
                                (last, same) = (now, 0);
                            }
                            assert!(
                                now_ms() - hidden < 2000.0 || same >= 3,
                                "the card's page was still writing two seconds after its window was closed: {now:?}, \
                                 hidden at {hidden:.0}"
                            );
                        }
                        let last = last.expect("the card had written before its Workbench was hidden");
                        view.close().unwrap();
                        self.on_main("drain_main_thread", |_| ());
                        if last <= hidden {
                            "; its page made no write after the hide".to_owned()
                        } else {
                            format!("; its page made its last write {:.0} ms after the hide", last - hidden)
                        }
                    }
                    _ => String::new(),
                };
                // The web view is closed: the app has released the store it
                // had, with the card's web view and its own.
                let released_after = self.the_retired_store_is_released(ending);
                if ending == "retired" {
                    self.the_next_workbench_finds_nothing();
                }
                // No sign of the card's page later than two seconds after the
                // hide; looked for a little later than that.
                let look_at = hidden + 2300.0;
                std::thread::sleep(Duration::from_millis((look_at - now_ms()).max(0.0) as u64));
                let sign = last_sign_of(ending).expect("the card said it was alive while it was up");
                assert!(
                    sign <= hidden + 2000.0,
                    "the card of a {ending} Workbench was still alive {:.0} ms after the hide",
                    sign - hidden
                );
                hides.push((ending, hidden));
                println!(
                    "vault window probe: a replacement Workbench with a disposable (not persistent) data store was \
                     {ending} with a card up; the card was closed{}{said}; the last sign of the card's page reached \
                     the probe's server {}; the app had released the data store, the web view and the card's web \
                     view {released_after:?} after the web view was closed{}",
                    if destroyed == Some(true) {
                        " and its page closed at once on the app's side"
                    } else {
                        " (WebKit does not say whether its page is closed)"
                    },
                    if sign <= hidden {
                        "before the hide".to_owned()
                    } else {
                        format!("{:.0} ms after the hide", sign - hidden)
                    },
                    if ending == "retired" {
                        "; the next web view had a different store, not persistent either, with no cookie and no \
                         local storage for the card's origin"
                    } else {
                        ""
                    }
                );
            }
            // And none of the three cards has shown itself since.
            for (ending, hidden) in hides {
                let sign = last_sign_of(ending).expect("the card said it was alive while it was up");
                assert!(
                    sign <= hidden + 2000.0,
                    "the card of a {ending} Workbench showed itself again {:.0} ms after the hide",
                    sign - hidden
                );
            }
            let first: &tauri::Webview = self.main.as_ref();
            first.show().unwrap();
            self.on_main("drain_main_thread", |_| ());
        }

        /// A retired Workbench's disposable data is destroyed as a whole: once
        /// its web view is closed, the app has released the store, the web
        /// view and its card's web view, and nothing holds them. (When
        /// WebKit's own storage process then drops what the store held is
        /// its behaviour, with no public way to look.)
        fn the_retired_store_is_released(&self, ending: &str) -> Duration {
            let started = Instant::now();
            loop {
                let left = self.on_main("left_of_the_retiring", |_| left_of_the_retiring());
                if left.is_empty() {
                    return started.elapsed();
                }
                assert!(
                    started.elapsed() < Duration::from_secs(10),
                    "a {ending} Workbench's web view was closed and these are still held: {left:?}"
                );
                std::thread::sleep(Duration::from_millis(50));
            }
        }

        /// The next Workbench gets a store of its own: the retired one is
        /// already released when this one exists, this one is not persistent
        /// either, and a page of the card's origin in it finds no cookie and
        /// nothing in local storage.
        fn the_next_workbench_finds_nothing(&mut self) {
            let next = self
                .main
                .as_ref()
                .window()
                .add_child(
                    tauri::webview::WebviewBuilder::new(
                        "replacement-next",
                        WebviewUrl::External(format!("http://localhost:{}/storage", self.port).parse().unwrap()),
                    )
                    .incognito(true)
                    .on_new_window(|_url, _features| NewWindowResponse::Deny),
                    tauri::LogicalPosition::new(0., 0.),
                    tauri::LogicalSize::new(4000., 4000.),
                )
                .unwrap();
            let storage = self.report("storage");
            assert!(
                storage["stored"].is_null() && storage["cookie"] == "",
                "the next Workbench's store holds what a retired one's card wrote: {storage}"
            );
            let (tx, rx) = mpsc::channel();
            next.with_webview(move |platform| {
                // SAFETY: Tauri hands out the live web view on the main thread.
                let persistent = unsafe {
                    let next = Retained::retain(platform.inner().cast::<WKWebView>()).expect("the next web view");
                    next.configuration().websiteDataStore().isPersistent()
                };
                let _ = tx.send((persistent, left_of_the_retiring()));
            })
            .unwrap();
            let (persistent, left) = rx.recv_timeout(Duration::from_secs(10)).expect("main thread answered");
            assert!(!persistent, "the next Workbench's data store is persistent");
            assert!(
                left.is_empty(),
                "the retired store is still held beside the next one: {left:?}"
            );
            next.close().unwrap();
            self.on_main("drain_main_thread", |_| ());
        }

        /// Erases everything in a web view's data store, as the shell does
        /// when it retires a Workbench, and waits until WebKit says it is done.
        /// Returns when that was, on the clock of `now_ms`.
        fn erase_the_store_of(&self, view: &tauri::Webview) -> f64 {
            let (tx, rx) = mpsc::channel();
            view.with_webview(move |platform| {
                let mtm = MainThreadMarker::new().expect("main thread");
                // SAFETY: Tauri hands out the live web view on the main thread.
                unsafe {
                    let view = Retained::retain(platform.inner().cast::<WKWebView>()).expect("the web view");
                    view.stopLoading();
                    let store = view.configuration().websiteDataStore();
                    let types = objc2_web_kit::WKWebsiteDataStore::allWebsiteDataTypes(mtm);
                    let since = objc2_foundation::NSDate::dateWithTimeIntervalSince1970(0.0);
                    let erased = block2::RcBlock::new(move || {
                        let _ = tx.send(now_ms());
                    });
                    store.removeDataOfTypes_modifiedSince_completionHandler(&types, &since, &erased);
                }
            })
            .unwrap();
            rx.recv_timeout(Duration::from_secs(20))
                .expect("the data store was erased")
        }

        /// Keeps a reference to the one card's web view for a later question,
        /// and says whether it has the data store of `opener` and whether that
        /// store is persistent. Also keeps weak
        /// references to that store and to both web views, which hold
        /// nothing, to ask later whether they are gone.
        fn keep_the_card_of(&self, opener: &tauri::Webview) -> (bool, bool) {
            let (tx, rx) = mpsc::channel();
            opener
                .with_webview(move |platform| {
                    let mtm = MainThreadMarker::new().expect("main thread");
                    // SAFETY: Tauri hands out the live web view on the main thread.
                    let shared = unsafe {
                        let opener = Retained::retain(platform.inner().cast::<WKWebView>()).expect("the opener");
                        let card = child_windows(mtm)
                            .iter()
                            .find_map(|window| child_view(window))
                            .and_then(|view| Retained::retain(Retained::as_ptr(&view) as *mut WKWebView))
                            .expect("the card's web view");
                        let shared = std::ptr::eq(
                            &*card.configuration().websiteDataStore(),
                            &*opener.configuration().websiteDataStore(),
                        );
                        RETIRING.set(Some(Retiring {
                            store: Weak::from_retained(&opener.configuration().websiteDataStore()),
                            workbench: Weak::from_retained(&opener),
                            card: Weak::from_retained(&card),
                        }));
                        KEPT_CARD.set(Some(card));
                        (shared, opener.configuration().websiteDataStore().isPersistent())
                    };
                    let _ = tx.send(shared);
                })
                .unwrap();
            rx.recv_timeout(Duration::from_secs(10)).expect("main thread answered")
        }

        fn activate(&self) {
            self.on_main("nsapp.activate", |mtm| {
                #[allow(deprecated)]
                NSApplication::sharedApplication(mtm).activateIgnoringOtherApps(true);
            });
        }

        /// The Workbench's top-level document gets the marker and the shell's
        /// script; the sandbox iframe inside it gets neither.
        fn open_workbench(&mut self) {
            self.main
                .navigate(format!("http://127.0.0.1:{}/workbench", self.port).parse().unwrap())
                .unwrap();
            let ready = self.report("workbench-ready");
            assert_eq!(ready["marker"], true, "{ready}");
            assert_eq!(ready["shell"], 1, "{ready}");
            assert_eq!(ready["handler"], "object", "{ready}");
            let frame = self.report("frame-ready");
            assert_eq!(frame["marker"], "undefined", "{frame}");
            assert_eq!(frame["shell"], "undefined", "{frame}");
            assert!(self.children().is_empty());
        }

        /// The Workbench reserves a blank window and writes into it, as any
        /// page of its origin could. The window exists but is not on screen,
        /// and the page's requests to the shell's URL schemes fail.
        fn reserve_and_draw(&mut self) {
            self.eval(
                r#"(async () => {
                    const child = probe.windows.reserved = window.open('about:blank', '_blank', 'popup,width=520,height=760');
                    child.document.write('<title>not the sandbox</title><h1 id="mark">drawn by the opener</h1><img src="tauri://localhost/x">');
                    const settle = (request) => request.then(() => 'loaded', () => 'failed');
                    probe.report({
                        case: 'reserved',
                        drawn: !!child.document.getElementById('mark'),
                        ipcFetch: await settle(child.fetch('ipc://localhost/probe', { method: 'POST', body: '{}' })),
                        tauriFetch: await settle(child.fetch('tauri://localhost/index.html')),
                        shell: typeof child.__PROBE_SHELL__,
                        handler: typeof (child.webkit && child.webkit.messageHandlers && child.webkit.messageHandlers.ipc),
                    });
                })()"#,
            );
            let reserved = self.report("reserved");
            assert_eq!(reserved["drawn"], true, "{reserved}");
            assert_eq!(reserved["ipcFetch"], "failed", "{reserved}");
            assert_eq!(reserved["tauriFetch"], "failed", "{reserved}");
            assert_eq!(reserved["shell"], "undefined", "{reserved}");
            assert_eq!(reserved["handler"], "undefined", "{reserved}");
            std::thread::sleep(Duration::from_millis(700));
            let hidden = self.children();
            assert_eq!(hidden.len(), 1, "{hidden:?}");
            assert!(!hidden[0].visible && !hidden[0].attached, "{hidden:?}");
            assert_eq!(hidden[0].title, format!("localhost:{}", self.port));
            assert_no_shell_state(&hidden[0]);
        }

        /// The window `probe.windows[name]`, whose sandbox document commits
        /// now, is closed by the shell without ever being on screen. `others`
        /// is how many windows are on screen meanwhile and stay.
        fn never_on_screen(&mut self, what: &str, name: &str, others: usize) {
            let started = Instant::now();
            loop {
                let children = self.children();
                assert_eq!(
                    children.iter().filter(|child| child.visible).count(),
                    others,
                    "{what} appeared: {children:?}"
                );
                if children.len() == others && started.elapsed() > Duration::from_millis(1500) {
                    break;
                }
                assert!(
                    started.elapsed() < Duration::from_secs(10),
                    "{what} was not closed: {children:?}"
                );
                std::thread::sleep(Duration::from_millis(40));
            }
            self.eval(&format!(
                "probe.report({{ case: 'refused', name: '{name}', closed: probe.windows['{name}'].closed }})"
            ));
            let refused = self.report("refused");
            assert_eq!(refused["closed"], true, "{what}: {refused}");
        }

        /// The Workbench asks for a window and is refused at once: `window.open`
        /// returns `null` and nothing was created, on screen or off.
        fn refused_at_open(&mut self, what: &str, address: &str) {
            self.eval(&format!(
                "probe.report({{ case: 'refused-at-open', none: window.open('{address}') === null }})"
            ));
            let refused = self.report("refused-at-open");
            assert_eq!(refused["none"], true, "{what} was not refused: {refused}");
            assert_eq!(self.child_windows(), 0, "{what} was created");
        }

        /// Makes the Finder the active app, as a user clicking its window would.
        /// This app's windows stay where they are. (`-[NSApplication deactivate]`
        /// alone leaves the app active when nothing else asks for the front.)
        /// Returns whether this app stopped being the active one.
        fn go_to_another_app(&self) -> bool {
            self.on_main("nsapp.activate_finder_and_deactivate", |mtm| {
                // SAFETY: Main thread; plain AppKit calls with constant arguments.
                unsafe {
                    let finder: Retained<objc2_foundation::NSArray> = objc2::msg_send![
                        objc2::class!(NSRunningApplication),
                        runningApplicationsWithBundleIdentifier: objc2_foundation::ns_string!("com.apple.finder")
                    ];
                    let finder = finder.firstObject().expect("the Finder is running");
                    // NSApplicationActivateAllWindows: an ordinary activation.
                    let _: bool = objc2::msg_send![&*finder, activateWithOptions: 1usize];
                }
                NSApplication::sharedApplication(mtm).deactivate();
            });
            let deadline = Instant::now() + Duration::from_millis(1500);
            while self.on_main("nsapp.is_active", |mtm| {
                NSApplication::sharedApplication(mtm).isActive()
            }) {
                if Instant::now() > deadline {
                    return false;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            true
        }

        fn hide_the_main_window(&self) {
            self.main.hide().unwrap();
            let deadline = Instant::now() + Duration::from_secs(5);
            while self.on_main_window("main_window.is_visible", |window, _| window.isVisible()) {
                assert!(Instant::now() < deadline, "the main window did not hide");
                std::thread::sleep(Duration::from_millis(50));
            }
        }

        /// No click and no key reaches a card the user has not had in front
        /// of them: for 0.75 s when it first appears, and for 2 s whenever
        /// they come back to it or the app comes forward.
        ///
        /// The card page arms itself half a second after it starts running, as
        /// the sandbox's Confirm does, and logs every click and key it gets.
        /// Clicks and keys are handed to the window the whole time,
        /// through this application's own event dispatch.
        fn a_card_takes_no_input_until_it_has_been_seen(&mut self) {
            let sandbox = format!("http://localhost:{}", self.port);
            let input = self.start_input();

            // First sight. The page runs, and arms, two seconds before it can
            // paint: when the card is displayed it would take a confirming
            // click at once, were the window to deliver one.
            self.eval(&format!("probe.windows.card = window.open('{sandbox}/card#slow')"));
            let mut before = now_ms();
            let displayed_after = loop {
                let children = self.children();
                if children.len() == 1 && children[0].shown() {
                    break before;
                }
                before = now_ms();
                assert!(self.child_windows() <= 1, "{children:?}");
                std::thread::sleep(Duration::from_millis(20));
            };
            let displayed_by = now_ms();
            self.arrived("style-released");
            std::thread::sleep(Duration::from_millis(2500));
            let log = self.card_log();
            assert!(
                log.armed_at < displayed_by,
                "the card was to be armed before it was displayed: {log:?}, displayed by {displayed_by}"
            );
            log.nothing_before("first sight", displayed_after + 750.0);
            log.something_after("first sight", displayed_after + 750.0);
            let shown = self.children();
            assert!(shown.len() == 1 && shown[0].shown(), "{shown:?}");
            if self.focus {
                assert!(shown[0].key, "a live card has the keyboard: {shown:?}");
            }

            // The main window, and the card with it, goes away and comes back
            // while the app stays where it is: two seconds from the return.
            let leaving = Leaving::At(self.order_the_main_window_out(&input));
            self.wait_children("the card to go with the main window", |children| {
                children.len() == 1 && !children[0].visible
            });
            std::thread::sleep(Duration::from_millis(500));
            let back = now_ms();
            self.main.show().unwrap();
            self.wait_children("the card to come back with the main window", |children| {
                children.len() == 1 && children[0].visible
            });
            std::thread::sleep(Duration::from_millis(3500));
            let log = self.card_log();
            input.nothing_handed_out_of_view_reached_the_page(
                "the card came back with the main window",
                &log,
                leaving,
                back,
            );
            log.something_after("the card came back with the main window", back + 2000.0);

            // Another window of the app covers the card completely and goes
            // away again: the same two seconds, from AppKit's own word on
            // whether the card can be seen.
            let cover = self.another_window_of_the_app("other");
            let card = self.children()[0].number;
            let leaving = Leaving::After(input.mark());
            self.on_main("cover_window.order_front", {
                let cover = cover.clone();
                move |mtm| {
                    let card = child_windows(mtm).into_iter().next().expect("the card");
                    let cover = ns_window(&cover);
                    cover.setFrame_display(card.frame(), true);
                    cover.orderFront(None);
                }
            });
            let deadline = Instant::now() + Duration::from_secs(4);
            let covered = loop {
                let children = self.children();
                if children[0].occluded {
                    break true;
                }
                if Instant::now() > deadline {
                    break false;
                }
                std::thread::sleep(Duration::from_millis(50));
            };
            if covered {
                std::thread::sleep(Duration::from_millis(500));
                let back = now_ms();
                cover.hide().unwrap();
                self.wait_children("the card to be uncovered", |children| !children[0].occluded);
                std::thread::sleep(Duration::from_millis(3500));
                let log = self.card_log();
                input.nothing_handed_out_of_view_reached_the_page("the card was uncovered", &log, leaving, back);
                log.something_after("the card was uncovered", back + 2000.0);
                println!("vault window probe: input after the card was fully covered and uncovered checked");
            } else {
                cover.hide().unwrap();
                std::thread::sleep(Duration::from_millis(2500));
                println!(
                    "vault window probe: AppKit did not report the covered card as hidden; full covering not checked"
                );
            }
            assert_eq!(self.children()[0].number, card);

            if self.focus {
                // The user goes to another app and returns.
                let leaving = Leaving::After(input.mark());
                if self.go_to_another_app() {
                    std::thread::sleep(Duration::from_millis(500));
                    let back = now_ms();
                    self.activate();
                    self.wait_until_active();
                    std::thread::sleep(Duration::from_millis(3500));
                    let log = self.card_log();
                    input.nothing_handed_out_of_view_reached_the_page(
                        "the user returned from another app",
                        &log,
                        leaving,
                        back,
                    );
                    log.something_after("the user returned from another app", back + 2000.0);
                    println!("vault window probe: input after returning from another app checked");
                } else {
                    println!(
                        "vault window probe: the system kept this app in front; returning from another app not checked"
                    );
                }

                // The app is hidden and comes forward again.
                let leaving = Leaving::After(input.mark());
                self.hide_the_app();
                std::thread::sleep(Duration::from_millis(500));
                let back = now_ms();
                self.activate();
                self.wait_until_active();
                std::thread::sleep(Duration::from_millis(3500));
                let log = self.card_log();
                input.nothing_handed_out_of_view_reached_the_page("the app came forward again", &log, leaving, back);
                log.something_after("the app came forward again", back + 2000.0);
            }
            let commands = self.card_log().commands.len();
            println!("vault window probe: {commands} command-key events reached the live card");

            // The Workbench's own web view is hidden while its page keeps
            // running, as under the app's account screen. Its card is closed,
            // it is refused another when it asks, and when it is shown again a
            // card is not live for two seconds.
            let workbench: &tauri::Webview = self.main.as_ref();
            workbench.hide().unwrap();
            self.wait_children("the card of a hidden Workbench to close", |children| {
                children.is_empty()
            });
            // The hidden Workbench page says how long its handle took to
            // turn `closed`.
            let hidden = self.opener_sees_closed("opener-hidden", "probe.windows.card", OPENER_SEES_CLOSED_MS);
            assert_eq!(hidden["closed"], true, "{hidden}");
            println!(
                "vault window probe: a hidden Workbench saw its card closed {} ms after it asked",
                hidden["after"]
            );
            self.refused_at_open(
                "a sandbox window asked for by a hidden Workbench",
                &format!("{sandbox}/quiet"),
            );
            self.refused_at_open("a reserved window asked for by a hidden Workbench", "about:blank");
            let back = now_ms();
            let workbench: &tauri::Webview = self.main.as_ref();
            workbench.show().unwrap();
            self.a_card_asked_for_on_arrival("the Workbench's web view was shown again", back);

            // Another web view of the main window is shown in front of the
            // Workbench, which is not hidden: the Workbench is covered all the
            // same, and is refused a window when it asks.
            let in_front = self
                .main
                .as_ref()
                .window()
                .add_child(
                    tauri::webview::WebviewBuilder::new(
                        "in-front",
                        WebviewUrl::External("about:blank".parse().unwrap()),
                    )
                    .incognito(true),
                    tauri::LogicalPosition::new(0., 0.),
                    tauri::LogicalSize::new(4000., 4000.),
                )
                .unwrap();
            self.on_main("drain_main_thread", |_| ());
            self.refused_at_open(
                "a sandbox window asked for by a covered Workbench",
                &format!("{sandbox}/quiet"),
            );

            // The web view in front is moved aside, which nothing announces:
            // the Workbench is in place again and reserves a window. Then the
            // web view is moved back over it, which nothing announces either,
            // so the reserved window is still there when the sandbox document
            // commits. The Workbench is read again there, and the window is
            // closed without ever being on screen.
            in_front.set_position(tauri::LogicalPosition::new(20000., 0.)).unwrap();
            self.on_main("drain_main_thread", |_| ());
            self.eval("probe.windows.covered = window.open('about:blank')");
            self.wait_children("a window reserved by an uncovered Workbench", |children| {
                children.len() == 1
            });
            in_front.set_position(tauri::LogicalPosition::new(0., 0.)).unwrap();
            self.on_main("drain_main_thread", |_| ());
            assert_eq!(
                self.child_windows(),
                1,
                "moving a web view is not announced, so the reserved window stays until its commit"
            );
            self.eval(&format!("probe.windows.covered.location.replace('{sandbox}/quiet')"));
            self.never_on_screen(
                "a sandbox window whose Workbench was covered before the commit",
                "covered",
                0,
            );
            // Uncovered, the user has arrived.
            let back = now_ms();
            in_front.close().unwrap();
            self.on_main("drain_main_thread", |_| ());
            self.a_card_asked_for_on_arrival("the web view in front of the Workbench was removed", back);

            // The main window comes back and a card is asked for at once: it
            // is displayed at once, and takes input two seconds after the
            // main window came back, not 0.75 s after it appeared.
            self.hide_the_main_window();
            std::thread::sleep(Duration::from_millis(300));
            let back = now_ms();
            self.main.show().unwrap();
            self.a_card_asked_for_on_arrival("the main window came back", back);

            if self.focus {
                // The same when the app itself comes forward.
                self.hide_the_app();
                let forward = now_ms();
                self.activate();
                self.wait_until_active();
                self.a_card_asked_for_on_arrival("the app came forward", forward);
            }
            input.stop();

            // A card is displayed in front of the app's other windows and with
            // the keyboard, and nothing moves or changes hands when it starts
            // to take input.
            cover.show().unwrap();
            self.on_main("cover_window.make_key_and_order_front", {
                let cover = cover.clone();
                move |_| ns_window(&cover).makeKeyAndOrderFront(None)
            });
            let in_front = self.windows_front_to_back();
            self.eval(&format!("probe.windows.card = window.open('{sandbox}/card')"));
            let shown = self.wait_children("a card with another window in front", |children| {
                children.len() == 1 && children[0].shown()
            });
            let (order, key) = (self.windows_front_to_back(), self.key_window());
            assert_ne!(in_front.first(), Some(&shown[0].number));
            assert_eq!(
                order.first(),
                Some(&shown[0].number),
                "the displayed card is not the app's frontmost window: {order:?}"
            );
            if self.focus {
                assert_eq!(
                    key,
                    Some(shown[0].number),
                    "the displayed card does not have the keyboard"
                );
            }
            std::thread::sleep(Duration::from_millis(1500));
            assert_eq!(
                (self.windows_front_to_back(), self.key_window()),
                (order, key),
                "windows moved or the keyboard changed hands when the card began to take input"
            );
            self.eval("probe.windows.card.close()");
            self.wait_children("the card to close", |children| children.is_empty());
            cover.destroy().unwrap();
        }

        /// A click or key is judged at the time it was made, not at the time
        /// the window is handed it: an event waits while the main thread is
        /// busy, and that wait must not count as time the user had the card.
        /// The probe hands the window events dated as it chooses.
        fn an_event_is_judged_at_the_time_it_was_made(&mut self) {
            self.eval(&format!(
                "probe.windows.card = window.open('http://localhost:{}/card')",
                self.port
            ));
            self.wait_children("a card", |children| children.len() == 1 && children[0].shown());
            // Read after the card was found displayed: no earlier than that.
            let displayed = self.on_main("uptime", |_| uptime());
            // Dated an hour ahead and handed over at once, inside the
            // interval: a timestamp never makes an event later than now.
            self.hand_the_card_input(Some(displayed + 3600.0));
            // Well past both intervals: 0.75 s in view, and 2 s after the
            // window was asked for.
            std::thread::sleep(Duration::from_millis(3000));
            // Handed over now, but made a tenth of a second after the card
            // appeared; made before it appeared; and dated zero.
            self.hand_the_card_input(Some(displayed + 0.1));
            self.hand_the_card_input(Some(displayed - 1.0));
            self.hand_the_card_input(Some(0.0));
            std::thread::sleep(Duration::from_millis(300));
            let log = self.card_log();
            assert_eq!(
                log.received().count(),
                0,
                "the card took input that was made before it could take any: {log:?}"
            );
            // Made now: taken, so the above did not pass by nothing arriving.
            self.hand_the_card_input(None);
            std::thread::sleep(Duration::from_millis(300));
            let log = self.card_log();
            assert!(
                !log.clicks.is_empty(),
                "no click made now reached the live card: {log:?}"
            );
            if self.focus {
                assert!(
                    !log.keys.is_empty() && !log.commands.is_empty(),
                    "no key made now reached the live card: {log:?}"
                );
            }
            self.eval("probe.windows.card.close()");
            self.wait_children("the card to close", |children| children.is_empty());
            println!(
                "vault window probe: a click, a key and a command key made before the card was live and handed \
                 to it afterwards were dropped (dated 0.1 s after it appeared, before it appeared, at zero, and \
                 an hour ahead while it was not yet live); made now, they were taken"
            );
        }

        /// One click, one key and one Command key for the card on
        /// screen, dated `dated` on the uptime clock, or now.
        fn hand_the_card_input(&self, dated: Option<f64>) {
            self.on_main("deliver_input_to_card", move |mtm| {
                let card = child_windows(mtm)
                    .into_iter()
                    .find(|window| window.isVisible())
                    .expect("the card is on screen");
                deliver_input(mtm, &card, dated, 0);
            });
        }

        /// A passkey ceremony needs the keyboard in the sandbox document. AppKit
        /// says the window is key at once; WebKit tells the page's process a
        /// moment later, so the page is asked until it says it has focus. A
        /// displayed, key window whose document never gets it fails.
        fn the_key_windows_document_has_the_keyboard(&mut self, name: &str) {
            let started = Instant::now();
            let mut asked = 0usize;
            loop {
                self.eval(&format!("probe.windows['{name}'].postMessage('focus', '*')"));
                let focus = self.report("child-focus");
                asked += 1;
                if focus["focused"] == true {
                    break;
                }
                let children = self.children();
                assert!(
                    started.elapsed() < Duration::from_secs(10),
                    "a displayed window with the keyboard has a document without it, asked {asked} times in {:?}: \
                     {focus}, {children:?}\n{}",
                    started.elapsed(),
                    trace::seen()
                );
                std::thread::sleep(Duration::from_millis(50));
            }
            let children = self.children();
            assert!(children.len() == 1 && children[0].key, "{children:?}");
            if asked > 1 {
                println!(
                    "vault window probe: the document of the shown window had the keyboard {:?} after its window \
                     did, at the {asked}th asking",
                    started.elapsed()
                );
            }
        }

        /// A card asked for right after the user arrived (`arrived` is taken
        /// before the arrival) is displayed at once and takes input no sooner
        /// than two seconds after the arrival.
        fn a_card_asked_for_on_arrival(&mut self, what: &str, arrived: f64) {
            self.eval(&format!(
                "probe.windows.card = window.open('http://localhost:{}/card')",
                self.port
            ));
            self.wait_children("the card asked for on arrival", |children| {
                children.len() == 1 && children[0].shown()
            });
            let displayed = now_ms();
            // "At once" is about the shell: it must not hold a card back until
            // the user has been there for the interval. On hosted runners
            // WebKit has blocked the app's main thread for about five seconds
            // while a web view or its process was being set up; time in which
            // the main thread answered nothing is recorded, said, and not
            // counted. A card held back with no such time recorded fails.
            // The main thread answers in the order it was asked, and a
            // question is put to it within 50 ms of the last answer, so one
            // more turn of it here is behind the answer to any question that
            // waited through a blocked stretch before the card was displayed.
            self.on_main("drain_main_thread", |_| ());
            let unanswered = trace::unanswered_between(arrived, displayed);
            if unanswered > 0.0 {
                println!(
                    "vault window probe: {what}: the card was displayed {:.0} ms after the arrival; for {unanswered:.0} \
                     ms of them the app's main thread did not answer, which is not counted as holding it back",
                    displayed - arrived
                );
            }
            assert!(
                displayed - unanswered < arrived + 1500.0,
                "{what}: the card was held back {:.0} ms ({unanswered:.0} ms of them the app's main thread did not \
                 answer)\n{}",
                displayed - arrived,
                trace::seen()
            );
            std::thread::sleep(Duration::from_millis(3500));
            let log = self.card_log();
            log.nothing_before(what, arrived + 2000.0);
            log.something_after(what, arrived + 2000.0);
            self.eval("probe.windows.card.close()");
            self.wait_children("the card to close", |children| children.is_empty());
        }

        /// Hides the app, as Command-H does; returns when it had left the front.
        fn hide_the_app(&self) -> f64 {
            self.on_main("nsapp.hide", |mtm| NSApplication::sharedApplication(mtm).hide(None));
            let deadline = Instant::now() + Duration::from_secs(10);
            while self.on_main("nsapp.is_active", |mtm| {
                NSApplication::sharedApplication(mtm).isActive()
            }) {
                assert!(Instant::now() < deadline, "the app did not leave the front");
                std::thread::sleep(Duration::from_millis(50));
            }
            now_ms()
        }

        /// A plain second window of this app, as a native app window is.
        fn another_window_of_the_app(&self, label: &str) -> WebviewWindow {
            WebviewWindowBuilder::new(&self.app, label, WebviewUrl::External("about:blank".parse().unwrap()))
                .title("another window")
                .visible(false)
                .incognito(true)
                .build()
                .unwrap()
        }

        /// The numbers of this app's windows that are on screen, front to back.
        fn windows_front_to_back(&self) -> Vec<isize> {
            self.on_main("nsapp.ordered_windows", |mtm| {
                let app = NSApplication::sharedApplication(mtm);
                // SAFETY: Main thread; AppKit's list of this app's windows.
                let windows: Retained<objc2_foundation::NSArray<NSWindow>> =
                    unsafe { objc2::msg_send![&*app, orderedWindows] };
                windows
                    .iter()
                    .filter(|window| window.isVisible())
                    .map(|window| window.windowNumber())
                    .collect()
            })
        }

        fn key_window(&self) -> Option<isize> {
            self.on_main("nsapp.key_window", |mtm| {
                NSApplication::sharedApplication(mtm)
                    .keyWindow()
                    .map(|window| window.windowNumber())
            })
        }

        fn wait_until_active(&self) {
            let deadline = Instant::now() + Duration::from_secs(10);
            while !self.on_main("nsapp.is_active", |mtm| {
                NSApplication::sharedApplication(mtm).isActive()
            }) {
                assert!(Instant::now() < deadline, "the app did not come forward");
                std::thread::sleep(Duration::from_millis(50));
            }
        }

        /// What the card page has received so far, on the page's own clock,
        /// which is this machine's.
        fn card_log(&mut self) -> CardLog {
            self.eval("probe.windows.card.postMessage('log', '*')");
            let log = self.report("card-log");
            // Each entry: when the page got it, and the two things that name
            // it (a click's place; a key's character and physical key).
            let entries = |key: &str, kind: Kind| -> Vec<Receipt> {
                log[key]
                    .as_array()
                    .expect("a list of entries")
                    .iter()
                    .map(|entry| Receipt {
                        kind,
                        at: entry[0].as_f64().expect("a time"),
                        named: (entry[1].clone(), entry[2].clone()),
                    })
                    .collect()
            };
            let receipts: Vec<Receipt> = [
                entries("clicks", Kind::Click),
                entries("keys", Kind::Key),
                entries("commands", Kind::Command),
            ]
            .concat();
            let times = |kind: Kind| -> Vec<f64> {
                receipts
                    .iter()
                    .filter(|receipt| receipt.kind == kind)
                    .map(|receipt| receipt.at)
                    .collect()
            };
            CardLog {
                armed_at: log["armedAt"].as_f64().expect("the card armed itself"),
                clicks: times(Kind::Click),
                keys: times(Kind::Key),
                commands: times(Kind::Command),
                receipts,
            }
        }

        /// Hands the child window a click on its content, a key and a Command
        /// key every 30 ms, until stopped, whether or not the window is on
        /// screen: a card that has gone away with the main window is still
        /// handed them, which is how the probe knows the shell drops them
        /// there. The events are made for the probe's own window and handed to
        /// its own application object or to the window, the way AppKit hands
        /// on what the system sends it; nothing is posted to the system.
        ///
        /// Each turn has a number, and its three events carry it to the page
        /// (see `named`). The turn is recorded on the main thread as it hands
        /// them over, with what the windows read at that moment, so a case can
        /// tell an event handed while the card was in front of the user from
        /// one handed after it had left, whenever the page got round to it.
        fn start_input(&self) -> InputStream {
            use std::sync::atomic::Ordering;
            let shared = std::sync::Arc::new(Handed::default());
            let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
            let stopped = stop.clone();
            let app = self.app.clone();
            let handed = shared.clone();
            let main = self.main.clone();
            let thread = std::thread::spawn(move || {
                while !stopped.load(Ordering::SeqCst) {
                    let (handed, main) = (handed.clone(), main.clone());
                    let _ = app.run_on_main_thread(move || {
                        let mtm = MainThreadMarker::new().expect("main thread");
                        let turn = handed.next.fetch_add(1, Ordering::SeqCst);
                        // The one on screen, if one is; otherwise whichever
                        // there is.
                        let windows = child_windows(mtm);
                        let card = windows
                            .iter()
                            .find(|window| window.isVisible())
                            .or(windows.first())
                            .cloned();
                        handed.turns.lock().expect("the turns").push(Turn {
                            number: turn,
                            at: now_ms(),
                            handed: card.is_some(),
                            card_on_screen: card.as_ref().is_some_and(|card| card.isVisible()),
                            // The main window may be gone at the very end.
                            main_window_visible: main.ns_window().is_ok() && ns_window(&main).isVisible(),
                            card_visible_to_appkit: card.as_ref().is_some_and(|card| {
                                card.occlusionState()
                                    .contains(objc2_app_kit::NSWindowOcclusionState::Visible)
                            }),
                            app_active: NSApplication::sharedApplication(mtm).isActive(),
                        });
                        if let Some(card) = card {
                            deliver_input(mtm, &card, None, turn);
                        }
                    });
                    std::thread::sleep(Duration::from_millis(30));
                }
            });
            InputStream {
                stop,
                thread,
                handed: shared,
            }
        }

        /// Orders the main window out in one turn of the main thread, as the
        /// shell's hiding it does, and returns the number of the first turn of
        /// the input stream after that one.
        fn order_the_main_window_out(&self, input: &InputStream) -> u64 {
            let (main, handed) = (self.main.clone(), input.handed.clone());
            self.on_main("main_window.order_out", move |_| {
                ns_window(&main).orderOut(None);
                handed.next.load(std::sync::atomic::Ordering::SeqCst)
            })
        }

        /// A sandbox address that redirects elsewhere never shows anything, and
        /// the unanswered window is closed at the deadline.
        fn a_redirect_never_shows(&mut self) {
            self.the_opener_poll_reads_what_it_sees();
            self.eval(&format!(
                r#"probe.windows.redirect = window.open('http://localhost:{}/redirect');
                   probe.report({{ case: 'redirect-asked', given: !!probe.windows.redirect }})"#,
                self.port
            ));
            let asked = self.report("redirect-asked");
            assert_eq!(asked["given"], true, "{asked}");
            // A refused navigation does not close the window: once the server
            // has answered with the redirect and the page has had a turn
            // since, the window is still there, hidden, and its opener does
            // not see it closed. (The deadline is far off.)
            self.report("redirect-served");
            self.eval("probe.report({ case: 'redirect-refused', closed: probe.windows.redirect.closed })");
            let refused = self.report("redirect-refused");
            assert_eq!(refused["closed"], false, "{refused}");
            let pending = self.children();
            assert!(pending.len() == 1 && !pending[0].visible, "{pending:?}");
            // The rule: it is never on screen, and it is gone by the deadline.
            // How long it stays before that is not promised; a window that
            // goes early has only gone sooner.
            self.gone_by_the_deadline("a window whose address redirected elsewhere");
            let redirect = self.opener_sees_closed("redirect-closed", "probe.windows.redirect", OPENER_SEES_CLOSED_MS);
            assert_eq!(redirect["closed"], true, "{redirect}");
            println!(
                "vault window probe: the redirected window's native window was gone by the deadline; its opener first \
                 read closed={} and read closed={} after {} ms ({} reads)",
                redirect["first"], redirect["closed"], redirect["after"], redirect["reads"]
            );
        }

        /// The page's own view of a window it opened: it holds the handle
        /// `handle` (a page expression, read once) and reads that handle's
        /// `closed` until it is true or `limit_ms` have passed on a monotonic
        /// clock, then reports `case` with the first and last values read,
        /// how many reads it made and when the last one was.
        fn opener_sees_closed(&mut self, case: &str, handle: &str, limit_ms: u64) -> Value {
            self.eval(&format!(
                r#"(async () => {{
                    const handle = {handle};
                    const start = performance.now();
                    const first = handle.closed;
                    let closed = first;
                    let reads = 1;
                    while (!closed && performance.now() - start < {limit_ms}) {{
                        await new Promise((resolve) => setTimeout(resolve, 50));
                        closed = handle.closed;
                        reads += 1;
                    }}
                    probe.report({{ case: '{case}', first, closed, reads, after: Math.round(performance.now() - start) }});
                }})()"#
            ));
            self.report(case)
        }

        /// The poll above, on handles whose answer is known: one that never
        /// closes is reported open, and only once its limit has passed; one
        /// that closes 200 ms into the poll is reported closed then, not at
        /// the limit.
        fn the_opener_poll_reads_what_it_sees(&mut self) {
            self.eval(
                r#"probe.windows.never = { closed: false };
                   probe.windows.later = { get closed() {
                       this.first ??= performance.now();
                       return performance.now() - this.first >= 200;
                   } };"#,
            );
            let never = self.opener_sees_closed("poll-never", "probe.windows.never", 300);
            assert!(
                never["first"].as_bool() == Some(false)
                    && never["closed"].as_bool() == Some(false)
                    && never["reads"].as_u64().is_some_and(|reads| reads >= 2)
                    && never["after"].as_f64().is_some_and(|after| after >= 300.0),
                "{never}"
            );
            let later = self.opener_sees_closed("poll-later", "probe.windows.later", OPENER_SEES_CLOSED_MS);
            assert!(
                later["first"].as_bool() == Some(false)
                    && later["closed"].as_bool() == Some(true)
                    && later["after"]
                        .as_f64()
                        .is_some_and(|after| (200.0..OPENER_SEES_CLOSED_MS as f64).contains(&after)),
                "{later}"
            );
        }

        /// Every other request for a window still reaches the shell's handler,
        /// which hands web links to the browser and drops the rest.
        fn other_requests_keep_their_handler(&mut self) {
            let workbench = format!("http://127.0.0.1:{}", self.port);
            self.eval(&format!(
                r#"probe.report({{ case: 'others', opened: [
                    'https://example.com/docs', '{workbench}/show/page', 'https://sandbox.avibe.bot/',
                    'https://localhost:{port}/window', 'http://localhost:1/window', 'about:blank#reserved',
                ].map((url) => !!window.open(url)) }})"#,
                port = self.port
            ));
            let others = self.report("others");
            assert_eq!(
                others["opened"],
                json!([false, false, false, false, false, false]),
                "{others}"
            );
            let handed: Vec<String> = self.browser.try_iter().collect();
            assert_eq!(
                handed[..5],
                [
                    "https://example.com/docs".to_owned(),
                    format!("{workbench}/show/page"),
                    "https://sandbox.avibe.bot/".to_owned(),
                    format!("https://localhost:{}/window", self.port),
                    "http://localhost:1/window".to_owned(),
                ]
            );
            // Only the exact blank page is a reservation. WebKit reports this
            // one with its fragment escaped.
            assert!(
                handed.len() == 6 && handed[5].starts_with("about:blank") && handed[5] != "about:blank",
                "{handed:?}"
            );
            assert!(self.children().is_empty());
        }

        /// Windows are reserved while another window of the app is being taken
        /// down. Every web view the shell builds announces its leaving, the
        /// other window's too; that must close nothing of a Workbench that is
        /// in place. (On its first CI run the probe lost one reserved window
        /// right after such a window was destroyed, once, and nothing was
        /// recording by what.)
        ///
        /// Three windows are asked for 20, 35 and 50 ms after the script
        /// starts, and the other window is destroyed between 0 and 54 ms after
        /// it, later each round, so that its leaving falls before, between
        /// and after them. Where it fell is counted from the record and said.
        fn another_window_going_away_closes_nothing(&mut self, rounds: usize) {
            let (mut before, mut between, mut after, mut unseen) = (0usize, 0usize, 0usize, 0usize);
            let (mut round, mut stood_still) = (0usize, 0usize);
            while round < rounds {
                let other = self.another_window_of_the_app(&format!("other-{round}-{stood_still}"));
                if self.focus {
                    // As in the case that failed: shown, and key for a moment.
                    other.show().unwrap();
                    self.on_main("other_window.make_key_and_order_front", {
                        let other = other.clone();
                        move |_| ns_window(&other).makeKeyAndOrderFront(None)
                    });
                } else {
                    self.on_main("drain_main_thread", |_| ());
                }
                trace::round_begins();
                self.eval(
                    r#"(() => {
                        const kept = probe.windows.kept = [];
                        const open = () => {
                            kept.push(window.open('about:blank'));
                            if (kept.length < 3) return setTimeout(open, 15);
                            setTimeout(() => probe.report({
                                case: 'kept',
                                opened: kept.map((child) => !!child),
                                closed: kept.map((child) => !child || child.closed),
                            }), 150);
                        };
                        setTimeout(open, 20);
                    })()"#,
                );
                std::thread::sleep(Duration::from_millis(6 * (round % 10) as u64));
                other.destroy().unwrap();
                let kept = self.report("kept");
                let held = self.child_windows();
                let seen = trace::round_ends();
                if seen.stood_still(RESERVE_DEADLINE) {
                    // Not the rule under test: the round outlasted the
                    // deadline, and the deadline alone closed windows. It is
                    // said and the round is asked again.
                    stood_still += 1;
                    println!(
                        "vault window probe: the probe stood still for {:?} in a round, longer than the reserve \
                         deadline, which closed {} of its windows; the round is repeated",
                        seen.lasted,
                        seen.closed_from.len()
                    );
                    assert!(
                        stood_still <= 3,
                        "the probe stood still in four rounds: {seen:?}\n{}",
                        trace::seen()
                    );
                    self.eval("probe.windows.kept.forEach((child) => child && !child.closed && child.close())");
                    self.wait_children("the kept windows to close", |children| children.is_empty());
                    continue;
                }
                assert!(
                    kept["opened"] == json!([true, true, true])
                        && kept["closed"] == json!([false, false, false])
                        && held == 3
                        && seen.asked == 3
                        && seen.most_held == 3
                        && seen.closed_from.is_empty(),
                    "round {round}: a reserved window was lost while another window of the app went away: \
                     {kept}, {held} windows held, {seen:?}\n{}",
                    trace::seen()
                );
                // Where the other window's web view announced its leaving,
                // counted in windows asked for by then.
                match seen.announced_after.as_slice() {
                    [] => unseen += 1,
                    asked if asked.iter().any(|asked| (1..3).contains(asked)) => between += 1,
                    asked if asked.iter().all(|asked| *asked == 0) => before += 1,
                    _ => after += 1,
                }
                self.eval("probe.windows.kept.forEach((child) => child.close())");
                self.wait_children("the kept windows to close", |children| children.is_empty());
                round += 1;
            }
            println!(
                "vault window probe: three windows were reserved while another window of the app was destroyed, \
                 {rounds} times, and none was lost; its web view announced its leaving before the first was \
                 asked for {before} times, between the first and the last {between} times, after the last \
                 {after} times, and not during the round {unseen} times"
            );
        }

        /// The main webview's pages cannot hold more than a few hidden windows,
        /// and those do not outlive the deadline.
        fn reservations_are_bounded(&mut self) {
            // Nothing may close a reserved window while these are asked for,
            // and never more than four may exist. If the probe stands still
            // for longer than the deadline while they are asked for, the
            // deadline closes some: that is said, and they are asked for
            // again once those are gone.
            for attempt in 0.. {
                trace::round_begins();
                self.eval(
                    "probe.report({ case: 'many', opened: [0, 1, 2, 3, 4, 5].map(() => !!window.open('about:blank')) })",
                );
                let many = self.report("many");
                let round = trace::round_ends();
                if round.stood_still(RESERVE_DEADLINE) {
                    println!(
                        "vault window probe: the probe stood still for {:?} while six windows were asked for, \
                         longer than the reserve deadline, which closed {}; they are asked for again",
                        round.lasted,
                        round.closed_from.len()
                    );
                    assert!(
                        attempt < 3,
                        "the probe stood still four times: {round:?}\n{}",
                        trace::seen()
                    );
                    self.gone_by_the_deadline("the reserved windows");
                    continue;
                }
                assert!(
                    many["opened"] == json!([true, true, true, true, false, false])
                        && round.asked == 6
                        && round.most_held == 4
                        && round.closed_from.is_empty(),
                    "{many}, {round:?}\n{}",
                    trace::seen()
                );
                break;
            }
            let held = self.children();
            assert_eq!(held.len(), 4, "{held:?}");
            assert!(held.iter().all(|child| !child.visible), "{held:?}");
            self.gone_by_the_deadline("the reserved windows");
        }

        /// The sandbox windows there are now are never on screen and are all
        /// closed by the deadline.
        fn gone_by_the_deadline(&mut self, what: &str) {
            let started = Instant::now();
            loop {
                let children = self.children();
                assert!(
                    children.iter().all(|child| !child.visible),
                    "{what} came on screen: {children:?}"
                );
                if children.is_empty() {
                    return;
                }
                assert!(
                    started.elapsed() < RESERVE_DEADLINE + DEADLINE_SLACK,
                    "{what} outlived the deadline: {children:?}"
                );
                std::thread::sleep(Duration::from_millis(40));
            }
        }

        fn the_main_window_takes_its_children_along(&mut self) {
            self.main.destroy().unwrap();
            let deadline = Instant::now() + Duration::from_secs(15);
            while self.child_windows() > 0 {
                assert!(Instant::now() < deadline, "children outlived the main window");
                std::thread::sleep(Duration::from_millis(100));
            }
            assert!(
                self.backlog.iter().all(|report| report["case"] != "elsewhere"),
                "{:?}",
                self.backlog
            );
            assert!(self.reports.try_iter().all(|report| report["case"] != "elsewhere"));
        }

        /// Whether a report named `case` has arrived, without waiting for it.
        fn arrived(&mut self, case: &str) -> bool {
            self.backlog.extend(self.reports.try_iter());
            assert!(
                self.backlog.iter().all(|report| report["case"] != "elsewhere"),
                "a page outside the sandbox loaded"
            );
            match self.backlog.iter().position(|report| report["case"] == case) {
                Some(index) => {
                    self.backlog.remove(index);
                    true
                }
                None => false,
            }
        }

        /// The shell's own install on a build whose signature does not
        /// associate it with the sandbox: no marker, and the sandbox's windows
        /// go where every other window goes.
        fn run_without_the_signed_association(mut self) {
            self.main
                .navigate(format!("http://127.0.0.1:{}/workbench", self.port).parse().unwrap())
                .unwrap();
            let ready = self.report("workbench-ready");
            assert_eq!(ready["marker"], false, "{ready}");
            assert_eq!(ready["shell"], 1, "{ready}");
            self.eval(
                r#"probe.report({ case: 'shipping', opened: [
                    'about:blank', 'https://sandbox.avibe.bot/r/release/index.html#mode=authorize&id=1',
                ].map((url) => !!window.open(url)) })"#,
            );
            let opened = self.report("shipping");
            assert_eq!(opened["opened"], json!([false, false]), "{opened}");
            let handed: Vec<String> = self.browser.try_iter().collect();
            assert_eq!(
                handed,
                [
                    "about:blank",
                    "https://sandbox.avibe.bot/r/release/index.html#mode=authorize&id=1"
                ]
            );
            assert_eq!(self.child_windows(), 0);
            println!("vault window probe: without the signed association there is no marker and no in-app window");
        }

        fn eval(&self, script: &str) {
            self.main.eval(script).unwrap();
        }

        /// The next report named `case`. A page that loaded outside the
        /// sandbox fails the probe wherever it shows up.
        fn report(&mut self, case: &str) -> Value {
            if let Some(index) = self.backlog.iter().position(|report| report["case"] == case) {
                return self.backlog.remove(index);
            }
            let deadline = Instant::now() + Duration::from_secs(20);
            loop {
                let wait = deadline.saturating_duration_since(Instant::now());
                let report = self
                    .reports
                    .recv_timeout(wait)
                    .unwrap_or_else(|_| panic!("no {case:?} report; unread: {:?}", self.backlog));
                assert_ne!(
                    report["case"], "elsewhere",
                    "a page outside the sandbox loaded: {report}"
                );
                if report["case"] == case {
                    return report;
                }
                self.backlog.push(report);
            }
        }

        #[track_caller]
        fn on_main<T: Send + 'static>(
            &self,
            operation: &'static str,
            work: impl FnOnce(MainThreadMarker) -> T + Send + 'static,
        ) -> T {
            let app = self.app.clone();
            crate::main_thread_diag::run_on_main_request(
                operation,
                crate::main_thread_diag::MAIN_THREAD_TIMEOUT,
                move |run| app.run_on_main_thread(move || run(())),
                move |()| work(MainThreadMarker::new().expect("main thread")),
                crate::main_thread_diag::capture_own_main_thread_stack,
                trace::try_seen,
            )
            .unwrap_or_else(|timeout| panic!("{timeout}"))
        }

        #[track_caller]
        fn on_main_window<T: Send + 'static>(
            &self,
            operation: &'static str,
            work: impl FnOnce(&NSWindow, &WKWebView) -> T + Send + 'static,
        ) -> T {
            let main = self.main.clone();
            crate::main_thread_diag::run_on_main_request(
                operation,
                crate::main_thread_diag::MAIN_THREAD_TIMEOUT,
                move |run| main.with_webview(run),
                move |platform| {
                    // SAFETY: Tauri hands out the live objects on the main thread.
                    let (window, webview) = unsafe {
                        (
                            Retained::retain(platform.ns_window().cast::<NSWindow>()).expect("main NSWindow"),
                            Retained::retain(platform.inner().cast::<WKWebView>()).expect("main WKWebView"),
                        )
                    };
                    crate::main_thread_diag::record_main_window(window.windowNumber());
                    work(&window, &webview)
                },
                crate::main_thread_diag::capture_own_main_thread_stack,
                trace::try_seen,
            )
            .unwrap_or_else(|timeout| panic!("{timeout}"))
        }

        /// Every native window that holds a child webview.
        fn children(&self) -> Vec<Seen> {
            let seen: Vec<Seen> = self.on_main_window("children.inspect", |main_window, main_webview| {
                let mtm = MainThreadMarker::new().expect("main thread");
                // SAFETY: Main thread; every object is live for this closure.
                unsafe {
                    let main_configuration = main_webview.configuration();
                    let main_store = main_configuration.websiteDataStore();
                    let main_controller = main_configuration.userContentController();
                    let main_preferences = main_configuration.preferences();
                    NSApplication::sharedApplication(mtm)
                        .windows()
                        .iter()
                        .filter_map(|window| {
                            let view = child_view(&window)?;
                            let webview = Retained::retain(Retained::as_ptr(&view) as *mut WKWebView)?;
                            let configuration = webview.configuration();
                            let store = configuration.websiteDataStore();
                            let controller = configuration.userContentController();
                            let preferences = configuration.preferences();
                            let size = window.contentRectForFrameRect(window.frame()).size;
                            Some(Seen {
                                visible: window.isVisible(),
                                revealed: view.alphaValue() == 1.0,
                                passes_clicks: window.ignoresMouseEvents(),
                                occluded: !window
                                    .occlusionState()
                                    .contains(objc2_app_kit::NSWindowOcclusionState::Visible),
                                number: window.windowNumber(),
                                key: window.isKeyWindow(),
                                attached: window
                                    .parentWindow()
                                    .is_some_and(|parent| std::ptr::eq(&*parent, main_window)),
                                title: window.title().to_string(),
                                url: webview
                                    .URL()
                                    .and_then(|url| url.absoluteString())
                                    .map(|url| url.to_string())
                                    .unwrap_or_default(),
                                width: size.width,
                                height: size.height,
                                shares_store: std::ptr::eq(&*store, &*main_store),
                                persistent: store.isPersistent(),
                                own_controller: !std::ptr::eq(&*controller, &*main_controller),
                                scripts: controller.userScripts().len(),
                                own_preferences: !std::ptr::eq(&*preferences, &*main_preferences),
                                fullscreen: preferences.isElementFullscreenEnabled(),
                                inspectable: is_inspectable(&webview),
                            })
                        })
                        .collect()
                }
            });
            let numbers: Vec<isize> = seen.iter().map(|child| child.number).collect();
            crate::main_thread_diag::record_sandbox_windows(&numbers);
            seen
        }

        fn wait_children(&self, what: &str, done: impl Fn(&[Seen]) -> bool) -> Vec<Seen> {
            let deadline = Instant::now() + Duration::from_secs(15);
            loop {
                let children = self.children();
                if done(&children) {
                    return children;
                }
                assert!(Instant::now() < deadline, "timed out waiting for {what}: {children:?}");
                std::thread::sleep(Duration::from_millis(100));
            }
        }

        /// A grid of colours from the first child window that is on screen, as
        /// its own views draw it. `None` while no child is on screen.
        fn child_pixels(&self) -> Option<Vec<(u8, u8, u8)>> {
            self.on_main("child_window.pixels", |mtm| {
                let window = child_windows(mtm).into_iter().find(|window| window.isVisible())?;
                window_pixels(&window)
            })
        }

        fn close_child_as_the_user(&self) {
            self.on_main("child_window.perform_close", |mtm| {
                for window in child_windows(mtm) {
                    window.performClose(None);
                }
            });
        }

        /// Counted without the main window, which may be gone.
        fn child_windows(&self) -> usize {
            self.on_main("child_windows.len", |mtm| {
                let numbers: Vec<isize> = child_windows(mtm).iter().map(|window| window.windowNumber()).collect();
                crate::main_thread_diag::record_sandbox_windows(&numbers);
                numbers.len()
            })
        }
    }

    /// A record of what the app's web views announced, of every request for a
    /// window and of every sandbox window that closes, with the call stack of
    /// the close, kept by the probe alone. It wraps the three methods the
    /// module added to wry's web view class and the module's answer to a
    /// request, and listens for windows closing; the module is not changed
    /// for it. It is printed when the probe fails, so a window that is gone
    /// sooner than a case expects is explained by the failure itself, and it
    /// counts what the cases that reserve windows assert.
    mod trace {
        use std::{
            backtrace::Backtrace,
            cell::RefCell,
            collections::VecDeque,
            ptr::NonNull,
            sync::{
                atomic::{AtomicBool, AtomicUsize, Ordering},
                Mutex, OnceLock,
            },
            time::{Duration, Instant},
        };

        use objc2::{
            rc::{Retained, Weak},
            runtime::{AnyClass, AnyObject, Imp, Sel},
            sel, ClassType, MainThreadMarker,
        };
        use objc2_app_kit::{NSView, NSWindow, NSWindowWillCloseNotification};
        use objc2_foundation::{NSNotification, NSNotificationCenter};
        use objc2_web_kit::WKWebView;

        type Announce = unsafe extern "C-unwind" fn(&AnyObject, Sel);
        type Create = unsafe extern "C-unwind" fn(
            &AnyObject,
            Sel,
            &AnyObject,
            &AnyObject,
            &AnyObject,
            &AnyObject,
        ) -> *mut AnyObject;

        const KEPT: usize = 80;
        const NAMES: [&str; 3] = ["viewDidHide", "viewDidUnhide", "viewDidMoveToWindow"];
        static ANNOUNCE: [OnceLock<Imp>; 3] = [OnceLock::new(), OnceLock::new(), OnceLock::new()];
        static ANSWER: OnceLock<Imp> = OnceLock::new();
        static ARMED: AtomicBool = AtomicBool::new(false);
        /// The Workbench web view's address, to recognize it by.
        static WORKBENCH: AtomicUsize = AtomicUsize::new(0);
        thread_local! {
            static WORKBENCH_VIEW: RefCell<Option<Weak<WKWebView>>> = const { RefCell::new(None) };
        }
        static LINES: Mutex<VecDeque<(f64, String, Option<Backtrace>)>> = Mutex::new(VecDeque::new());
        static ROUND: Mutex<Option<Counting>> = Mutex::new(None);
        /// Stretches in which the app's main thread did not answer, as
        /// (from, until) on the clock of `now_ms`.
        static UNANSWERED: Mutex<Vec<(f64, f64)>> = Mutex::new(Vec::new());
        /// Shorter than this is an ordinary busy moment and is not recorded.
        const UNANSWERED_FROM: Duration = Duration::from_secs(1);

        /// Asks the app's main thread for an answer, one question at a time,
        /// for as long as the app runs, and records each stretch of a second
        /// or more in which none came. The question is a closure posted to
        /// the main thread; a thread that is blocked is not unblocked by it.
        pub fn watch_the_main_thread(app: tauri::AppHandle) {
            static WATCHING: AtomicBool = AtomicBool::new(false);
            if WATCHING.swap(true, Ordering::SeqCst) {
                return;
            }
            std::thread::spawn(move || loop {
                let (asked, asked_ms) = (Instant::now(), super::now_ms());
                let (tx, rx) = std::sync::mpsc::channel();
                // The stretch is recorded by the answer itself, on the main
                // thread: whatever is posted to the main thread after this
                // question finds it recorded.
                let posted = app.run_on_main_thread(move || {
                    let waited = asked.elapsed();
                    if waited >= UNANSWERED_FROM {
                        UNANSWERED
                            .lock()
                            .expect("the stretches")
                            .push((asked_ms, asked_ms + waited.as_secs_f64() * 1000.0));
                        note(
                            format!(
                                "the app's main thread did not answer for {} ms, until now",
                                waited.as_millis()
                            ),
                            None,
                        );
                    }
                    let _ = tx.send(());
                });
                if posted.is_err() || rx.recv().is_err() {
                    return;
                }
                std::thread::sleep(Duration::from_millis(50));
            });
        }

        /// How much of the time between two moments (on the clock of
        /// `now_ms`) the app's main thread did not answer, in milliseconds.
        /// A stretch is recorded when its question is answered; the caller
        /// first lets the main thread answer what was posted before.
        pub fn unanswered_between(from: f64, until: f64) -> f64 {
            UNANSWERED
                .lock()
                .expect("the stretches")
                .iter()
                .map(|(began, ended)| (ended.min(until) - began.max(from)).max(0.0))
                .sum()
        }

        struct Counting {
            began: Instant,
            asked: usize,
            most_held: usize,
            announced_after: Vec<usize>,
            closed: Vec<Backtrace>,
        }

        /// What was seen while one case asked for windows.
        #[derive(Debug)]
        pub struct Round {
            /// How long the round took.
            pub lasted: Duration,
            /// Requests for a new window that reached the app.
            pub asked: usize,
            /// The most sandbox windows that existed right after a request.
            pub most_held: usize,
            /// For each sandbox window that closed: the module's frames on the
            /// stack of the close, innermost first.
            pub closed_from: Vec<String>,
            /// For each announcement by a web view other than the Workbench's:
            /// how many windows had been asked for by then.
            pub announced_after: Vec<usize>,
        }

        impl Round {
            /// The probe stood still for longer than the reserve deadline, and
            /// every window that closed was closed by its deadline and by
            /// nothing else. Hosted runners have blocked the app's main thread
            /// for seconds inside WebKit while a web view was being created;
            /// a case that reserves windows says so instead of failing, and
            /// still fails on a close of any other origin.
            pub fn stood_still(&self, deadline: Duration) -> bool {
                !self.closed_from.is_empty()
                    && self.lasted >= deadline
                    && self
                        .closed_from
                        .iter()
                        .all(|from| from.starts_with("close <- open_child::{closure"))
            }
        }

        /// Starts counting.
        pub fn round_begins() {
            *ROUND.lock().expect("the round") = Some(Counting {
                began: Instant::now(),
                asked: 0,
                most_held: 0,
                announced_after: Vec::new(),
                closed: Vec::new(),
            });
            note("--- asking begins ---".to_owned(), None);
        }

        pub fn round_ends() -> Round {
            note("--- answered ---".to_owned(), None);
            let counted = ROUND.lock().expect("the round").take().expect("a round was begun");
            Round {
                lasted: counted.began.elapsed(),
                asked: counted.asked,
                most_held: counted.most_held,
                closed_from: counted.closed.iter().map(origin).collect(),
                announced_after: counted.announced_after,
            }
        }

        fn counting(count: impl FnOnce(&mut Counting)) {
            if let Some(round) = ROUND.lock().expect("the round").as_mut() {
                count(round);
            }
        }

        fn note(line: String, stack: Option<Backtrace>) {
            let mut lines = LINES.lock().expect("the record");
            if lines.len() == KEPT {
                lines.pop_front();
            }
            lines.push_back((super::now_ms(), line, stack));
        }

        /// The module's frames on a stack, innermost first, by their last
        /// names: `close <- open_child::{closure#5}::{closure#0}` is the
        /// reserve deadline.
        fn origin(stack: &Backtrace) -> String {
            stack
                .to_string()
                .lines()
                .map(str::trim)
                .filter_map(|frame| frame.split_once("macos_vault_window::"))
                .map(|(_, name)| name.to_owned())
                .take(3)
                .collect::<Vec<_>>()
                .join(" <- ")
        }

        fn format_lines(lines: &VecDeque<(f64, String, Option<Backtrace>)>) -> String {
            let mut before = None;
            lines
                .iter()
                .map(|(at, line, stack)| {
                    let since = before.replace(*at).map_or(0.0, |before: f64| at - before);
                    // No frame of the module: AppKit is closing the window
                    // itself, as when the user closes it; the module is told
                    // by its delegate after this.
                    let from = stack.as_ref().map_or(String::new(), |stack| match origin(stack) {
                        from if from.is_empty() => ", from AppKit (the window's own close, as by the user)".to_owned(),
                        from => format!(", from {from}"),
                    });
                    format!("  [{at:.0}, +{since:.0} ms] {line}{from}")
                })
                .collect::<Vec<_>>()
                .join("\n")
        }

        /// The record, oldest first, with the time since the entry before.
        pub fn seen() -> String {
            let lines = LINES.lock().expect("the record");
            format_lines(&lines)
        }

        /// Non-blocking snapshot for timeout diagnostics: never waits on `LINES.lock()`.
        pub fn try_seen() -> String {
            match LINES.try_lock() {
                Ok(lines) => format_lines(&lines),
                Err(std::sync::TryLockError::WouldBlock) => "unavailable (trace busy)".to_owned(),
                Err(std::sync::TryLockError::Poisoned(poisoned)) => format_lines(&poisoned.into_inner()),
            }
        }

        /// Bounded snapshot for process exit: retries `LINES.try_lock()` briefly to absorb
        /// ordinary transient contention, then reports unavailable without masking the panic.
        pub fn seen_at_exit() -> String {
            crate::main_thread_diag::try_read_with_budget(
                &LINES,
                crate::main_thread_diag::TRACE_EXIT_RETRY_BUDGET,
                format_lines,
            )
            .unwrap_or_else(|reason| reason.to_owned())
        }

        fn windows(mtm: MainThreadMarker) -> Vec<isize> {
            let numbers: Vec<isize> = super::child_windows(mtm)
                .iter()
                .map(|window| window.windowNumber())
                .collect();
            crate::main_thread_diag::record_sandbox_windows(&numbers);
            numbers
        }

        /// The three things the module reads about the Workbench's web view.
        fn workbench() -> String {
            let view = WORKBENCH_VIEW
                .try_with(|view| view.borrow().as_ref().and_then(Weak::load))
                .ok()
                .flatten();
            let Some(view) = view else {
                return "gone".to_owned();
            };
            let view: &WKWebView = &view;
            // SAFETY: Main thread; a view's superview lives while the view is in it.
            let in_front: Vec<String> = match unsafe { view.superview() } {
                None => vec!["no superview".to_owned()],
                Some(parent) => {
                    let mut after = false;
                    let mut found = Vec::new();
                    for sibling in parent.subviews().iter() {
                        if std::ptr::addr_eq(&*sibling as *const NSView, view as *const WKWebView) {
                            after = true;
                        } else if after {
                            let frame = sibling.frame();
                            let object: &AnyObject = sibling.as_ref();
                            found.push(format!(
                                "{}{} at {:.0},{:.0} {:.0}x{:.0}",
                                object.class().name().to_string_lossy(),
                                if sibling.isHidden() { " (hidden)" } else { "" },
                                frame.origin.x,
                                frame.origin.y,
                                frame.size.width,
                                frame.size.height
                            ));
                        }
                    }
                    found
                }
            };
            format!(
                "in a window: {}, hidden or in a hidden view: {}, views in front: {in_front:?}",
                view.window().is_some(),
                view.isHiddenOrHasHiddenAncestor()
            )
        }

        fn announced(which: usize, this: &AnyObject, selector: Sel) {
            // SAFETY: The implementation the module added for this selector,
            // which takes no argument and returns nothing.
            let original: Announce =
                unsafe { std::mem::transmute::<Imp, Announce>(*ANNOUNCE[which].get().expect("armed")) };
            let Some(mtm) = MainThreadMarker::new() else {
                // SAFETY: As above.
                return unsafe { original(this, selector) };
            };
            let before = windows(mtm);
            let is_workbench = std::ptr::from_ref(this) as usize == WORKBENCH.load(Ordering::SeqCst);
            let read = workbench();
            // SAFETY: As above.
            unsafe { original(this, selector) };
            let after = windows(mtm);
            if !is_workbench {
                counting(|round| round.announced_after.push(round.asked));
            }
            note(
                format!(
                    "{} on {}; the Workbench was {read}; sandbox windows {before:?} -> {after:?}",
                    NAMES[which],
                    if is_workbench {
                        "the Workbench"
                    } else {
                        "another web view"
                    }
                ),
                None,
            );
        }

        unsafe extern "C-unwind" fn did_hide(this: &AnyObject, selector: Sel) {
            announced(0, this, selector);
        }

        unsafe extern "C-unwind" fn did_unhide(this: &AnyObject, selector: Sel) {
            announced(1, this, selector);
        }

        unsafe extern "C-unwind" fn did_move(this: &AnyObject, selector: Sel) {
            announced(2, this, selector);
        }

        /// A page asked for a new window: the module's answer is passed on
        /// untouched, and the sandbox windows that exist right after it are
        /// counted.
        unsafe extern "C-unwind" fn asked_for_a_window(
            delegate: &AnyObject,
            selector: Sel,
            opener: &AnyObject,
            configuration: &AnyObject,
            action: &AnyObject,
            features: &AnyObject,
        ) -> *mut AnyObject {
            // SAFETY: The implementation this one replaced, for this selector,
            // called with the arguments WebKit passed.
            let given = unsafe {
                let answer = std::mem::transmute::<Imp, Create>(*ANSWER.get().expect("armed"));
                answer(delegate, selector, opener, configuration, action, features)
            };
            if let Some(mtm) = MainThreadMarker::new() {
                let held = windows(mtm);
                counting(|round| {
                    round.asked += 1;
                    round.most_held = round.most_held.max(held.len());
                });
                note(
                    format!(
                        "a window was asked for and {}; sandbox windows now {held:?}",
                        if given.is_null() { "refused" } else { "given" }
                    ),
                    None,
                );
            }
            given
        }

        /// Starts the record, once, for the Workbench's web view.
        pub fn arm(workbench: &WKWebView) {
            if ARMED.swap(true, Ordering::SeqCst) {
                return;
            }
            WORKBENCH.store(std::ptr::from_ref(workbench) as usize, Ordering::SeqCst);
            // SAFETY: Tauri hands out the live web view on the main thread.
            let held = unsafe { Retained::retain(std::ptr::from_ref(workbench).cast_mut()) };
            WORKBENCH_VIEW.with_borrow_mut(|view| *view = held.as_ref().map(Weak::from_retained));
            // wry's class: the direct subclass of `WKWebView`.
            let mut class: &'static AnyClass = workbench.class();
            while let Some(parent) = class.superclass() {
                if std::ptr::eq(parent, WKWebView::class()) {
                    break;
                }
                class = parent;
            }
            let wrappers: [(Sel, Announce); 3] = [
                (sel!(viewDidHide), did_hide),
                (sel!(viewDidUnhide), did_unhide),
                (sel!(viewDidMoveToWindow), did_move),
            ];
            let own = class.instance_methods();
            for (which, (selector, wrapper)) in wrappers.into_iter().enumerate() {
                // Only a method the class itself defines: one found on a
                // superclass belongs to every view in the process.
                if let Some(method) = own.iter().find(|method| method.name() == selector) {
                    // SAFETY: The wrapper has the method's own signature and
                    // calls what it replaces.
                    let original = unsafe { method.set_implementation(std::mem::transmute::<Announce, Imp>(wrapper)) };
                    let _ = ANNOUNCE[which].set(original);
                }
            }
            // The answer to a page's request for a window: the module put its
            // own in front of wry's on the UI delegate's class.
            // SAFETY: Main thread; the delegate is a live object.
            if let Some(delegate) = unsafe { workbench.UIDelegate() } {
                let delegate: &AnyObject = delegate.as_ref();
                let selector = sel!(webView:createWebViewWithConfiguration:forNavigationAction:windowFeatures:);
                let own = delegate.class().instance_methods();
                if let Some(method) = own.iter().find(|method| method.name() == selector) {
                    // SAFETY: As above.
                    let answer =
                        unsafe { method.set_implementation(std::mem::transmute::<Create, Imp>(asked_for_a_window)) };
                    let _ = ANSWER.set(answer);
                }
            }
            let closing = block2::RcBlock::new(|notification: NonNull<NSNotification>| {
                // SAFETY: AppKit posts this on the main thread with a live
                // notification whose object is the window.
                let notification = unsafe { notification.as_ref() };
                let Some(object) = notification.object() else {
                    return;
                };
                // SAFETY: The object of this notification is an `NSWindow`.
                let window: &NSWindow = unsafe { &*Retained::as_ptr(&object).cast::<NSWindow>() };
                if super::child_view(window).is_none() {
                    return;
                }
                // The frames are named only when the record is read.
                counting(|round| round.closed.push(Backtrace::force_capture()));
                note(
                    format!("sandbox window {} is closing", window.windowNumber()),
                    Some(Backtrace::force_capture()),
                );
            });
            // SAFETY: Main thread; the name is AppKit's. The observation is
            // kept for the life of the process.
            let observer = unsafe {
                NSNotificationCenter::defaultCenter().addObserverForName_object_queue_usingBlock(
                    Some(NSWindowWillCloseNotification),
                    None,
                    None,
                    &closing,
                )
            };
            std::mem::forget(observer);
        }
    }
    thread_local! {
        /// The card's web view the probe is asking about; main thread only.
        static KEPT_CARD: std::cell::RefCell<Option<Retained<WKWebView>>> = const { std::cell::RefCell::new(None) };
    }

    /// When the probe's server last heard from each card that says it is
    /// alive, by the card's name, on the clock of `now_ms`.
    static CARD_SIGNS: std::sync::Mutex<Vec<(String, f64)>> = std::sync::Mutex::new(Vec::new());

    fn last_sign_of(card: &str) -> Option<f64> {
        CARD_SIGNS
            .lock()
            .expect("the signs")
            .iter()
            .find(|(name, _)| name == card)
            .map(|(_, at)| *at)
    }

    struct Retiring {
        store: Weak<objc2_web_kit::WKWebsiteDataStore>,
        workbench: Weak<WKWebView>,
        card: Weak<WKWebView>,
    }

    thread_local! {
        /// The replacement Workbench being retired; main thread only.
        static RETIRING: std::cell::RefCell<Option<Retiring>> = const { std::cell::RefCell::new(None) };
    }

    /// What of the retiring Workbench is still held by anything: its data
    /// store, its web view, its card's web view.
    fn left_of_the_retiring() -> Vec<&'static str> {
        RETIRING.with_borrow(|retiring| {
            let Some(retiring) = retiring else {
                return Vec::new();
            };
            [
                ("its data store", retiring.store.load().is_some()),
                ("its web view", retiring.workbench.load().is_some()),
                ("its card's web view", retiring.card.load().is_some()),
            ]
            .into_iter()
            .filter_map(|(what, held)| held.then_some(what))
            .collect()
        })
    }

    /// The cookies in a web view's data store, by name and value.
    fn store_cookies(view: &tauri::Webview) -> Vec<(String, String)> {
        view.cookies()
            .expect("the store's cookies are read")
            .iter()
            .map(|cookie| (cookie.name().to_owned(), cookie.value().to_owned()))
            .collect()
    }

    /// Whether the kept card's page has been destroyed, as WebKit says it;
    /// `None` when WebKit has no word for it.
    fn kept_card_is_destroyed() -> Option<bool> {
        use objc2_foundation::NSObjectProtocol;
        let card = KEPT_CARD.take()?;
        // SAFETY: Main thread; the selector is checked to exist and returns a BOOL.
        unsafe {
            card.respondsToSelector(objc2::sel!(_isClosed))
                .then(|| objc2::msg_send![&*card, _isClosed])
        }
    }

    fn now_ms() -> f64 {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .expect("a clock after 1970")
            .as_secs_f64()
            * 1000.0
    }

    /// How an event the probe hands a card names itself to the page, so that
    /// what the page logs can be traced to the turn that handed it over. A
    /// click is named by its place in the page; a key by its character and by
    /// the physical key it claims to come from. Names repeat after 6400 turns
    /// for clicks, 676 for keys and 208 for Command keys: minutes and seconds,
    /// where the page is at most moments behind.
    mod named {
        /// The letters and the virtual key code of each on an ANSI keyboard.
        const KEYS: [(char, u16); 26] = [
            ('a', 0x00),
            ('b', 0x0B),
            ('c', 0x08),
            ('d', 0x02),
            ('e', 0x0E),
            ('f', 0x03),
            ('g', 0x05),
            ('h', 0x04),
            ('i', 0x22),
            ('j', 0x26),
            ('k', 0x28),
            ('l', 0x25),
            ('m', 0x2E),
            ('n', 0x2D),
            ('o', 0x1F),
            ('p', 0x23),
            ('q', 0x0C),
            ('r', 0x0F),
            ('s', 0x01),
            ('t', 0x11),
            ('u', 0x20),
            ('v', 0x09),
            ('w', 0x0D),
            ('x', 0x07),
            ('y', 0x10),
            ('z', 0x06),
        ];
        /// With Command: letters no menu of the app answers to.
        const WITH_COMMAND: [char; 8] = ['j', 'k', 'u', 'y', 'i', 'b', 'd', 'l'];
        /// Clicks land on a grid of 80 by 80 places, 4 points apart, inside
        /// the smallest window the shell makes.
        const PLACES: u64 = 80;

        fn place(index: u64) -> f64 {
            8.0 + 4.0 * index as f64
        }

        /// Where turn `turn` clicks, in the page's own coordinates.
        pub fn click(turn: u64) -> (f64, f64) {
            (place(turn % PLACES), place(turn / PLACES % PLACES))
        }

        /// The character and the key code of turn `turn`'s key.
        pub fn key(turn: u64) -> (char, u16) {
            (KEYS[(turn % 26) as usize].0, KEYS[(turn / 26 % 26) as usize].1)
        }

        /// The character and the key code of turn `turn`'s Command key.
        pub fn command(turn: u64) -> (char, u16) {
            (WITH_COMMAND[(turn % 8) as usize], KEYS[(turn / 8 % 26) as usize].1)
        }

        /// What the page calls the physical key with this key code.
        fn code(key_code: u16) -> String {
            let letter = KEYS
                .iter()
                .find(|(_, code)| *code == key_code)
                .expect("a letter's key")
                .0;
            format!("Key{}", letter.to_ascii_uppercase())
        }

        /// Whether what the page logged is what turn `turn` handed over.
        pub fn is(kind: super::Kind, turn: u64, named: &(serde_json::Value, serde_json::Value)) -> bool {
            match kind {
                super::Kind::Click => {
                    let (x, y) = click(turn);
                    let near = |logged: &serde_json::Value, place: f64| {
                        logged.as_f64().is_some_and(|logged| (logged - place).abs() < 1.5)
                    };
                    near(&named.0, x) && near(&named.1, y)
                }
                super::Kind::Key | super::Kind::Command => {
                    let (character, key_code) = if kind == super::Kind::Key {
                        key(turn)
                    } else {
                        command(turn)
                    };
                    named.0.as_str() == Some(character.to_string().as_str())
                        && named.1.as_str() == Some(code(key_code).as_str())
                }
            }
        }
    }

    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    enum Kind {
        Click,
        Key,
        Command,
    }

    /// One turn of the input stream, recorded on the main thread as it hands
    /// its events over (or finds no card on screen to hand them to).
    #[derive(Clone, Debug)]
    struct Turn {
        number: u64,
        /// On the clock of `now_ms`, just before the events are handed over.
        at: f64,
        /// There was a card, and it was handed the events.
        handed: bool,
        card_on_screen: bool,
        main_window_visible: bool,
        card_visible_to_appkit: bool,
        app_active: bool,
    }

    impl Turn {
        /// By what the probe read at that moment, the card was in front of
        /// the user. The shell reads the same three things, and more, in the
        /// same turn; where this is false it must drop the events.
        fn in_view(&self) -> bool {
            self.handed
                && self.card_on_screen
                && self.main_window_visible
                && self.card_visible_to_appkit
                && self.app_active
        }
    }

    #[derive(Default)]
    struct Handed {
        next: std::sync::atomic::AtomicU64,
        turns: std::sync::Mutex<Vec<Turn>>,
    }

    struct InputStream {
        stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
        thread: std::thread::JoinHandle<()>,
        handed: std::sync::Arc<Handed>,
    }

    /// Where a leaving begins.
    #[derive(Clone, Copy, Debug)]
    enum Leaving {
        /// At this turn exactly: the turn before it ordered the main window
        /// out.
        At(u64),
        /// At the first turn from this one on that finds the card out of
        /// view: the leaving is not the probe's own act (another app comes
        /// forward, AppKit hides the app).
        After(u64),
    }

    /// What became of the events around one leaving and return.
    #[derive(Debug)]
    struct Edge {
        /// Events handed after the card had left and before the return, and
        /// in the two seconds after the return.
        handed_while_away: usize,
        handed_after_the_return: usize,
        /// Turns while away at which the main window read visible.
        main_window_read_visible: usize,
        /// Events handed while the card was still in view that the page
        /// logged after it had left.
        logged_after_leaving: usize,
        /// The longest the page took to log an event after it was handed over.
        longest_lag_ms: f64,
        /// Events handed after the card had left and before it could take
        /// input again that reached the page. The rule says none.
        reached_the_page: Vec<String>,
    }

    impl InputStream {
        fn stop(self) {
            self.stop.store(true, std::sync::atomic::Ordering::SeqCst);
            self.thread.join().expect("the input thread ended");
        }

        /// The number the next turn will have. Taken before the user is made
        /// to leave: every turn from here on is looked at.
        fn mark(&self) -> u64 {
            self.handed.next.load(std::sync::atomic::Ordering::SeqCst)
        }

        /// Traces each thing the page logged to the turn that handed it over,
        /// and says what became of the events around a leaving and the return
        /// at `back`.
        ///
        /// The page logs an event when it gets round to it, which can be
        /// after the card has left the screen for an event the shell rightly
        /// took while the card was still there. So the question is not when
        /// the page logged an event but when it was handed over: from the
        /// leaving until two seconds after the return, nothing handed over
        /// may reach the page. Something the page logged that no turn handed
        /// over fails too.
        fn edge(&self, what: &str, log: &CardLog, leaving: Leaving, back: f64) -> Edge {
            let turns = self.handed.turns.lock().expect("the turns").clone();
            let left = match leaving {
                Leaving::At(turn) => turns.iter().find(|seen| seen.number >= turn),
                Leaving::After(turn) => turns.iter().find(|seen| seen.number >= turn && !seen.in_view()),
            }
            .unwrap_or_else(|| panic!("{what}: no turn of the input stream after the card left"));
            let away = |turn: &&Turn| turn.number >= left.number && turn.at < back;
            let mut edge = Edge {
                handed_while_away: 3 * turns.iter().filter(away).filter(|turn| turn.handed).count(),
                handed_after_the_return: 3 * turns
                    .iter()
                    .filter(|turn| turn.handed && turn.at >= back && turn.at < back + 2000.0)
                    .count(),
                main_window_read_visible: turns
                    .iter()
                    .filter(away)
                    .filter(|turn| turn.main_window_visible)
                    .count(),
                logged_after_leaving: 0,
                longest_lag_ms: 0.0,
                reached_the_page: Vec::new(),
            };
            for receipt in &log.receipts {
                // The page's clock is this machine's, in whole milliseconds.
                let turn = turns
                    .iter()
                    .rev()
                    .find(|turn| {
                        turn.handed
                            && turn.at <= receipt.at + 5.0
                            && named::is(receipt.kind, turn.number, &receipt.named)
                    })
                    .unwrap_or_else(|| {
                        panic!(
                            "{what}: the page logged a {:?} named {:?} that no turn of the probe handed over",
                            receipt.kind, receipt.named
                        )
                    });
                let lag = receipt.at - turn.at;
                edge.longest_lag_ms = edge.longest_lag_ms.max(lag);
                if turn.number < left.number {
                    if receipt.at > left.at {
                        edge.logged_after_leaving += 1;
                    }
                } else if turn.at < back + 2000.0 {
                    edge.reached_the_page.push(format!(
                        "a {:?} handed to the card {:.0} ms after it left and {:.0} ms before the earliest moment \
                         it could take input again (at hand-over: card on screen {}, main window visible {}, card \
                         visible to AppKit {}, app active {}); the page logged it {lag:.0} ms later",
                        receipt.kind,
                        turn.at - left.at,
                        back + 2000.0 - turn.at,
                        turn.card_on_screen,
                        turn.main_window_visible,
                        turn.card_visible_to_appkit,
                        turn.app_active
                    ));
                }
            }
            edge
        }

        /// See `edge`: fails if an event handed over after the card had left
        /// reached the page, or if none was handed over then.
        fn nothing_handed_out_of_view_reached_the_page(&self, what: &str, log: &CardLog, leaving: Leaving, back: f64) {
            let edge = self.edge(what, log, leaving, back);
            assert!(
                edge.reached_the_page.is_empty(),
                "{what}: the card received input it was handed while it could take none: {:#?}\n{edge:?}",
                edge.reached_the_page
            );
            assert!(
                edge.handed_while_away > 0 && edge.handed_after_the_return > 0,
                "{what}: nothing was handed to the card while it could take none, so nothing is shown: {edge:?}"
            );
            println!(
                "vault window probe: {what}: {} events were handed to the card while it was away and {} in the two \
                 seconds after the return, and none reached the page; {} handed while it was still in view were \
                 logged by the page after it had left; the page logged an event at most {:.0} ms after it was \
                 handed over{}",
                edge.handed_while_away,
                edge.handed_after_the_return,
                edge.logged_after_leaving,
                edge.longest_lag_ms,
                if matches!(leaving, Leaving::At(_)) {
                    format!(
                        "; after it was ordered out the main window read visible at {} turns",
                        edge.main_window_read_visible
                    )
                } else {
                    String::new()
                }
            );
        }
    }

    /// One thing the page logged: when, and the two things that name it.
    #[derive(Clone, Debug)]
    struct Receipt {
        kind: Kind,
        at: f64,
        named: (Value, Value),
    }

    /// When the card armed itself, and when it received each click and key.
    #[derive(Debug)]
    struct CardLog {
        armed_at: f64,
        clicks: Vec<f64>,
        keys: Vec<f64>,
        /// Keys pressed with Command, which reach a window another way.
        commands: Vec<f64>,
        /// All of them, with their names.
        receipts: Vec<Receipt>,
    }

    impl CardLog {
        fn received(&self) -> impl Iterator<Item = f64> + '_ {
            self.clicks.iter().chain(&self.keys).chain(&self.commands).copied()
        }

        fn nothing_before(&self, what: &str, time: f64) {
            self.nothing_between(what, 0.0, time);
        }

        fn nothing_between(&self, what: &str, from: f64, until: f64) {
            let early: Vec<f64> = self
                .received()
                .filter(|at| *at > from && *at < until)
                .map(|at| at - until)
                .collect();
            assert!(
                early.is_empty(),
                "{what}: the card received input before it could (ms relative to the earliest allowed moment): {early:?}"
            );
        }

        /// The stream was really being delivered: without this, "nothing
        /// arrived early" could mean that nothing ever arrives.
        fn something_after(&self, what: &str, time: f64) {
            assert!(
                self.clicks.iter().any(|at| *at >= time),
                "{what}: no click reached the card afterwards: {self:?}"
            );
        }
    }

    /// The system's uptime in seconds, the clock of an event's timestamp.
    fn uptime() -> f64 {
        objc2_foundation::NSProcessInfo::processInfo().systemUptime()
    }

    /// One click, one key and one Command key for `window`, handed to the
    /// application, each naming turn `turn` to the page (see `named`).
    ///
    /// A click for a window on screen goes through the application object, as
    /// AppKit's own do. A window that is not on screen is handed it directly:
    /// either way it arrives at the window's `sendEvent:`, which is where the
    /// shell takes or drops it.
    fn deliver_input(mtm: MainThreadMarker, window: &NSWindow, dated: Option<f64>, turn: u64) {
        use objc2_app_kit::{NSEvent, NSEventModifierFlags, NSEventType};
        use objc2_foundation::{NSPoint, NSString};
        let Some(content) = window.contentView() else {
            return;
        };
        let frame = content.frame();
        // The page counts from its top left corner, the window from its
        // bottom left.
        let (x, y) = named::click(turn);
        let at = NSPoint::new(frame.origin.x + x, frame.origin.y + frame.size.height - y);
        let number = window.windowNumber();
        let nothing: Option<&AnyObject> = None;
        let app = NSApplication::sharedApplication(mtm);
        // SAFETY: Main thread. The two class methods are AppKit's own event
        // constructors, called with the argument types their selectors declare.
        unsafe {
            // An event says when it was made, on the clock of the system's
            // uptime: now, unless the case dates it otherwise.
            let uptime: f64 = dated.unwrap_or_else(uptime);
            for kind in [NSEventType::LeftMouseDown, NSEventType::LeftMouseUp] {
                let event: Option<Retained<NSEvent>> = objc2::msg_send![
                    objc2::class!(NSEvent),
                    mouseEventWithType: kind,
                    location: at,
                    modifierFlags: NSEventModifierFlags::empty(),
                    timestamp: uptime,
                    windowNumber: number,
                    context: nothing,
                    eventNumber: 0isize,
                    clickCount: 1isize,
                    pressure: 1.0f32
                ];
                let event = event.expect("a mouse event");
                if window.isVisible() {
                    let _: () = objc2::msg_send![&*app, sendEvent: &*event];
                } else {
                    let _: () = objc2::msg_send![window, sendEvent: &*event];
                }
            }
            let (character, key_code) = named::key(turn);
            let key = NSString::from_str(&character.to_string());
            let key: &NSString = &key;
            for kind in [NSEventType::KeyDown, NSEventType::KeyUp] {
                let event: Option<Retained<NSEvent>> = objc2::msg_send![
                    objc2::class!(NSEvent),
                    keyEventWithType: kind,
                    location: at,
                    modifierFlags: NSEventModifierFlags::empty(),
                    timestamp: uptime,
                    windowNumber: number,
                    context: nothing,
                    characters: key,
                    charactersIgnoringModifiers: key,
                    isARepeat: false,
                    keyCode: key_code
                ];
                let event = event.expect("a key event");
                // A key goes to the window it is made for, not to whichever
                // window of the app has the keyboard.
                let _: () = objc2::msg_send![window, sendEvent: &*event];
            }
            // A key with Command is offered to a window as a key equivalent
            // before it is sent as an event.
            let (character, key_code) = named::command(turn);
            let key = NSString::from_str(&character.to_string());
            let key: &NSString = &key;
            let event: Option<Retained<NSEvent>> = objc2::msg_send![
                objc2::class!(NSEvent),
                keyEventWithType: NSEventType::KeyDown,
                location: at,
                modifierFlags: NSEventModifierFlags::Command,
                timestamp: uptime,
                windowNumber: number,
                context: nothing,
                characters: key,
                charactersIgnoringModifiers: key,
                isARepeat: false,
                keyCode: key_code
            ];
            let event = event.expect("a command-key event");
            let _: bool = objc2::msg_send![window, performKeyEquivalent: &*event];
        }
    }

    /// The native window of a window Tauri built.
    fn ns_window(window: &WebviewWindow) -> Retained<NSWindow> {
        // SAFETY: Tauri hands out its live NSWindow; this is the main thread.
        unsafe { Retained::retain(window.ns_window().expect("a native window").cast::<NSWindow>()) }
            .expect("a native window")
    }

    fn is_magenta((red, green, blue): (u8, u8, u8)) -> bool {
        red > 200 && blue > 200 && green < 80
    }

    fn is_green((red, green, blue): (u8, u8, u8)) -> bool {
        green > 200 && red < 80 && blue < 80
    }

    /// What the window's own layer tree draws, rendered in this process; no
    /// screen capture is involved and nothing is saved. A 9 x 9 grid over the
    /// content area. Rendering starts at the window's frame view, so the
    /// opacity and order of everything inside the window apply.
    fn window_pixels(window: &NSWindow) -> Option<Vec<(u8, u8, u8)>> {
        let content = window.contentView()?;
        // SAFETY: Main thread; AppKit objects that live for this call.
        unsafe {
            let frame_view = content.superview()?;
            let bounds = frame_view.bounds();
            let bitmap: Option<Retained<AnyObject>> =
                objc2::msg_send![&*frame_view, bitmapImageRepForCachingDisplayInRect: bounds];
            let bitmap = bitmap?;
            let _: () = objc2::msg_send![&*frame_view, cacheDisplayInRect: bounds, toBitmapImageRep: &*bitmap];
            let data: *const u8 = objc2::msg_send![&*bitmap, bitmapData];
            let (width, height, row, samples): (isize, isize, isize, isize) = (
                objc2::msg_send![&*bitmap, pixelsWide],
                objc2::msg_send![&*bitmap, pixelsHigh],
                objc2::msg_send![&*bitmap, bytesPerRow],
                objc2::msg_send![&*bitmap, samplesPerPixel],
            );
            if data.is_null() || samples < 3 || width < 40 || height < 80 {
                return None;
            }
            let (width, height, row, samples) = (width as usize, height as usize, row as usize, samples as usize);
            let bytes = std::slice::from_raw_parts(data, row * height);
            // The bitmap's first row is the top of the window; skip the title bar.
            let scale = height as f64 / bounds.size.height;
            let title_bar = bounds.size.height - content.frame().size.height;
            let top = ((title_bar + 4.0) * scale) as usize;
            let mut colours = Vec::new();
            for grid_y in 1..10 {
                for grid_x in 1..10 {
                    let x = width * grid_x / 10;
                    let y = top + (height - top) * grid_y / 10;
                    let pixel = &bytes[y * row + x * samples..y * row + x * samples + 3];
                    colours.push((pixel[0], pixel[1], pixel[2]));
                }
            }
            Some(colours)
        }
    }

    fn child_windows(mtm: MainThreadMarker) -> Vec<Retained<NSWindow>> {
        NSApplication::sharedApplication(mtm)
            .windows()
            .iter()
            .filter(|window| child_view(window).is_some())
            .collect()
    }

    /// The child webview a window holds, inside its plain content view.
    fn child_view(window: &NSWindow) -> Option<Retained<objc2_app_kit::NSView>> {
        window.contentView()?.subviews().iter().find(|view| is_child_view(view))
    }

    /// Whether a view is a child's webview. WebKit observes its webviews, so
    /// the object's class is a subclass the system derived from the child class.
    fn is_child_view(view: &objc2_app_kit::NSView) -> bool {
        // The class is registered when the first child is made.
        let Some(child) = AnyClass::get(CHILD_CLASS) else {
            return false;
        };
        let object: &AnyObject = view.as_ref();
        let mut class = Some(object.class());
        while let Some(current) = class {
            if std::ptr::eq(current, child) {
                return true;
            }
            class = current.superclass();
        }
        false
    }

    /// The sandbox page's own view of where it runs.
    /// `opener_frames` is 1 when the Workbench opened the window (its sandbox
    /// iframe) and 0 when that iframe did.
    fn assert_child_page(child: &Value, name: &str, opener_frames: u8) {
        assert_eq!(child["window"], name, "{child}");
        assert_eq!(child["opener"], true, "{child}");
        assert_eq!(
            child["frames"], opener_frames,
            "the opener's frames are readable: {child}"
        );
        for nothing_of_the_shell in ["shell", "marker", "tauri", "ipc", "handler"] {
            assert_eq!(
                child[nothing_of_the_shell], "undefined",
                "{nothing_of_the_shell}: {child}"
            );
        }
        for refused in ["ipcFetch", "tauriFetch", "tauriImage"] {
            assert_eq!(child[refused], "failed", "{refused}: {child}");
        }
        for off in ["fullscreen", "pictureInPicture"] {
            assert_eq!(child[off], false, "{off}: {child}");
        }
    }

    /// The size the page asked for; AppKit shortens a window the screen cannot hold.
    fn assert_requested_size(child: &Seen, width: f64, height: f64) {
        assert_eq!(child.width, width, "{child:?}");
        assert!(child.height <= height && child.height >= height.min(400.0), "{child:?}");
    }

    /// The opener's browsing data, and nothing else of its webview.
    fn assert_no_shell_state(child: &Seen) {
        assert!(child.shares_store, "{child:?}");
        assert!(!child.persistent, "the probe's store is disposable: {child:?}");
        assert!(child.own_controller, "{child:?}");
        assert_eq!(child.scripts, 0, "{child:?}");
        assert!(child.own_preferences && !child.fullscreen, "{child:?}");
        assert_eq!(child.inspectable, inspection_expected(), "Vault Web Inspector");
    }

    fn inspection_expected() -> bool {
        std::env::var("AVIBE_VAULT_WINDOW_PROBE_INSPECTABLE").as_deref() == Ok("1")
    }

    fn is_inspectable(webview: &WKWebView) -> bool {
        // SAFETY: The selector checks availability and the probe reads live
        // WebViews on the main thread.
        webview.respondsToSelector(objc2::sel!(isInspectable)) && unsafe { webview.isInspectable() }
    }

    /// Answers each connection on a thread of its own. WebKit opens
    /// connections it does not use at once; read one after another, such a
    /// connection held every later request up until its read timed out, and
    /// with it every page load and report of the probe.
    fn serve(listener: TcpListener, port: u16, reports: Sender<Value>) {
        for stream in listener.incoming() {
            let Ok(stream) = stream else {
                continue;
            };
            let reports = reports.clone();
            std::thread::spawn(move || answer(stream, port, reports));
        }
    }

    fn answer(mut stream: std::net::TcpStream, port: u16, reports: Sender<Value>) {
        {
            let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
            let mut request = Vec::new();
            let complete = loop {
                let mut chunk = [0u8; 4096];
                match stream.read(&mut chunk) {
                    Ok(count) if count > 0 => request.extend_from_slice(&chunk[..count]),
                    _ => break false,
                }
                if let Some(split) = request.windows(4).position(|bytes| bytes == b"\r\n\r\n") {
                    let headers = String::from_utf8_lossy(&request[..split]).to_lowercase();
                    let length = headers
                        .lines()
                        .find_map(|line| line.strip_prefix("content-length:"))
                        .map_or(0, |length| length.trim().parse::<usize>().unwrap());
                    if request.len() >= split + 4 + length {
                        break true;
                    }
                }
                if request.len() > 4 << 20 {
                    break false;
                }
            };
            if !complete {
                return;
            }
            let text = String::from_utf8_lossy(&request).into_owned();
            let path = text
                .lines()
                .next()
                .and_then(|line| line.split_whitespace().nth(1))
                .unwrap_or("/");
            let page = |body: &str| {
                format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                    body.len(),
                    body
                )
            };
            if path == "/slow.css" || path == "/never.css" {
                let reports = reports.clone();
                let hold = if path == "/slow.css" { STYLE_HOLD } else { STUCK_HOLD };
                std::thread::spawn(move || {
                    std::thread::sleep(hold);
                    if hold == STYLE_HOLD {
                        let _ = reports.send(json!({ "case": "style-released" }));
                    }
                    let _ = stream.write_all(
                        format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/css\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                            SLOW_STYLE.len(),
                            SLOW_STYLE
                        )
                        .as_bytes(),
                    );
                });
                return;
            }
            if let Some(card) = path.strip_prefix("/alive/") {
                let mut signs = CARD_SIGNS.lock().expect("the signs");
                signs.retain(|(name, _)| name != card);
                signs.push((card.to_owned(), now_ms()));
            }
            let response = match path {
                "/slow-window" => page(SLOW_PAGE),
                "/stuck-window" => page(STUCK_PAGE),
                "/quiet" => page(QUIET_PAGE),
                "/card" => page(CARD_PAGE),
                "/storage" => page(STORAGE_PAGE),
                path if path.starts_with("/alive/") => page("ok"),
                "/workbench" => page(&WORKBENCH_PAGE.replace("PORT", &port.to_string())),
                "/frame" => page(FRAME_PAGE),
                "/window" => page(&WINDOW_PAGE.replace("PORT", &port.to_string())),
                "/redirect" => {
                    let _ = reports.send(json!({ "case": "redirect-served" }));
                    format!(
                    "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{port}/elsewhere\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                    )
                }
                "/report" => {
                    let body = text.split_once("\r\n\r\n").map_or("", |(_, body)| body);
                    if let Ok(report) = serde_json::from_str::<Value>(body) {
                        let _ = reports.send(report);
                    }
                    page("ok")
                }
                "/elsewhere" | "/show/page" => page(ELSEWHERE_PAGE),
                _ => "HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_owned(),
            };
            let _ = stream.write_all(response.as_bytes());
        }
    }
}
