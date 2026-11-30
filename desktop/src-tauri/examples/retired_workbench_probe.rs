//! Native WebView probe for retired Workbench web views, for CI only. It
//! launches a regular app, which macOS activates and which takes focus: do not
//! run it on a live desktop. Its data is hermetic: it does not start Avibe or
//! use an OS credential store, and `tests/run_cookie_probe.py` supplies an
//! empty HOME and a test root.
//!
//! Each Workbench stand-in is a child web view of one physical window, built
//! the way `build_main_child` builds a Runtime document (about:blank, hidden,
//! then navigated). Its page and an iframe in it ping the loopback server every
//! 200 ms, and the page holds an event stream open and answers each event with
//! a ping. The views are retired through the shell's own `instance_store::retire`.
//! A retired view must be freed natively (macOS: a weak reference to its
//! WKWebView goes nil), its event stream must close, and its page, iframe and
//! event handler must go silent.
//!
//! A page told to close can act once more in the moment after: its process
//! hears of the close a little later, and a hidden page's throttled timer may
//! fire once in between (measured on macos-26: the last sign at most 1.16 s
//! after `retire` returned, in 600 retirements, and never more than one ping
//! per view). So a sign is a failure only when it is later than [`BOUND`]
//! after `retire` returned, or when a view sends more than [`LATE_SIGNS`]
//! of them, or reopens its event stream; a page that kept running would ping
//! every 200 ms and reconnect. Each sign is dated by the page's own clock,
//! carried in the ping, so a ping handled late is not mistaken for one sent
//! late. The last sign's lag is printed for the record.
//!
//! Before any of that, the same stand-in is asked for its URL while it has
//! none. Tauri skips the first navigation of a web view created at
//! about:blank, so a Runtime document has no URL from its creation until its
//! first navigation starts, and the shell reads view URLs from worker threads
//! at any time. wry 0.57.0 unwrapped the nil `WKWebView.URL` and ended the app
//! on its main thread; with the fix the workspace pins (`desktop/Cargo.toml`,
//! `[patch.crates-io]`) it is an error, which is what the shell is written
//! for. A probe that gets past item 1 has shown both: the URL was nil, and
//! asking for it did not end the process.
//!
//! After the retirements, item 3 asks who holds the keyboard in a window that
//! was built without focus and brought forward later, as the shell builds its
//! app windows (hidden, then shown) and the Mini window (on screen, then
//! summoned by a shortcut). Every window's web view is a child of tao's
//! content view here, and nothing makes it the first responder: such a window
//! comes forward with tao's view holding the keyboard, and typing does
//! nothing until a click. The shell gives the page the keyboard itself, once,
//! as it builds such a window (`macos_first_responder::give_to_page`), and
//! this probe calls the same function at the shell's moment for each kind: a
//! turn after the build for an app window, in the turn of the build for the
//! Mini window. A window that does not get that step is read too, for the
//! record. And a window in which another view already holds the keyboard, as
//! the App Lock cover does in a window built while the app is locked, must
//! keep it there: the stand-in is a plain view that accepts the keyboard, not
//! the lock's own cover.
//!
//! Item 4 asks the same module whom the keyboard goes back to when the lock's
//! cover comes out (`restored`), for each holder a cover can have recorded.
//!
//! Item 5 types a key. A window is built from this thread with the builder
//! settings `app_windows.rs` uses (hidden, without focus, at about:blank, its
//! drag handler off), given the shell's step, navigated to a page, and brought
//! forward, in the shell's order; then one key goes through the window as
//! AppKit sends a typed key. The page counts the keys it hears on its window,
//! with nothing in it focused. The same window without the step must hear
//! none: that is the app before the step, and what shows this case can tell
//! the difference. Show windows, which also get the shell's native title
//! bar, are run and printed but not judged: one of two heard nothing in two
//! runs, and why is not known. The key is sent to the window itself, so which
//! window is key on a desktop is not part of this.
//!
//! WebKit throttles timers in a hidden page, nearly to nothing within seconds,
//! so silence alone proves nothing; the weak reference and the stream decide.
//! A hidden control view that is not retired must keep its WKWebView and its
//! event stream and still run script; its ping counts are printed.
// The Show window's native title bar, compiled in from its source file as the
// Show probe does: the library does not export it.
#[cfg(target_os = "macos")]
#[path = "../src/macos_show_titlebar.rs"]
#[allow(dead_code)]
mod macos_show_titlebar;

// This probe has no App Lock owner; a title-bar press here is never deferred.
#[cfg(target_os = "macos")]
mod app_lock {
    pub enum EntryKind {
        Command,
    }
    pub fn defer_kind(_: &tauri::AppHandle, _: EntryKind, _: impl FnOnce(&tauri::AppHandle) + Send + 'static) -> bool {
        false
    }
}

use std::{
    collections::HashMap,
    io::{Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tauri::{webview::WebviewBuilder, AppHandle, LogicalPosition, Manager, Webview, WebviewUrl};
#[cfg(target_os = "macos")]
use tauri::{WebviewWindow, WebviewWindowBuilder};

/// No sign of a retired page later than this after `retire` returned.
const BOUND: f64 = 5000.0;
/// Signs a dying page may still give after `retire` returned.
const LATE_SIGNS: usize = 5;
/// The control view's ping counts are printed over this window.
const CONTROL_WINDOW: f64 = 1500.0;

/// Wall-clock milliseconds, the clock the page's `Date.now()` uses.
fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_secs_f64() * 1000.0
}

#[derive(Default)]
struct Seen {
    /// Per ping: when the page sent it (its own clock), or when it was handled.
    pings: HashMap<String, Vec<f64>>,
    streams_open: HashMap<String, Vec<f64>>,
    streams_closed: HashMap<String, usize>,
}

type Shared = Arc<Mutex<Seen>>;

fn page(name: &str) -> String {
    format!(
        "<!doctype html><title>{name}</title><script>\
         setInterval(() => fetch('/ping/{name}?t=' + Date.now(), {{cache: 'no-store'}}).catch(() => {{}}), 200);\
         new EventSource('/events/{name}').onmessage = () => fetch('/ping/{name}-stream?t=' + Date.now(), {{cache: 'no-store'}}).catch(() => {{}});\
         </script><iframe src='/frame/{name}'></iframe>"
    )
}

/// A page that says when it has loaded, when it hears a key on its window
/// (nothing in it is focused), and while its document has focus.
fn keys(name: &str) -> String {
    format!(
        "<!doctype html><title>{name}</title><body><script>\
         const say = (what) => fetch('/ping/{name}-' + what + '?t=' + Date.now(), {{cache: 'no-store'}}).catch(() => {{}});\
         window.addEventListener('keydown', () => say('key'), true);\
         setInterval(() => {{ if (document.hasFocus()) say('focused'); }}, 100);\
         say('loaded');\
         </script>"
    )
}

fn frame(name: &str) -> String {
    format!(
        "<!doctype html><script>\
         setInterval(() => fetch('/ping/{name}-frame?t=' + Date.now(), {{cache: 'no-store'}}).catch(() => {{}}), 200);\
         </script>"
    )
}

fn serve(mut stream: TcpStream, seen: Shared) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut request = Vec::new();
    while !request.windows(4).any(|bytes| bytes == b"\r\n\r\n") {
        let mut chunk = [0u8; 2048];
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return,
            Ok(count) => request.extend_from_slice(&chunk[..count]),
        }
        if request.len() > 65536 {
            return;
        }
    }
    let text = String::from_utf8_lossy(&request).into_owned();
    let path = text
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .unwrap_or("/")
        .to_owned();
    let (path, query) = path.split_once('?').unwrap_or((&path, ""));
    let mut parts = path.trim_start_matches('/').splitn(2, '/');
    let (kind, name) = (parts.next().unwrap_or(""), parts.next().unwrap_or("").to_owned());
    let html = |body: String| {
        format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nCache-Control: no-store\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
    };
    match kind {
        "page" => {
            let _ = stream.write_all(html(page(&name)).as_bytes());
        }
        "frame" => {
            let _ = stream.write_all(html(frame(&name)).as_bytes());
        }
        "keys" => {
            let _ = stream.write_all(html(keys(&name)).as_bytes());
        }
        "ping" => {
            // Date the sign by when the page sent it; a request handled late
            // is not a page acting late.
            let sent = query
                .strip_prefix("t=")
                .and_then(|value| value.parse::<f64>().ok())
                .unwrap_or_else(now);
            seen.lock().unwrap().pings.entry(name).or_default().push(sent);
            let _ =
                stream.write_all(b"HTTP/1.1 204 No Content\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n");
        }
        "events" => {
            let head =
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n\r\n: open\n\n";
            if stream.write_all(head.as_bytes()).is_err() {
                return;
            }
            seen.lock()
                .unwrap()
                .streams_open
                .entry(name.clone())
                .or_default()
                .push(now());
            // The client never sends more; a read returns only when it closes.
            let _ = stream.set_read_timeout(None);
            let mut reader = stream.try_clone().unwrap();
            let writer = std::thread::spawn(move || {
                while stream.write_all(b"data: tick\n\n").is_ok() {
                    std::thread::sleep(Duration::from_millis(200));
                }
            });
            let mut byte = [0u8; 1];
            while matches!(reader.read(&mut byte), Ok(count) if count > 0) {}
            let _ = reader.shutdown(std::net::Shutdown::Both);
            let _ = writer.join();
            *seen.lock().unwrap().streams_closed.entry(name).or_default() += 1;
        }
        _ => {
            let _ = stream.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
        }
    }
}

fn pings_since(seen: &Shared, name: &str, since: f64) -> usize {
    seen.lock()
        .unwrap()
        .pings
        .get(name)
        .map_or(0, |pings| pings.iter().filter(|at| **at >= since).count())
}

fn wait_for(what: &str, timeout: Duration, mut done: impl FnMut() -> bool) {
    let deadline = Instant::now() + timeout;
    while !done() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// The child web view `build_main_child` makes: about:blank, auto-resized,
/// hidden at once, then navigated by the instance client.
fn workbench(app: &AppHandle, label: &str, disposable: bool, directory: Option<PathBuf>) -> Webview {
    let (sender, receiver) = std::sync::mpsc::channel();
    let handle = app.clone();
    let label = label.to_owned();
    app.run_on_main_thread(move || {
        let physical = handle.get_window("main").unwrap();
        let mut builder = WebviewBuilder::new(&label, WebviewUrl::External("about:blank".parse().unwrap()))
            .incognito(disposable)
            .auto_resize();
        if let Some(directory) = directory {
            builder = builder.data_directory(directory);
        }
        let size = physical
            .inner_size()
            .unwrap()
            .to_logical::<f64>(physical.scale_factor().unwrap());
        let view = physical.add_child(builder, LogicalPosition::new(0., 0.), size).unwrap();
        view.hide().unwrap();
        sender.send(view).unwrap();
    })
    .unwrap();
    receiver.recv_timeout(Duration::from_secs(10)).unwrap()
}

/// A view that has not been navigated yet has no URL. Asked from a worker
/// thread, as the shell asks, that is an error and not the end of the app.
#[cfg(target_os = "macos")]
fn assert_no_url_before_navigation(view: &Webview) {
    let url = view.url();
    assert!(
        url.is_err(),
        "a view that was never navigated reported a URL: {url:?}; this case no longer covers the nil URL"
    );
}

/// When the shell's step runs for a window it has built.
#[cfg(target_os = "macos")]
#[derive(Clone, Copy, PartialEq)]
enum Step {
    /// Not at all: what a window has by itself.
    None,
    /// In the main-thread turn that built the window, as for the Mini window
    /// (`pet.rs` builds it on the main thread).
    SameTurn,
    /// From another thread, so a turn later, as for an app window
    /// (`app_windows.rs` builds it from an async task).
    LaterTurn,
}

/// A window with its own web view, built without focus as the shell builds
/// its app windows (`visible` false) and the Mini window (`visible` true),
/// with the shell's step at the given moment.
#[cfg(target_os = "macos")]
fn unfocused_window(app: &AppHandle, label: &str, visible: bool, step: Step, what: &str) -> WebviewWindow {
    use avibe_desktop_lib::macos_first_responder::give_to_page;
    let (sender, receiver) = std::sync::mpsc::channel();
    let handle = app.clone();
    let label = label.to_owned();
    app.run_on_main_thread(move || {
        let window = WebviewWindowBuilder::new(&handle, &label, WebviewUrl::External("about:blank".parse().unwrap()))
            .inner_size(400., 300.)
            .visible(visible)
            .focused(false)
            .build()
            .unwrap();
        if step == Step::SameTurn {
            give_to_page(&window);
        }
        sender.send(window).unwrap();
    })
    .unwrap();
    let window = receiver.recv_timeout(Duration::from_secs(10)).unwrap();
    if step == Step::LaterTurn {
        give_to_page(&window);
    }
    let keyboard = native::keyboard(&window);
    println!(
        "{what}: built, on screen {}, first responder {} (the web view: {})",
        keyboard.on_screen, keyboard.holder, keyboard.in_page
    );
    window
}

/// Brings the window forward the way the shell does, then reads who holds
/// the keyboard in it. The window is in front once it is on screen; what it
/// did on the way is done a moment later.
#[cfg(target_os = "macos")]
fn brought_forward(window: &WebviewWindow, what: &str) -> native::Keyboard {
    window.unminimize().unwrap();
    window.show().unwrap();
    window.set_focus().unwrap();
    wait_for("the window to be on screen", Duration::from_secs(10), || {
        native::keyboard(window).on_screen
    });
    std::thread::sleep(Duration::from_millis(500));
    let keyboard = native::keyboard(window);
    println!(
        "{what}: brought forward, key window {}, first responder {} (the web view: {}, the stand-in cover: {})",
        keyboard.key_window, keyboard.holder, keyboard.in_page, keyboard.in_cover
    );
    if !keyboard.in_page && !keyboard.in_cover {
        // For the record: whether asking the web view itself to take the
        // keyboard now, as `Webview::set_focus` does, gives it to it.
        let page: &Webview = window.as_ref();
        page.set_focus().unwrap();
        std::thread::sleep(Duration::from_millis(500));
        let asked = native::keyboard(window);
        println!(
            "{what}: after Webview::set_focus, first responder {} (the web view: {})",
            asked.holder, asked.in_page
        );
    }
    keyboard
}

/// What the shell does to a new app window between building it and loading
/// its page.
#[cfg(target_os = "macos")]
#[derive(Clone, Copy, PartialEq)]
enum Kind {
    /// Nothing: the app before the shell gave a new window's page the keyboard.
    WithoutStep,
    /// The shell's step: Terminal, Editor, Files.
    App,
    /// The step, then the Show window's native title bar, which sets the
    /// window's style mask: the shell's order for a Show.
    Show,
    /// The title bar, then the step: not the shell's order; for the record.
    ShowTitleBarFirst,
}

/// Builds a window as `app_windows.rs` builds an app window, from this thread
/// and not the main one, does what the shell does to it before its page
/// loads, navigates it and brings it forward in the shell's order, then types
/// one key. Returns whether the page heard it.
#[cfg(target_os = "macos")]
fn typed_key_reaches_page(app: &AppHandle, label: &str, kind: Kind, address: SocketAddr, seen: &Shared) -> bool {
    use avibe_desktop_lib::macos_first_responder::give_to_page;
    let what = match kind {
        Kind::WithoutStep => "an app window without the shell's step",
        Kind::App => "an app window as the shell builds it",
        Kind::Show => "a Show window as the shell builds it (the step, then its title bar)",
        Kind::ShowTitleBarFirst => "a Show window with its title bar first and the step after",
    };
    let window = WebviewWindowBuilder::new(app, label, WebviewUrl::External("about:blank".parse().unwrap()))
        .title("Avibe")
        .inner_size(820., 540.)
        .min_inner_size(720., 480.)
        .center()
        .resizable(true)
        .decorations(true)
        .disable_drag_drop_handler()
        .visible(false)
        .focused(false)
        .incognito(true)
        .on_navigation(|_| true)
        .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny)
        .on_page_load(|_, _| {})
        .build()
        .unwrap();
    let destination: tauri::Url = format!("http://{address}/keys/{label}").parse().unwrap();
    let title_bar = || {
        let labels = ["Annotate", "Open Chat", "Share", "Open in Browser"].map(str::to_owned);
        macos_show_titlebar::install(&window, labels, destination.clone(), |_| {});
    };
    match kind {
        Kind::WithoutStep => {}
        Kind::App => give_to_page(&window),
        Kind::Show => {
            give_to_page(&window);
            title_bar();
        }
        Kind::ShowTitleBarFirst => {
            title_bar();
            give_to_page(&window);
        }
    }
    let started = now();
    window.navigate(destination.clone()).unwrap();
    wait_for(&format!("{label} to load"), Duration::from_secs(20), || {
        pings_since(seen, &format!("{label}-loaded"), started) >= 1
    });
    window.unminimize().unwrap();
    window.show().unwrap();
    window.set_focus().unwrap();
    wait_for("the window to be on screen", Duration::from_secs(10), || {
        native::keyboard(&window).on_screen
    });
    std::thread::sleep(Duration::from_millis(500));
    let keyboard = native::keyboard(&window);
    // A key that reaches the page is counted as soon as its report arrives;
    // one that does not is given this long to arrive anyway. Who holds the
    // keyboard decides which it is, not the wait: tao's view consumes the key.
    let key = format!("{label}-key");
    let type_one = |wait: u64| {
        let typed = now();
        native::type_key(&window);
        let deadline = Instant::now() + Duration::from_secs(wait);
        while pings_since(seen, &key, typed) == 0 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        pings_since(seen, &key, typed)
    };
    let heard = type_one(if keyboard.in_page { 10 } else { 2 });
    println!(
        "{label}: {what}: key window {}, first responder {} (the web view: {}); the document had focus {} times since it loaded; one key typed, the page heard {heard}",
        keyboard.key_window,
        keyboard.holder,
        keyboard.in_page,
        pings_since(seen, &format!("{label}-focused"), started),
    );
    if heard == 0 && kind != Kind::WithoutStep {
        // For the record: whether a second key a moment later is heard, and
        // whether one is after the page is made first responder afresh.
        let later = type_one(3);
        native::first_responder_afresh(&window);
        let afresh = type_one(3);
        let after = native::keyboard(&window);
        println!(
            "{label}: a second key later: the page heard {later}; after the page was made first responder afresh (now {}): {afresh}",
            after.holder
        );
    }
    heard >= 1
}

fn start(view: &Webview, address: SocketAddr, seen: &Shared) {
    let name = view.label().to_owned();
    let started = now();
    view.navigate(format!("http://{address}/page/{name}").parse().unwrap())
        .unwrap();
    wait_for(&format!("{name} to run"), Duration::from_secs(20), || {
        pings_since(seen, &name, started) >= 3
            && pings_since(seen, &format!("{name}-frame"), started) >= 3
            && seen.lock().unwrap().streams_open.get(&name).map_or(0, Vec::len) >= 1
    });
    #[cfg(target_os = "macos")]
    native::track(view);
}

fn stream_open(seen: &Shared, name: &str) -> bool {
    let seen = seen.lock().unwrap();
    seen.streams_open.get(name).map_or(0, Vec::len) > seen.streams_closed.get(name).copied().unwrap_or(0)
}

/// Retires a view through the shell's own helper; returns when it returned.
fn retire(app: &AppHandle, view: &Webview) -> f64 {
    avibe_desktop_lib::instance_store::retire(view).unwrap();
    let returned = now();
    assert!(app.get_webview(view.label()).is_none());
    returned
}

/// After retirement returns, the web view is freed, its event stream closes,
/// and no sign of its page, iframe or event handler comes later than [`BOUND`]
/// after `returned`. Watches until just past the bound, failing at the first
/// sign of a page that kept running.
fn assert_stopped(app: &AppHandle, name: &str, seen: &Shared, returned: f64) {
    #[cfg(target_os = "macos")]
    wait_for(
        &format!("{name}'s WKWebView to be freed"),
        Duration::from_secs(5),
        || native::freed(app, name),
    );
    #[cfg(not(target_os = "macos"))]
    let _ = app;
    wait_for(&format!("{name} event stream to close"), Duration::from_secs(5), || {
        !stream_open(seen, name)
    });
    let signals = [name.to_owned(), format!("{name}-frame"), format!("{name}-stream")];
    let late = || {
        let seen = seen.lock().unwrap();
        let signs: Vec<f64> = signals
            .iter()
            .filter_map(|signal| seen.pings.get(signal))
            .flatten()
            .copied()
            .filter(|at| *at > returned)
            .collect();
        let reopened = seen
            .streams_open
            .get(name)
            .map_or(0, |opened| opened.iter().filter(|at| **at > returned).count());
        (signs, reopened)
    };
    let check = || {
        let (signs, reopened) = late();
        let last = signs.iter().copied().fold(0.0_f64, f64::max).max(returned) - returned;
        assert!(
            last <= BOUND,
            "{name} kept running after retirement: a sign {last:.0} ms after retire returned"
        );
        assert!(
            signs.len() <= LATE_SIGNS,
            "{name} kept running after retirement: {} signs after retire returned",
            signs.len()
        );
        assert_eq!(reopened, 0, "{name} reopened its event stream after retirement");
        (signs.len(), last)
    };
    while now() < returned + BOUND + 250.0 {
        check();
        std::thread::sleep(Duration::from_millis(50));
    }
    let (count, last) = check();
    if count == 0 {
        println!("{name}: no sign after retire returned");
    } else {
        println!("{name}: {count} late sign(s), the last {last:.0} ms after retire returned");
    }
}

#[cfg(target_os = "macos")]
mod native {
    use std::{cell::RefCell, collections::HashMap};

    use objc2::rc::{Retained, Weak};
    use objc2::{define_class, msg_send, MainThreadMarker, MainThreadOnly};
    use objc2_app_kit::{NSView, NSWindow};
    use tauri::{AppHandle, Webview, WebviewWindow};

    define_class!(
        /// Stands in for the App Lock cover: a view put into a window's
        /// content that takes the keyboard on purpose.
        #[unsafe(super(NSView))]
        #[thread_kind = MainThreadOnly]
        #[name = "AvibeProbeCover"]
        struct Cover;
        impl Cover {
            #[unsafe(method(acceptsFirstResponder))]
            fn accepts_first_responder(&self) -> bool {
                true
            }
        }
    );

    /// Puts a stand-in cover into the window's content and gives it the
    /// keyboard, as the lock does when a window's content is set while the
    /// app is locked. Returns whether the window gave it the keyboard.
    pub fn cover(window: &WebviewWindow) -> bool {
        let (sender, receiver) = std::sync::mpsc::channel();
        window
            .with_webview(move |platform| {
                let mtm = MainThreadMarker::new().unwrap();
                // SAFETY: Tauri hands out the live NSWindow on the main thread.
                let window = unsafe { Retained::retain(platform.ns_window().cast::<NSWindow>()) }.unwrap();
                let content = window.contentView().unwrap();
                let cover: Retained<Cover> = unsafe { msg_send![Cover::alloc(mtm), initWithFrame: content.bounds()] };
                content.addSubview(&cover);
                sender.send(window.makeFirstResponder(Some(&cover))).unwrap();
            })
            .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap()
    }

    thread_local! {
        /// Main-thread only: weak references to each tracked WKWebView.
        static TRACKED: RefCell<HashMap<String, Weak<NSView>>> = RefCell::new(HashMap::new());
    }

    /// Records a weak reference to the view's WKWebView. It goes nil only
    /// once the last strong reference, wry's or WebKit's, is released.
    pub fn track(view: &Webview) {
        let (sender, receiver) = std::sync::mpsc::channel();
        let label = view.label().to_owned();
        view.with_webview(move |platform| {
            // SAFETY: Tauri hands out the live WKWebView on the main thread.
            let view = unsafe { Retained::retain(platform.inner().cast::<NSView>()) }.unwrap();
            TRACKED.with(|tracked| tracked.borrow_mut().insert(label, Weak::from_retained(&view)));
            sender.send(()).unwrap();
        })
        .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap();
    }

    /// Who holds the keyboard in a window, read on the main thread.
    pub struct Keyboard {
        pub on_screen: bool,
        pub key_window: bool,
        /// The first responder is the WKWebView or a view inside it.
        pub in_page: bool,
        /// The first responder is the stand-in cover.
        pub in_cover: bool,
        /// The first responder's class, for the record.
        pub holder: String,
    }

    pub fn keyboard(window: &WebviewWindow) -> Keyboard {
        let (sender, receiver) = std::sync::mpsc::channel();
        window
            .with_webview(move |platform| {
                // SAFETY: Tauri hands out the live WKWebView and its NSWindow
                // on the main thread.
                let page = unsafe { Retained::retain(platform.inner().cast::<NSView>()) }.unwrap();
                let window = unsafe { Retained::retain(platform.ns_window().cast::<NSWindow>()) }.unwrap();
                let responder = window.firstResponder();
                let holder = responder
                    .as_ref()
                    .map(|responder| responder.class().name().to_string_lossy().into_owned())
                    .unwrap_or_else(|| "none".to_owned());
                let view = responder.and_then(|responder| responder.downcast::<NSView>().ok());
                let in_page = view.as_ref().is_some_and(|view| view.isDescendantOf(&page));
                let in_cover = view.is_some_and(|view| view.downcast::<Cover>().is_ok());
                sender
                    .send(Keyboard {
                        on_screen: window.isVisible(),
                        key_window: window.isKeyWindow(),
                        in_page,
                        in_cover,
                        holder,
                    })
                    .unwrap();
            })
            .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap()
    }

    /// One key, down and up, sent through the window as AppKit sends a typed
    /// key: to whoever is its first responder.
    pub fn type_key(window: &WebviewWindow) {
        use objc2::{runtime::AnyObject, ClassType};
        use objc2_app_kit::{NSEvent, NSEventModifierFlags, NSEventType};
        use objc2_foundation::{NSPoint, NSProcessInfo, NSString};
        let (sender, receiver) = std::sync::mpsc::channel();
        window
            .with_webview(move |platform| {
                // SAFETY: Tauri hands out the live NSWindow on the main thread.
                let window = unsafe { Retained::retain(platform.ns_window().cast::<NSWindow>()) }.unwrap();
                let time = NSProcessInfo::processInfo().systemUptime();
                let context: Option<&AnyObject> = None;
                let keys = NSString::from_str("a");
                for kind in [NSEventType::KeyDown, NSEventType::KeyUp] {
                    // SAFETY: NSEvent's documented constructor and argument types.
                    let event: Option<Retained<NSEvent>> = unsafe {
                        msg_send![NSEvent::class(), keyEventWithType: kind, location: NSPoint::new(0., 0.),
                            modifierFlags: NSEventModifierFlags::empty(), timestamp: time,
                            windowNumber: window.windowNumber(), context: context, characters: &*keys,
                            charactersIgnoringModifiers: &*keys, isARepeat: false, keyCode: 0u16]
                    };
                    window.sendEvent(&event.unwrap());
                }
                sender.send(()).unwrap();
            })
            .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap();
    }

    /// Takes the keyboard from whoever has it and gives it to the page again.
    pub fn first_responder_afresh(window: &WebviewWindow) {
        let (sender, receiver) = std::sync::mpsc::channel();
        window
            .with_webview(move |platform| {
                // SAFETY: Tauri hands out the live WKWebView and its NSWindow
                // on the main thread.
                let page = unsafe { Retained::retain(platform.inner().cast::<NSView>()) }.unwrap();
                let window = unsafe { Retained::retain(platform.ns_window().cast::<NSWindow>()) }.unwrap();
                window.makeFirstResponder(None);
                window.makeFirstResponder(Some(&page));
                sender.send(()).unwrap();
            })
            .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap();
    }

    /// Whom `restored` gives a window's keyboard back to, for each holder a
    /// cover can have recorded. Each answer is "page", "same" (the recorded
    /// holder), "none" or "other".
    pub struct Restored {
        pub nothing: &'static str,
        pub window_itself: &'static str,
        pub content_view: &'static str,
        pub view_taken_out: &'static str,
        pub view_in_window: &'static str,
        /// With a second page on show: the window itself was recorded.
        pub two_pages: &'static str,
    }

    pub fn restored(window: &WebviewWindow) -> Restored {
        use avibe_desktop_lib::macos_first_responder::restored;
        use objc2_app_kit::NSResponder;
        use objc2_web_kit::WKWebView;
        let (sender, receiver) = std::sync::mpsc::channel();
        window
            .with_webview(move |platform| {
                let mtm = MainThreadMarker::new().unwrap();
                // SAFETY: Tauri hands out the live WKWebView and its NSWindow
                // on the main thread.
                let page = unsafe { Retained::retain(platform.inner().cast::<NSView>()) }.unwrap();
                let window = unsafe { Retained::retain(platform.ns_window().cast::<NSWindow>()) }.unwrap();
                let content = window.contentView().unwrap();
                let name = |answer: Option<Retained<NSResponder>>, before: Option<&NSResponder>| match answer {
                    None => "none",
                    Some(answer) if std::ptr::eq(&*answer, &**page as &NSResponder) => "page",
                    Some(answer) if before.is_some_and(|before| std::ptr::eq(&*answer, before)) => "same",
                    Some(_) => "other",
                };
                let asked =
                    |before: Option<Retained<NSResponder>>| name(restored(&window, before.clone()), before.as_deref());
                let itself: Retained<NSResponder> = Retained::into_super(window.clone());
                let tao: Retained<NSResponder> = Retained::into_super(content.clone());
                let out: Retained<Cover> = unsafe { msg_send![Cover::alloc(mtm), initWithFrame: content.bounds()] };
                let out: Retained<NSResponder> = Retained::into_super(Retained::into_super(out));
                // In the window's content, beside the page and hidden, so
                // that the page stays the one page on show.
                let inside: Retained<Cover> = unsafe { msg_send![Cover::alloc(mtm), initWithFrame: content.bounds()] };
                inside.setHidden(true);
                content.addSubview(&inside);
                let inside: Retained<NSResponder> = Retained::into_super(Retained::into_super(inside));
                let nothing = asked(None);
                let window_itself = asked(Some(itself.clone()));
                let content_view = asked(Some(tao));
                let view_taken_out = asked(Some(out));
                let view_in_window = asked(Some(inside));
                // A second page on show: nobody can be chosen for the user.
                let second: Retained<WKWebView> =
                    unsafe { msg_send![WKWebView::alloc(mtm), initWithFrame: content.bounds()] };
                content.addSubview(&second);
                let two_pages = asked(Some(itself));
                second.removeFromSuperview();
                sender
                    .send(Restored {
                        nothing,
                        window_itself,
                        content_view,
                        view_taken_out,
                        view_in_window,
                        two_pages,
                    })
                    .unwrap();
            })
            .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap()
    }

    /// Whether the tracked WKWebView has been deallocated.
    pub fn freed(app: &AppHandle, label: &str) -> bool {
        let (sender, receiver) = std::sync::mpsc::channel();
        let label = label.to_owned();
        app.run_on_main_thread(move || {
            let freed = TRACKED.with(|tracked| tracked.borrow()[&label].load().is_none());
            sender.send(freed).unwrap();
        })
        .unwrap();
        receiver.recv_timeout(std::time::Duration::from_secs(10)).unwrap()
    }
}

fn main() {
    let root = PathBuf::from(std::env::var_os("AVIBE_COOKIE_PROBE_ROOT").expect("explicit test root"));
    assert!(root.is_dir());
    let home = PathBuf::from(std::env::var_os("HOME").expect("test HOME"));
    assert!(home.starts_with(&root), "HOME must be inside the test root");
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let seen = Shared::default();
    let server_seen = seen.clone();
    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let seen = server_seen.clone();
            std::thread::spawn(move || serve(stream, seen));
        }
    });
    let app = tauri::Builder::default().build(tauri::generate_context!()).unwrap();
    let mut seen = Some(seen);
    app.run(move |app, event| {
        let tauri::RunEvent::Ready = event else { return };
        let Some(seen) = seen.take() else { return };
        // A visible, unfocused physical window, as the shell's main window is
        // while a Workbench is covered.
        tauri::window::WindowBuilder::new(app, "main")
            .inner_size(900., 600.)
            .focused(false)
            .build()
            .unwrap();
        let handle = app.clone();
        let root = root.clone();
        // Retirement must run off the UI thread, as the shell runs it.
        std::thread::spawn(move || {
            let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                let control = workbench(&handle, "control", true, Some(root.join("control")));
                #[cfg(target_os = "macos")]
                {
                    assert_no_url_before_navigation(&control);
                    println!("item 1: a web view that was never navigated has no URL, and asking for it is an error, not the end of the app");
                }
                start(&control, address, &seen);
                // Once navigated it has one, read the same way.
                assert_eq!(
                    control.url().expect("a navigated view has a URL").as_str(),
                    format!("http://{address}/page/control")
                );
                let disposable = workbench(&handle, "disposable", true, Some(root.join("disposable")));
                start(&disposable, address, &seen);
                let persistent = workbench(&handle, "persistent", false, None);
                start(&persistent, address, &seen);

                // A disposable store is retired the way sign-out, an
                // instance switch and a rebind retire it.
                let disposable_returned = retire(&handle, &disposable);
                // A persistent store goes through the same destruction
                // (`destroy_completed`, which `retire` ends with and which the
                // local Runtime and the account view use directly).
                let persistent_returned = retire(&handle, &persistent);
                assert_stopped(&handle, "disposable", &seen, disposable_returned);
                println!("item 2: instance_store::retire freed the WKWebView and stopped the page, its iframe and its event stream");
                assert_stopped(&handle, "persistent", &seen, persistent_returned);
                println!("item 2: retiring a persistent-store view freed the WKWebView and stopped the page, its iframe and its event stream");

                // The silence above is not WebKit idling a hidden page: the
                // hidden control view, never retired, still has its WKWebView
                // and its event stream, and its page still runs script.
                #[cfg(target_os = "macos")]
                assert!(!native::freed(&handle, "control"), "the control WKWebView was freed");
                assert!(stream_open(&seen, "control"), "the control event stream closed");
                let asked = now();
                control
                    .eval("fetch('/ping/control-eval', {cache: 'no-store'})")
                    .unwrap();
                wait_for("the hidden control page to run script", Duration::from_secs(10), || {
                    pings_since(&seen, "control-eval", asked) >= 1
                });
                let since = now() - CONTROL_WINDOW;
                println!(
                    "control: hidden and unretired, WKWebView alive, event stream open, script runs; in the last {CONTROL_WINDOW} ms its timers pinged {} times (iframe {}) and it answered {} events",
                    pings_since(&seen, "control", since),
                    pings_since(&seen, "control-frame", since),
                    pings_since(&seen, "control-stream", since),
                );
                let control_returned = retire(&handle, &control);
                assert_stopped(&handle, "control", &seen, control_returned);

                #[cfg(target_os = "macos")]
                {
                    use avibe_desktop_lib::macos_first_responder::give_to_page;
                    // For the record: a window of each kind without the
                    // shell's step.
                    let what = "a window built hidden and without focus, without the shell's step";
                    let plain = unfocused_window(&handle, "plain", false, Step::None, what);
                    brought_forward(&plain, what);
                    let what = "a window built on screen and without focus, without the shell's step";
                    let plain = unfocused_window(&handle, "plain-on-screen", true, Step::None, what);
                    brought_forward(&plain, what);
                    // The shell's two kinds of window, each with the step at
                    // the shell's moment for it. They are judged at the end,
                    // so that everything below is read first.
                    let what = "an app window (built hidden and without focus, the step a turn later)";
                    let app_window = unfocused_window(&handle, "app-window", false, Step::LaterTurn, what);
                    let hidden = brought_forward(&app_window, what).in_page;
                    let what = "the Mini window (built on screen and without focus, the step in the same turn)";
                    let summoned = unfocused_window(&handle, "summoned", true, Step::SameTurn, what);
                    let on_screen = brought_forward(&summoned, what).in_page;
                    // A view in the window that already holds the keyboard keeps it.
                    let what = "a window whose stand-in cover holds the keyboard";
                    let covered = unfocused_window(&handle, "covered", false, Step::None, what);
                    assert!(native::cover(&covered), "the stand-in cover did not get the keyboard");
                    give_to_page(&covered);
                    let before = native::keyboard(&covered);
                    assert!(
                        before.in_cover,
                        "the shell's step took the keyboard from a view that held it: first responder {}",
                        before.holder
                    );
                    let after = brought_forward(&covered, what);
                    assert!(
                        after.in_cover,
                        "bringing the window forward took the keyboard from the stand-in cover: first responder {}",
                        after.holder
                    );
                    assert!(
                        hidden && on_screen,
                        "a window built without focus does not give its page the keyboard once it is \
                         brought forward (app window: {hidden}, Mini window: {on_screen}); typing in it \
                         would do nothing until a click"
                    );
                    println!("item 3: a window built without focus gives its page the keyboard once it is brought forward, and leaves it with a view that already holds it");

                    // Whom the lock gives the keyboard back to at unlock.
                    let back = native::restored(&app_window);
                    println!(
                        "the keyboard goes back to: {} when nothing was recorded, {} for the window itself, {} for tao's content view, {} for a view taken out of the window, {} for a view still in it, {} for the window itself with two pages on show",
                        back.nothing,
                        back.window_itself,
                        back.content_view,
                        back.view_taken_out,
                        back.view_in_window,
                        back.two_pages
                    );
                    assert_eq!(
                        (
                            back.nothing,
                            back.window_itself,
                            back.content_view,
                            back.view_taken_out,
                            back.view_in_window,
                            back.two_pages
                        ),
                        ("page", "page", "page", "page", "same", "same"),
                        "a holder that is nobody in particular must give way to the one page on show; \
                         a view put into the window keeps the keyboard, and so does any holder when two pages are on show"
                    );
                    println!("item 4: at unlock the keyboard goes back to its holder if that is a view put into the window, and to the window's one page otherwise");

                    // A typed key, in the shell's order of calls. An app
                    // window is judged. A Show window is not yet: in two
                    // runs one of two heard nothing, the first built, in
                    // either order. So each order runs twice, alternating,
                    // with app windows before and after, and all is printed.
                    let typed = |label: &str, kind: Kind| typed_key_reaches_page(&handle, label, kind, address, &seen);
                    let without = typed("typed-1-without", Kind::WithoutStep);
                    let with = typed("typed-2-app", Kind::App) & typed("typed-3-app", Kind::App);
                    let shows = [
                        typed("typed-4-show", Kind::Show),
                        typed("typed-5-show-titlebar-first", Kind::ShowTitleBarFirst),
                        typed("typed-6-show", Kind::Show),
                        typed("typed-7-show-titlebar-first", Kind::ShowTitleBarFirst),
                    ];
                    let after = typed("typed-8-app", Kind::App);
                    println!("Show windows heard the typed key, in the order built: {shows:?}; the app window after them: {after}");
                    assert!(
                        !without,
                        "a window without the shell's step heard the typed key: this case no longer tells the step apart"
                    );
                    assert!(
                        with && after,
                        "a key typed into a new app window did not reach its page (before the Show windows: {with}, \
                         after them: {after}): the page is not the one that gets the keys once the window is \
                         navigated and brought forward"
                    );
                    println!("item 5: a key typed into a new app window reaches its page, and does not without the shell's step");
                }

                println!("retired workbench probe passed");
            }));
            handle.exit(if outcome.is_ok() { 0 } else { 1 });
        });
    });
}
