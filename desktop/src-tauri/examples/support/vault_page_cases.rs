//! The Vault page out of the app itself, with a real WKWebView under the real
//! name, and no network.
//!
//! The Workbench stand-in is a loopback page. Its data store starts with a
//! route for every host of `avibe.bot`, to a listener of this probe's own that
//! refuses each CONNECT and writes down where it was to go. So whatever the
//! store does not send to the app's listener is seen here, and none of it
//! leaves the computer. What the app gives out is told from the network's by
//! its `Cache-Control`.
//!
//! `AVIBE_VAULT_WINDOW_PROBE_PAGE=carried` runs the shell's own install.
//! `=none` runs it in an app that cannot serve the page. `=used` runs it in an
//! app whose store has been in use: first two processes of an app without it
//! fill a lasting store, with the page from the network (this needs one) and
//! then with another page that is to be kept for a year; the third installs.

use std::{
    io::{Read, Write},
    net::{SocketAddr, SocketAddrV4, TcpListener},
    ptr::NonNull,
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, Receiver},
        Arc, Mutex,
    },
    time::{Duration, Instant},
};

use block2::RcBlock;
use objc2::{
    msg_send,
    rc::Retained,
    runtime::{AnyObject, Imp, NSObjectProtocol, Sel},
    sel, MainThreadMarker,
};
use objc2_app_kit::{NSApplication, NSView};
use objc2_foundation::{
    ns_string, NSArray, NSSet, NSURLAuthenticationChallenge, NSURLCredential, NSURLSessionAuthChallengeDisposition,
};
use objc2_web_kit::{WKWebView, WKWebsiteDataRecord};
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
    return { status: response.status, type: response.type, same: response.url === url, keep: response.headers.get('cache-control'), sum: 'sha256-' + btoa(String.fromCharCode(...new Uint8Array(sum))) };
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

/// What [`stranger`] gives out for every path: a page that says it is not the
/// carried one, to be kept as long as the network's.
const OTHER_PAGE: &str = "<!doctype html><title>another page</title><script>(window.opener || window.parent).postMessage({ type: 'another page' }, '*')</script>";

/// A listener for the name that speaks TLS with a certificate of its own, and
/// how often it was asked.
fn stranger() -> (SocketAddrV4, Arc<AtomicUsize>) {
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
    let asked = Arc::new(AtomicUsize::new(0));
    let count = asked.clone();
    tauri::async_runtime::spawn(async move {
        let listener = tokio::net::TcpListener::from_std(listener).unwrap();
        while let Ok((mut stream, _)) = listener.accept().await {
            let (acceptor, count) = (acceptor.clone(), count.clone());
            tokio::spawn(async move {
                let mut head = [0; 2048];
                let _ = stream.read(&mut head).await;
                let _ = stream.write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n").await;
                if let Ok(mut stream) = acceptor.accept(stream).await {
                    // WebKit also connects ahead and then asks for nothing.
                    if !matches!(stream.read(&mut head).await, Ok(read) if read > 0) {
                        return;
                    }
                    count.fetch_add(1, Ordering::SeqCst);
                    let _ = stream
                        .write_all(
                            format!(
                                "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nAccess-Control-Allow-Origin: *\r\nCache-Control: public, max-age=31536000, immutable\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{OTHER_PAGE}",
                                OTHER_PAGE.len()
                            )
                            .as_bytes(),
                        )
                        .await;
                    let _ = stream.shutdown().await;
                }
            });
        }
    });
    (address, asked)
}

/// Which run this is; the name is the value of `AVIBE_VAULT_WINDOW_PROBE_PAGE`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Run {
    Carried,
    None,
    /// The three processes of `used`, in this order.
    FromTheNetwork,
    AnotherPage,
    Used,
}

const STORE: &str = "AVIBE_VAULT_WINDOW_PROBE_STORE";

pub fn run(name: &str) {
    let run = match name {
        "carried" => Run::Carried,
        "none" => Run::None,
        "from-the-network" => Run::FromTheNetwork,
        "another-page" => Run::AnotherPage,
        "used" => Run::Used,
        other => panic!("no such run: {other}"),
    };
    // A lasting store that only these three processes have.
    let store = std::env::var(STORE).unwrap_or_else(|_| uuid::Uuid::new_v4().to_string());
    if run == Run::Used {
        for earlier in ["from-the-network", "another-page"] {
            let status = std::process::Command::new(std::env::current_exe().unwrap())
                .env("AVIBE_VAULT_WINDOW_PROBE_PAGE", earlier)
                .env(STORE, &store)
                .status()
                .unwrap();
            assert!(status.success(), "{earlier}");
        }
    }
    let store = *uuid::Uuid::parse_str(&store).unwrap().as_bytes();

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let workbench: tauri::Url = format!("http://{}/", listener.local_addr().unwrap()).parse().unwrap();
    let (tell, reports) = mpsc::channel();
    std::thread::spawn(move || serve(listener, tell));
    let proxy = TcpListener::bind("127.0.0.1:0").unwrap();
    let SocketAddr::V4(refuses) = proxy.local_addr().unwrap() else {
        unreachable!("bound to an IPv4 address")
    };
    let asked = Arc::new(Mutex::new(Vec::new()));
    let noted = asked.clone();
    std::thread::spawn(move || elsewhere(proxy, noted));

    let app = tauri::Builder::default().build(crate::context()).unwrap();
    let mut once = Some(reports);
    app.run(move |app, event| {
        if let tauri::RunEvent::ExitRequested { api, code: None, .. } = &event {
            api.prevent_exit();
        }
        let tauri::RunEvent::Ready = event else { return };
        let Some(reports) = once.take() else { return };
        let build = |label: &str, url: &tauri::Url| {
            let builder = WebviewWindowBuilder::new(app, label, WebviewUrl::External(url.clone()))
                .on_new_window(|_, _| NewWindowResponse::Deny);
            let builder = match run {
                Run::Carried | Run::None => builder.incognito(true),
                _ => builder.profile_identifier(store),
            };
            builder.build().unwrap()
        };
        // The page as a document of its own, which a store keeps apart from
        // the page in a frame.
        let alone = (!matches!(run, Run::Carried | Run::None)).then(|| build("alone", &"about:blank".parse().unwrap()));
        let cases = Cases {
            app: app.clone(),
            window: build("main", &workbench),
            alone,
            workbench: workbench.clone(),
            reports,
            asked: asked.clone(),
            refuses,
        };
        std::thread::spawn(move || {
            let failed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| cases.run(run))).is_err();
            println!("vault page, {run:?}: {}", if failed { "FAILED" } else { "passed" });
            std::process::exit(i32::from(failed));
        });
    });
}

/// Makes wry's web views take any certificate, so that a kept page can be put
/// under the address without the host's own key.
fn take_any_certificate(webview: &WKWebView) {
    type Say = NSURLSessionAuthChallengeDisposition;
    type Done = block2::DynBlock<dyn Fn(Say, *mut NSURLCredential)>;
    type Answer = unsafe extern "C-unwind" fn(&AnyObject, Sel, &WKWebView, &NSURLAuthenticationChallenge, &Done);
    unsafe extern "C-unwind" fn answer(
        _: &AnyObject,
        _: Sel,
        _: &WKWebView,
        challenge: &NSURLAuthenticationChallenge,
        done: &Done,
    ) {
        // SAFETY: WebKit passes a live challenge; its space has a trust or null.
        unsafe {
            let trust: *const objc2_security::SecTrust = msg_send![&*challenge.protectionSpace(), serverTrust];
            if trust.is_null() {
                done.call((Say::RejectProtectionSpace, std::ptr::null_mut()));
                return;
            }
            let credential: Retained<NSURLCredential> =
                msg_send![objc2::class!(NSURLCredential), credentialForTrust: trust];
            done.call((Say::UseCredential, Retained::as_ptr(&credential).cast_mut()));
        }
    }
    // SAFETY: Main thread; the implementation has the selector's signature.
    unsafe {
        let delegate = webview.navigationDelegate().unwrap();
        let object: &AnyObject = delegate.as_ref();
        let _ = objc2::ffi::class_addMethod(
            std::ptr::from_ref(object.class()).cast_mut(),
            sel!(webView:didReceiveAuthenticationChallenge:completionHandler:),
            std::mem::transmute::<Answer, Imp>(answer),
            c"v@:@@@?".as_ptr(),
        );
        webview.setNavigationDelegate(None);
        webview.setNavigationDelegate(Some(&delegate));
    }
}

/// What the pinned release is called and where it lies.
struct Pinned {
    release: Value,
    build: String,
    origin: String,
    page: String,
}

impl Pinned {
    fn read() -> Self {
        let release: Value =
            serde_json::from_str(include_str!("../../../../vibe/data/vault_sandbox_release.json")).unwrap();
        let build = release["buildHash"].as_str().unwrap().to_owned();
        let origin = release["sandboxOrigin"].as_str().unwrap().to_owned();
        let page = format!("{origin}/v/{build}/index.html");
        Self {
            release,
            build,
            origin,
            page,
        }
    }

    /// What the page says to its parent when it runs.
    fn ready(&self) -> Value {
        json!({ "from": self.origin, "type": "ready", "build": self.build })
    }
}

const TITLE: &str = "Avibe Vault Sandbox";

/// The status the real host gives for `url`, asked past WebKit.
fn answers(url: &str) -> String {
    let real = std::process::Command::new("/usr/bin/curl")
        .args(["--silent", "--max-time", "20", "--output", "/dev/null"])
        .args(["--write-out", "%{http_code}", url])
        .output()
        .unwrap();
    String::from_utf8_lossy(&real.stdout).into_owned()
}

struct Cases {
    app: AppHandle,
    window: WebviewWindow,
    alone: Option<WebviewWindow>,
    workbench: tauri::Url,
    reports: Receiver<Value>,
    asked: Arc<Mutex<Vec<String>>>,
    refuses: SocketAddrV4,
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
        Self::on(&self.window, then)
    }

    fn on<T: Send + 'static>(
        window: &WebviewWindow,
        then: impl FnOnce(&WKWebView, MainThreadMarker) -> T + Send + 'static,
    ) -> T {
        let (tell, told) = mpsc::channel();
        window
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
            .filter(|line| line.contains(&format!(" {}:443 ", vault_page::HOST)))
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

    /// The title the page has as a document of its own, in a plain web view.
    fn title_alone(&self, url: &str, anew: bool) -> String {
        let window = self.alone.as_ref().unwrap();
        window.navigate("about:blank".parse().unwrap()).unwrap();
        std::thread::sleep(Duration::from_millis(500));
        window.navigate(url.parse().unwrap()).unwrap();
        std::thread::sleep(Duration::from_secs(3));
        if anew {
            Self::on(window, |webview, _| {
                // SAFETY: Main thread; a live web view.
                unsafe { webview.reloadFromOrigin() };
            });
            std::thread::sleep(Duration::from_secs(3));
        }
        // SAFETY: As above.
        let title = Self::on(window, |webview, _| {
            unsafe { webview.title() }.map(|title| title.to_string())
        });
        println!("alone: {title:?}");
        title.unwrap_or_default()
    }

    /// The sites for which the store holds "https only" from an earlier visit.
    fn https_only(&self) -> Vec<String> {
        let (tell, told) = mpsc::channel();
        self.on_main(move |webview, _| {
            let kinds = NSSet::from_slice(&[ns_string!("_WKWebsiteDataTypeHSTSCache")]);
            let found = RcBlock::new(move |records: NonNull<NSArray<WKWebsiteDataRecord>>| {
                // SAFETY: WebKit passes a live array.
                let names = unsafe { records.as_ref() }
                    .iter()
                    .map(|record| unsafe { record.displayName() }.to_string());
                let _ = tell.send(names.collect::<Vec<_>>());
            });
            // SAFETY: Main thread; WebKit's own name for the kind, which it
            // ignores if it does not know it.
            unsafe {
                webview
                    .configuration()
                    .websiteDataStore()
                    .fetchDataRecordsOfTypes_completionHandler(&kinds, &found);
            }
        });
        let names = told.recv_timeout(Duration::from_secs(10)).expect("the store");
        println!("https only: {names:?}");
        names
    }

    fn holds_the_rule(&self) -> bool {
        self.https_only()
            .iter()
            .any(|site| vault_page::HOST.ends_with(site.as_str()))
    }

    /// Sends every host of the site, the page's included, to the listener that
    /// refuses and writes down.
    fn refuse_the_rest(&self) {
        let listener = self.refuses;
        assert!(self.on_main(move |webview, mtm| store_routes::set(
            webview,
            mtm,
            Some(&store_routes::Route {
                host: "avibe.bot",
                listener,
                login: None,
                failover: false,
            })
        )));
    }

    fn install(&self) {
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
        let (tell, told) = mpsc::channel();
        let began = Instant::now();
        self.on_main(move |_, _| {
            vault_page::when_ready(move |ready| {
                let _ = tell.send(ready);
            });
        });
        let ready = told
            .recv_timeout(Duration::from_secs(30))
            .expect("the store is cleared");
        println!("loadable: {ready}, after {:?}", began.elapsed());
        assert_eq!(ready, self.on_main(|_, _| !vault_page::shut()));
        self.reload();
    }

    /// The page in the sandbox's own window.
    fn opens_in_its_window(&self, pinned: &Pinned) {
        // A window appears only for the Workbench the user is looking at.
        self.on_main(|webview, mtm| {
            #[allow(deprecated)]
            NSApplication::sharedApplication(mtm).activateIgnoringOtherApps(true);
            if let Some(window) = webview.window() {
                window.makeKeyAndOrderFront(None);
            }
        });
        std::thread::sleep(Duration::from_secs(1));
        let opened = self.ask(
            "window",
            &format!("window.child = window.open('about:blank', '_blank', 'popup,width=400,height=500'); child.location.href = {:?} + '#mode=authorize&id=probe'; await pause(3000); return child !== null && !child.closed", pinned.page),
        );
        assert_eq!(opened, json!(true));
        assert_eq!(self.child_title().as_deref(), Some(TITLE));
        self.ask("closed", "child.close(); return true");
    }

    fn run(self, run: Run) {
        let pinned = Pinned::read();
        std::thread::sleep(Duration::from_millis(1500));
        match run {
            Run::Carried | Run::None => self.in_a_new_store(&pinned, run == Run::Carried),
            Run::FromTheNetwork => self.fill_from_the_network(&pinned),
            Run::AnotherPage => self.fill_with_another_page(&pinned),
            Run::Used => self.in_a_used_store(&pinned),
        }
    }

    /// As in every app before this one, the page comes from the network.
    fn fill_from_the_network(&self, pinned: &Pinned) {
        let page = &pinned.page;
        assert_eq!(
            self.ask("frame", &format!("return frame({page:?}, 20000)"))[0],
            pinned.ready()
        );
        assert_eq!(self.title_alone(page, false), TITLE);
        assert!(self.holds_the_rule(), "the network's page comes with \"https only\"");
        std::thread::sleep(Duration::from_secs(5));
    }

    /// Another page takes the kept one's place under the same address.
    fn fill_with_another_page(&self, pinned: &Pinned) {
        let page = &pinned.page;
        let (listener, asked) = stranger();
        Self::on(self.alone.as_ref().unwrap(), |webview, _| take_any_certificate(webview));
        assert!(self.on_main(move |webview, mtm| {
            take_any_certificate(webview);
            store_routes::set(
                webview,
                mtm,
                Some(&store_routes::Route {
                    host: vault_page::HOST,
                    listener,
                    login: None,
                    failover: false,
                }),
            )
        }));
        let read = self.ask(
            "read anew",
            &format!("return (await fetch({page:?}, {{ cache: 'reload', mode: 'cors', credentials: 'omit' }})).text()"),
        );
        assert_eq!(read, json!(OTHER_PAGE));
        assert_eq!(self.title_alone(page, true), "another page");
        println!("asked for the window: {}", asked.load(Ordering::SeqCst));
        assert_eq!(
            self.ask("frame", &format!("return frame({page:?}, 8000)"))[0]["type"],
            "another page"
        );
        println!("and for the frame: {}", asked.load(Ordering::SeqCst));
        assert_eq!(self.title_alone(page, false), "another page");
        println!("and for the window again: {}", asked.load(Ordering::SeqCst));
        // That both were kept is for the next process to show, which has nobody
        // to ask.
        // WebKit writes what it keeps a little later.
        std::thread::sleep(Duration::from_secs(5));
    }

    /// The first start of this app on a store that has been in use.
    fn in_a_used_store(&self, pinned: &Pinned) {
        let page = &pinned.page;
        self.refuse_the_rest();
        // The control: with nobody to ask, the store shows what it has kept.
        assert_eq!(
            self.ask("kept", &format!("return frame({page:?}, 8000)"))[0]["type"],
            "another page"
        );
        assert_eq!(self.title_alone(page, false), "another page");
        assert!(self.holds_the_rule());
        // It may have connected ahead; nobody there gave it a page.
        self.strayed();
        self.alone
            .as_ref()
            .unwrap()
            .navigate("about:blank".parse().unwrap())
            .unwrap();

        self.install();
        assert_eq!(
            self.ask("frame", &format!("return frame({page:?}, 15000)"))[0],
            pinned.ready()
        );
        self.opens_in_its_window(pinned);
        assert_eq!(self.strayed(), 0, "nothing may ask for the name elsewhere");
    }

    fn in_a_new_store(mut self, pinned: &Pinned, carried: bool) {
        let Pinned {
            release,
            build,
            origin,
            page,
        } = pinned;
        self.refuse_the_rest();
        // The control: what the count below means.
        let before = self.ask("before", &format!("return read({page:?})"));
        assert!(before.is_string(), "the page must not come from anywhere yet: {before}");
        assert!(self.strayed() > 0, "the probe must see where the store goes");

        if !carried {
            assert!(vault_page::ANSWERER.set(None).is_ok());
        }
        self.install();
        assert_eq!(self.on_main(|_, _| vault_page::shut()), !carried);
        let builds = self.ask("releases", "return window.__AVIBE_DESKTOP_VAULT_PAGES__");
        if !carried {
            assert_eq!(builds, json!([]), "the Workbench must learn that there is no page");
            // As the app is: with no other route to go on to, and the real host
            // within reach.
            self.on_main(|webview, mtm| store_routes::set(webview, mtm, None));
            assert_eq!(answers(page), "200", "this case needs the real host");
            assert!(self.ask("lookup", &format!("return read({page:?})")).is_string());
            assert_eq!(
                self.ask(
                    "window",
                    "const w = window.open('about:blank', '_blank', 'popup,width=400,height=500'); return w === null"
                ),
                json!(true)
            );
            return;
        }
        assert_eq!(builds[0], build.as_str());
        assert_eq!(builds.as_array().map(Vec::len), Some(5));

        // Every file, as the Workbench reads it before it opens anything.
        for (path, sum) in release["resources"].as_object().unwrap() {
            let read = self.ask("file", &format!("return read({:?})", format!("{origin}{path}")));
            assert_eq!(
                read,
                json!({ "status": 200, "type": "cors", "same": true, "keep": "no-store", "sum": sum }),
                "{path}"
            );
        }

        assert_eq!(
            self.ask("frame", &format!("return frame({page:?}, 15000)"))[0],
            pinned.ready()
        );
        self.opens_in_its_window(pinned);
        self.asks_the_mac();

        assert_eq!(self.strayed(), 0, "nothing may ask for the name elsewhere");

        // Plain http, another port and a child host have nobody here. Asked as
        // the app is, with no other route to go on to, and with the network
        // there.
        self.on_main(|webview, mtm| store_routes::set(webview, mtm, None));
        println!(
            "over plain http the real host answers {}",
            answers(&page.replace("https:", "http:"))
        );
        for url in [
            format!("http://{}/v/{build}/index.html", vault_page::HOST),
            format!("{origin}:8443/v/{build}/index.html"),
            format!("https://a.{}/v/{build}/index.html", vault_page::HOST),
        ] {
            let reached = format!(
                "return fetch({url:?}, {{ mode: 'no-cors', cache: 'no-store' }}).then(() => true, (e) => String(e))"
            );
            assert!(self.ask("refused", &reached).is_string(), "{url}");
        }

        // The direct path to an instance comes and goes; the page stays.
        let (listener, _) = stranger();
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
            self.ask("with a direct path", &format!("return (await read({page:?})).keep")),
            "no-store"
        );
        assert!(self.on_main(|webview, mtm| store_routes::set(webview, mtm, None)));
        assert_eq!(
            self.ask("without it again", &format!("return (await read({page:?})).keep")),
            "no-store"
        );

        // WebKit's network process ends and starts anew.
        self.refuse_the_rest();
        let network: i32 = self.on_main(|webview, _| {
            // SAFETY: Main thread; the method is WebKit's own, asked for first.
            unsafe {
                let store = webview.configuration().websiteDataStore();
                assert!(store.respondsToSelector(sel!(_networkProcessIdentifier)));
                msg_send![&*store, _networkProcessIdentifier]
            }
        });
        assert!(network > 0);
        // SAFETY: A process of this app's own web views.
        assert_eq!(unsafe { libc::kill(network, libc::SIGKILL) }, 0);
        std::thread::sleep(Duration::from_secs(1));
        let after = self.ask(
            "after the network process",
            &format!("return (await read({page:?})).keep"),
        );
        assert_eq!(after, "no-store");
        assert_eq!(self.strayed(), 0);

        // Without the route, in stores of their own, the name is refused
        // whoever answers: a stranger with a certificate of their own, and the
        // real host with the real one.
        self.other_window("stranger");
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
        assert!(self
            .ask("another certificate", &format!("return read({page:?})"))
            .is_string());
        assert_eq!(
            self.ask("in a frame", &format!("return frame({page:?}, 4000)")),
            json!([])
        );

        assert_eq!(answers(page), "200", "this case needs the real host");
        self.other_window("real");
        // Any other host is as it was.
        let other = "return fetch('https://avibe.bot/', { mode: 'no-cors', cache: 'no-store' }).then(() => true, (e) => String(e))";
        assert_eq!(self.ask("another host", other), json!(true));
        assert!(self
            .ask("the real certificate", &format!("return read({page:?})"))
            .is_string());
        assert_eq!(
            self.ask("in a frame", &format!("return frame({page:?}, 4000)")),
            json!([])
        );
    }

    /// The Workbench asks whether this Mac lets the app use the page's passkeys.
    /// This probe carries nobody's signature, so the Mac must never say yes.
    fn asks_the_mac(&self) {
        let ask = "window.webkit.messageHandlers.avibeVaultPasskey.postMessage(null)";
        let answer = self.ask("may the app", &format!("return {ask}"));
        assert!(answer == "unconfirmed" || answer == "unknown", "{answer}");
        assert_eq!(
            self.ask("asked twice at once", &format!("return Promise.all([{ask}, {ask}])")),
            json!([answer, answer]),
            "everybody who waits is answered"
        );
        let framed = format!(
            "const f = document.createElement('iframe'); document.body.append(f); return f.contentWindow.{}",
            ask.trim_start_matches("window.")
        );
        assert_eq!(
            self.ask("from a frame", &framed),
            "unknown",
            "only the page itself is answered"
        );
    }

    /// Goes on in a new window with a new store and no route.
    fn other_window(&mut self, label: &'static str) {
        let (tell, told) = mpsc::channel();
        let (app, workbench) = (self.app.clone(), self.workbench.clone());
        self.app
            .run_on_main_thread(move || {
                let window = WebviewWindowBuilder::new(&app, label, WebviewUrl::External(workbench))
                    .incognito(true)
                    .build()
                    .unwrap();
                let _ = tell.send(window);
            })
            .unwrap();
        self.window = told.recv_timeout(Duration::from_secs(10)).expect("another window");
        std::thread::sleep(Duration::from_millis(1500));
    }
}
