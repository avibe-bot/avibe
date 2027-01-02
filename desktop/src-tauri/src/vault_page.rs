//! The Vault sandbox's page, out of the app itself.
//!
//! Protected Vault steps are confirmed in a page of
//! `https://sandbox.avibe.bot`, in a frame of the Workbench and in a window of
//! its own (`macos_vault_window`). That name is what the passkeys belong to,
//! so it stays. Where the page comes from does not have to be the network:
//! this app carries it, and answers for that one name itself. Opening a
//! Protected entry of a home on this computer then needs no internet.
//!
//! How:
//!
//! - **The pages.** One per sandbox release that a stable Avibe this app can
//!   show asks for. They are compiled into the executable with the release
//!   files that name their sums, and every file is checked against its sum at
//!   every start. A page that does not match is not served.
//! - **The answer.** A listener on this computer's loopback address takes
//!   `CONNECT sandbox.avibe.bot:443`, speaks TLS with a certificate made at
//!   this start, and serves those files and nothing else. They are public
//!   files, so it asks nobody who they are.
//! - **The route.** The data store of a Workbench's web view sends that name,
//!   and only that, to the listener, without leave to go elsewhere when the
//!   listener does not answer (`store_routes`).
//! - **The certificate.** WebKit asks the app about it, and the app accepts
//!   exactly the one it made. `Info.plist` names the host in an App Transport
//!   Security exception, without which WebKit refuses whatever the app says;
//!   the exception alone accepts nothing.
//! - **What is left from before.** The network's page came under the same
//!   address, to be kept for a year, and WebKit takes what it has kept without
//!   asking anybody; a service worker registered under the name would answer in
//!   the page's place. Both are taken away at every start, before the page can
//!   be loaded. The page's own storage stays: it holds which approvals were
//!   already used.
//!
//! If any of this fails the page is not loaded, in the frame or in the window,
//! and the name leads nowhere: there is no way back to the network. The
//! Workbench learns from `window.__AVIBE_DESKTOP_VAULT_PAGES__` which releases
//! the app carries, an empty list if it cannot serve any, and says so.

use std::{
    cell::RefCell,
    collections::HashMap,
    io::Read,
    net::{Ipv4Addr, SocketAddrV4},
    sync::{Arc, OnceLock},
    time::Duration,
};

use base64::{engine::general_purpose::STANDARD, Engine};
use block2::{DynBlock, RcBlock};
use http_body_util::Full;
use hyper::{
    body::{Bytes, Incoming},
    header::{self, HeaderValue},
    Method, Request, Response, StatusCode,
};
use objc2::{
    msg_send,
    rc::Retained,
    runtime::{AnyObject, Imp, Sel},
    sel, ClassType, MainThreadMarker,
};
use objc2_foundation::{
    NSArray, NSSet, NSString, NSURLAuthenticationChallenge, NSURLAuthenticationMethodServerTrust, NSURLCredential,
    NSURLSessionAuthChallengeDisposition,
};
use objc2_security::SecTrust;
use objc2_web_kit::{
    WKUserScript, WKUserScriptInjectionTime, WKWebView, WKWebsiteDataRecord, WKWebsiteDataTypeDiskCache,
    WKWebsiteDataTypeFetchCache, WKWebsiteDataTypeMemoryCache, WKWebsiteDataTypeServiceWorkerRegistrations,
};
use sha2::{Digest, Sha256};
use tauri::{AppHandle, Manager, Webview};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::TcpStream,
    time::timeout,
};
use tokio_rustls::{rustls, TlsAcceptor};

pub(crate) const HOST: &str = "sandbox.avibe.bot";

/// The releases this app carries, newest first: the release file that names
/// every sum, and the files. The first is the one this Avibe itself asks for;
/// the others are those of the stable versions whose Workbench can open the
/// window in this app, for a home that runs one of them.
const CARRIED: [(&str, &[u8]); 5] = [
    (
        include_str!("../../../vibe/data/vault_sandbox_release.json"),
        include_bytes!("../vault-pages/bfd48841a73f427bcec0f24a33bd8b44580282678c1311b49aaa21252e1f2b9a.tar.gz"),
    ),
    (
        include_str!("../vault-pages/f97de79176370dcf3051854254aaaf283fe8a57365ce9fbf711e0746da7c72f3.json"),
        include_bytes!("../vault-pages/f97de79176370dcf3051854254aaaf283fe8a57365ce9fbf711e0746da7c72f3.tar.gz"),
    ),
    (
        include_str!("../vault-pages/06c70f760680ffcbe4550f8ab477be52d97ab2faa8642664502edced26ccdc8b.json"),
        include_bytes!("../vault-pages/06c70f760680ffcbe4550f8ab477be52d97ab2faa8642664502edced26ccdc8b.tar.gz"),
    ),
    (
        include_str!("../vault-pages/7f90ab8f63c9d9bb4ccccac6b98d9a925588deb7db00768e500d9631c3961370.json"),
        include_bytes!("../vault-pages/7f90ab8f63c9d9bb4ccccac6b98d9a925588deb7db00768e500d9631c3961370.tar.gz"),
    ),
    (
        include_str!("../vault-pages/31abc4f68a989990b27423d7121fd22cbf0068276ed5ff3afaf3a2b5296888c4.json"),
        include_bytes!("../vault-pages/31abc4f68a989990b27423d7121fd22cbf0068276ed5ff3afaf3a2b5296888c4.tar.gz"),
    ),
];

/// What the hosted page is served with (`vercel.json` of the sandbox).
const POLICY: &str = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'; worker-src 'none'; frame-ancestors http://localhost:* http://127.0.0.1:* http://[::1]:* https://*.avibe.bot https://avibe.bot";

/// Connections served at a time; WebKit opens a handful.
const SERVED: usize = 64;
/// How long a connection may take to say what it wants.
const PATIENCE: Duration = Duration::from_secs(10);
/// How long a connection is kept at all.
const LIFE: Duration = Duration::from_secs(300);
const HEAD_LIMIT: usize = 4096;
/// No release comes near it.
const UNPACKED_LIMIT: u64 = 16 * 1024 * 1024;

#[derive(serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct Release {
    algorithm: String,
    sandbox_origin: String,
    build_hash: String,
    resources: HashMap<String, String>,
    manifest_hash: String,
}

/// Every file of every release whose sums hold, by the path it is asked for.
#[derive(Default)]
struct Pages {
    files: HashMap<String, Bytes>,
    builds: Vec<String>,
}

impl Pages {
    fn carried() -> Self {
        let mut pages = Self::default();
        for (release, packed) in CARRIED {
            match files_of(release, packed) {
                Some((build, files)) => {
                    pages.builds.push(build);
                    pages.files.extend(files);
                }
                None => eprintln!("a Vault page in this app does not match its sums and is not served"),
            }
        }
        pages
    }
}

/// The files of one release, if it is whole: every file the release names is
/// there with the sum it names, and no other file is.
fn files_of(release: &str, packed: &[u8]) -> Option<(String, HashMap<String, Bytes>)> {
    let release: Release = serde_json::from_str(release).ok()?;
    if release.algorithm != "sha256" || release.sandbox_origin != format!("https://{HOST}") {
        return None;
    }
    let base = format!("/v/{}/", release.build_hash);
    let mut wanted = release.resources;
    wanted.insert(format!("{base}build-manifest.json"), release.manifest_hash);
    let mut files = HashMap::new();
    let mut archive = tar::Archive::new(flate2::read::GzDecoder::new(packed).take(UNPACKED_LIMIT));
    for entry in archive.entries().ok()? {
        let mut entry = entry.ok()?;
        let path = format!("{base}{}", entry.path().ok()?.to_str()?);
        let mut bytes = Vec::new();
        entry.read_to_end(&mut bytes).ok()?;
        let sum = format!("sha256-{}", STANDARD.encode(Sha256::digest(&bytes)));
        if wanted.remove(&path)? != sum {
            return None;
        }
        files.insert(path, Bytes::from(bytes));
    }
    wanted.is_empty().then_some((release.build_hash, files))
}

fn kind_of(path: &str) -> Option<&'static str> {
    Some(match path.rsplit_once('.')?.1 {
        "html" => "text/html; charset=utf-8",
        "js" => "application/javascript; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        _ => return None,
    })
}

fn answer(pages: &Pages, request: &Request<Incoming>) -> Response<Full<Bytes>> {
    respond(pages, request.method(), request.uri().path(), request.uri().query())
}

fn respond(pages: &Pages, method: &Method, path: &str, query: Option<&str>) -> Response<Full<Bytes>> {
    let file = pages.files.get(path).zip(kind_of(path)).filter(|_| query.is_none());
    let mut response = match file {
        Some((bytes, kind)) if method == Method::GET => {
            let mut response = Response::new(Full::new(bytes.clone()));
            response
                .headers_mut()
                .insert(header::CONTENT_TYPE, HeaderValue::from_static(kind));
            response
        }
        _ => {
            let mut response = Response::new(Full::default());
            *response.status_mut() = StatusCode::NOT_FOUND;
            response
        }
    };
    let headers = response.headers_mut();
    for (name, value) in [
        (header::CONTENT_SECURITY_POLICY, POLICY),
        (header::ACCESS_CONTROL_ALLOW_ORIGIN, "*"),
        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        (header::REFERRER_POLICY, "no-referrer"),
        // The next start has another app, and with it perhaps another page.
        (header::CACHE_CONTROL, "no-store"),
    ] {
        headers.insert(name, HeaderValue::from_static(value));
    }
    headers.insert("cross-origin-resource-policy", HeaderValue::from_static("cross-origin"));
    response
}

/// What is served, and the sum of the certificate it is served with.
struct Service {
    pages: Arc<Pages>,
    tls: TlsAcceptor,
    certificate: [u8; 32],
}

impl Service {
    fn make() -> Option<Self> {
        let pages = Pages::carried();
        if pages.builds.is_empty() {
            return None;
        }
        let (certificate, key) = certificate()?;
        let sum = Sha256::digest(&certificate).into();
        let provider = Arc::new(rustls::crypto::ring::default_provider());
        let mut config = rustls::ServerConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .ok()?
            .with_no_client_auth()
            .with_single_cert(vec![certificate], key)
            .ok()?;
        config.alpn_protocols = vec![b"http/1.1".to_vec()];
        Some(Self {
            pages: Arc::new(pages),
            tls: TlsAcceptor::from(Arc::new(config)),
            certificate: sum,
        })
    }
}

/// A certificate for the host that only this start of the app accepts. Its
/// key never leaves the process.
fn certificate() -> Option<(
    rustls::pki_types::CertificateDer<'static>,
    rustls::pki_types::PrivateKeyDer<'static>,
)> {
    use chrono::Datelike;
    let day = |offset: i64| {
        let day = chrono::DateTime::from_timestamp(
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .ok()?
                .as_secs() as i64
                + offset * 86_400,
            0,
        )?;
        Some(rcgen::date_time_ymd(day.year(), day.month() as u8, day.day() as u8))
    };
    let mut wanted = rcgen::CertificateParams::new(vec![HOST.to_owned()]).ok()?;
    wanted.distinguished_name = rcgen::DistinguishedName::new();
    wanted
        .distinguished_name
        .push(rcgen::DnType::CommonName, "Avibe, this computer");
    wanted.is_ca = rcgen::IsCa::ExplicitNoCa;
    wanted.key_usages = vec![rcgen::KeyUsagePurpose::DigitalSignature];
    wanted.extended_key_usages = vec![rcgen::ExtendedKeyUsagePurpose::ServerAuth];
    // Apple's systems refuse a server certificate that lasts longer than 825
    // days; the app does not run for one.
    (wanted.not_before, wanted.not_after) = (day(-2)?, day(365)?);
    let key = rcgen::KeyPair::generate().ok()?;
    let made = wanted.self_signed(&key).ok()?;
    let key = rustls::pki_types::PrivatePkcs8KeyDer::from(key.serialize_der());
    Some((made.der().clone(), key.into()))
}

/// The listener's address, which stays taken for as long as the app runs, and
/// what it serves, if it can.
pub(crate) struct Answerer {
    address: SocketAddrV4,
    service: Arc<Service>,
}

/// `None` inside: this app cannot answer, for as long as it runs.
pub(crate) static ANSWERER: OnceLock<Option<Answerer>> = OnceLock::new();

/// Where the name leads when there is no listener: a port of this computer
/// that nothing is expected to serve.
const NOWHERE: SocketAddrV4 = SocketAddrV4::new(Ipv4Addr::LOCALHOST, 1);

/// Starts the listener, once.
fn answerer() -> Option<&'static Answerer> {
    ANSWERER
        .get_or_init(|| {
            let service = Arc::new(Service::make()?);
            let listener = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).ok()?;
            listener.set_nonblocking(true).ok()?;
            let std::net::SocketAddr::V4(address) = listener.local_addr().ok()? else {
                return None;
            };
            tauri::async_runtime::spawn(serve(listener, service.clone()));
            Some(Answerer { address, service })
        })
        .as_ref()
}

async fn serve(listener: std::net::TcpListener, service: Arc<Service>) {
    let Ok(listener) = tokio::net::TcpListener::from_std(listener) else {
        return;
    };
    let room = Arc::new(tokio::sync::Semaphore::new(SERVED));
    loop {
        let Ok(place) = room.clone().acquire_owned().await else {
            return;
        };
        match listener.accept().await {
            Ok((stream, peer)) if peer.ip().is_loopback() => {
                let service = service.clone();
                tokio::spawn(async move {
                    let _place = place;
                    let _ = timeout(LIFE, connection(stream, &service)).await;
                });
            }
            Ok(_) => {}
            // Out of descriptors, or the peer was gone already: the listener
            // itself is still good.
            Err(_) => tokio::time::sleep(Duration::from_millis(100)).await,
        }
    }
}

async fn connection(mut stream: TcpStream, service: &Service) -> Option<()> {
    let accepted = timeout(PATIENCE, head(&mut stream)).await.ok()??;
    if !accepted {
        let _ = stream
            .write_all(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            .await;
        return None;
    }
    stream
        .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        .await
        .ok()?;
    let stream = timeout(PATIENCE, service.tls.accept(stream)).await.ok()?.ok()?;
    let pages = service.pages.clone();
    hyper::server::conn::http1::Builder::new()
        // A store keeps to a live connection whatever its routes say by then.
        .keep_alive(false)
        .serve_connection(
            hyper_util::rt::TokioIo::new(stream),
            hyper::service::service_fn(move |request| {
                let response = answer(&pages, &request);
                async move { Ok::<_, std::convert::Infallible>(response) }
            }),
        )
        .await
        .ok()
}

/// Reads the request head, byte for byte up to its end, and says whether it
/// asks for the one address this listener is for. `None` if it never ends.
async fn head(stream: &mut TcpStream) -> Option<bool> {
    let mut head = Vec::with_capacity(256);
    while !head.ends_with(b"\r\n\r\n") {
        if head.len() >= HEAD_LIMIT {
            return Some(false);
        }
        // Nothing beyond the head may be taken: TLS begins there.
        head.push(stream.read_u8().await.ok()?);
    }
    Some(asks_for_the_page(&head))
}

fn asks_for_the_page(head: &[u8]) -> bool {
    let line = head.split(|byte| *byte == b'\r').next().unwrap_or_default();
    line.eq_ignore_ascii_case(format!("CONNECT {HOST}:443 HTTP/1.1").as_bytes())
}

/// How long the page waits for a store to be cleared. The Workbench waits 15
/// seconds for the frame, so this ends first.
const CLEARING_LIMIT: Duration = Duration::from_secs(10);

thread_local! {
    static STATE: RefCell<State> = RefCell::new(State::default());
}

/// Main thread only.
#[derive(Default)]
struct State {
    /// A step of [`install`] failed: the page stays unloaded for this start.
    broken: bool,
    /// The stores being cleared of what an earlier page left.
    clearing: Vec<Clearing>,
    started: u64,
    /// Who waits for the page to be loadable, or to be known not to be.
    waiting: Vec<Waiter>,
}

struct Clearing {
    id: u64,
    /// It has taken longer than [`CLEARING_LIMIT`]: nobody waits for it, and
    /// until it ends the page is not loaded.
    overdue: bool,
}

type Waiter = Box<dyn FnOnce(bool)>;

impl State {
    fn start_clearing(&mut self) -> u64 {
        self.started += 1;
        self.clearing.push(Clearing {
            id: self.started,
            overdue: false,
        });
        self.started
    }

    fn shut(&self) -> bool {
        self.broken || self.clearing.iter().any(|one| one.overdue)
    }

    /// Whether the page may be loaded, or `None` while that is being waited for.
    fn ready(&self) -> Option<bool> {
        if self.shut() {
            Some(false)
        } else {
            self.clearing.is_empty().then_some(true)
        }
    }

    /// The clearing `id` names has ended, however late: what an earlier page
    /// left is gone.
    fn end_clearing(&mut self, id: u64) {
        self.clearing.retain(|one| one.id != id);
    }

    fn time_is_up(&mut self, id: u64) {
        if let Some(one) = self.clearing.iter_mut().find(|one| one.id == id) {
            one.overdue = true;
        }
    }
}

/// Whether this app cannot serve the page now. Never where [`install`] was not
/// called, as in the window's own probe. Main thread.
pub(crate) fn shut() -> bool {
    STATE.with_borrow(State::shut)
}

/// Calls `then` with whether the page may be loaded: at once, or when what an
/// earlier page left is gone or has taken too long. Main thread.
pub(crate) fn when_ready(then: impl FnOnce(bool) + 'static) {
    match STATE.with_borrow(State::ready) {
        Some(ready) => then(ready),
        None => STATE.with_borrow_mut(|state| state.waiting.push(Box::new(then))),
    }
}

/// Changes the state and tells those who waited, if there is something to tell.
fn change(what: impl FnOnce(&mut State)) {
    let told = STATE.with_borrow_mut(|state| {
        what(state);
        state.ready().map(|ready| (ready, std::mem::take(&mut state.waiting)))
    });
    if let Some((ready, waiting)) = told {
        for waiter in waiting {
            waiter(ready);
        }
    }
}

/// Makes `window`'s web view take the page from this app, in its frames and in
/// every window opened from it, which share its data store.
pub(crate) fn install(window: &Webview) {
    let app = window.app_handle().clone();
    let _ = window.with_webview(move |platform| {
        let Some(mtm) = MainThreadMarker::new() else {
            return;
        };
        // SAFETY: Tauri hands out the live WKWebView, on the main thread, for
        // the duration of this closure.
        let Some(webview) = (unsafe { Retained::retain(platform.inner().cast::<WKWebView>()) }) else {
            return;
        };
        let answerer = answerer();
        let routed = crate::store_routes::keep(
            &webview,
            mtm,
            &crate::store_routes::Route {
                host: HOST,
                listener: answerer.map_or(NOWHERE, |answerer| answerer.address),
                login: None,
                failover: false,
            },
        );
        if answerer.is_none() || !routed || !answers_challenges(&webview) {
            eprintln!("this app cannot serve the Vault's page; it stays shut");
            change(|state| state.broken = true);
        }
        clear_leftovers(&webview, &app);
        crate::passkey_question::install(&webview, HOST, mtm);
        let builds = answerer
            .filter(|_| !shut())
            .map(|answerer| answerer.service.pages.builds.as_slice());
        // SAFETY: Main thread; the script is made of constants and sums.
        unsafe {
            let script = WKUserScript::initWithSource_injectionTime_forMainFrameOnly(
                mtm.alloc(),
                &NSString::from_str(&marker(builds.unwrap_or_default())),
                WKUserScriptInjectionTime::AtDocumentStart,
                true,
            );
            webview.configuration().userContentController().addUserScript(&script);
        }
    });
}

/// Tells the Workbench which releases of the page this app carries.
fn marker(builds: &[String]) -> String {
    format!(
        "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_VAULT_PAGES__', {{ value: Object.freeze({}) }});",
        serde_json::to_string(builds).expect("a list of sums")
    )
}

/// Takes away what can answer in the page's place without this app being
/// asked: kept copies of an earlier page, and service workers it registered.
/// WebKit holds both by site, so those of every host of `avibe.bot` go; they
/// come again when a page of theirs is loaded. Sign-ins and storage stay.
fn clear_leftovers(webview: &WKWebView, app: &AppHandle) {
    // SAFETY: Main thread; the store lives as long as the web view, and WebKit
    // calls each block once, on the main thread.
    unsafe {
        let store = webview.configuration().websiteDataStore();
        if !store.isPersistent() {
            return;
        }
        let id = STATE.with_borrow_mut(State::start_clearing);
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            tokio::time::sleep(CLEARING_LIMIT).await;
            let _ = app.run_on_main_thread(move || change(|state| state.time_is_up(id)));
        });
        let kinds = NSSet::from_slice(&[
            WKWebsiteDataTypeServiceWorkerRegistrations,
            WKWebsiteDataTypeDiskCache,
            WKWebsiteDataTypeMemoryCache,
            WKWebsiteDataTypeFetchCache,
        ]);
        let (held, asked) = (store.clone(), kinds.clone());
        let found = RcBlock::new(move |records: std::ptr::NonNull<NSArray<WKWebsiteDataRecord>>| {
            let left: Vec<_> = records
                .as_ref()
                .iter()
                .filter(|record| holds_host(&record.displayName().to_string()))
                .collect();
            held.removeDataOfTypes_forDataRecords_completionHandler(
                &asked,
                &NSArray::from_retained_slice(&left),
                &RcBlock::new(move || change(|state| state.end_clearing(id))),
            );
        });
        store.fetchDataRecordsOfTypes_completionHandler(&kinds, &found);
    }
}

/// Whether what WebKit keeps under `site` includes the host's.
fn holds_host(site: &str) -> bool {
    HOST == site || HOST.strip_suffix(site).is_some_and(|rest| rest.ends_with('.'))
}

type Completion = DynBlock<dyn Fn(NSURLSessionAuthChallengeDisposition, *mut NSURLCredential)>;
type ChallengeImp =
    unsafe extern "C-unwind" fn(&AnyObject, Sel, &WKWebView, &NSURLAuthenticationChallenge, &Completion);

/// Makes the app answer for this web view when WebKit asks about a
/// certificate. wry's navigation delegate has no such method, and one class
/// serves every web view wry builds, so it is added once. `false` when a
/// method of that name is there and is not this one.
fn answers_challenges(webview: &WKWebView) -> bool {
    let selector = sel!(webView:didReceiveAuthenticationChallenge:completionHandler:);
    // SAFETY: Main thread; the delegate is a live object.
    let Some(delegate) = (unsafe { webview.navigationDelegate() }) else {
        return false;
    };
    let object: &AnyObject = delegate.as_ref();
    let class = object.class();
    // SAFETY: The implementation has the signature the selector declares.
    let ours = unsafe { std::mem::transmute::<ChallengeImp, Imp>(did_receive_challenge) };
    if let Some(method) = class.instance_method(selector) {
        return std::ptr::fn_addr_eq(method.implementation(), ours);
    }
    // SAFETY: The class is live for the process; the encoding states no
    // result and three objects, the last a block. WebKit asks a delegate what
    // it can do once, when it is set, so this web view's is set again.
    unsafe {
        let added = objc2::ffi::class_addMethod(
            std::ptr::from_ref(class).cast_mut(),
            selector,
            ours,
            c"v@:@@@?".as_ptr(),
        );
        webview.setNavigationDelegate(None);
        webview.setNavigationDelegate(Some(&delegate));
        added.as_bool()
    }
}

unsafe extern "C-unwind" fn did_receive_challenge(
    _delegate: &AnyObject,
    _selector: Sel,
    _webview: &WKWebView,
    challenge: &NSURLAuthenticationChallenge,
    done: &Completion,
) {
    answer_challenge(challenge, done);
}

/// Accepts the certificate this app made for the host and refuses every other
/// for it. A certificate of any other host is checked as usual, and whatever
/// else WebKit asks is answered as if this app had no answer.
pub(crate) fn answer_challenge(challenge: &NSURLAuthenticationChallenge, done: &Completion) {
    let space = challenge.protectionSpace();
    // SAFETY: A constant of Foundation.
    let about_trust = *space.authenticationMethod() == *unsafe { NSURLAuthenticationMethodServerTrust };
    let elsewhere = if !about_trust {
        Some(NSURLSessionAuthChallengeDisposition::RejectProtectionSpace)
    } else if !space.host().to_string().eq_ignore_ascii_case(HOST) {
        Some(NSURLSessionAuthChallengeDisposition::PerformDefaultHandling)
    } else {
        None
    };
    if let Some(answer) = elsewhere {
        done.call((answer, std::ptr::null_mut()));
        return;
    }
    // SAFETY: The space is about a server's trust, so it has one, which lives
    // as long as the space.
    let trust: Option<&SecTrust> = unsafe {
        let trust: *const SecTrust = msg_send![&*space, serverTrust];
        trust.as_ref()
    };
    let credential = trust
        .filter(|trust| made_here(trust))
        .map(|trust| -> Retained<NSURLCredential> {
            // SAFETY: The class method of that name, with the trust it is for.
            unsafe { msg_send![NSURLCredential::class(), credentialForTrust: std::ptr::from_ref(trust)] }
        });
    match credential {
        Some(credential) => done.call((
            NSURLSessionAuthChallengeDisposition::UseCredential,
            Retained::as_ptr(&credential).cast_mut(),
        )),
        None => done.call((
            NSURLSessionAuthChallengeDisposition::CancelAuthenticationChallenge,
            std::ptr::null_mut(),
        )),
    }
}

/// Whether the certificate a server showed is the one this app made.
fn made_here(trust: &SecTrust) -> bool {
    let Some(answerer) = ANSWERER.get().and_then(Option::as_ref) else {
        return false;
    };
    // SAFETY: The chain is an array of certificates, the server's own first;
    // index 0 is asked only if there is one.
    let shown = unsafe {
        let Some(chain) = trust.certificate_chain().filter(|chain| chain.count() > 0) else {
            return false;
        };
        let Some(leaf) = chain
            .value_at_index(0)
            .cast::<objc2_security::SecCertificate>()
            .as_ref()
        else {
            return false;
        };
        leaf.data().to_vec()
    };
    Sha256::digest(shown)[..] == answerer.service.certificate
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pages() -> Pages {
        Pages::carried()
    }

    #[test]
    fn every_carried_page_matches_its_sums_and_the_first_is_the_one_this_avibe_asks_for() {
        let pages = pages();
        assert_eq!(pages.builds.len(), CARRIED.len());
        let asked: Release = serde_json::from_str(CARRIED[0].0).unwrap();
        assert_eq!(pages.builds[0], asked.build_hash);
        for path in asked.resources.keys() {
            assert!(pages.files.contains_key(path), "{path}");
        }
        assert_eq!(pages.files.len(), 4 * CARRIED.len());
    }

    #[test]
    fn a_page_with_a_changed_missing_or_added_file_is_not_served() {
        let (release, packed) = CARRIED[0];
        let (_, whole) = files_of(release, packed).unwrap();
        let base = whole
            .keys()
            .next()
            .unwrap()
            .splitn(4, '/')
            .take(3)
            .collect::<Vec<_>>()
            .join("/")
            + "/";
        let pack = |files: &[(&str, &[u8])]| {
            let mut archive = tar::Builder::new(flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::fast()));
            for (name, bytes) in files {
                let mut head = tar::Header::new_ustar();
                head.set_size(bytes.len() as u64);
                head.set_mode(0o644);
                archive.append_data(&mut head, name, *bytes).unwrap();
            }
            archive.into_inner().unwrap().finish().unwrap()
        };
        let all: Vec<(&str, &[u8])> = whole
            .iter()
            .map(|(path, bytes)| (&path[base.len()..], &bytes[..]))
            .collect();
        assert!(files_of(release, &pack(&all)).is_some());

        for left_out in 0..all.len() {
            let mut files = all.clone();
            files.remove(left_out);
            assert!(
                files_of(release, &pack(&files)).is_none(),
                "without {}",
                all[left_out].0
            );
            let mut files = all.clone();
            let changed = [files[left_out].1, b" "].concat();
            files[left_out].1 = &changed;
            assert!(
                files_of(release, &pack(&files)).is_none(),
                "changed {}",
                all[left_out].0
            );
        }
        let mut files = all.clone();
        files.push(("more.html", b"more"));
        assert!(files_of(release, &pack(&files)).is_none());
        // Files of one release under the sums of another.
        assert!(files_of(CARRIED[1].0, packed).is_none());
    }

    #[test]
    fn only_the_files_of_the_releases_are_answered() {
        let pages = pages();
        let asked: Release = serde_json::from_str(CARRIED[0].0).unwrap();
        let page = format!("/v/{}/index.html", asked.build_hash);
        let response = respond(&pages, &Method::GET, &page, None);
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], "text/html; charset=utf-8");
        assert_eq!(response.headers()[header::CONTENT_SECURITY_POLICY], POLICY);
        assert_eq!(response.headers()[header::ACCESS_CONTROL_ALLOW_ORIGIN], "*");
        for path in asked.resources.keys() {
            assert_eq!(
                respond(&pages, &Method::GET, path, None).status(),
                StatusCode::OK,
                "{path}"
            );
        }
        for (method, path, query) in [
            (Method::POST, page.as_str(), None),
            (Method::GET, page.as_str(), Some("a=b")),
            (Method::GET, "/", None),
            (Method::GET, "/index.html", None),
            (Method::GET, "/v/0000/index.html", None),
            (Method::GET, "/.well-known/webauthn", None),
        ] {
            let response = respond(&pages, &method, path, query);
            assert_eq!(response.status(), StatusCode::NOT_FOUND, "{method} {path}");
            assert_eq!(response.headers()[header::CONTENT_SECURITY_POLICY], POLICY);
        }
    }

    #[test]
    fn the_listener_is_for_one_address() {
        for (head, taken) in [
            (
                "CONNECT sandbox.avibe.bot:443 HTTP/1.1\r\nHost: sandbox.avibe.bot\r\n\r\n",
                true,
            ),
            ("CONNECT SANDBOX.avibe.bot:443 HTTP/1.1\r\n\r\n", true),
            ("CONNECT sandbox.avibe.bot:80 HTTP/1.1\r\n\r\n", false),
            ("CONNECT a.sandbox.avibe.bot:443 HTTP/1.1\r\n\r\n", false),
            ("CONNECT avibe.bot:443 HTTP/1.1\r\n\r\n", false),
            ("GET http://sandbox.avibe.bot/ HTTP/1.1\r\n\r\n", false),
            ("", false),
        ] {
            assert_eq!(asks_for_the_page(head.as_bytes()), taken, "{head:?}");
        }
    }

    #[test]
    fn who_waits_for_the_stores_hears_once_and_a_late_end_opens_the_next_try() {
        let mut state = State::default();
        assert_eq!(state.ready(), Some(true));
        let (first, second) = (state.start_clearing(), state.start_clearing());
        assert_eq!(state.ready(), None);
        state.end_clearing(first);
        assert_eq!(state.ready(), None, "one store is not cleared yet");
        state.end_clearing(second);
        assert_eq!(state.ready(), Some(true));
        // Its time runs out after it has ended: nothing.
        state.time_is_up(second);
        assert_eq!(state.ready(), Some(true));

        let late = state.start_clearing();
        state.time_is_up(late);
        assert!(state.shut(), "nobody waits for it, and nothing is loaded");
        assert_eq!(state.ready(), Some(false));
        state.end_clearing(late);
        assert_eq!(state.ready(), Some(true));

        state.broken = true;
        state.start_clearing();
        assert_eq!(state.ready(), Some(false), "there is nothing to wait for");

        // The same through the calls the web views make.
        let heard = std::rc::Rc::new(RefCell::new(Vec::new()));
        let wait = || {
            let heard = heard.clone();
            when_ready(move |ready| heard.borrow_mut().push(ready));
        };
        wait();
        let id = STATE.with_borrow_mut(State::start_clearing);
        wait();
        assert_eq!(*heard.borrow(), [true]);
        change(|state| state.time_is_up(id));
        wait();
        assert_eq!(*heard.borrow(), [true, false, false]);
        change(|state| state.end_clearing(id));
        wait();
        assert_eq!(*heard.borrow(), [true, false, false, true]);
    }

    #[test]
    fn what_webkit_keeps_for_the_site_is_found_by_its_name() {
        for (site, ours) in [
            ("avibe.bot", true),
            ("sandbox.avibe.bot", true),
            ("other-avibe.bot", false),
            ("vibe.bot", false),
            ("127.0.0.1", false),
            ("localhost", false),
        ] {
            assert_eq!(holds_host(site), ours, "{site}");
        }
    }

    #[test]
    fn the_page_learns_the_releases_on_the_top_level_document_only() {
        assert_eq!(
            marker(&[]),
            "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_VAULT_PAGES__', { value: Object.freeze([]) });"
        );
        assert!(marker(&pages().builds).contains(&format!("Object.freeze([\"{}\"", pages().builds[0])));
    }

    /// The whole way a browser takes, short of WebKit: CONNECT, TLS with the
    /// certificate of this start, one file.
    #[tokio::test]
    async fn a_file_is_served_over_tls_with_the_certificate_of_this_start() {
        let service = Arc::new(Service::make().unwrap());
        let listener = std::net::TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        listener.set_nonblocking(true).unwrap();
        let address = listener.local_addr().unwrap();
        let serving = tokio::spawn(serve(listener, service.clone()));

        let mut refused = TcpStream::connect(address).await.unwrap();
        refused
            .write_all(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            .await
            .unwrap();
        let mut said = String::new();
        refused.read_to_string(&mut said).await.unwrap();
        assert!(said.starts_with("HTTP/1.1 403 "), "{said}");

        let mut stream = TcpStream::connect(address).await.unwrap();
        stream
            .write_all(format!("CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n").as_bytes())
            .await
            .unwrap();
        let mut said = vec![0; b"HTTP/1.1 200 Connection Established\r\n\r\n".len()];
        stream.read_exact(&mut said).await.unwrap();
        assert!(said.starts_with(b"HTTP/1.1 200 "));

        // Every start makes another certificate; the client below knows this
        // one and no other.
        let (another, _) = certificate().unwrap();
        assert_ne!(<[u8; 32]>::from(Sha256::digest(&another)), service.certificate);
        #[derive(Debug)]
        struct Exactly([u8; 32]);
        impl rustls::client::danger::ServerCertVerifier for Exactly {
            fn verify_server_cert(
                &self,
                shown: &rustls::pki_types::CertificateDer<'_>,
                _: &[rustls::pki_types::CertificateDer<'_>],
                name: &rustls::pki_types::ServerName<'_>,
                _: &[u8],
                _: rustls::pki_types::UnixTime,
            ) -> Result<rustls::client::danger::ServerCertVerified, rustls::Error> {
                assert_eq!(name.to_str(), HOST);
                (<[u8; 32]>::from(Sha256::digest(shown)) == self.0)
                    .then(rustls::client::danger::ServerCertVerified::assertion)
                    .ok_or(rustls::Error::General("another certificate".into()))
            }
            fn verify_tls12_signature(
                &self,
                _: &[u8],
                _: &rustls::pki_types::CertificateDer<'_>,
                _: &rustls::DigitallySignedStruct,
            ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
                Ok(rustls::client::danger::HandshakeSignatureValid::assertion())
            }
            fn verify_tls13_signature(
                &self,
                _: &[u8],
                _: &rustls::pki_types::CertificateDer<'_>,
                _: &rustls::DigitallySignedStruct,
            ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
                Ok(rustls::client::danger::HandshakeSignatureValid::assertion())
            }
            fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
                rustls::crypto::ring::default_provider()
                    .signature_verification_algorithms
                    .supported_schemes()
            }
        }
        let config = rustls::ClientConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
            .with_safe_default_protocol_versions()
            .unwrap()
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(Exactly(service.certificate)))
            .with_no_client_auth();
        let mut stream = tokio_rustls::TlsConnector::from(Arc::new(config))
            .connect(HOST.try_into().unwrap(), stream)
            .await
            .unwrap();
        let build = &service.pages.builds[0];
        stream
            .write_all(format!("GET /v/{build}/build-manifest.json HTTP/1.1\r\nHost: {HOST}\r\n\r\n").as_bytes())
            .await
            .unwrap();
        let mut answer = Vec::new();
        let _ = stream.read_to_end(&mut answer).await;
        assert!(answer.starts_with(b"HTTP/1.1 200 OK"));
        assert!(answer.ends_with(&service.pages.files[&format!("/v/{build}/build-manifest.json")]));
        serving.abort();
    }
}
