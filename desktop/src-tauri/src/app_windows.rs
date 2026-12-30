//! The single native owner for standalone Apps. Page input chooses bounded
//! launch metadata; the published Runtime chooses authority, origin and store.
use crate::instance_client::{self, AppRuntime};
use futures_util::{future::BoxFuture, future::Shared, FutureExt};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    sync::{
        atomic::{AtomicBool, AtomicU64, Ordering},
        Arc, Mutex, OnceLock,
    },
};
use tauri::{AppHandle, Manager, Webview, WebviewUrl, WebviewWindow, WebviewWindowBuilder};
use url::Url;

pub(crate) static LAUNCH_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
const WINDOW_PREFIX: &str = "avibe-app-";
const NEW_WINDOW_MARKER: &str = "--new-";
const MAX_REQUEST: usize = 32768;
const SAFE_INTEGER: u64 = 9_007_199_254_740_991;
pub(crate) const NATIVE_APP_WINDOW_MARKER: &str =
    "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_NATIVE_APP_WINDOW__', { value: true });";
/// Asks the page whether a close would discard its unsaved state. The answer is
/// a JSON string so the WebKit bridge never has to serialize a page object.
const CLOSE_GUARD_QUERY: &str = "(()=>{try{const g=window.__AVIBE_APP_WINDOW_CLOSE_GUARD__;const c=typeof g==='function'?g():null;return c?JSON.stringify({message:c.message,confirm:c.confirm,cancel:c.cancel}):''}catch(_){return ''}})()";
/// A page that does not answer in time closes as it did before it could ask.
const CLOSE_GUARD_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(2);
const CLOSE_GUARD_TEXT: usize = 512;
pub(crate) const PROTOCOL_SCRIPT: &str = concat!("if(window.self===window.top){Object.defineProperty(window,'__AVIBE_APP_LAUNCH_PROTOCOL__',{value:1});Object.defineProperty(window,'__AVIBE_APP_DOCUMENT__',{value:crypto.randomUUID()});}", include_str!("show_links.js"));

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Request {
    /// Native-verified shared link. Never accepted from the page launch payload.
    #[serde(skip)]
    pub shared_url: Option<Url>,
    pub app_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    pub new_window: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mode: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub origin: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub request_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub params: Option<Params>,
}
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Params {
    #[serde(skip_serializing_if = "Option::is_none")]
    path: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cwd: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    filename: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    name: Option<String>,
    #[serde(
        default,
        deserialize_with = "optional_mtime",
        skip_serializing_if = "Option::is_none"
    )]
    mtime: Option<Option<f64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    new_file_dir: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    root_dir: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    mime: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    line: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    column: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    end_column: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    initial_tab: Option<String>,
}
fn optional_mtime<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Option<Option<f64>>, D::Error> {
    Option::<f64>::deserialize(deserializer).map(Some)
}
fn bounded(value: &str, max: usize) -> bool {
    value.len() <= max && !value.contains('\0')
}
/// The title a repeated launch gives the window it reuses: its request's,
/// except for a Show window. Its page names it after the Show's current
/// title (`show_window_title`), and a Dock tile, a search result or an
/// in-flight request may still carry the Show's old name. A new Show window
/// still starts with the request's title until its page names it.
fn reused_title<'a>(target: &AppWindowTarget, request: &'a Request) -> Option<&'a str> {
    match target {
        AppWindowTarget::ShowPage(_) | AppWindowTarget::SharedShow(_) => None,
        AppWindowTarget::Builtin(_) => request.title.as_deref().filter(|title| !title.trim().is_empty()),
    }
}
fn request_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
}
impl Request {
    fn target(&self, protocol: bool) -> Result<AppWindowTarget, String> {
        let target = parse_target(&self.app_id, self.session_id.as_deref())?;
        if self.title.as_ref().is_some_and(|s| !bounded(s, 512)) {
            return Err("invalid_app_launch".into());
        }
        let rich = protocol
            || self.source.is_some()
            || self.mode.is_some()
            || self.origin.is_some()
            || self.request_id.is_some()
            || self.params.is_some();
        if rich
            && !(self.request_id.as_deref().is_some_and(request_id)
                && self.origin.as_ref().is_some_and(|s| bounded(s, 4096))
                && self.source.as_deref().is_some_and(|s| {
                    matches!(
                        s,
                        "dock"
                            | "apps-launcher"
                            | "library"
                            | "command-palette"
                            | "dock-shortcut"
                            | "show-control"
                            | "show-route"
                            | "file-browser"
                            | "chat-attachment"
                            | "deep-link"
                            | "show-link"
                    )
                })
                && self.mode.as_deref() == Some(if self.new_window { "newWindow" } else { "activate" }))
        {
            return Err("invalid_app_launch".into());
        }
        if let Some(params) = &self.params {
            params.validate(&self.app_id)?;
            if self.app_id == "showpage" {
                if let Some(path) = &params.path {
                    let url = Url::parse(&format!("https://show.invalid{path}")).map_err(|_| "invalid_app_launch")?;
                    if !path.starts_with("/show/")
                        || format!(
                            "{}{}{}",
                            url.path(),
                            url.query().map(|q| format!("?{q}")).unwrap_or_default(),
                            url.fragment().map(|h| format!("#{h}")).unwrap_or_default()
                        ) != *path
                        || crate::show_links::route(&url)
                            != self.session_id.clone().map(crate::show_links::Route::Private)
                    {
                        return Err("invalid_app_launch".into());
                    }
                }
            }
        }
        Ok(target)
    }
}
impl Params {
    fn validate(&self, app: &str) -> Result<(), String> {
        for value in [&self.path, &self.cwd, &self.new_file_dir, &self.root_dir]
            .into_iter()
            .flatten()
        {
            if !bounded(value, 4096) {
                return Err("invalid_app_launch".into());
            }
        }
        for value in [&self.filename, &self.name].into_iter().flatten() {
            if !bounded(value, 512) {
                return Err("invalid_app_launch".into());
            }
        }
        if self.mime.as_ref().is_some_and(|s| !bounded(s, 256))
            || self.mtime.flatten().is_some_and(|n| !n.is_finite())
            || self.line.is_some_and(|n| n == 0 || n > SAFE_INTEGER)
            || self.column.is_some_and(|n| n > SAFE_INTEGER)
            || self
                .end_column
                .is_some_and(|n| n > SAFE_INTEGER || n < self.column.unwrap_or(0))
            || self
                .initial_tab
                .as_deref()
                .is_some_and(|s| !matches!(s, "apps" | "showpages"))
        {
            return Err("invalid_app_launch".into());
        }
        let keys = serde_json::to_value(self).expect("params");
        for key in keys.as_object().expect("params object").keys() {
            let allowed = match app {
                "files" => matches!(key.as_str(), "path" | "rootDir"),
                "showpage" => key == "path",
                "terminal" => key == "cwd",
                "editor" => matches!(
                    key.as_str(),
                    "path" | "filename" | "mtime" | "newFileDir" | "rootDir" | "line" | "column" | "endColumn"
                ),
                "preview" => matches!(key.as_str(), "path" | "name" | "mime" | "mtime"),
                "library" => key == "initialTab",
                _ => false,
            };
            if !allowed {
                return Err("invalid_app_launch".into());
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum AppWindowTarget {
    Builtin(&'static str),
    ShowPage(String),
    SharedShow(String),
}
impl AppWindowTarget {
    fn base_label(&self) -> String {
        match self {
            Self::Builtin(id) => format!("{WINDOW_PREFIX}{id}"),
            Self::ShowPage(id) => format!("{WINDOW_PREFIX}show-{}", hex_encode(id.as_bytes())),
            Self::SharedShow(id) => format!("{WINDOW_PREFIX}share-{}", hex_encode(id.as_bytes())),
        }
    }
}
pub(crate) fn parse_target(app: &str, session: Option<&str>) -> Result<AppWindowTarget, String> {
    match (app, session) {
        ("files", None) => Ok(AppWindowTarget::Builtin("files")),
        ("terminal", None) => Ok(AppWindowTarget::Builtin("terminal")),
        ("editor", None) => Ok(AppWindowTarget::Builtin("editor")),
        ("preview", None) => Ok(AppWindowTarget::Builtin("preview")),
        ("library", None) => Ok(AppWindowTarget::Builtin("library")),
        ("models", None) => Ok(AppWindowTarget::Builtin("models")),
        ("showpage", Some(id)) if valid_show_session_id(id.trim()) => Ok(AppWindowTarget::ShowPage(id.trim().into())),
        ("sharedshow", Some(id)) if valid_show_session_id(id.trim()) => {
            Ok(AppWindowTarget::SharedShow(id.trim().into()))
        }
        _ => Err("invalid_app_launch".into()),
    }
}
fn valid_show_session_id(id: &str) -> bool {
    id.len() <= 128
        && id.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b':' | b'-'))
}
pub(crate) fn target_url(origin: &Url, target: &AppWindowTarget) -> Url {
    let mut url = origin.clone();
    match target {
        AppWindowTarget::Builtin(id) => url.set_path(&format!("/apps/{id}")),
        AppWindowTarget::ShowPage(id) => url.set_path(&format!("/apps/show/{}", id.replace(':', "%3A"))),
        AppWindowTarget::SharedShow(id) => url.set_path(&format!("/p/{id}/")),
    }
    url.set_query(Some("standalone=1"));
    url.set_fragment(None);
    url
}
pub(crate) fn is_app_window(label: &str) -> bool {
    label.starts_with(WINDOW_PREFIX)
}
fn same_origin(origin: &Url, url: &Url) -> bool {
    matches!(url.scheme(), "http" | "https")
        && origin.origin() == url.origin()
        && url.username().is_empty()
        && url.password().is_none()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Status {
    Opened,
    Fallback,
    Stale,
}
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct Outcome {
    pub request_id: String,
    pub status: Status,
}
#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct Snapshot {
    request_id: String,
    window_id: String,
    app_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    session_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    title: Option<String>,
    source: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    params: Option<Params>,
}
impl Snapshot {
    fn new(request: &Request, label: &str) -> Self {
        Self {
            request_id: request
                .request_id
                .clone()
                .unwrap_or_else(|| format!("legacy-{}", NEXT.fetch_add(1, Ordering::SeqCst))),
            window_id: label.into(),
            app_id: request.app_id.clone(),
            session_id: request.session_id.clone(),
            title: request.title.clone(),
            source: request.source.clone().unwrap_or_else(|| "dock".into()),
            params: request.params.clone(),
        }
    }
}
static NEXT: AtomicU64 = AtomicU64::new(1);

type LaunchOutcome = tokio::sync::watch::Sender<Option<Status>>;

/// Resource-table identity fences native handles even if Tauri reuses a label.
#[derive(Default)]
pub(crate) struct Document {
    resource: OnceLock<tauri::ResourceId>,
    generation: AtomicU64,
    invalidated: tokio::sync::Notify,
    outcomes: Mutex<BTreeMap<(u64, String), LaunchOutcome>>,
}
impl tauri::Resource for Document {}
impl Document {
    async fn wait_for_load(
        &self,
        current: impl FnOnce() -> bool,
        ready: &tokio::sync::Notify,
        deadline: tokio::time::Instant,
    ) -> bool {
        // Subscribe before checking the source so a reload or retirement cannot slip between them.
        let navigation = self.invalidated.notified();
        if !current() {
            return true;
        }
        tokio::select! {
            _ = navigation => true,
            result = tokio::time::timeout_at(deadline, ready.notified()) => result.is_ok(),
        }
    }
    fn begin_navigation(&self) {
        let mut outcomes = self.outcomes.lock().expect("outcomes");
        self.generation.fetch_add(1, Ordering::SeqCst);
        self.invalidated.notify_waiters();
        // Dropping the senders wakes replays still waiting on this document.
        outcomes.clear();
    }
    async fn launch_once(
        &self,
        generation: u64,
        id: &str,
        launch: impl std::future::Future<Output = Status>,
    ) -> Status {
        let key = (generation, id.to_owned());
        let replay = {
            let mut outcomes = self.outcomes.lock().expect("outcomes");
            if self.generation.load(Ordering::SeqCst) != generation {
                return Status::Stale;
            }
            match outcomes.entry(key.clone()) {
                std::collections::btree_map::Entry::Occupied(entry) => Some(entry.get().subscribe()),
                std::collections::btree_map::Entry::Vacant(entry) => {
                    entry.insert(tokio::sync::watch::channel(None).0);
                    None
                }
            }
        };
        if let Some(mut replay) = replay {
            return replay
                .wait_for(Option::is_some)
                .await
                .ok()
                .and_then(|value| *value)
                .unwrap_or(Status::Stale);
        }
        let status = launch.await;
        let outcomes = self.outcomes.lock().expect("outcomes");
        let Some(sender) = outcomes.get(&key) else {
            return Status::Stale;
        };
        sender.send_replace(Some(status));
        status
    }
    fn bind(self: &Arc<Self>, view: &Webview) {
        self.resource
            .get_or_init(|| view.resources_table().add_arc(self.clone()));
    }
    fn owns(self: &Arc<Self>, view: &Webview) -> bool {
        self.resource.get().is_some_and(|id| {
            view.resources_table()
                .get::<Self>(*id)
                .is_ok_and(|v| Arc::ptr_eq(&v, self))
        })
    }
}
#[derive(Default)]
struct Registry {
    documents: BTreeMap<String, Arc<Document>>,
    windows: BTreeMap<String, Arc<AppWindow>>,
    retired_work: RetiredWork<AppWindow>,
}
type CleanupResult = Result<(), String>;
type CleanupCompletion = Shared<BoxFuture<'static, CleanupResult>>;

/// One detached result owner per physical object. Concurrent callers join an
/// in-flight run and success is terminal; a failure is NOT cached forever, so
/// a later settle or close can verify whether the view and its directory are
/// now gone instead of wedging the app until restart.
#[derive(Default)]
struct Cleanup {
    state: Mutex<CleanupState>,
}
#[derive(Default)]
enum CleanupState {
    #[default]
    Idle,
    Running(CleanupCompletion),
    Succeeded,
}
impl Cleanup {
    fn succeeded(&self) -> bool {
        matches!(*self.state.lock().expect("cleanup"), CleanupState::Succeeded)
    }

    fn start(
        self: &Arc<Self>,
        work: impl std::future::Future<Output = CleanupResult> + Send + 'static,
        settled: impl FnOnce(&CleanupResult) + Send + 'static,
    ) -> CleanupCompletion {
        let mut state = self.state.lock().expect("cleanup");
        match &*state {
            CleanupState::Succeeded => return futures_util::future::ready(Ok(())).boxed().shared(),
            CleanupState::Running(completion) => return completion.clone(),
            CleanupState::Idle => {}
        }
        let cache = self.clone();
        let task = tauri::async_runtime::spawn(async move {
            let result = work.await;
            {
                let mut state = cache.state.lock().expect("cleanup");
                *state = if result.is_ok() {
                    CleanupState::Succeeded
                } else {
                    CleanupState::Idle
                };
            }
            settled(&result);
            result
        });
        let completion = async move { task.await.map_err(|error| error.to_string()).and_then(|result| result) }
            .boxed()
            .shared();
        *state = CleanupState::Running(completion.clone());
        completion
    }
}

fn retire_window_step<V, W>(
    observed: &AtomicBool,
    directory: &Mutex<Option<tempfile::TempDir>>,
    remove_timeout: std::time::Duration,
    find_webview: impl Fn() -> Option<V>,
    find_window: impl Fn() -> Option<W>,
    retire_webview: impl FnOnce(V) -> Result<(), String>,
    destroy_window: impl FnOnce(W) -> Result<(), String>,
) -> Result<(), String> {
    let step = if let Some(view) = find_webview() {
        observed.store(true, Ordering::SeqCst);
        let physical = find_window();
        let erased = retire_webview(view);
        let destroyed = physical.or_else(&find_window).map_or(Ok(()), destroy_window);
        erased.and(destroyed)
    } else if !observed.load(Ordering::SeqCst) {
        return Err("app_window_retirement_unobserved".to_owned());
    } else {
        find_window().map_or(Ok(()), destroy_window)
    };
    let removed = if find_webview().is_none() && find_window().is_none() {
        crate::instance_store::remove_store_directory_within(&mut directory.lock().expect("directory"), remove_timeout)
    } else {
        Err("app_window_still_registered".to_owned())
    };
    step.and(removed)
}

/// Shared discovery, independent of the live label index. Snapshots retain the
/// exact object and every waiter sees its same completion, including failures.
struct RetiredWork<T>(Vec<(String, Arc<T>)>);
impl<T> Default for RetiredWork<T> {
    fn default() -> Self {
        Self(Vec::new())
    }
}
impl<T> RetiredWork<T> {
    fn register(&mut self, label: &str, entry: &Arc<T>, retired: &AtomicBool, cleanup: &Cleanup) {
        retired.store(true, Ordering::SeqCst);
        if !cleanup.succeeded() && !self.0.iter().any(|(_, old)| Arc::ptr_eq(old, entry)) {
            self.0.push((label.to_owned(), entry.clone()));
        }
    }
    fn snapshot(&self) -> Vec<(String, Arc<T>)> {
        self.0.clone()
    }
    fn completed(&mut self, entry: &Arc<T>) {
        self.0.retain(|(_, old)| !Arc::ptr_eq(old, entry));
    }
}
fn remove_owned<T>(index: &mut BTreeMap<String, Arc<T>>, label: &str, entry: &Arc<T>) -> bool {
    if index.get(label).is_some_and(|current| Arc::ptr_eq(current, entry)) {
        index.remove(label);
        true
    } else {
        false
    }
}
#[derive(Default)]
struct Windows(Mutex<Registry>);
fn registry(app: &AppHandle) -> tauri::State<'_, Windows> {
    app.manage(Windows::default());
    app.state::<Windows>()
}
pub(crate) fn document(app: &AppHandle, label: &str) -> Arc<Document> {
    let doc = Arc::new(Document::default());
    let reg = registry(app);
    let mut reg = reg.0.lock().expect("app windows");
    // Closed Runtime resources have no future receiver. In-flight work keeps
    // its own Arc and still has to pass the native resource/document fence.
    reg.documents.retain(|label, _| app.get_webview(label).is_some());
    reg.documents.insert(label.into(), doc.clone());
    doc
}
pub(crate) fn document_load(view: &Webview, doc: &Arc<Document>, started: bool) {
    doc.bind(view);
    if started {
        doc.begin_navigation();
        #[cfg(any(windows, target_os = "macos"))]
        crate::instance_downloads::document_changed(view);
    }
}

/// Non-authorizing snapshot: download policy is decided by each native observer.
#[cfg(any(windows, target_os = "macos"))]
#[derive(Clone)]
pub(crate) struct DownloadDocument {
    view: Webview,
    doc: Arc<Document>,
    generation: u64,
}
#[cfg(any(windows, target_os = "macos"))]
impl DownloadDocument {
    pub(crate) fn capture(view: &Webview) -> Option<Self> {
        let reg = registry(view.app_handle());
        let doc = reg.0.lock().ok()?.documents.get(view.label())?.clone();
        doc.owns(view).then(|| Self {
            view: view.clone(),
            generation: doc.generation.load(Ordering::SeqCst),
            doc,
        })
    }
    pub(crate) fn current(&self) -> bool {
        self.doc.owns(&self.view) && self.doc.generation.load(Ordering::SeqCst) == self.generation
    }
    pub(crate) fn same(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.doc, &other.doc) && self.generation == other.generation
    }
    pub(crate) fn label(&self) -> &str {
        self.view.label()
    }
}
struct AppWindow {
    destination: Mutex<Url>,
    runtime: AppRuntime,
    document: Arc<Document>,
    target: AppWindowTarget,
    snapshot: Mutex<Snapshot>,
    directory: Mutex<Option<tempfile::TempDir>>,
    retired: AtomicBool,
    ready: tokio::sync::Notify,
    /// True once retirement has observed and acted on this window's WebView.
    observed: AtomicBool,
    /// A close or quit is asking this window's page; one question at a time.
    asking: AtomicBool,
    cleanup: Arc<Cleanup>,
}
#[derive(Clone)]
struct Source {
    runtime: AppRuntime,
    view: Webview,
    document: Arc<Document>,
    generation: u64,
    delivery: Option<avibe_runtime_host::deep_link::DeepLinkNavigation>,
    child: Option<Arc<AppWindow>>,
}
impl Source {
    fn capture(view: &Webview) -> Option<Self> {
        let app = view.app_handle();
        let reg = registry(app);
        let reg = reg.0.lock().ok()?;
        let doc = reg.documents.get(view.label())?.clone();
        if !doc.owns(view) {
            return None;
        }
        let child = reg.windows.get(view.label()).cloned();
        drop(reg);
        let runtime = if let Some(child) = &child {
            if matches!(child.target, AppWindowTarget::SharedShow(_))
                || child.retired.load(Ordering::SeqCst)
                || !child.runtime.current(app)
                || !view.url().is_ok_and(|url| same_origin(&child.runtime.origin, &url))
            {
                return None;
            }
            child.runtime.clone()
        } else {
            instance_client::app_runtime(view)?
        };
        Some(Self {
            runtime,
            view: view.clone(),
            generation: doc.generation.load(Ordering::SeqCst),
            document: doc,
            delivery: None,
            child,
        })
    }
    // Read only by the macOS share effects (`show_share::macos`).
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    fn document_current(&self) -> bool {
        !self
            .child
            .as_ref()
            .is_some_and(|entry| entry.retired.load(Ordering::SeqCst))
            && self.document.owns(&self.view)
            && self.document.generation.load(Ordering::SeqCst) == self.generation
    }
    fn current(&self) -> bool {
        if self
            .child
            .as_ref()
            .is_some_and(|entry| entry.retired.load(Ordering::SeqCst))
        {
            return false;
        }
        self.delivery.as_ref().is_none_or(|delivery| {
            self.view
                .app_handle()
                .state::<Mutex<crate::DeepLinks>>()
                .lock()
                .is_ok_and(|links| {
                    links.owns_app_launch(delivery)
                        && links.pending_for_owner(instance_client::presentation_owner(self.view.app_handle()))
                })
        }) && self.runtime.current(self.view.app_handle())
            && self.document.owns(&self.view)
            && self.document.generation.load(Ordering::SeqCst) == self.generation
            && self.view.url().is_ok_and(|url| same_origin(&self.runtime.origin, &url))
    }
}

/// Who may share a Show (`show_share`): the Workbench, or a Show app window
/// the shell opened for exactly one Show, both on this computer's Runtime. The
/// window's registered identity and current document decide it, never the
/// page's request; `current` turns false once that document is gone.
// Its route and current-document reads serve only the macOS share effects.
#[derive(Clone)]
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub(crate) struct ShareSource {
    source: Source,
    system_entry: bool,
    show: Option<String>,
    route: Option<String>,
}
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
impl ShareSource {
    /// The Show this window was opened for, or `None` for the Workbench.
    pub(crate) fn bound_show(&self) -> Option<&str> {
        self.show.as_deref()
    }
    /// The path the shell opened a Show window at, `/apps/show/<id>`.
    pub(crate) fn bound_route(&self) -> Option<&str> {
        self.route.as_deref()
    }
    pub(crate) fn current(&self) -> bool {
        self.source.current()
            && (self.show.is_some()
                || if self.system_entry {
                    instance_client::is_current_runtime(&self.source.view)
                } else {
                    crate::pet::is_workbench(&self.source.view)
                })
    }
    /// The same document is still loaded, read without a round trip through
    /// the event loop, so it holds on the main thread inside a WebView call.
    pub(crate) fn document_current(&self) -> bool {
        self.source.document_current()
    }
    /// The Runtime still holds its receipt (`AppRuntime::receipt_current`):
    /// safe on the main thread; the caller checks the URL.
    pub(crate) fn receipt_current(&self) -> bool {
        self.source.runtime.receipt_current(self.source.view.app_handle())
    }
    pub(crate) fn view(&self) -> &Webview {
        &self.source.view
    }
    pub(crate) fn origin(&self) -> &Url {
        &self.source.runtime.origin
    }
}
fn is_loopback(origin: &Url) -> bool {
    origin.scheme() == "http" && matches!(origin.host_str(), Some("127.0.0.1" | "[::1]"))
}
pub(crate) fn share_source(view: &Webview) -> Option<ShareSource> {
    capture_show_source(view, false)
}

/// Installation uses the coordinator's current Runtime receipt, including a
/// selected remote instance. Outbound sharing retains its loopback-only policy.
pub(crate) fn entry_source(view: &Webview) -> Option<ShareSource> {
    capture_show_source(view, true)
}

fn capture_show_source(view: &Webview, system_entry: bool) -> Option<ShareSource> {
    let source = Source::capture(view)?;
    if !system_entry && !is_loopback(&source.runtime.origin) {
        return None;
    }
    let mut route = None;
    let show = match &source.child {
        None => {
            if !(if system_entry {
                instance_client::is_current_runtime(view)
            } else {
                crate::pet::is_workbench(view)
            }) {
                return None;
            }
            None
        }
        Some(child) => {
            let AppWindowTarget::ShowPage(id) = &child.target else {
                return None;
            };
            // The document is still the Show route the shell opened.
            let expected = target_url(&source.runtime.origin, &child.target);
            if view.url().ok()?.path() != expected.path() {
                return None;
            }
            route = Some(expected.path().to_owned());
            Some(id.clone())
        }
    };
    let candidate = ShareSource {
        source,
        system_entry,
        show,
        route,
    };
    candidate.current().then_some(candidate)
}

fn snapshot_script(snapshot: &Snapshot, event: bool) -> String {
    let json = serde_json::to_string(snapshot).expect("snapshot");
    format!("if(window.self===window.top){{const value={json};window.__AVIBE_APP_LAUNCH__=value;try{{sessionStorage.setItem('__avibe_app_launch',JSON.stringify(value))}}catch{{}}{} }}",if event {"window.dispatchEvent(new CustomEvent('avibe:app-launch',{detail:value}));"} else {""})
}
fn initial_snapshot(snapshot: &Snapshot) -> String {
    let json = serde_json::to_string(snapshot).expect("snapshot");
    format!("if(window.self===window.top){{let value={json};try{{const saved=JSON.parse(sessionStorage.getItem('__avibe_app_launch')||'null');if(saved?.windowId===value.windowId)value=saved;}}catch{{}}window.__AVIBE_APP_LAUNCH__=value;}}")
}
fn parse_navigation(url: &Url) -> Option<Request> {
    if url.scheme() != "avibe-app"
        || url.host_str() != Some("launch")
        || !url.path().is_empty()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.port().is_some()
        || url.fragment().is_some()
        || url.as_str().len() > MAX_REQUEST * 3
    {
        return None;
    }
    let pairs: Vec<_> = url.query_pairs().collect();
    if pairs.len() != 1 || pairs[0].0 != "request" || pairs[0].1.len() > MAX_REQUEST {
        return None;
    }
    serde_json::from_str(&pairs[0].1).ok()
}

/// A click carries its original URL; only this document's native Runtime can
/// decide whether it names one of its Shows.
fn open_link(view: &Webview, navigation: &Url) {
    let Some((url, id)) = crate::show_links::parse_request(navigation) else {
        return;
    };
    let Some(source) = Source::capture(view) else { return };
    if crate::app_lock::is_locked(view.app_handle()) {
        return;
    }
    tauri::async_runtime::spawn(async move {
        if !source.current() {
            return;
        }
        let Some(client) = source.view.app_handle().try_state::<instance_client::Client>() else {
            return;
        };
        if !crate::show_links::current_instance(&url, &source.runtime.origin, &client.coordinator.state()) {
            crate::handle_new_window_request(url);
            return;
        }
        let (app_id, session, params, shared_url) = match crate::show_links::route(&url) {
            Some(crate::show_links::Route::Private(session)) => {
                let path = format!(
                    "{}{}{}",
                    url.path(),
                    url.query().map(|q| format!("?{q}")).unwrap_or_default(),
                    url.fragment().map(|h| format!("#{h}")).unwrap_or_default()
                );
                (
                    "showpage",
                    session,
                    Some(Params {
                        path: Some(path),
                        ..Params::default()
                    }),
                    None,
                )
            }
            Some(crate::show_links::Route::Shared(share)) => ("sharedshow", share, None, Some(url.clone())),
            None => return,
        };
        let request = Request {
            shared_url,
            app_id: app_id.into(),
            session_id: Some(session),
            title: None,
            new_window: false,
            source: Some("show-link".into()),
            mode: Some("activate".into()),
            origin: Some(source.runtime.origin.origin().ascii_serialization()),
            request_id: Some(id),
            params,
        };
        if launch(&source, &request, true).await == Status::Fallback && source.current() {
            crate::handle_new_window_request(url);
        }
    });
}
/// Both per-WebView and plugin paths call this; the first consumes the scheme.
/// Native WebView identity, not a page marker, admits the request.
pub(crate) fn navigation(view: &Webview, url: &Url) -> Option<bool> {
    if url.scheme() != "avibe-app" {
        return None;
    }
    if url.host_str() == Some("show-link") {
        open_link(view, url);
        return Some(false);
    }
    if crate::direct::shell::page_request(view, url) {
        return Some(false);
    }
    if close_navigation(url) {
        request_close(view);
        return Some(false);
    }
    let Some(request) = parse_navigation(url) else {
        return Some(false);
    };
    let Some(id) = request
        .request_id
        .as_deref()
        .filter(|id| request_id(id))
        .map(str::to_owned)
    else {
        return Some(false);
    };
    let Some(source) = Source::capture(view) else {
        return Some(false);
    };
    let source_for_callback = source.clone();
    // Correlate the result to the JS document too: queued eval cannot deliver
    // fallback into an exact-URL reload between native inspection and execution.
    let _=view.eval_with_callback("window.__AVIBE_APP_DOCUMENT__",move |raw| {
        let Some(token)=document_token_result(&raw) else {return};
        if !source_for_callback.current() {return;}
        let source_for_callback = source_for_callback.clone();
        let request = request.clone();
        let id = id.clone();
        tauri::async_runtime::spawn(async move {
            let status=launch(&source_for_callback,&request,true).await;
            if !source_for_callback.current() {return;}
            let value=serde_json::to_string(&Outcome{request_id:id,status}).expect("outcome");
            let token=serde_json::to_string(&token).expect("token");
            let _=source_for_callback.view.eval(format!("if(window.self===window.top&&window.__AVIBE_APP_DOCUMENT__==={token})window.dispatchEvent(new CustomEvent('avibe:app-launch-result',{{detail:{value}}}));"));
        });
    });
    Some(false)
}
/// `avibe-app://close`, exactly: a native App window's page asking for its
/// own ordinary close.
fn close_navigation(url: &Url) -> bool {
    url.scheme() == "avibe-app"
        && url.host_str() == Some("close")
        && url.path().is_empty()
        && url.query().is_none()
        && url.fragment().is_none()
        && url.username().is_empty()
        && url.password().is_none()
        && url.port().is_none()
}
/// Only a live App window's current document may close it, and only through
/// the same close a user starts, so its unsaved-state question still applies.
/// The Workbench and other windows are not App windows and are ignored.
fn request_close(view: &Webview) {
    let live = registry(view.app_handle())
        .0
        .lock()
        .expect("app windows")
        .windows
        .get(view.label())
        .is_some_and(|entry| !entry.retired.load(Ordering::SeqCst) && entry.document.owns(view));
    if live {
        let _ = view.window().close();
    }
}
pub(crate) fn navigation_for(app: &AppHandle, label: &str, doc: &Arc<Document>, url: &Url) -> bool {
    if url.scheme() != "avibe-app" {
        return true;
    }
    if let Some(view) = app.get_webview(label).filter(|view| doc.owns(view)) {
        navigation(&view, url);
    }
    false
}
pub(crate) fn child_navigation(view: &Webview, url: &Url) -> bool {
    let entry = registry(view.app_handle())
        .0
        .lock()
        .expect("app windows")
        .windows
        .get(view.label())
        .cloned();
    let Some(entry) = entry else { return false };
    if entry.retired.load(Ordering::SeqCst) || !entry.document.owns(view) || !entry.runtime.current(view.app_handle()) {
        return false;
    }
    let destination = entry.destination.lock().expect("destination").clone();
    if url.as_str() == "about:blank" || same_origin(&destination, url) {
        return true;
    }
    // A shared page's external identity-provider navigation needs the browser's
    // own admission flow. Never promote that provider to an App window origin.
    if matches!(entry.target, AppWindowTarget::SharedShow(_)) && matches!(url.scheme(), "http" | "https") {
        crate::handle_new_window_request(destination);
    }
    false
}
pub(crate) async fn open_legacy(view: &Webview, request: Request) -> Result<(), String> {
    let source = Source::capture(view).ok_or_else(|| "stale_app_launch".to_owned())?;
    match launch(&source, &request, false).await {
        Status::Fallback => Err("invalid_app_launch".into()),
        // Legacy callers treat any rejection as fallback. A stale request must
        // be consumed instead of reopening against a successor Runtime.
        Status::Opened | Status::Stale => Ok(()),
    }
}
/// System launchers must observe stale/failure, rather than treating either as
/// a successful legacy request or navigating the Workbench as a fallback.
/// An opened entry also names the window that shows it, which its launcher follows.
pub(crate) async fn open_system_entry(
    view: &Webview,
    request: Request,
    receipt: avibe_runtime_host::instance_client::coordinator::ShowReceipt,
) -> (Status, Option<String>) {
    let Some(source) = Source::capture(view) else {
        return (Status::Stale, None);
    };
    let _launch = LAUNCH_LOCK.lock().await;
    let status = launch_owned(&source, &request, false, Some(receipt), None).await;
    let label = match (status, request.target(false)) {
        (Status::Opened, Ok(target)) => {
            reusable(source.view.app_handle(), &target, &source.runtime).map(|(label, _)| label)
        }
        _ => None,
    };
    (status, label)
}
/// Bring an open, unretired app window to the front, as a launch that reuses it does.
pub(crate) fn focus(app: &AppHandle, label: &str) -> bool {
    let live = registry(app)
        .0
        .lock()
        .expect("app windows")
        .windows
        .get(label)
        .is_some_and(|entry| !entry.retired.load(Ordering::SeqCst));
    live && app.get_webview_window(label).is_some_and(|window| activate(&window))
}
/// The open window a non-new-window launch of `target` from `runtime` reuses.
fn reusable(app: &AppHandle, target: &AppWindowTarget, runtime: &AppRuntime) -> Option<(String, Arc<AppWindow>)> {
    let reg = registry(app);
    let reg = reg.0.lock().expect("app windows");
    let mut matches: Vec<_> = reg
        .windows
        .iter()
        .filter(|(_, e)| !e.retired.load(Ordering::SeqCst) && &e.target == target && e.runtime.same_document(runtime))
        .map(|(label, e)| (label.clone(), e.clone()))
        .collect();
    matches.sort_by_key(|(label, _)| (label != &target.base_label(), label.clone()));
    matches
        .into_iter()
        .find(|(label, _)| app.get_webview_window(label).is_some())
}
pub(crate) struct ShowLaunch {
    source: Source,
    request: Request,
}
pub(crate) fn prepare_show(
    view: &Webview,
    session: &str,
    delivery: avibe_runtime_host::deep_link::DeepLinkNavigation,
) -> Option<ShowLaunch> {
    let mut source = Source::capture(view)?;
    source.delivery = Some(delivery);
    let request = Request {
        shared_url: None,
        app_id: "showpage".into(),
        session_id: Some(session.into()),
        title: None,
        new_window: false,
        source: Some("deep-link".into()),
        mode: Some("activate".into()),
        origin: Some(source.runtime.origin.origin().ascii_serialization()),
        request_id: Some(format!("deep-link-{}", NEXT.fetch_add(1, Ordering::SeqCst))),
        params: None,
    };
    Some(ShowLaunch { source, request })
}
pub(crate) async fn open_show(launch_request: ShowLaunch) -> Status {
    let ShowLaunch { source, request } = launch_request;
    let token = document_token(&source.view).await;
    if !source.current() {
        return Status::Stale;
    }
    let status = launch(&source, &request, true).await;
    if !source.current() {
        return Status::Stale;
    }
    if status == Status::Fallback {
        let Some(_windows) = instance_client::lock_app_runtime(source.view.app_handle()).await else {
            return Status::Stale;
        };
        if !source.current() {
            return Status::Stale;
        }
        if let Some(token) = token {
            let snapshot = Snapshot::new(&request, source.view.label());
            let script = snapshot_script(&snapshot, true);
            let token = serde_json::to_string(&token).expect("token");
            let (tx, rx) = tokio::sync::oneshot::channel();
            let tx = Mutex::new(Some(tx));
            let submitted = source
                .view
                .eval_with_callback(
                    format!(
                        "(()=>{{if(window.__AVIBE_APP_DOCUMENT__!=={token})return false;{script};return true;}})()"
                    ),
                    move |raw| {
                        if let Some(tx) = tx.lock().expect("fallback deposit").take() {
                            let _ = tx.send(raw == "true");
                        }
                    },
                )
                .is_ok();
            let deposited = submitted
                && tokio::time::timeout(std::time::Duration::from_secs(5), rx)
                    .await
                    .is_ok_and(|value| value == Ok(true));
            if !deposited || !source.current() {
                return Status::Stale;
            }
        } else {
            return Status::Stale;
        }
    }
    status
}
async fn document_token(view: &Webview) -> Option<String> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    let tx = Mutex::new(Some(tx));
    view.eval_with_callback("window.__AVIBE_APP_DOCUMENT__", move |raw| {
        if let Some(tx) = tx.lock().expect("document token").take() {
            let _ = tx.send(document_token_result(&raw));
        }
    })
    .ok()?;
    tokio::time::timeout(std::time::Duration::from_secs(5), rx)
        .await
        .ok()?
        .ok()?
}
fn document_token_result(raw: &str) -> Option<String> {
    serde_json::from_str::<String>(raw)
        .ok()
        .filter(|token| !token.is_empty())
}
async fn launch(source: &Source, request: &Request, protocol: bool) -> Status {
    let status = launch_serialized(source, request, protocol).await;
    // A link received during an App build remains with the existing pending
    // owner. Wake it after both serializers are released, on every exit.
    crate::apply_pending_deep_link(source.view.app_handle());
    status
}
async fn launch_serialized(source: &Source, request: &Request, protocol: bool) -> Status {
    if !source.current() {
        return Status::Stale;
    }
    let launch = async {
        let status = with_launch_lock(|deadline| async move {
            if !source.current() {
                return Status::Stale;
            }
            launch_owned(source, request, protocol, None, Some(deadline)).await
        })
        .await;
        if status == Status::Fallback && !source.current() {
            Status::Stale
        } else {
            status
        }
    };
    match &request.request_id {
        Some(id) => source.document.launch_once(source.generation, id, launch).await,
        None => launch.await,
    }
}
async fn with_launch_lock<F: std::future::Future<Output = Status>>(
    launch: impl FnOnce(tokio::time::Instant) -> F,
) -> Status {
    // The browser stops listening after 10 seconds. Queueing behind another
    // launch must share the load budget and leave time for cleanup and reply.
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(5);
    let Ok(_launch) = tokio::time::timeout_at(deadline, LAUNCH_LOCK.lock()).await else {
        return Status::Fallback;
    };
    launch(deadline).await
}
async fn launch_owned(
    source: &Source,
    request: &Request,
    protocol: bool,
    show_receipt: Option<avibe_runtime_host::instance_client::coordinator::ShowReceipt>,
    deadline: Option<tokio::time::Instant>,
) -> Status {
    let Ok(target) = request.target(protocol) else {
        return Status::Fallback;
    };
    if request
        .origin
        .as_deref()
        .is_some_and(|expected| expected != source.runtime.origin.origin().ascii_serialization())
    {
        return Status::Fallback;
    }
    let app = source.view.app_handle();
    if let Some(url) = &request.shared_url {
        let Some(client) = app.try_state::<instance_client::Client>() else {
            return Status::Stale;
        };
        if !crate::show_links::current_instance(url, &source.runtime.origin, &client.coordinator.state()) {
            return Status::Stale;
        }
    }
    let destination = request
        .shared_url
        .clone()
        .unwrap_or_else(|| target_url(&source.runtime.origin, &target));
    let runtime_lock = instance_client::lock_app_runtime(app);
    let windows = if let Some(deadline) = deadline {
        match tokio::time::timeout_at(deadline, runtime_lock).await {
            Ok(windows) => windows,
            Err(_) => return Status::Fallback,
        }
    } else {
        runtime_lock.await
    };
    let Some(_windows) = windows else {
        return Status::Stale;
    };
    if !source.current() {
        return Status::Stale;
    }
    let existing = if request.new_window {
        None
    } else {
        reusable(app, &target, &source.runtime)
    };
    if let Some((label, entry)) = existing {
        let window = app.get_webview_window(&label).expect("registered app window");
        let snapshot = Snapshot::new(request, &label);
        if request.shared_url.is_some() {
            *entry.destination.lock().expect("destination") = destination.clone();
            if window.navigate(destination).is_err() {
                return Status::Fallback;
            }
        }
        *entry.snapshot.lock().expect("snapshot") = snapshot.clone();
        if let Some(title) = reused_title(&target, request) {
            let _ = window.set_title(title);
        }
        // The destination stays unchanged: repeated Editor/Terminal requests
        // update their consumer without replacing the live document or buffers.
        let _ = window.eval(snapshot_script(&snapshot, true));
        if let Some(receipt) = show_receipt {
            return activate_show(source, &window, receipt).await;
        }
        activate(&window);
        return if source.current() {
            Status::Opened
        } else {
            Status::Stale
        };
    }
    let base = target.base_label();
    let occupied = registry(app).0.lock().expect("app windows").windows.contains_key(&base);
    let label = if request.new_window || occupied || app.get_window(&base).is_some() {
        format!("{base}{NEW_WINDOW_MARKER}{}", NEXT.fetch_add(1, Ordering::SeqCst))
    } else {
        base
    };
    let directory = if source.runtime.disposable {
        let Ok(root) = app
            .path()
            .app_local_data_dir()
            .map(|path| path.join(crate::instance_store::INSTANCE_STORES_DIR))
        else {
            return Status::Fallback;
        };
        if std::fs::create_dir_all(&root).is_err() {
            return Status::Fallback;
        }
        match tempfile::tempdir_in(root) {
            Ok(dir) => Some(dir),
            Err(_) => return Status::Fallback,
        }
    } else {
        None
    };
    let path = directory.as_ref().map(|dir| dir.path().to_owned());
    let doc = document(app, &label);
    let snapshot = Snapshot::new(request, &label);
    let entry = Arc::new(AppWindow {
        destination: Mutex::new(destination.clone()),
        runtime: source.runtime.clone(),
        document: doc.clone(),
        target: target.clone(),
        snapshot: Mutex::new(snapshot.clone()),
        directory: Mutex::new(directory),
        retired: AtomicBool::new(false),
        ready: tokio::sync::Notify::new(),
        observed: AtomicBool::new(false),
        asking: AtomicBool::new(false),
        cleanup: Arc::new(Cleanup::default()),
    });
    registry(app)
        .0
        .lock()
        .expect("app windows")
        .windows
        .insert(label.clone(), entry.clone());
    // The direct session of the instance view this window was opened from,
    // if it has one; its route here where that can only be given now.
    let direct_route = crate::direct::shell::app_window_route(app, &source.runtime.origin).await;
    let app_for_nav = app.clone();
    let label_for_nav = label.clone();
    let doc_for_nav = doc.clone();
    let loaded_entry = entry.clone();
    let expected_url = destination.clone();
    let mut builder =
        WebviewWindowBuilder::new(app, &label, WebviewUrl::External("about:blank".parse().expect("blank")))
            .title(
                request
                    .title
                    .as_deref()
                    .filter(|s| !s.trim().is_empty())
                    .unwrap_or("Avibe"),
            )
            .inner_size(default_size(&target).0, default_size(&target).1)
            .min_inner_size(default_size(&target).0.min(720.), default_size(&target).1.min(480.))
            .center()
            .resizable(true)
            .decorations(true)
            .disable_drag_drop_handler()
            .visible(false)
            .focused(false)
            .incognito(source.runtime.disposable)
            .initialization_script(NATIVE_APP_WINDOW_MARKER)
            .initialization_script(crate::app_lock::VOICE_MARKER)
            .initialization_script(if matches!(target, AppWindowTarget::SharedShow(_)) {
                ""
            } else {
                PROTOCOL_SCRIPT
            })
            // Only a Show window learns it can share and export; `show_share` checks again.
            .initialization_script(if matches!(target, AppWindowTarget::ShowPage(_)) {
                format!(
                    "{}{}",
                    crate::show_share::show_window_markers(),
                    crate::show_entry::marker()
                )
            } else {
                String::new()
            })
            .initialization_script(initial_snapshot(&snapshot))
            .on_navigation(move |url| navigation_for(&app_for_nav, &label_for_nav, &doc_for_nav, url))
            .on_new_window(|url, _| crate::handle_new_window_request(url))
            .on_page_load(move |view, event| {
                document_load(
                    view.as_ref(),
                    &loaded_entry.document,
                    event.event() == tauri::webview::PageLoadEvent::Started,
                );
                if event.event() == tauri::webview::PageLoadEvent::Finished
                    && same_origin(&loaded_entry.runtime.origin, event.url())
                    && loaded_entry.runtime.current(view.app_handle())
                {
                    let snapshot = loaded_entry.snapshot.lock().expect("snapshot").clone();
                    let _ = view.eval(snapshot_script(&snapshot, true));
                    if event.url() == &expected_url {
                        loaded_entry.ready.notify_one();
                    }
                }
            });
    // A Show window is named after its Show, as its page names its document.
    if matches!(target, AppWindowTarget::ShowPage(_)) {
        builder = crate::show_window_title::follow(builder);
    }
    if let Some(path) = path {
        builder = builder.data_directory(path);
    }
    if let Some(proxy) = app
        .config()
        .app
        .windows
        .iter()
        .find(|window| window.label == crate::MAIN_WINDOW)
        .and_then(|window| window.proxy_url.clone())
    {
        builder = builder.proxy_url(proxy);
    }
    if let Some(arguments) = direct_route.as_ref().and_then(|route| route.arguments.as_deref()) {
        builder = builder.additional_browser_args(arguments);
    }
    // Its page is told this window's path, as its instance view's is.
    if source.runtime.disposable {
        if let Some(script) = crate::direct::shell::page_script(app, &label, &source.runtime.origin) {
            builder = builder.initialization_script(script);
        }
    }
    // As the instance view it was opened from: no notifications permission
    // for another computer's instance on Windows.
    if source.runtime.disposable && cfg!(windows) {
        builder = builder.on_permission_request(|_, kind| crate::direct::shell::remote_instance_permission(kind));
    }

    let window = match builder.build() {
        Ok(window) => window,
        Err(_) => {
            // A failed builder may still leave a native window. Its lifetime
            // must complete before the caller can take Workbench fallback.
            if let Some(window) = app.get_webview_window(&label) {
                entry.document.bind(window.as_ref());
                return discard(app, &label, entry, Status::Fallback, show_receipt.is_some()).await;
            }
            if app.get_window(&label).is_some() {
                // No WebView/store completion can be established from a
                // physical handle alone. Keep that exact failure discoverable.
                return discard(app, &label, entry, Status::Fallback, show_receipt.is_some()).await;
            }
            let reg = registry(app);
            let mut reg = reg.0.lock().expect("app windows");
            reg.windows.remove(&label);
            reg.documents.remove(&label);
            return Status::Fallback;
        }
    };
    entry.document.bind(window.as_ref());
    // Built hidden and without focus: its page gets the keyboard now, so
    // that typing works as soon as the window is brought forward.
    #[cfg(target_os = "macos")]
    crate::macos_first_responder::give_to_page(&window);
    if source.runtime.disposable {
        crate::direct::shell::app_window_created(app, &label, &source.runtime.origin, direct_route);
    }
    // ui/design: show-pages/desktop-native-controls/group-*. The shell owns the
    // four native buttons; existing web controls own annotation and sharing.
    #[cfg(target_os = "macos")]
    if matches!(target, AppWindowTarget::ShowPage(_)) && crate::show_share::supported() {
        let control_window = window.clone();
        let control_entry = entry.clone();
        let labels = [
            ("chat.showPage.annotate.toggle", "Annotate"),
            ("apps.window.openChat", "Open Chat"),
            ("chat.showPage.share", "Share"),
            ("apps.window.openInBrowser", "Open in Browser"),
        ]
        .map(|(key, fallback)| crate::product_text(key).unwrap_or_else(|| fallback.to_owned()));
        crate::macos_show_titlebar::install(
            &window,
            labels,
            target_url(&source.runtime.origin, &target),
            move |action| {
                use crate::macos_show_titlebar::Action;
                let app = control_window.app_handle();
                if control_entry.retired.load(Ordering::SeqCst) {
                    return;
                }
                let Some(main) = control_entry.runtime.webview(app) else {
                    return;
                };
                let AppWindowTarget::ShowPage(session) = &control_entry.target else {
                    return;
                };
                match action {
                    Action::Chat => {
                        // SPA navigation keeps this Runtime document and its Show windows alive.
                        let session = serde_json::to_string(session).expect("session is JSON");
                        let _ = main.eval(format!(
                            "window.dispatchEvent(new CustomEvent('avibe:desktop-show-chat',{{detail:{session}}}));"
                        ));
                        crate::focus_or_restore_main_window(app);
                    }
                    Action::Browser => {
                        let mut url = control_entry.runtime.origin.clone();
                        url.set_path(&format!("/show/{}/", session.replace(':', "%3A")));
                        url.set_query(None);
                        url.set_fragment(None);
                        tauri::async_runtime::spawn_blocking(move || {
                            if tauri_plugin_opener::open_url(url.as_str(), None::<&str>).is_err() {
                                eprintln!("failed to open the Show in the system browser");
                            }
                        });
                    }
                    _ => {}
                }
            },
        );
    }
    let cleanup_app = app.clone();
    let cleanup_label = label.clone();
    let cleanup_entry = entry.clone();
    window.on_window_event(move |event| {
        if let tauri::WindowEvent::CloseRequested { api, .. } = event {
            // User close uses the same store-completion owner as replacement,
            // after the page agrees to lose any unsaved state.
            api.prevent_close();
            let app = cleanup_app.clone();
            let label = cleanup_label.clone();
            let entry = cleanup_entry.clone();
            tauri::async_runtime::spawn(async move {
                settle_close(
                    &entry.retired,
                    &entry.asking,
                    async {
                        match app.get_webview_window(&label) {
                            Some(window) => confirm_discard(&app, &window).await,
                            None => true,
                        }
                    },
                    || async {
                        let _ = retire(&app, &label, &entry).await;
                    },
                )
                .await;
            });
        }
        if matches!(event, tauri::WindowEvent::Destroyed) {
            // Destruction is not evidence of cookie erasure. Keep the receipt
            // and directory until the existing retirement operation completes.
            drop(begin_retirement(&cleanup_app, &cleanup_label, &cleanup_entry));
            crate::direct::shell::poke(&cleanup_app);
            // Its Mac App launcher quits with the last window it follows.
            crate::show_entry::detach(&cleanup_app, &cleanup_label);
        }
    });
    let projected = if source.runtime.disposable {
        let runtime = source.runtime.webview(app);
        let destination = destination.clone();
        let child = window.as_ref().clone();
        let epoch = source.runtime.epoch.clone();
        let projected_source = source.clone();
        tokio::task::spawn_blocking(move || {
            let parent = runtime.ok_or_else(|| "stale".to_owned())?;
            epoch.check().map_err(|_| "stale".to_owned())?;
            let cookies = parent.cookies_for_url(destination).map_err(|_| "cookies".to_owned())?;
            if !projected_source.current() {
                return Err("stale".to_owned());
            }
            crate::instance_store::project(&child, &cookies, &epoch).map_err(|_| "projection".to_owned())
        })
        .await
        .is_ok_and(|result| result.is_ok())
    } else {
        true
    };
    let current = source.current();
    if !projected || !current {
        return discard(
            app,
            &label,
            entry,
            if current { Status::Fallback } else { Status::Stale },
            show_receipt.is_some(),
        )
        .await;
    }
    if window.navigate(destination).is_err() {
        return discard(app, &label, entry, Status::Fallback, show_receipt.is_some()).await;
    }
    if !source.current() {
        return discard(app, &label, entry, Status::Stale, show_receipt.is_some()).await;
    }
    // Navigation is asynchronous. Keep the white about:blank document hidden
    // until the app has loaded its themed document. System Show launches keep
    // their longer deadline and still acquire the activation effect afterwards.
    let strict = show_receipt.is_some();
    if strict || !matches!(target, AppWindowTarget::SharedShow(_)) {
        let deadline = deadline.unwrap_or_else(|| tokio::time::Instant::now() + std::time::Duration::from_secs(30));
        let timed_out = !source
            .document
            .wait_for_load(|| source.current(), &entry.ready, deadline)
            .await;
        if !source.current() || entry.retired.load(Ordering::SeqCst) {
            return discard(app, &label, entry, Status::Stale, strict).await;
        }
        if timed_out {
            let removed = retire_failed_launch(app, &label, &entry, strict).await;
            return discard_result(Status::Fallback, removed, false);
        }
    }
    if let Some(receipt) = show_receipt {
        let status = activate_show(source, &window, receipt).await;
        return if status == Status::Opened {
            status
        } else {
            discard(app, &label, entry, status, true).await
        };
    }
    activate(&window);
    Status::Opened
}
async fn discard(app: &AppHandle, label: &str, entry: Arc<AppWindow>, status: Status, strict: bool) -> Status {
    let removed = retire_failed_launch(app, label, &entry, strict).await;
    if !removed && strict {
        return Status::Fallback;
    }
    discard_result(status, removed, true)
}
async fn retire_failed_launch(app: &AppHandle, label: &str, entry: &Arc<AppWindow>, strict: bool) -> bool {
    let removed = retire(app, label, entry).await.is_ok();
    if !removed && strict {
        if let Some(client) = app.try_state::<instance_client::Client>() {
            client.coordinator.show_retirement_failed();
        }
    }
    removed
}
fn discard_result(status: Status, removed: bool, may_be_visible: bool) -> Status {
    if !removed && may_be_visible && status == Status::Fallback {
        Status::Opened
    } else {
        status
    }
}
async fn retire(app: &AppHandle, label: &str, entry: &Arc<AppWindow>) -> Result<(), String> {
    begin_retirement(app, label, entry).await
}

fn begin_retirement(app: &AppHandle, label: &str, entry: &Arc<AppWindow>) -> CleanupCompletion {
    {
        let reg = registry(app);
        let mut reg = reg.0.lock().expect("app windows");
        reg.retired_work.register(label, entry, &entry.retired, &entry.cleanup);
    }
    entry.ready.notify_one();
    entry.document.invalidated.notify_waiters();
    // Retirement hides the window before its store completes and it is
    // destroyed; its Mac App launcher stops standing for it now.
    crate::show_entry::detach(app, label);
    let app_owned = app.clone();
    let label_owned = label.to_owned();
    let owned = entry.clone();
    let cleanup_app = app.clone();
    let cleanup_label = label.to_owned();
    let cleanup_entry = entry.clone();
    entry.cleanup.start(
        async move {
            tokio::task::spawn_blocking(move || {
                retire_window_step(
                    &owned.observed,
                    &owned.directory,
                    crate::instance_store::DIRECTORY_REMOVE_TIMEOUT,
                    || {
                        app_owned
                            .get_webview_window(&label_owned)
                            .filter(|window| owned.document.owns(window.as_ref()))
                    },
                    || app_owned.get_window(&label_owned),
                    |window| {
                        let _ = window.hide();
                        if owned.runtime.disposable {
                            crate::instance_store::retire(window.as_ref())
                        } else {
                            crate::instance_store::destroy_completed(window.as_ref())
                        }
                    },
                    |window| crate::instance_store::destroy_window_completed(&window),
                )
            })
            .await
            .map_err(|error| error.to_string())
            .and_then(|result| result)
        },
        move |result| {
            if result.is_ok() {
                let reg = registry(&cleanup_app);
                let mut reg = reg.0.lock().expect("app windows");
                if remove_owned(&mut reg.windows, &cleanup_label, &cleanup_entry) {
                    remove_owned(&mut reg.documents, &cleanup_label, &cleanup_entry.document);
                }
                reg.retired_work.completed(&cleanup_entry);
            }
        },
    )
}
#[derive(Debug, Deserialize, PartialEq)]
struct CloseConfirmation {
    message: String,
    confirm: String,
    cancel: String,
}
/// The page's confirmation, or `None` when it has nothing to lose or answered
/// with something that cannot be shown as two distinct buttons.
fn close_confirmation_result(raw: &str) -> Option<CloseConfirmation> {
    let answer = serde_json::from_str::<String>(raw).ok()?;
    let confirmation = serde_json::from_str::<CloseConfirmation>(&answer).ok()?;
    let shown = |text: &str| !text.trim().is_empty() && bounded(text, CLOSE_GUARD_TEXT);
    (shown(&confirmation.message)
        && shown(&confirmation.confirm)
        && shown(&confirmation.cancel)
        && confirmation.confirm != confirmation.cancel)
        .then_some(confirmation)
}
async fn close_confirmation(window: &WebviewWindow) -> Option<CloseConfirmation> {
    let (tx, rx) = tokio::sync::oneshot::channel();
    let tx = Mutex::new(Some(tx));
    window
        .as_ref()
        .eval_with_callback(CLOSE_GUARD_QUERY, move |raw| {
            if let Some(tx) = tx.lock().expect("close guard").take() {
                let _ = tx.send(close_confirmation_result(&raw));
            }
        })
        .ok()?;
    tokio::time::timeout(CLOSE_GUARD_TIMEOUT, rx).await.ok()?.ok()?
}
/// Whether this window's page state may be discarded. A page with unsaved
/// state gets a native dialog in front of its own window; only its confirm
/// button discards. No answer, or nothing unsaved, discards as before.
pub(crate) async fn confirm_discard(app: &AppHandle, window: &WebviewWindow) -> bool {
    use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
    let Some(confirmation) = close_confirmation(window).await else {
        return true;
    };
    let (tx, rx) = tokio::sync::oneshot::channel();
    activate(window);
    if crate::app_lock::show_discard_question(app, window, move |confirmed| {
        let _ = tx.send(confirmed);
    }) {
        return rx.await.unwrap_or(false);
    }
    let (tx, rx) = tokio::sync::oneshot::channel();
    app.dialog()
        .message(confirmation.message)
        .title(window.title().unwrap_or_default())
        .kind(MessageDialogKind::Warning)
        .parent(window)
        .buttons(MessageDialogButtons::OkCancelCustom(
            confirmation.confirm,
            confirmation.cancel,
        ))
        .show(move |confirmed| {
            let _ = tx.send(confirmed);
        });
    rx.await.unwrap_or(false)
}
/// Whether any App window is open, so a quit has page state it might discard.
pub(crate) fn any_open(app: &AppHandle) -> bool {
    registry(app)
        .0
        .lock()
        .expect("app windows")
        .windows
        .values()
        .any(|entry| !entry.retired.load(Ordering::SeqCst))
}
/// A quit asks every App window the same question its own close does, one
/// window at a time. A single cancel keeps every window and ends the quit;
/// a window already asking for its own close also ends it, since that answer
/// is still the user's to give.
pub(crate) async fn confirm_discard_all(app: &AppHandle) -> bool {
    let entries: Vec<_> = registry(app)
        .0
        .lock()
        .expect("app windows")
        .windows
        .iter()
        .filter(|(_, entry)| !entry.retired.load(Ordering::SeqCst))
        .filter_map(|(label, entry)| Some((entry.clone(), app.get_webview_window(label)?)))
        .collect();
    confirm_in_turn(
        &entries,
        |(entry, _)| &entry.asking,
        |(_, window)| {
            let app = app.clone();
            let window = window.clone();
            async move { confirm_discard(&app, &window).await }
        },
    )
    .await
}
/// One user close at a time. Only a confirmed discard retires the window; a
/// cancel leaves it live, and a later close asks again.
async fn settle_close<R>(
    retired: &AtomicBool,
    asking: &AtomicBool,
    discard: impl std::future::Future<Output = bool>,
    retire: impl FnOnce() -> R,
) where
    R: std::future::Future<Output = ()>,
{
    if retired.load(Ordering::SeqCst) || asking.swap(true, Ordering::SeqCst) {
        return;
    }
    if discard.await {
        retire().await;
    }
    asking.store(false, Ordering::SeqCst);
}
/// Asks each window in turn. A cancel, or a window still answering its own
/// close, ends the round with every later window unasked.
async fn confirm_in_turn<W, F>(
    windows: &[W],
    asking: impl Fn(&W) -> &AtomicBool,
    mut discard: impl FnMut(&W) -> F,
) -> bool
where
    F: std::future::Future<Output = bool>,
{
    for window in windows {
        let gate = asking(window);
        if gate.swap(true, Ordering::SeqCst) {
            return false;
        }
        let confirmed = discard(window).await;
        gate.store(false, Ordering::SeqCst);
        if !confirmed {
            return false;
        }
    }
    true
}
pub(crate) fn close_all(app: &AppHandle) {
    close_matching(app, |_| true);
}

pub(crate) fn close_before(app: &AppHandle, generation: u64) {
    close_matching(app, |entry| entry.runtime.epoch.value < generation);
}

fn close_matching(app: &AppHandle, matches: impl Fn(&AppWindow) -> bool) {
    let entries = {
        let reg = registry(app);
        let mut reg = reg.0.lock().expect("app windows");
        let entries: Vec<_> = reg
            .windows
            .iter()
            .filter(|(_, entry)| matches(entry))
            .map(|(label, entry)| (label.clone(), entry.clone()))
            .collect();
        // Register the entire batch before releasing the discovery lock. Even
        // a window already closing belongs to this batch's settlement.
        for (label, entry) in &entries {
            reg.retired_work.register(label, entry, &entry.retired, &entry.cleanup);
        }
        entries
    };
    for (label, entry) in entries {
        if let Some(window) = app.get_webview_window(&label) {
            if entry.document.owns(window.as_ref()) {
                let _ = window.hide();
            }
        }
        drop(begin_retirement(app, &label, &entry));
    }
}
/// Join exactly the resources invalidation already retired. Never enumerate and
/// close the currently live windows to manufacture a completion signal.
pub(crate) async fn settle_retired(app: &AppHandle) -> Result<(), String> {
    let work = {
        let reg = registry(app);
        let registry = reg.0.lock().expect("app windows");
        registry.retired_work.snapshot()
    };
    let mut failure = None;
    for (label, entry) in work {
        if let Err(error) = retire(app, &label, &entry).await {
            failure.get_or_insert(error);
        }
    }
    failure.map_or(Ok(()), Err)
}
/// Replacement waits for all of the parent's stores. A failed native
/// completion stays owned and fails the replacement, while a later settle or
/// close retries and clears it once the view and its directory are both gone.
pub(crate) async fn close_runtime_completed(app: &AppHandle, parent: &str, physical: u64) -> Result<(), String> {
    let entries = {
        let reg = registry(app);
        let mut reg = reg.0.lock().expect("app windows");
        let live: Vec<_> = reg
            .windows
            .iter()
            .filter(|(_, entry)| entry.runtime.belongs_to(parent, physical))
            .map(|(label, entry)| (label.clone(), entry.clone()))
            .collect();
        for (label, entry) in &live {
            reg.retired_work.register(label, entry, &entry.retired, &entry.cleanup);
        }
        reg.retired_work
            .snapshot()
            .into_iter()
            .filter(|(_, entry)| entry.runtime.belongs_to(parent, physical))
            .collect::<Vec<_>>()
    };
    // Start the whole batch before yielding to the first completion.
    let completions: Vec<_> = entries
        .iter()
        .map(|(label, entry)| begin_retirement(app, label, entry))
        .collect();
    let mut result = Ok(());
    for completion in completions {
        if let Err(error) = completion.await {
            result = Err(error);
        }
    }
    result
}
async fn activate_show(
    source: &Source,
    window: &WebviewWindow,
    receipt: avibe_runtime_host::instance_client::coordinator::ShowReceipt,
) -> Status {
    let app = window.app_handle();
    let Some(client) = app.try_state::<instance_client::Client>() else {
        return Status::Stale;
    };
    let Some(effect) = client.coordinator.show_effect(receipt) else {
        return Status::Stale;
    };
    if !source.current() {
        return Status::Stale;
    }
    let window = window.clone();
    let runtime = source.runtime.clone();
    let handle = app.clone();
    let (tx, rx) = tokio::sync::oneshot::channel();
    if app
        .run_on_main_thread(move || {
            let status = if !effect.current() || !runtime.receipt_current(&handle) {
                Status::Stale
            } else if activate(&window) {
                Status::Opened
            } else {
                Status::Fallback
            };
            let _ = tx.send(status);
        })
        .is_err()
    {
        return Status::Fallback;
    }
    rx.await.unwrap_or(Status::Fallback)
}
fn activate(window: &WebviewWindow) -> bool {
    // OS presentation refusal leaves the same owned result, so it never
    // authorizes a competing Workbench fallback.
    window
        .unminimize()
        .and_then(|_| window.show())
        .and_then(|_| window.set_focus())
        .is_ok()
        && window.is_visible().unwrap_or(false)
        && !window.is_minimized().unwrap_or(true)
}
fn default_size(target: &AppWindowTarget) -> (f64, f64) {
    match target {
        AppWindowTarget::Builtin("terminal") => (820., 540.),
        AppWindowTarget::Builtin("editor") => (1000., 640.),
        AppWindowTarget::Builtin("preview") => (900., 640.),
        AppWindowTarget::Builtin("library") => (940., 640.),
        AppWindowTarget::Builtin("models") => (1040., 720.),
        AppWindowTarget::ShowPage(_) => (1040., 720.),
        _ => (920., 600.),
    }
}
fn hex_encode(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(all(target_os = "macos", feature = "show-window-probe"))]
#[path = "app_windows_probe.rs"]
mod probe;
#[cfg(all(target_os = "macos", feature = "show-window-probe"))]
pub(crate) use probe::run as run_probe;

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[tokio::test(start_paused = true)]
    async fn interrupted_load_releases_the_launch_without_waiting_for_the_deadline() {
        for interruption in ["reload", "source retirement", "target retirement"] {
            let source = Document::default();
            let retired = AtomicBool::new(false);
            let ready = tokio::sync::Notify::new();
            let start = tokio::time::Instant::now();
            let deadline = start + std::time::Duration::from_secs(30);
            let current = || !retired.load(Ordering::SeqCst) && source.generation.load(Ordering::SeqCst) == 0;
            let wait = source.wait_for_load(current, &ready, deadline);
            let interrupt = async {
                match interruption {
                    "reload" => source.begin_navigation(),
                    "source retirement" => {
                        retired.store(true, Ordering::SeqCst);
                        source.invalidated.notify_waiters();
                    }
                    _ => ready.notify_one(),
                }
            };
            assert!(tokio::join!(wait, interrupt).0);
            assert_eq!(tokio::time::Instant::now(), start);
            if !current() {
                assert!(source.wait_for_load(current, &ready, deadline).await);
                assert_eq!(tokio::time::Instant::now(), start);
            }
        }
    }

    #[test]
    fn hidden_load_timeout_allows_fallback_even_if_cleanup_fails() {
        assert_eq!(discard_result(Status::Fallback, false, false), Status::Fallback);
        assert_eq!(discard_result(Status::Fallback, false, true), Status::Opened);
        assert_eq!(discard_result(Status::Stale, false, false), Status::Stale);
    }

    #[tokio::test]
    async fn concurrent_and_completed_replays_share_one_launch() {
        let doc = Document::default();
        let first = doc.launch_once(0, "same", async {
            tokio::task::yield_now().await;
            Status::Opened
        });
        let replay = doc.launch_once(0, "same", async { panic!("duplicate launch") });
        assert_eq!(tokio::join!(first, replay), (Status::Opened, Status::Opened));
        assert_eq!(
            doc.launch_once(0, "same", async { panic!("completed launch") }).await,
            Status::Opened
        );
    }

    #[tokio::test(start_paused = true)]
    async fn queue_timeout_is_shared_and_remembered() {
        let doc = Document::default();
        let _busy = LAUNCH_LOCK.lock().await;
        let first = doc.launch_once(0, "queued", with_launch_lock(|_| async { panic!("busy lock") }));
        let replay = doc.launch_once(0, "queued", async { panic!("duplicate queued launch") });
        assert_eq!(tokio::join!(first, replay), (Status::Fallback, Status::Fallback));
        drop(_busy);
        assert_eq!(
            doc.launch_once(0, "queued", async { panic!("lost timeout") }).await,
            Status::Fallback
        );
    }

    #[tokio::test]
    async fn reload_wakes_waiters_and_isolates_the_next_document() {
        let doc = Document::default();
        let (release, blocked) = tokio::sync::oneshot::channel();
        let first = doc.launch_once(0, "same", async {
            blocked.await.unwrap();
            Status::Opened
        });
        let replay = doc.launch_once(0, "same", async { panic!("duplicate launch") });
        let reload = async {
            doc.begin_navigation();
            assert_eq!(
                doc.launch_once(0, "same", async { panic!("stale launch") }).await,
                Status::Stale
            );
            assert_eq!(
                doc.launch_once(1, "same", async { Status::Fallback }).await,
                Status::Fallback
            );
        };
        let waiter = async {
            let result = tokio::time::timeout(std::time::Duration::from_secs(1), replay).await;
            release.send(()).unwrap();
            result.unwrap()
        };
        assert_eq!(tokio::join!(first, waiter, reload), (Status::Stale, Status::Stale, ()));
        assert_eq!(
            doc.launch_once(1, "same", async { panic!("overwritten outcome") })
                .await,
            Status::Fallback
        );
    }

    fn request(app: &str, params: serde_json::Value) -> Request {
        serde_json::from_value(
            json!({"appId":app,"sessionId":if app=="showpage"{Some("legacy:session.1")}else{None},
            "source":"dock","mode":"activate","newWindow":false,"origin":"https://runtime.example.test",
            "requestId":"action_1","params":params}),
        )
        .unwrap()
    }
    #[test]
    fn show_landing_metadata_is_canonical_and_bound_to_its_session() {
        for path in [
            "/show/legacy%3Asession.1/wake-routing?q=two#faces",
            "/show/legacy%3asession.1/wake-routing?q=two#faces",
            "/show/%6cegacy%3asession%2e1/wake-routing?q=two#faces",
        ] {
            let input = request("showpage", json!({"path":path}));
            assert!(input.target(true).is_ok());
            assert_eq!(input.params.unwrap().path.as_deref(), Some(path));
        }
        for path in [
            "/show/other/",
            "/show/legacy%3Asession.1/../other/",
            "//external.example/show/legacy%3Asession.1/",
            "/settings",
        ] {
            assert!(
                request("showpage", json!({"path":path})).target(true).is_err(),
                "{path}"
            );
        }
        let mut payload = serde_json::to_value(request("showpage", json!({}))).unwrap();
        payload["sharedUrl"] = json!("https://external.example/p/share/");
        assert!(serde_json::from_value::<Request>(payload).is_err());
    }
    // Review of 9b67dcd0: a Show renamed since a Dock tile, a search result or an
    // in-flight request took its name must not have that old name written back
    // when the request reuses the open window. The page names a Show window.
    #[test]
    fn a_reused_show_window_keeps_the_title_its_page_gave_it() {
        let mut stale = request("showpage", json!(null));
        stale.title = Some("Old name".into());
        let target = stale.target(true).unwrap();
        assert_eq!(
            reused_title(&target, &stale),
            None,
            "a stale launcher name is not written back"
        );
        // Other App windows are still named by their launch.
        let mut editor = request("editor", json!({"path":"/tmp/a.md"}));
        editor.title = Some("a.md".into());
        assert_eq!(reused_title(&editor.target(true).unwrap(), &editor), Some("a.md"));
        editor.title = Some("  ".into());
        assert_eq!(reused_title(&editor.target(true).unwrap(), &editor), None);
    }

    // The old owner accepted only four targets and silently discarded state.
    // This table pins the shared native data boundary, not UI resolution policy.
    #[test]
    fn six_targets_preserve_typed_state_without_path_urls() {
        for (app, params) in [
            ("files", json!({"path":"/tmp/project","rootDir":"/tmp"})),
            ("terminal", json!({"cwd":"/tmp/project"})),
            (
                "editor",
                json!({"path":"/tmp/file","filename":"file","mtime":null,"line":1,"column":0,"endColumn":0}),
            ),
            (
                "preview",
                json!({"path":"/tmp/image","name":"image","mime":"image/png","mtime":12.5}),
            ),
            ("showpage", json!({})),
            ("library", json!({"initialTab":"showpages"})),
            ("models", json!({})),
        ] {
            let input = request(app, params.clone());
            let target = input.target(true).unwrap();
            let destination = target_url(&"https://runtime.example.test/".parse().unwrap(), &target);
            assert_eq!(
                destination.origin().ascii_serialization(),
                "https://runtime.example.test"
            );
            assert_eq!(destination.query(), Some("standalone=1"));
            assert!(!destination.as_str().contains("/tmp/"));
            assert_eq!(
                serde_json::to_value(Snapshot::new(&input, &target.base_label())).unwrap()["params"],
                params
            );
        }
        assert_eq!(
            target_url(
                &"http://127.0.0.1:5123/".parse().unwrap(),
                &parse_target("showpage", Some("legacy:session.1")).unwrap()
            )
            .as_str(),
            "http://127.0.0.1:5123/apps/show/legacy%3Asession.1?standalone=1"
        );
    }
    #[test]
    fn closed_params_and_target_applicability_reject_foreign_authority() {
        for (app, params) in [
            ("showpage", json!({"mtime":null})),
            ("library", json!({"path":"/tmp"})),
            ("terminal", json!({"path":"/tmp"})),
            ("files", json!({"cwd":"/tmp"})),
            ("preview", json!({"line":1})),
            ("editor", json!({"initialTab":"apps"})),
            ("editor", json!({"line":0})),
            ("editor", json!({"column":SAFE_INTEGER+1})),
            ("editor", json!({"column":4,"endColumn":3})),
            ("library", json!({"initialTab":"other"})),
            ("models", json!({"path":"/tmp"})),
        ] {
            assert!(request(app, params).target(true).is_err(), "{app}");
        }
        for params in [
            json!({"command":"sh"}),
            json!({"path":22}),
            json!({"column":-1}),
            json!({"column":0.5}),
            json!({"mtime":"today"}),
        ] {
            assert!(serde_json::from_value::<Params>(params).is_err());
        }
        let mut input = request("files", json!({"path":"é".repeat(2048)}));
        assert!(input.target(true).is_ok());
        input.params.as_mut().unwrap().path.as_mut().unwrap().push('x');
        assert!(input.target(true).is_err());
        for id in ["", "bad.id", "bad/id", &"x".repeat(129)] {
            input.request_id = Some(id.into());
            assert!(input.target(true).is_err());
        }
    }
    #[derive(Default)]
    struct SyntheticWindow {
        retired: AtomicBool,
        cleanup: Arc<Cleanup>,
    }

    fn begin_synthetic(
        work: &Arc<Mutex<RetiredWork<SyntheticWindow>>>,
        label: &str,
        entry: &Arc<SyntheticWindow>,
        result: impl std::future::Future<Output = CleanupResult> + Send + 'static,
    ) -> CleanupCompletion {
        work.lock()
            .unwrap()
            .register(label, entry, &entry.retired, &entry.cleanup);
        let work = work.clone();
        let entry_owned = entry.clone();
        entry.cleanup.start(result, move |result| {
            if result.is_ok() {
                work.lock().unwrap().completed(&entry_owned);
            }
        })
    }

    #[tokio::test]
    async fn retirement_waiters_share_success_or_failure_without_consuming_discovery() {
        for result in [Ok(()), Err("native cleanup failed".to_owned())] {
            let records = Arc::new(Mutex::new(RetiredWork::default()));
            let entry = Arc::new(SyntheticWindow::default());
            let calls = Arc::new(AtomicU64::new(0));
            let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
            let (release_tx, release_rx) = tokio::sync::oneshot::channel();
            let counted = calls.clone();
            let outcome = result.clone();
            let first = begin_synthetic(&records, "same-label", &entry, async move {
                counted.fetch_add(1, Ordering::SeqCst);
                entered_tx.send(()).unwrap();
                release_rx.await.unwrap();
                outcome
            });
            entered_rx.await.unwrap();
            // A user close is in flight before close_all/parent settlement.
            // Marked-retired objects still register, idempotently by identity.
            let second = begin_synthetic(&records, "same-label", &entry, async { panic!("cleanup repeated") });
            let first_snapshot = records.lock().unwrap().snapshot();
            let second_snapshot = records.lock().unwrap().snapshot();
            assert_eq!(first_snapshot.len(), 1);
            assert_eq!(second_snapshot.len(), 1);
            assert!(Arc::ptr_eq(&first_snapshot[0].1, &second_snapshot[0].1));
            assert!(first.clone().now_or_never().is_none());
            assert!(second.clone().now_or_never().is_none());
            release_tx.send(()).unwrap();
            assert_eq!(first.await, result);
            assert_eq!(second.await, result);
            // Future settlers do not repeat a settled success; a failure stays
            // in discovery so a later settle retries rather than wedging forever.
            assert_eq!(records.lock().unwrap().snapshot().len(), usize::from(result.is_err()));
            if result.is_ok() {
                assert_eq!(
                    begin_synthetic(&records, "same-label", &entry, async { panic!("cleanup retried") }).await,
                    Ok(())
                );
                assert_eq!(calls.load(Ordering::SeqCst), 1);
            } else {
                let retried = calls.clone();
                assert_eq!(
                    begin_synthetic(&records, "same-label", &entry, async move {
                        retried.fetch_add(1, Ordering::SeqCst);
                        Ok(())
                    })
                    .await,
                    Ok(())
                );
                assert_eq!(calls.load(Ordering::SeqCst), 2);
                assert!(records.lock().unwrap().snapshot().is_empty());
            }
        }
    }

    #[tokio::test]
    async fn cancelling_a_retirement_waiter_does_not_cancel_result_publication() {
        let records = Arc::new(Mutex::new(RetiredWork::default()));
        let entry = Arc::new(SyntheticWindow::default());
        let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = tokio::sync::oneshot::channel();
        let first = begin_synthetic(&records, "closed", &entry, async move {
            entered_tx.send(()).unwrap();
            release_rx.await.unwrap();
            Err("preserved failure".into())
        });
        let cancelled = tokio::spawn(first);
        entered_rx.await.unwrap();
        cancelled.abort();
        assert!(cancelled.await.unwrap_err().is_cancelled());
        let successor = begin_synthetic(&records, "closed", &entry, async { panic!("cancel restarted cleanup") });
        assert!(successor.clone().now_or_never().is_none());
        release_tx.send(()).unwrap();
        assert_eq!(successor.await, Err("preserved failure".into()));
        assert_eq!(records.lock().unwrap().snapshot().len(), 1);
        assert!(!entry.cleanup.succeeded());
        assert!(matches!(*entry.cleanup.state.lock().unwrap(), CleanupState::Idle));
    }

    #[tokio::test]
    async fn retirement_identity_survives_label_reuse_and_live_removal() {
        let records = Arc::new(Mutex::new(RetiredWork::default()));
        let old = Arc::new(SyntheticWindow::default());
        let new = Arc::new(SyntheticWindow::default());
        let (entered_tx, entered_rx) = tokio::sync::oneshot::channel();
        let (release_tx, release_rx) = tokio::sync::oneshot::channel();
        let completion = begin_synthetic(&records, "reused", &old, async move {
            entered_tx.send(()).unwrap();
            release_rx.await.unwrap();
            Ok(())
        });
        entered_rx.await.unwrap();
        let mut live = BTreeMap::from([("reused".to_owned(), old.clone())]);
        assert!(remove_owned(&mut live, "reused", &old));
        assert_eq!(records.lock().unwrap().snapshot().len(), 1);
        live.insert("reused".into(), new.clone());
        let new_completion = begin_synthetic(&records, "reused", &new, async { Err("new object failure".into()) });
        assert_eq!(new_completion.await, Err("new object failure".into()));
        assert_eq!(records.lock().unwrap().snapshot().len(), 2);
        release_tx.send(()).unwrap();
        assert_eq!(completion.await, Ok(()));
        assert!(!remove_owned(&mut live, "reused", &old));
        assert!(Arc::ptr_eq(live.get("reused").unwrap(), &new));
        let snapshot = records.lock().unwrap().snapshot();
        assert_eq!(snapshot.len(), 1);
        assert!(Arc::ptr_eq(&snapshot[0].1, &new));
    }

    #[tokio::test]
    async fn cancellation_does_not_register_but_confirmed_close_owns_missing_window_failure() {
        let records = Arc::new(Mutex::new(RetiredWork::default()));
        let entry = Arc::new(SyntheticWindow::default());
        let asking = AtomicBool::new(false);
        settle_close(&entry.retired, &asking, async { false }, || async {
            begin_synthetic(&records, "closed", &entry, async { panic!("cancel retired a window") })
                .await
                .unwrap();
        })
        .await;
        assert!(records.lock().unwrap().snapshot().is_empty());
        assert!(matches!(*entry.cleanup.state.lock().unwrap(), CleanupState::Idle));
        let observed = Arc::new(AtomicBool::new(false));
        let directory = Arc::new(Mutex::new(None));
        let run_step = |obs: &Arc<AtomicBool>, dir: &Arc<Mutex<Option<tempfile::TempDir>>>| {
            let obs = obs.clone();
            let dir = dir.clone();
            async move {
                retire_window_step(
                    &obs,
                    &dir,
                    std::time::Duration::ZERO,
                    || Option::<()>::None,
                    || Option::<()>::None,
                    |_| Ok(()),
                    |_| Ok(()),
                )
            }
        };
        settle_close(&entry.retired, &asking, async { true }, || async {
            let result = begin_synthetic(&records, "closed", &entry, run_step(&observed, &directory)).await;
            assert_eq!(result, Err("app_window_retirement_unobserved".into()));
        })
        .await;
        // Destroyed / physical-only absence before retirement ever observed the
        // window keeps failing closed on later retries too.
        assert_eq!(records.lock().unwrap().snapshot().len(), 1);
        assert_eq!(
            begin_synthetic(&records, "closed", &entry, run_step(&observed, &directory)).await,
            Err("app_window_retirement_unobserved".into())
        );
        assert_eq!(records.lock().unwrap().snapshot().len(), 1);
    }

    #[tokio::test]
    async fn closed_window_settles_on_retry_only_when_view_and_directory_are_both_gone() {
        // 1. Erasure times out on Attempt 1 while the window is destroyed and
        // its directory removed; Attempt 2 settles and clears retired_work.
        let records = Arc::new(Mutex::new(RetiredWork::default()));
        let entry = Arc::new(SyntheticWindow::default());
        let observed = Arc::new(AtomicBool::new(false));
        let present = Arc::new(AtomicBool::new(true));
        let dir = tempfile::tempdir().unwrap();
        let dir_path = dir.path().to_path_buf();
        let directory = Arc::new(Mutex::new(Some(dir)));

        let first = {
            let observed = observed.clone();
            let present = present.clone();
            let directory = directory.clone();
            begin_synthetic(&records, "show-1", &entry, async move {
                retire_window_step(
                    &observed,
                    &directory,
                    std::time::Duration::ZERO,
                    || present.load(Ordering::SeqCst).then_some(()),
                    || present.load(Ordering::SeqCst).then_some(()),
                    |()| Err("instance store erasure timed out".into()),
                    |()| {
                        present.store(false, Ordering::SeqCst);
                        Ok(())
                    },
                )
            })
            .await
        };
        assert_eq!(first, Err("instance store erasure timed out".into()));
        assert!(!dir_path.exists());
        assert_eq!(records.lock().unwrap().snapshot().len(), 1);

        let second = {
            let observed = observed.clone();
            let present = present.clone();
            let directory = directory.clone();
            begin_synthetic(&records, "show-1", &entry, async move {
                retire_window_step(
                    &observed,
                    &directory,
                    std::time::Duration::ZERO,
                    || present.load(Ordering::SeqCst).then_some(()),
                    || present.load(Ordering::SeqCst).then_some(()),
                    |()| panic!("webview is already gone"),
                    |()| panic!("window is already gone"),
                )
            })
            .await
        };
        assert_eq!(second, Ok(()));
        assert!(records.lock().unwrap().snapshot().is_empty());

        // 2. While the WebView is still registered, retries keep failing closed
        // and never drop or delete the directory.
        let live_records = Arc::new(Mutex::new(RetiredWork::default()));
        let live_entry = Arc::new(SyntheticWindow::default());
        let live_observed = Arc::new(AtomicBool::new(false));
        let live_dir = tempfile::tempdir().unwrap();
        let live_path = live_dir.path().to_path_buf();
        let live_directory = Arc::new(Mutex::new(Some(live_dir)));
        for _ in 0..2 {
            let obs = live_observed.clone();
            let dir = live_directory.clone();
            let res = begin_synthetic(&live_records, "still-live", &live_entry, async move {
                retire_window_step(
                    &obs,
                    &dir,
                    std::time::Duration::ZERO,
                    || Some(()),
                    || Some(()),
                    |()| Err("instance store erasure timed out".into()),
                    |()| Ok(()),
                )
            })
            .await;
            assert!(res.is_err());
            assert!(live_path.exists());
            assert_eq!(live_records.lock().unwrap().snapshot().len(), 1);
        }

        // 3. If WebView destruction succeeds but physical window destruction
        // times out, retries keep trying physical window destruction and fail
        // closed until both registrations disappear.
        let win_records = Arc::new(Mutex::new(RetiredWork::default()));
        let win_entry = Arc::new(SyntheticWindow::default());
        let win_observed = Arc::new(AtomicBool::new(false));
        let view_alive = Arc::new(AtomicBool::new(true));
        let phys_alive = Arc::new(AtomicBool::new(true));
        let destroy_calls = Arc::new(AtomicU64::new(0));
        let win_dir = tempfile::tempdir().unwrap();
        let win_path = win_dir.path().to_path_buf();
        let win_directory = Arc::new(Mutex::new(Some(win_dir)));
        for attempt in 0..2 {
            let obs = win_observed.clone();
            let v_alive = view_alive.clone();
            let p_alive = phys_alive.clone();
            let calls = destroy_calls.clone();
            let dir = win_directory.clone();
            let res = begin_synthetic(&win_records, "phys-stuck", &win_entry, async move {
                retire_window_step(
                    &obs,
                    &dir,
                    std::time::Duration::ZERO,
                    || v_alive.load(Ordering::SeqCst).then_some(()),
                    || p_alive.load(Ordering::SeqCst).then_some(()),
                    |()| {
                        v_alive.store(false, Ordering::SeqCst);
                        Ok(())
                    },
                    |()| {
                        calls.fetch_add(1, Ordering::SeqCst);
                        Err("app window destruction timed out".into())
                    },
                )
            })
            .await;
            assert_eq!(
                res,
                Err("app window destruction timed out".into()),
                "attempt {attempt} must fail while physical window remains"
            );
            assert!(win_path.exists());
            assert_eq!(win_records.lock().unwrap().snapshot().len(), 1);
        }
        assert_eq!(destroy_calls.load(Ordering::SeqCst), 2);
        let settled_win = {
            let obs = win_observed.clone();
            let v_alive = view_alive.clone();
            let p_alive = phys_alive.clone();
            let calls = destroy_calls.clone();
            let dir = win_directory.clone();
            begin_synthetic(&win_records, "phys-stuck", &win_entry, async move {
                retire_window_step(
                    &obs,
                    &dir,
                    std::time::Duration::ZERO,
                    || v_alive.load(Ordering::SeqCst).then_some(()),
                    || p_alive.load(Ordering::SeqCst).then_some(()),
                    |()| panic!("webview is already gone"),
                    |()| {
                        calls.fetch_add(1, Ordering::SeqCst);
                        p_alive.store(false, Ordering::SeqCst);
                        Ok(())
                    },
                )
            })
            .await
        };
        assert_eq!(settled_win, Ok(()));
        assert_eq!(destroy_calls.load(Ordering::SeqCst), 3);
        assert!(!win_path.exists());
        assert!(win_records.lock().unwrap().snapshot().is_empty());

        // 4. While the directory cannot be removed, retries keep failing closed
        // even after the view and window are gone; once removable, the next retry settles.
        let locked_records = Arc::new(Mutex::new(RetiredWork::default()));
        let locked_entry = Arc::new(SyntheticWindow::default());
        let locked_observed = Arc::new(AtomicBool::new(false));
        let locked_present = Arc::new(AtomicBool::new(true));
        let parent = tempfile::tempdir().unwrap();
        let locked_dir = tempfile::tempdir_in(parent.path()).unwrap();
        let locked_path = locked_dir.path().to_path_buf();
        std::fs::write(locked_path.join("profile.dat"), b"cookie").unwrap();
        #[cfg(unix)]
        let unlock_parent = {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&locked_path, std::fs::Permissions::from_mode(0o500)).unwrap();
            std::fs::set_permissions(parent.path(), std::fs::Permissions::from_mode(0o500)).unwrap();
            parent.path().to_path_buf()
        };
        #[cfg(windows)]
        let windows_lock = {
            use std::os::windows::fs::OpenOptionsExt;
            std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .share_mode(0)
                .open(locked_path.join("profile.dat"))
                .unwrap()
        };
        let locked_directory = Arc::new(Mutex::new(Some(locked_dir)));

        for attempt in 0..2 {
            let obs = locked_observed.clone();
            let pres = locked_present.clone();
            let dir = locked_directory.clone();
            let res = begin_synthetic(&locked_records, "locked", &locked_entry, async move {
                tokio::task::spawn_blocking(move || {
                    retire_window_step(
                        &obs,
                        &dir,
                        std::time::Duration::from_millis(80),
                        || pres.load(Ordering::SeqCst).then_some(()),
                        || pres.load(Ordering::SeqCst).then_some(()),
                        |()| Err("instance store erasure timed out".into()),
                        |()| {
                            pres.store(false, Ordering::SeqCst);
                            Ok(())
                        },
                    )
                })
                .await
                .unwrap()
            })
            .await;
            assert!(res.is_err(), "attempt {attempt} must fail while directory is locked");
            assert!(locked_path.exists());
            assert_eq!(locked_records.lock().unwrap().snapshot().len(), 1);
        }

        // Release the lock briefly after the retry starts to prove the
        // blocking retry loop clears transient locks (e.g. msedgewebview2.exe)
        // on the same attempt without reporting failure.
        let path_to_unlock = locked_path.clone();
        std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(80));
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&unlock_parent, std::fs::Permissions::from_mode(0o700));
                let _ = std::fs::set_permissions(&path_to_unlock, std::fs::Permissions::from_mode(0o700));
            }
            #[cfg(windows)]
            {
                let _ = path_to_unlock;
                drop(windows_lock);
            }
        });

        let final_res = begin_synthetic(&locked_records, "locked", &locked_entry, async move {
            tokio::task::spawn_blocking(move || {
                retire_window_step(
                    &locked_observed,
                    &locked_directory,
                    std::time::Duration::from_secs(2),
                    || locked_present.load(Ordering::SeqCst).then_some(()),
                    || locked_present.load(Ordering::SeqCst).then_some(()),
                    |()| panic!("webview is already gone"),
                    |()| panic!("window is already gone"),
                )
            })
            .await
            .unwrap()
        })
        .await;
        assert_eq!(final_res, Ok(()));
        assert!(!locked_path.exists());
        assert!(locked_records.lock().unwrap().snapshot().is_empty());
    }

    #[tokio::test]
    async fn a_cancelled_close_keeps_the_window_live_and_askable() {
        let (retired, asking) = (AtomicBool::new(false), AtomicBool::new(false));
        let retires = AtomicU64::new(0);
        let retire = || async {
            retires.fetch_add(1, Ordering::SeqCst);
            retired.store(true, Ordering::SeqCst);
        };
        settle_close(&retired, &asking, async { false }, retire).await;
        assert_eq!(retires.load(Ordering::SeqCst), 0);
        assert!(!retired.load(Ordering::SeqCst) && !asking.load(Ordering::SeqCst));

        // A close while another is still asking does not ask or retire again.
        asking.store(true, Ordering::SeqCst);
        settle_close(&retired, &asking, async { unreachable!("asked twice") }, retire).await;
        assert_eq!(retires.load(Ordering::SeqCst), 0);
        asking.store(false, Ordering::SeqCst);

        settle_close(&retired, &asking, async { true }, retire).await;
        assert_eq!(retires.load(Ordering::SeqCst), 1);
        assert!(retired.load(Ordering::SeqCst) && !asking.load(Ordering::SeqCst));
        settle_close(
            &retired,
            &asking,
            async { unreachable!("asked after retiring") },
            retire,
        )
        .await;
        assert_eq!(retires.load(Ordering::SeqCst), 1);
    }
    #[tokio::test]
    async fn a_quit_stops_at_the_first_window_that_keeps_its_state() {
        let windows: Vec<(bool, AtomicBool)> = [true, false, true]
            .into_iter()
            .map(|answer| (answer, AtomicBool::new(false)))
            .collect();
        let asked = Mutex::new(Vec::new());
        let ask = |window: &(bool, AtomicBool)| {
            asked.lock().unwrap().push(window.0);
            let answer = window.0;
            async move { answer }
        };
        assert!(!confirm_in_turn(&windows, |window| &window.1, ask).await);
        assert_eq!(*asked.lock().unwrap(), vec![true, false]);
        assert!(windows.iter().all(|window| !window.1.load(Ordering::SeqCst)));

        // A window still answering its own close ends the quit unasked.
        windows[0].1.store(true, Ordering::SeqCst);
        asked.lock().unwrap().clear();
        assert!(!confirm_in_turn(&windows, |window| &window.1, ask).await);
        assert!(asked.lock().unwrap().is_empty());
        windows[0].1.store(false, Ordering::SeqCst);

        assert!(confirm_in_turn(&windows[..1], |window| &window.1, ask).await);
        assert!(confirm_in_turn(&windows[..0], |window| &window.1, ask).await);
    }
    #[test]
    fn only_the_exact_close_address_requests_a_close() {
        assert!(close_navigation(&Url::parse("avibe-app://close").unwrap()));
        for other in [
            "avibe-app://close/",
            "avibe-app://close?now=1",
            "avibe-app://close#x",
            "avibe-app://user@close",
            "avibe-app://close:1",
            "avibe-app://launch?request=%7B%7D",
            "https://close",
        ] {
            assert!(!close_navigation(&Url::parse(other).unwrap()), "{other}");
        }
    }
    #[test]
    fn close_asks_only_for_a_showable_page_confirmation() {
        let answer = |value: serde_json::Value| serde_json::to_string(&value.to_string()).unwrap();
        assert_eq!(
            close_confirmation_result(&answer(
                json!({"message":"Discard unsaved changes and close this window?","confirm":"Discard and Close","cancel":"Cancel"})
            )),
            Some(CloseConfirmation {
                message: "Discard unsaved changes and close this window?".into(),
                confirm: "Discard and Close".into(),
                cancel: "Cancel".into(),
            })
        );
        // Nothing unsaved, no answer, a throwing guard and malformed answers
        // all close the window as before.
        for raw in [
            "\"\"".to_owned(),
            String::new(),
            "null".to_owned(),
            "{\"message\":\"m\",\"confirm\":\"c\",\"cancel\":\"x\"}".to_owned(),
            answer(json!({"message":"m","confirm":"Close"})),
            answer(json!({"message":"m","confirm":"Same","cancel":"Same"})),
            answer(json!({"message":" ","confirm":"c","cancel":"x"})),
            answer(json!({"message":"m","confirm":1,"cancel":"x"})),
            answer(json!({"message":"m".repeat(CLOSE_GUARD_TEXT + 1),"confirm":"c","cancel":"x"})),
        ] {
            assert_eq!(close_confirmation_result(&raw), None, "{raw}");
        }
    }
    #[test]
    fn legacy_shape_remains_accepted_but_partial_protocol_and_new_tab_do_not() {
        let mut old: Request =
            serde_json::from_value(json!({"appId":"editor","newWindow":false,"sessionId":null})).unwrap();
        assert!(old.target(false).is_ok());
        assert!(old.target(true).is_err());
        old.params = Some(Params::default());
        assert!(old.target(false).is_err());
        let mut rich = request("files", json!({}));
        rich.mode = Some("newTab".into());
        assert!(rich.target(true).is_err());
        rich.mode = Some("newWindow".into());
        assert!(rich.target(true).is_err());
        rich.new_window = true;
        assert!(rich.target(true).is_ok());
    }
    #[test]
    fn document_token_requires_an_actual_nonempty_callback_value() {
        for invalid in ["", "null", "undefined", "\"\"", "{}", "42", "false", "\"unterminated"] {
            assert!(document_token_result(invalid).is_none(), "{invalid}");
        }
        assert_eq!(
            document_token_result("\"native-document\"").as_deref(),
            Some("native-document")
        );
    }
    #[test]
    fn only_exact_bounded_navigation_envelope_is_consumed_as_a_request() {
        let json = serde_json::to_string(&request("terminal", json!({"cwd":"/tmp/a b"}))).unwrap();
        let mut uri: Url = "avibe-app://launch".parse().unwrap();
        uri.query_pairs_mut().append_pair("request", &json);
        assert_eq!(
            parse_navigation(&uri).unwrap().params.unwrap().cwd.as_deref(),
            Some("/tmp/a b")
        );
        for raw in [
            uri.to_string().replace("launch?", "launch/?"),
            uri.to_string().replace("launch?", "user@launch?"),
            format!("{uri}&extra=1"),
            format!("{uri}#fragment"),
            uri.to_string().replace("avibe-app:", "https:"),
        ] {
            assert!(parse_navigation(&raw.parse().unwrap()).is_none(), "{raw}");
        }
        uri.query_pairs_mut().append_pair("request", &json);
        assert!(parse_navigation(&uri).is_none());
    }
    #[test]
    fn show_ids_and_canonical_identity_do_not_include_launch_state() {
        for bad in [
            "",
            "..",
            ".session",
            "session/other",
            "session?query",
            "session#fragment",
            &"a".repeat(129),
        ] {
            assert!(parse_target("showpage", Some(bad)).is_err());
        }
        assert!(
            parse_target("showpage", Some(&"a".repeat(128)))
                .unwrap()
                .base_label()
                .len()
                <= 512
        );
        let mut input = request("editor", json!({"path":"/tmp/a"}));
        let first = input.target(true).unwrap().base_label();
        input.params.as_mut().unwrap().path = Some("/tmp/b".into());
        assert_eq!(input.target(true).unwrap().base_label(), first);
        assert_ne!(
            parse_target("showpage", Some("a:b")).unwrap().base_label(),
            parse_target("showpage", Some("a-b")).unwrap().base_label()
        );
        assert!(!same_origin(
            &"https://runtime.example.test/".parse().unwrap(),
            &"https://user@runtime.example.test/apps/files".parse().unwrap()
        ));
    }
    // Execute the native producer scripts as JS. Real React/native consumer and
    // lifecycle observations belong to the separate finite archive probe.
    #[test]
    fn snapshot_before_event_reuse_and_reload_preserve_the_live_document() {
        let initial = Snapshot::new(&request("editor", json!({"path":"/tmp/first"})), "avibe-app-editor");
        let mut repeated = initial.clone();
        repeated.request_id = "second".into();
        repeated.params.as_mut().unwrap().path = Some("/tmp/second".into());
        let script = format!(
            r#"
const assert=require('node:assert/strict');const values=new Map();
global.sessionStorage={{getItem:k=>values.get(k),setItem:(k,v)=>values.set(k,v)}};
global.CustomEvent=class{{constructor(type,options){{this.type=type;this.detail=options.detail;}}}};
global.window={{buffer:'unsaved',dispatchEvent(event){{assert.equal(this.__AVIBE_APP_LAUNCH__,event.detail);this.events=(this.events||0)+1;}}}};window.self=window;window.top=window;
{}
assert.equal(window.__AVIBE_APP_LAUNCH__.params.path,'/tmp/first');
{}
assert.equal(window.buffer,'unsaved');assert.equal(window.events,1);assert.equal(window.__AVIBE_APP_LAUNCH__.requestId,'second');
delete window.__AVIBE_APP_LAUNCH__;
{}
assert.equal(window.__AVIBE_APP_LAUNCH__.requestId,'second');
"#,
            initial_snapshot(&initial),
            snapshot_script(&repeated, true),
            initial_snapshot(&initial)
        );
        let result = std::process::Command::new("node")
            .arg("-e")
            .arg(script)
            .output()
            .unwrap();
        assert!(result.status.success(), "{}", String::from_utf8_lossy(&result.stderr));
    }
}
