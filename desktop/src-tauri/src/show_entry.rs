//! macOS system entries reuse the existing native instance and window owners.
//! A launcher carries a registry key, never a URL, token or selected-instance default.
use avibe_runtime_host::show_entry::{self as model, Entry, Instance, Show};
use serde::{Deserialize, Serialize};
#[cfg(target_os = "macos")]
use serde_json::json;
use serde_json::Value;
use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};
use tauri::{AppHandle, Manager, Webview};

use avibe_runtime_host::instance_client::coordinator::ShowReady;

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Installed {
    entry: Entry,
    application: PathBuf,
}

/// The key sits outside the delivery lock: `advance` holds that lock across
/// coordinator calls that wake this module, which takes the state lock.
struct Pending {
    key: String,
    delivery: Mutex<Delivery>,
}

struct Delivery {
    installed: Installed,
    received: Instant,
    serial: Option<u64>,
}

/// How long a received entry may wait for Avibe to open its window.
const EXPIRY: Duration = Duration::from_secs(5 * 60);

#[derive(Default)]
struct State {
    pending: Option<Arc<Pending>>,
    running: bool,
    dirty: bool,
    followed: Followed,
}

impl State {
    fn pending_key(&self) -> Option<String> {
        self.pending.as_ref().map(|pending| pending.key.clone())
    }

    /// A launcher for `key` is wanted only while a window follows it or its
    /// delivery is still pending; the launcher itself ends on host exit.
    fn unwanted(&self, key: &str) -> bool {
        !self.followed.has(key) && self.pending_key().as_deref() != Some(key)
    }
}

/// Which Avibe windows each entry's running launcher follows. A launcher's
/// Dock icon and ⌘Tab item stand for exactly these windows: a window joins when
/// that entry opens or brings it forward, and leaves when it is destroyed.
/// Rules: docs/plans/4972-show-launcher-running.md.
#[derive(Default)]
struct Followed {
    /// Entry key to window labels, most recently opened or focused last.
    windows: HashMap<String, Vec<String>>,
}

impl Followed {
    /// Returns the entries left without a window: a window shows one Show,
    /// so it follows only the entry that last claimed it.
    #[must_use]
    fn follow(&mut self, key: &str, label: &str) -> Vec<String> {
        let mut emptied = self.detach(label);
        emptied.retain(|other| other != key);
        self.windows.entry(key.to_owned()).or_default().push(label.to_owned());
        emptied
    }

    /// Returns the entries left without a window.
    fn detach(&mut self, label: &str) -> Vec<String> {
        let mut emptied = Vec::new();
        self.windows.retain(|key, labels| {
            let before = labels.len();
            labels.retain(|other| other != label);
            if labels.is_empty() && before > 0 {
                emptied.push(key.clone());
            }
            !labels.is_empty()
        });
        emptied
    }

    fn has(&self, key: &str) -> bool {
        self.windows.get(key).is_some_and(|labels| !labels.is_empty())
    }

    /// The window a launcher activation brings forward: the latest one first.
    fn candidates(&self, key: &str) -> Vec<String> {
        self.windows
            .get(key)
            .map(|labels| labels.iter().rev().cloned().collect())
            .unwrap_or_default()
    }
}

#[derive(Default)]
pub(crate) struct Entries {
    state: Mutex<State>,
    #[cfg(target_os = "macos")]
    install: tokio::sync::Mutex<()>,
}

pub(crate) fn marker() -> &'static str {
    if cfg!(target_os = "macos") {
        "if(window.self===window.top)Object.defineProperty(window,'__AVIBE_DESKTOP_SHOW_ENTRY__',{value:1});"
    } else {
        ""
    }
}

fn root(app: &AppHandle) -> Result<PathBuf, String> {
    app.path()
        .app_local_data_dir()
        .map(|p| p.join("show-entries"))
        .map_err(|_| "entry_storage_unavailable".into())
}

/// Only native URL events enter here. Unknown keys are consumed, never routed
/// through the old local-only Show deep link.
pub(crate) fn receive(app: &AppHandle, raw: &str) -> bool {
    let Some(key) = model::parse_link(raw) else {
        return false;
    };
    if let Some(links) = app.try_state::<Mutex<crate::DeepLinks>>() {
        if let Ok(mut links) = links.lock() {
            links.clear_pending();
        }
    }
    let result = root(app).and_then(|root| {
        let bytes = std::fs::read(root.join(format!("{key}.json"))).map_err(|_| "entry_missing")?;
        if bytes.len() > 16 * 1024 {
            return Err("entry_invalid".into());
        }
        let installed: Installed = serde_json::from_slice(&bytes).map_err(|_| "entry_invalid")?;
        if !installed.entry.validate() || installed.entry.key() != key {
            return Err("entry_missing".into());
        }
        // Pre-existing shared receipts must not select an instance or resume
        // windows before failing. Recipients use their original Safari URL.
        if matches!(installed.entry.show, Show::Shared { .. }) {
            return Err("entry_share_admission_unavailable".into());
        }
        Ok(installed)
    });
    match result {
        Ok(installed) => {
            let entries = app.state::<Entries>();
            let serial = app
                .try_state::<crate::instance_client::Client>()
                .and_then(|client| client.coordinator.receive_show(installed.entry.clone()).ok());
            let replaced = {
                let mut state = entries.state.lock().expect("entries");
                let replaced = state.pending_key();
                state.pending = Some(Arc::new(Pending {
                    key: key.to_owned(),
                    delivery: Mutex::new(Delivery {
                        installed,
                        received: Instant::now(),
                        serial,
                    }),
                }));
                replaced
            };
            if let Some(replaced) = replaced {
                release(app, &replaced);
            }
            // Expiry is checked when a delivery advances; make sure one that is
            // never woken again still expires and ends its launcher.
            let handle = app.clone();
            tauri::async_runtime::spawn(async move {
                tokio::time::sleep(EXPIRY + Duration::from_secs(1)).await;
                wake(&handle);
            });
            wake(app);
        }
        Err(error) => {
            clear(app);
            release(app, key);
            fail(app, &error);
        }
    }
    true
}

/// A launcher activation (Dock click or ⌘Tab) re-sends its key. When that
/// entry already has a window, bring it forward at once and open nothing new.
/// Otherwise the key takes the ordinary delivery through `receive`.
pub(crate) fn focus(app: &AppHandle, raw: &str) -> bool {
    let Some(key) = model::parse_link(raw) else {
        return false;
    };
    if crate::app_lock::is_locked(app) {
        return false;
    }
    let Some(entries) = app.try_state::<Entries>() else {
        return false;
    };
    let candidates = entries.state.lock().expect("entries").followed.candidates(key);
    let Some(label) = candidates
        .into_iter()
        .find(|label| crate::app_windows::focus(app, label))
    else {
        return false;
    };
    // The newest entry request wins, as a new delivery would replace the old one.
    if let Some(links) = app.try_state::<Mutex<crate::DeepLinks>>() {
        if let Ok(mut links) = links.lock() {
            links.clear_pending();
        }
    }
    clear(app);
    follow(app, key, &label);
    true
}

/// Record that `label` now stands for entry `key`, ending any launcher the
/// window was taken from. A window destroyed before this sends no later detach.
fn follow(app: &AppHandle, key: &str, label: &str) {
    let Some(entries) = app.try_state::<Entries>() else {
        return;
    };
    let emptied = entries.state.lock().expect("entries").followed.follow(key, label);
    for other in emptied {
        release(app, &other);
    }
    if app.get_webview_window(label).is_none() {
        detach(app, label);
    }
}

/// A window this entry's launcher followed is gone.
pub(crate) fn detach(app: &AppHandle, label: &str) {
    let Some(entries) = app.try_state::<Entries>() else {
        return;
    };
    let emptied = entries.state.lock().expect("entries").followed.detach(label);
    for key in emptied {
        release(app, &key);
    }
}

pub(crate) fn clear(app: &AppHandle) {
    if let Some(client) = app.try_state::<crate::instance_client::Client>() {
        client.coordinator.cancel_show();
    }
    if let Some(entries) = app.try_state::<Entries>() {
        let cleared = {
            let mut state = entries.state.lock().expect("entries");
            let cleared = state.pending_key();
            state.pending = None;
            cleared
        };
        if let Some(cleared) = cleared {
            release(app, &cleared);
        }
    }
}

/// End the launcher of an entry with no followed window and no pending
/// delivery: its Dock icon would otherwise stand for nothing.
fn release(app: &AppHandle, key: &str) {
    let Some(entries) = app.try_state::<Entries>() else {
        return;
    };
    if entries.state.lock().expect("entries").unwanted(key) {
        terminate_launchers(app, key.to_owned());
    }
}

/// Decided again where the signal is sent: a re-sent key or a newly followed
/// window between the decision and the main thread keeps the launcher.
#[cfg(target_os = "macos")]
fn still_unwanted(app: &AppHandle, key: &str) -> bool {
    app.try_state::<Entries>()
        .is_some_and(|entries| entries.state.lock().expect("entries").unwanted(key))
}

/// Signals only this Avibe's launchers for the key, by their own bundle
/// identity. Same-user process signals need no permission prompt.
#[cfg(target_os = "macos")]
fn terminate_launchers(app: &AppHandle, key: String) {
    let Ok(host) = host_application() else {
        return;
    };
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if !still_unwanted(&handle, &key) {
            return;
        }
        use objc2_app_kit::NSRunningApplication;
        use objc2_foundation::{NSBundle, NSString};
        let identifier = NSString::from_str(&format!("bot.avibe.show.{key}"));
        let host_key = NSString::from_str("AvibeHostApplication");
        for running in NSRunningApplication::runningApplicationsWithBundleIdentifier(&identifier).iter() {
            let ours = running
                .bundleURL()
                .and_then(|url| NSBundle::bundleWithURL(&url))
                .and_then(|bundle| bundle.objectForInfoDictionaryKey(&host_key))
                .and_then(|value| value.downcast::<NSString>().ok())
                .is_some_and(|value| std::path::Path::new(&value.to_string()) == host);
            if ours {
                running.forceTerminate();
            }
        }
    });
}

#[cfg(not(target_os = "macos"))]
fn terminate_launchers(_app: &AppHandle, _key: String) {}

fn fail(app: &AppHandle, error: &str) {
    use tauri_plugin_dialog::DialogExt;
    eprintln!("Show entry: {error}");
    let title = crate::product_text("chat.showPage.macAppOpenFailedTitle").unwrap_or_else(|| "Avibe".into());
    let body = crate::product_text("chat.showPage.macAppOpenFailedBody").unwrap_or_else(|| error.into());
    app.dialog().message(body).title(title).show(|_| {});
}

/// Event-driven continuation: bootstrap, account publication and page completion
/// all wake the same pending delivery. The existing coordinator owns credentials.
pub(crate) fn wake(app: &AppHandle) {
    if !cfg!(target_os = "macos") || crate::app_lock::is_locked(app) {
        return;
    }
    let Some(entries) = app.try_state::<Entries>() else {
        return;
    };
    let delivery = {
        let mut state = entries.state.lock().expect("entries");
        if state.running {
            state.dirty = true;
            return;
        }
        let Some(delivery) = state.pending.clone() else { return };
        state.running = true;
        state.dirty = false;
        delivery
    };
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        let outcome = advance(&app, &delivery).await;
        let entries = app.state::<Entries>();
        let mut state = entries.state.lock().expect("entries");
        state.running = false;
        let current = state
            .pending
            .as_ref()
            .is_some_and(|pending| Arc::ptr_eq(pending, &delivery));
        if current && !matches!(outcome, Ok(false)) {
            state.pending = None;
        }
        let successor = state.pending.is_some() && (!current || state.dirty);
        drop(state);
        if current {
            if !matches!(outcome, Ok(false)) {
                release(&app, &delivery.key);
                if let (Some(serial), Some(client)) = (
                    delivery.delivery.lock().expect("delivery").serial,
                    app.try_state::<crate::instance_client::Client>(),
                ) {
                    client.coordinator.discard_show(serial);
                }
            }
            if let Err(error) = outcome {
                fail(&app, &error);
            }
        }
        if successor {
            wake(&app);
        }
    });
}

async fn advance(app: &AppHandle, pending: &Arc<Pending>) -> Result<bool, String> {
    let Some(client) = app.try_state::<crate::instance_client::Client>() else {
        return Ok(false);
    };
    let (entry, serial) = {
        let mut d = pending.delivery.lock().expect("delivery");
        if d.received.elapsed() > EXPIRY {
            return Err("entry_expired".into());
        }
        if d.serial.is_none() {
            d.serial = Some(
                client
                    .coordinator
                    .receive_show(d.installed.entry.clone())
                    .map_err(|e| e.code)?,
            );
        }
        (d.installed.entry.clone(), d.serial.expect("submitted"))
    };
    if matches!(entry.instance, Instance::Local { .. }) && !crate::instance_client::local_origin_ready(app) {
        return Ok(false);
    }
    let ready = client.coordinator.prepare_show().await.map_err(|e| e.code)?;
    let opened = match ready {
        ShowReady::Waiting => return Ok(!client.coordinator.show_pending()),
        ShowReady::Account(pending) => {
            if pending.receipt.serial == serial {
                crate::instance_client::present_show_account(app, pending.receipt);
            }
            return Ok(false);
        }
        ShowReady::Runtime(pending) => pending,
    };
    if opened.receipt.serial != serial {
        return Ok(true);
    }
    if crate::instance_client::presentation_busy(app) {
        return Ok(false);
    }
    {
        let Some(effect) = client.coordinator.show_effect(opened.receipt) else {
            return Ok(false);
        };
        if !crate::instance_client::resume_show_runtime(app, &effect)
            .await
            .map_err(|e| e.code)?
        {
            return Ok(false);
        }
    }
    let Some(view) = crate::instance_client::runtime_webview(app) else {
        return Ok(false);
    };
    let Some(source) = crate::app_windows::entry_source(&view) else {
        return Ok(false);
    };
    #[cfg(target_os = "macos")]
    {
        let metadata = read(&source, &entry.session_id).await.ok_or("entry_access_denied")?;
        if !entry.instance.matches_server(metadata["instanceId"].as_str()) {
            return Err("entry_instance_mismatch".into());
        }
        if matches!(entry.show, Show::Shared { .. }) {
            // Recipient identity/admission is a separate unresolved contract.
            // The owner-window slice must not claim a cached shared page is admitted.
            return Err("entry_share_admission_unavailable".into());
        }
    }
    if !source.current()
        || !client.coordinator.show_current(opened.receipt)
        || !entry.instance.matches(&client.coordinator.state().connection.committed)
    {
        return Ok(false);
    }
    let request = crate::app_windows::Request {
        shared_url: None,
        app_id: "showpage".into(),
        session_id: Some(entry.session_id),
        title: Some(entry.title),
        new_window: false,
        source: None,
        mode: None,
        origin: None,
        request_id: None,
        params: None,
    };
    let key = pending.key.clone();
    match crate::app_windows::open_system_entry(&view, request, opened.receipt).await {
        (crate::app_windows::Status::Opened, label) => {
            client.coordinator.finish_show(opened.receipt);
            if let Some(label) = label {
                follow(app, &key, &label);
            }
            Ok(true)
        }
        (crate::app_windows::Status::Stale, _) => Ok(false),
        (crate::app_windows::Status::Fallback, _) => Err("entry_open_failed".into()),
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct InstallRequest {
    session_id: String,
    #[serde(default)]
    reveal: bool,
}

#[tauri::command]
pub async fn desktop_show_install(webview: Webview, request: InstallRequest) -> Result<Value, String> {
    #[cfg(target_os = "macos")]
    {
        install(webview, request).await
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (webview, request.session_id, request.reveal);
        Err("unsupported".into())
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct StatusRequest {
    session_id: String,
}

/// Read one admitted target. This never repairs an entry or invokes its launcher.
#[tauri::command]
pub async fn desktop_show_status(webview: Webview, request: StatusRequest) -> Result<Value, String> {
    #[cfg(target_os = "macos")]
    {
        let source = installation_source(&webview, &request.session_id)?;
        let app = webview.app_handle();
        let entries = app.state::<Entries>();
        let _install = entries.install.lock().await;
        let (source, entry, _) = installation_target(source, request.session_id).await?;
        let storage = root(app)?;
        let host = host_application()?;
        let instance = entry.instance.clone();
        let installed = tokio::task::spawn_blocking(move || installed_status(&storage, &entry, &host))
            .await
            .map_err(|_| "entry_status_unavailable")??;
        let client = app.state::<crate::instance_client::Client>();
        if !source.current() || !instance.matches(&client.coordinator.state().connection.committed) {
            return Err("stale_app_launch".into());
        }
        Ok(json!({"installed": installed}))
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (webview, request.session_id);
        Err("unsupported".into())
    }
}

#[cfg(target_os = "macos")]
fn installed_status(storage: &std::path::Path, entry: &Entry, host: &std::path::Path) -> Result<bool, String> {
    let Some(installed) = read_record(storage, entry)? else {
        return Ok(false);
    };
    match std::fs::symlink_metadata(&installed.application) {
        Ok(metadata) if metadata.is_dir() => {}
        Ok(_) => return Ok(false),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err("entry_status_unavailable".into()),
    }
    bundle_matches(&installed.application, entry, host)
}

#[cfg(target_os = "macos")]
fn bundle_info(application: &std::path::Path) -> Result<Value, String> {
    let output = std::process::Command::new("/usr/bin/plutil")
        .args(["-convert", "json", "-o", "-", "--"])
        .arg(application.join("Contents/Info.plist"))
        .output()
        .map_err(|_| "entry_status_unavailable")?;
    if !output.status.success() {
        return Err("entry_status_unavailable".into());
    }
    serde_json::from_slice(&output.stdout).map_err(|_| "entry_invalid".into())
}

#[cfg(target_os = "macos")]
fn verify_bundle(application: &std::path::Path, entry: &Entry, host: &std::path::Path) -> Result<Value, String> {
    // Check the same key, host, bundle identity and seal used by the existing
    // installer's existing-entry branch, without executing or rewriting it.
    if !std::fs::symlink_metadata(application.join("Contents")).is_ok_and(|metadata| metadata.is_dir()) {
        return Err("entry_invalid".into());
    }
    let info = bundle_info(application)?;
    if info["AvibeShowEntryKey"].as_str() != Some(entry.key().as_str())
        || info["CFBundleIdentifier"].as_str() != Some(entry.bundle_identifier().as_str())
        || info["AvibeHostApplication"].as_str() != host.to_str()
    {
        return Err("entry_invalid".into());
    }
    let verified = std::process::Command::new("/usr/bin/codesign")
        .args(["--verify", "--strict"])
        .arg(application)
        .output()
        .map_err(|_| "entry_status_unavailable")?;
    if !verified.status.success() {
        return Err("entry_invalid".into());
    }
    Ok(info)
}

#[cfg(target_os = "macos")]
fn bundle_matches(application: &std::path::Path, entry: &Entry, host: &std::path::Path) -> Result<bool, String> {
    if !application.join("Contents/Info.plist").is_file() {
        return Ok(false);
    }
    match verify_bundle(application, entry, host) {
        Ok(_) => Ok(true),
        Err(error) if error == "entry_invalid" => Ok(false),
        Err(error) => Err(error),
    }
}

#[cfg(target_os = "macos")]
fn owns_application(application: &std::path::Path, entry: &Entry, host: &std::path::Path) -> bool {
    std::fs::symlink_metadata(application).is_ok_and(|metadata| metadata.is_dir())
        && matches!(bundle_matches(application, entry, host), Ok(true))
}

#[cfg(target_os = "macos")]
fn installation_source(webview: &Webview, session_id: &str) -> Result<crate::app_windows::ShareSource, String> {
    if !model::identifier(session_id) {
        return Err("invalid_request".into());
    }
    if webview.url().is_ok_and(|url| url.path().starts_with("/p/")) {
        return Err("entry_share_admission_unavailable".into());
    }
    let source = crate::app_windows::entry_source(webview).ok_or("forbidden")?;
    if source.bound_show().is_some_and(|bound| bound != session_id) {
        return Err("forbidden".into());
    }
    Ok(source)
}

#[cfg(target_os = "macos")]
async fn installation_target(
    source: crate::app_windows::ShareSource,
    session_id: String,
) -> Result<(crate::app_windows::ShareSource, Entry, Value), String> {
    let app = source.view().app_handle().clone();
    if !source.current() {
        return Err("stale_app_launch".into());
    }
    let client = app
        .try_state::<crate::instance_client::Client>()
        .ok_or("desktop_client_unavailable")?;
    let instance = Instance::from_target(&client.coordinator.state().connection.committed);
    let metadata = read(&source, &session_id).await.ok_or("entry_access_denied")?;
    if !instance.matches_server(metadata["instanceId"].as_str()) {
        return Err("entry_instance_mismatch".into());
    }
    if !source.current() || !instance.matches(&client.coordinator.state().connection.committed) {
        return Err("stale_app_launch".into());
    }
    let entry = Entry {
        version: 1,
        instance,
        session_id,
        show: Show::from_path(metadata["route"].as_str().ok_or("entry_invalid")?).ok_or("entry_invalid")?,
        title: metadata["title"].as_str().ok_or("entry_invalid")?.into(),
    };
    if !entry.validate() {
        return Err("entry_invalid".into());
    }
    if matches!(entry.show, Show::Shared { .. }) {
        return Err("entry_share_admission_unavailable".into());
    }
    Ok((source, entry, metadata))
}

#[cfg(target_os = "macos")]
fn host_application() -> Result<PathBuf, String> {
    let host = std::env::current_exe()
        .map_err(|_| "entry_host_unavailable")?
        .parent()
        .and_then(|p| p.parent())
        .and_then(|p| p.parent())
        .ok_or("entry_host_unavailable")?
        .to_owned();
    if host.extension().and_then(|s| s.to_str()) != Some("app") {
        return Err("entry_host_unavailable".into());
    }
    Ok(host)
}

#[cfg(target_os = "macos")]
fn application_basename(title: impl Iterator<Item = char>, suffix: &str) -> String {
    let mut name = String::new();
    for c in title {
        let c = if matches!(c, '/' | ':' | '\\') { '-' } else { c };
        if name.len() + c.len_utf8() + suffix.len() > 255 {
            break;
        }
        name.push(c);
    }
    name.push_str(suffix);
    name
}

#[cfg(target_os = "macos")]
fn visible_basename(mut name: String) -> String {
    if name.starts_with('.') {
        name.replace_range(..1, "-");
    }
    name
}

#[cfg(target_os = "macos")]
fn path_is_free(path: &std::path::Path) -> std::io::Result<bool> {
    match std::fs::symlink_metadata(path) {
        Ok(_) => Ok(false),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(true),
        Err(error) => Err(error),
    }
}

#[cfg(target_os = "macos")]
fn new_application(applications: &std::path::Path, entry: &Entry, host: &std::path::Path) -> Result<PathBuf, String> {
    // Older builds could publish this deterministic name before saving a receipt.
    let legacy = applications.join(application_basename(
        entry.title.chars().take(80),
        &legacy_suffix(&entry.key()),
    ));
    if owns_application(&legacy, entry, host) {
        return Ok(legacy);
    }
    for number in 1u64.. {
        let suffix = if number == 1 {
            ".app".into()
        } else {
            format!(" {number}.app")
        };
        let path = applications.join(visible_basename(application_basename(entry.title.chars(), &suffix)));
        if path_is_free(&path).map_err(|_| "entry_install_failed")? || owns_application(&path, entry, host) {
            return Ok(path);
        }
    }
    unreachable!()
}

#[cfg(target_os = "macos")]
fn record_path(storage: &std::path::Path, entry: &Entry) -> PathBuf {
    storage.join(format!("{}.json", entry.key()))
}

#[cfg(target_os = "macos")]
fn read_record(storage: &std::path::Path, entry: &Entry) -> Result<Option<Installed>, String> {
    let bytes = match std::fs::read(record_path(storage, entry)) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err("entry_status_unavailable".into()),
    };
    if bytes.len() > 16 * 1024 {
        return Err("entry_invalid".into());
    }
    let installed: Installed = serde_json::from_slice(&bytes).map_err(|_| "entry_invalid")?;
    if !installed.entry.validate()
        || installed.entry.key() != entry.key()
        || !installed.application.is_absolute()
        || installed.application.extension().and_then(|s| s.to_str()) != Some("app")
    {
        return Err("entry_invalid".into());
    }
    Ok(Some(installed))
}

#[cfg(target_os = "macos")]
fn stage_record(storage: &std::path::Path, installed: &Installed) -> Result<tempfile::NamedTempFile, String> {
    use std::io::Write;
    std::fs::create_dir_all(storage).map_err(|_| "entry_write_failed")?;
    let mut file = tempfile::NamedTempFile::new_in(storage).map_err(|_| "entry_write_failed")?;
    file.write_all(&serde_json::to_vec(installed).expect("receipt"))
        .map_err(|_| "entry_write_failed")?;
    Ok(file)
}

#[cfg(target_os = "macos")]
fn write_record(storage: &std::path::Path, installed: &Installed) -> Result<(), String> {
    stage_record(storage, installed)?
        .persist(record_path(storage, &installed.entry))
        .map_err(|_| "entry_write_failed")?;
    Ok(())
}

#[cfg(target_os = "macos")]
fn legacy_suffix(key: &str) -> String {
    format!(" ({}).app", &key[..12])
}

#[cfg(target_os = "macos")]
fn legacy_destination(applications: &std::path::Path, installed: &Installed) -> Option<PathBuf> {
    if installed.application.parent()? != applications {
        return None;
    }
    let stem = installed
        .application
        .file_name()?
        .to_str()?
        .strip_suffix(&legacy_suffix(&installed.entry.key()))?;
    Some(applications.join(visible_basename(format!("{stem}.app"))))
}

#[cfg(target_os = "macos")]
fn has_legacy_name(installed: &Installed, info: &Value) -> bool {
    // The installed bundle title stays fixed even if a reinstall saved newer
    // Show metadata. It also distinguishes a title that happens to end in "(key)".
    info["CFBundleDisplayName"].as_str().is_some_and(|title| {
        installed.application.file_name().and_then(|name| name.to_str())
            == Some(application_basename(title.chars().take(80), &legacy_suffix(&installed.entry.key())).as_str())
    })
}

#[cfg(target_os = "macos")]
fn recover_moved_entry(
    storage: &std::path::Path,
    applications: &std::path::Path,
    host: &std::path::Path,
    installed: &mut Installed,
) {
    // If Desktop exited between the move and the receipt write, only the
    // verified bundle at the deterministic new path can repair the receipt.
    let Some(destination) = legacy_destination(applications, installed) else {
        return;
    };
    if std::fs::symlink_metadata(&destination).is_ok_and(|metadata| metadata.is_dir())
        && verify_bundle(&destination, &installed.entry, host).is_ok_and(|info| has_legacy_name(installed, &info))
        && !owns_application(&installed.application, &installed.entry, host)
    {
        installed.application = destination;
        let _ = write_record(storage, installed);
    }
}

#[cfg(target_os = "macos")]
fn rename_exclusive(from: &std::path::Path, to: &std::path::Path) -> std::io::Result<()> {
    use std::{
        ffi::CString,
        os::{fd::AsRawFd, unix::ffi::OsStrExt},
    };
    let invalid = || std::io::Error::from(std::io::ErrorKind::InvalidInput);
    let parent = from
        .parent()
        .filter(|parent| Some(*parent) == to.parent())
        .ok_or_else(invalid)?;
    let directory = std::fs::File::open(parent)?;
    let from = CString::new(from.file_name().ok_or_else(invalid)?.as_bytes())?;
    let to = CString::new(to.file_name().ok_or_else(invalid)?.as_bytes())?;
    let fd = directory.as_raw_fd();
    // SAFETY: The directory and both NUL-terminated leaf names stay live.
    // Both names resolve inside the same directory without following links.
    if unsafe { libc::renameatx_np(fd, from.as_ptr(), fd, to.as_ptr(), libc::RENAME_EXCL) } == 0 {
        Ok(())
    } else {
        Err(std::io::Error::last_os_error())
    }
}

#[cfg(target_os = "macos")]
fn migrate_legacy(
    storage: &std::path::Path,
    applications: &std::path::Path,
    host: &std::path::Path,
    installed: &mut Installed,
    is_running: impl FnOnce(&str) -> bool,
) {
    use std::os::unix::fs::MetadataExt;
    let Some(destination) = legacy_destination(applications, installed) else {
        return;
    };
    let Ok(original) = std::fs::symlink_metadata(&installed.application) else {
        return;
    };
    if !matches!(path_is_free(&destination), Ok(true))
        || !original.is_dir()
        || !verify_bundle(&installed.application, &installed.entry, host)
            .is_ok_and(|info| has_legacy_name(installed, &info))
    {
        return;
    }
    let next = Installed {
        entry: installed.entry.clone(),
        application: destination,
    };
    let Ok(file) = stage_record(storage, &next) else { return };
    // Launch Services' running snapshot cannot reserve the app. A concurrent
    // Dock launch can still race the move and may need to be retried.
    if is_running(&next.entry.bundle_identifier())
        || rename_exclusive(&installed.application, &next.application).is_err()
    {
        return;
    }
    if !std::fs::symlink_metadata(&next.application)
        .is_ok_and(|metadata| metadata.dev() == original.dev() && metadata.ino() == original.ino())
    {
        let _ = rename_exclusive(&next.application, &installed.application);
        return;
    }
    if file.persist(record_path(storage, &next.entry)).is_err()
        && rename_exclusive(&next.application, &installed.application).is_ok()
    {
        return;
    }
    // If rollback itself was blocked, recover_moved_entry can repair the
    // receipt on the next pass. Reveal the actual path in this pass.
    *installed = next;
}

#[cfg(target_os = "macos")]
fn launcher_running(bundle_identifier: &str) -> bool {
    use objc2_app_kit::NSRunningApplication;
    use objc2_foundation::NSString;
    !NSRunningApplication::runningApplicationsWithBundleIdentifier(&NSString::from_str(bundle_identifier)).is_empty()
}

#[cfg(target_os = "macos")]
fn install_entry(
    storage: &std::path::Path,
    applications: &std::path::Path,
    host: &std::path::Path,
    entry: Entry,
    mut payload: Value,
) -> Result<Installed, String> {
    let mut previous = read_record(storage, &entry)?;
    if let Some(previous) = previous.as_mut() {
        recover_moved_entry(storage, applications, host, previous);
    }
    let application = match previous {
        Some(previous) if owns_application(&previous.application, &entry, host) => previous.application,
        _ => new_application(applications, &entry, host)?,
    };
    let mut installed = Installed { entry, application };
    payload["destination"] = json!(installed.application);
    // Launch uses the receipt, so publish it before the app can be opened.
    // A retry can allocate again if the recorded path never received our app.
    write_record(storage, &installed)?;
    run_installer(&payload)?;
    migrate_legacy(storage, applications, host, &mut installed, launcher_running);
    Ok(installed)
}

#[cfg(target_os = "macos")]
async fn install(webview: Webview, request: InstallRequest) -> Result<Value, String> {
    let source = installation_source(&webview, &request.session_id)?;
    let app = webview.app_handle();
    let entries = app.state::<Entries>();
    let _install = entries.install.lock().await;
    let (_source, entry, metadata) = installation_target(source, request.session_id).await?;
    let storage = root(app)?;
    let host = host_application()?;
    let home = app.path().home_dir().map_err(|_| "entry_storage_unavailable")?;
    let applications = home.join("Applications/Avibe Shows");
    let reveal = request.reveal;
    let payload = json!({
        "key": entry.key(), "title": entry.title, "hostApplication": host,
        "icon": metadata["icon"],
        "failureTitle": crate::product_text("chat.showPage.macAppOpenFailedTitle").unwrap_or_else(|| "Avibe".into()),
        "failureBody": crate::product_text("chat.showPage.macAppOpenFailedBody").unwrap_or_default(),
        "acknowledge": crate::product_text("common.ok").unwrap_or_else(|| "OK".into()),
    });
    tokio::task::spawn_blocking(move || -> Result<(), String> {
        let installed = install_entry(&storage, &applications, &host, entry, payload)?;
        if reveal {
            let status = std::process::Command::new("/usr/bin/open")
                .arg("-R")
                .arg(&installed.application)
                .status()
                .map_err(|_| "entry_reveal_failed")?;
            if !status.success() {
                return Err("entry_reveal_failed".into());
            }
        }
        Ok(())
    })
    .await
    .map_err(|_| "entry_install_failed")??;
    Ok(json!({"installed": true}))
}

/// The launcher program this Avibe build installs into every entry.
#[cfg(target_os = "macos")]
const LAUNCHER: &[u8] = include_bytes!(concat!(env!("OUT_DIR"), "/show-entry"));

/// Runs the embedded installer once. For an existing entry it only checks the
/// entry's identity and seal and replaces an outdated launcher program.
#[cfg(target_os = "macos")]
fn run_installer(payload: &Value) -> Result<(), String> {
    use std::{
        io::Write,
        os::unix::fs::PermissionsExt,
        process::{Command, Stdio},
    };
    let temporary = tempfile::tempdir().map_err(|_| "entry_storage_unavailable")?;
    let launcher = temporary.path().join("show-entry");
    std::fs::write(&launcher, LAUNCHER).map_err(|_| "entry_write_failed")?;
    std::fs::set_permissions(&launcher, std::fs::Permissions::from_mode(0o700)).map_err(|_| "entry_write_failed")?;
    let mut child = Command::new(&launcher)
        .arg("--install")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|_| "entry_install_failed")?;
    child
        .stdin
        .take()
        .ok_or("entry_install_failed")?
        .write_all(&serde_json::to_vec(payload).expect("payload"))
        .map_err(|_| "entry_install_failed")?;
    let output = child.wait_with_output().map_err(|_| "entry_install_failed")?;
    if !output.status.success() {
        return Err("entry_install_failed".into());
    }
    Ok(())
}

/// Refresh recorded launchers in the background and migrate idle legacy names.
pub(crate) fn refresh_installed(app: &AppHandle) {
    #[cfg(target_os = "macos")]
    {
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            let entries = app.state::<Entries>();
            let _install = entries.install.lock().await;
            let (Ok(storage), Ok(host), Ok(home)) = (root(&app), host_application(), app.path().home_dir()) else {
                return;
            };
            let applications = home.join("Applications/Avibe Shows");
            let _ = tokio::task::spawn_blocking(move || refresh_entries(&storage, &applications, &host)).await;
        });
    }
    #[cfg(not(target_os = "macos"))]
    let _ = app;
}

#[cfg(target_os = "macos")]
fn recorded_entries(storage: &std::path::Path) -> Vec<Installed> {
    let Ok(records) = std::fs::read_dir(storage) else {
        return Vec::new();
    };
    records
        .flatten()
        .filter(|record| record.path().extension().and_then(|s| s.to_str()) == Some("json"))
        .filter_map(|record| {
            let bytes = std::fs::read(record.path())
                .ok()
                .filter(|bytes| bytes.len() <= 16 * 1024)?;
            let installed: Installed = serde_json::from_slice(&bytes).ok()?;
            (installed.entry.validate()
                && record.path().file_stem().and_then(|s| s.to_str()) == Some(installed.entry.key().as_str())
                && installed.application.is_absolute())
            .then_some(installed)
        })
        .collect()
}

#[cfg(target_os = "macos")]
fn refresh_entries(storage: &std::path::Path, applications: &std::path::Path, host: &std::path::Path) {
    for mut installed in recorded_entries(storage) {
        recover_moved_entry(storage, applications, host, &mut installed);
        if !installed.application.join("Contents/Info.plist").is_file() {
            continue;
        }
        migrate_legacy(storage, applications, host, &mut installed, launcher_running);
        let payload = json!({
            "key": installed.entry.key(), "title": installed.entry.title, "hostApplication": host,
            "destination": installed.application, "icon": null,
            "failureTitle": "", "failureBody": "", "acknowledge": "", "refreshOnly": true,
        });
        if run_installer(&payload).is_err() {
            eprintln!("Show entry: launcher refresh skipped");
        }
    }
}

#[cfg(target_os = "macos")]
async fn read(source: &crate::app_windows::ShareSource, session: &str) -> Option<Value> {
    let (sender, receiver) = tokio::sync::oneshot::channel();
    let session = session.to_owned();
    let origin = source.origin().origin().ascii_serialization();
    let body = format!(
        "const run=async()=>{{ {} }};return JSON.stringify(await run());",
        include_str!("show_entry_read.js")
    );
    if !crate::show_share::macos::with_wk(source.view(), move |view, mtm| {
        crate::macos_show_share::call_script(
            view,
            mtm,
            &body,
            &[("sessionID", &session), ("origin", &origin)],
            move |value| {
                let _ = sender.send(value);
            },
        );
    }) {
        return None;
    }
    let raw = tokio::time::timeout(Duration::from_secs(15), receiver)
        .await
        .ok()?
        .ok()??;
    serde_json::from_str(&raw).ok()
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;

    fn entry(title: &str) -> Entry {
        Entry {
            version: 1,
            instance: Instance::Local { instance_id: None },
            session_id: "show:one".into(),
            show: Show::Owner {
                session_id: "show:one".into(),
            },
            title: title.into(),
        }
    }

    #[test]
    fn basename_budgets_the_full_utf8_component_for_titles_and_collision_numbers() {
        let cases = [
            ("A/B:C\\D".to_owned(), ".app", "A-B-C-D".to_owned()),
            ("a".repeat(256), ".app", "a".repeat(251)),
            ("测".repeat(100), ".app", "测".repeat(83)),
            ("测".repeat(100), " 10.app", "测".repeat(82)),
            ("🧪".repeat(64), " 2.app", "🧪".repeat(62)),
        ];
        for (title, suffix, expected) in cases {
            let name = application_basename(title.chars(), suffix);
            assert_eq!(name, format!("{expected}{suffix}"));
            assert!(name.len() <= 255);
        }
    }

    #[test]
    fn new_installs_take_the_first_free_finder_name() {
        let home = tempfile::tempdir().unwrap();
        let applications = home.path().join("Applications/Avibe Shows");
        let host = home.path().join("Avibe Fixture.app");
        let show = entry("A/B");
        let plain = applications.join("A-B.app");
        assert_eq!(new_application(&applications, &show, &host).unwrap(), plain);
        assert_eq!(
            new_application(&applications, &entry(".Hidden"), &host).unwrap(),
            applications.join("-Hidden.app")
        );
        std::fs::create_dir_all(&plain).unwrap();
        let second = applications.join("A-B 2.app");
        assert_eq!(new_application(&applications, &show, &host).unwrap(), second);
        // A broken symlink also occupies the name.
        std::os::unix::fs::symlink(home.path().join("missing.app"), &second).unwrap();
        assert_eq!(
            new_application(&applications, &show, &host).unwrap(),
            applications.join("A-B 3.app")
        );
        assert!(rename_exclusive(&plain, &second).is_err());
        assert!(plain.is_dir());
        assert!(second.is_symlink());
    }

    fn fixture_paths(home: &std::path::Path) -> (PathBuf, PathBuf, PathBuf) {
        let storage = home.join("Library/Application Support/Avibe/show-entries");
        let applications = home.join("Applications/Avibe Shows");
        let host = home.join("Avibe Fixture.app");
        std::fs::create_dir_all(host.join("Contents")).unwrap();
        std::fs::write(host.join("Contents/Info.plist"), b"fixture host").unwrap();
        (storage, applications, host)
    }

    fn fixture_payload(entry: &Entry, host: &std::path::Path) -> Value {
        json!({
            "key": entry.key(), "title": entry.title, "hostApplication": host,
            "icon": null, "failureTitle": "", "failureBody": "", "acknowledge": "",
        })
    }

    fn install_fixture(home: &std::path::Path) -> (PathBuf, PathBuf, PathBuf, Installed) {
        let (storage, applications, host) = fixture_paths(home);
        let entry = entry("看板 / Weekly");
        let application = applications.join(application_basename(entry.title.chars(), &legacy_suffix(&entry.key())));
        let mut payload = fixture_payload(&entry, &host);
        payload["destination"] = json!(application);
        run_installer(&payload).unwrap();
        let installed = Installed { entry, application };
        write_record(&storage, &installed).unwrap();
        (storage, applications, host, installed)
    }

    #[test]
    fn reinstall_can_allocate_a_new_path_when_another_show_owns_the_old_one() {
        let home = tempfile::tempdir().unwrap();
        let (storage, applications, host) = fixture_paths(home.path());
        let first = entry("Weekly");
        let install = |entry: &Entry| {
            install_entry(
                &storage,
                &applications,
                &host,
                entry.clone(),
                fixture_payload(entry, &host),
            )
            .unwrap()
        };
        let original = install(&first).application;
        std::fs::remove_dir_all(&original).unwrap();

        let mut second = first.clone();
        second.session_id = "show:two".into();
        second.show = Show::Owner {
            session_id: second.session_id.clone(),
        };
        assert_eq!(install(&second).application, original);
        assert_eq!(installed_status(&storage, &first, &host), Ok(false));

        let reinstalled = install(&first);
        assert_eq!(reinstalled.application, applications.join("Weekly 2.app"));
        assert_eq!(install(&first).application, reinstalled.application);
        assert_eq!(installed_status(&storage, &first, &host), Ok(true));
        assert_eq!(installed_status(&storage, &second, &host), Ok(true));
    }

    #[test]
    fn install_saves_its_receipt_before_publication_and_reuses_an_owned_candidate() {
        use std::os::unix::fs::MetadataExt;
        let home = tempfile::tempdir().unwrap();
        let (storage, applications, host) = fixture_paths(home.path());
        let entry = entry("Weekly");
        let normal = fixture_payload(&entry, &host);
        let mut fail = normal.clone();
        fail["refreshOnly"] = json!(true);
        assert!(install_entry(&storage, &applications, &host, entry.clone(), fail).is_err());
        let reserved = read_record(&storage, &entry).unwrap().unwrap().application;
        assert!(!reserved.exists());
        let installed = install_entry(&storage, &applications, &host, entry.clone(), normal.clone()).unwrap();
        assert_eq!(installed.application, reserved);
        let inode = std::fs::metadata(&reserved).unwrap().ino();
        std::fs::remove_file(record_path(&storage, &entry)).unwrap();
        let adopted = install_entry(&storage, &applications, &host, entry, normal).unwrap();
        assert_eq!(adopted.application, reserved);
        assert_eq!(std::fs::metadata(&reserved).unwrap().ino(), inode);
        assert_eq!(std::fs::read_dir(&applications).unwrap().count(), 1);
    }

    #[test]
    fn refresh_accepts_only_a_real_app_directory_at_the_recorded_path() {
        let home = tempfile::tempdir().unwrap();
        let (storage, applications, host, installed) = install_fixture(home.path());
        let moved = home.path().join("Moved.app");
        std::fs::rename(&installed.application, &moved).unwrap();
        std::os::unix::fs::symlink(&moved, &installed.application).unwrap();
        let contents = std::fs::read(moved.join("Contents/Info.plist")).unwrap();
        let mut payload = fixture_payload(&installed.entry, &host);
        payload["destination"] = json!(installed.application);
        payload["refreshOnly"] = json!(true);
        assert!(run_installer(&payload).is_err());
        refresh_entries(&storage, &applications, &host);
        assert!(installed.application.is_symlink());
        assert_eq!(std::fs::read(moved.join("Contents/Info.plist")).unwrap(), contents);
        assert_eq!(installed_status(&storage, &installed.entry, &host), Ok(false));
    }

    #[test]
    fn refresh_retries_legacy_names_and_preserves_the_signed_bundle_and_bookmark() {
        use objc2_foundation::{NSString, NSURLBookmarkCreationOptions, NSURLBookmarkResolutionOptions, NSURL};
        use std::os::unix::fs::MetadataExt;

        let home = tempfile::tempdir().unwrap();
        let (storage, applications, host, mut installed) = install_fixture(home.path());
        let old = installed.application.clone();
        let new = applications.join("看板 - Weekly.app");
        let identifier = installed.entry.bundle_identifier();
        let old_url = NSURL::fileURLWithPath_isDirectory(&NSString::from_str(old.to_str().unwrap()), true);
        let bookmark = old_url
            .bookmarkDataWithOptions_includingResourceValuesForKeys_relativeToURL_error(
                NSURLBookmarkCreationOptions::empty(),
                None,
                None,
            )
            .unwrap();
        let inode = std::fs::metadata(&old).unwrap().ino();
        let icon_path = "Contents/Resources/Show.icns";
        let icon = std::fs::read(old.join(icon_path)).unwrap();
        let digest = bundle_info(&old).unwrap()["AvibeLauncherDigest"].clone();
        // Simulate a sealed launcher from an older build so refresh must also
        // replace the executable, which previously replaced the app directory.
        assert!(std::process::Command::new("/usr/bin/plutil")
            .args(["-replace", "AvibeLauncherDigest", "-string", "old-build", "--"])
            .arg(old.join("Contents/Info.plist"))
            .status()
            .unwrap()
            .success());
        assert!(std::process::Command::new("/usr/bin/codesign")
            .args(["--force", "--sign", "-", "--options", "runtime"])
            .arg(&old)
            .output()
            .unwrap()
            .status
            .success());

        migrate_legacy(&storage, &applications, &host, &mut installed, |bundle| {
            assert_eq!(bundle, identifier);
            true
        });
        assert_eq!(installed.application, old);
        std::fs::create_dir(&new).unwrap();
        refresh_entries(&storage, &applications, &host);
        assert_eq!(recorded_entries(&storage)[0].application, old);
        assert_eq!(bundle_info(&old).unwrap()["AvibeLauncherDigest"], digest);
        assert!(std::fs::read_dir(&new).unwrap().next().is_none());

        // A newer Show title in the receipt does not rename the installed title.
        installed.entry.title = "Renamed in Show".into();
        write_record(&storage, &installed).unwrap();
        std::fs::remove_dir(&new).unwrap();
        refresh_entries(&storage, &applications, &host);
        refresh_entries(&storage, &applications, &host);
        let records = recorded_entries(&storage);
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].application, new);
        assert_eq!(records[0].entry.title, "Renamed in Show");
        assert!(!old.exists());
        assert_eq!(std::fs::metadata(&new).unwrap().ino(), inode);
        assert_eq!(std::fs::read(new.join(icon_path)).unwrap(), icon);
        let info = verify_bundle(&new, &installed.entry, &host).unwrap();
        assert_eq!(info["CFBundleIdentifier"], identifier);
        assert_eq!(info["CFBundleDisplayName"], "看板 / Weekly");
        assert_eq!(installed_status(&storage, &installed.entry, &host), Ok(true));
        // SAFETY: A null out-parameter requests no staleness result.
        let resolved = unsafe {
            NSURL::URLByResolvingBookmarkData_options_relativeToURL_bookmarkDataIsStale_error(
                &bookmark,
                NSURLBookmarkResolutionOptions::WithoutUI | NSURLBookmarkResolutionOptions::WithoutMounting,
                None,
                std::ptr::null_mut(),
            )
        }
        .unwrap();
        let resolved = PathBuf::from(resolved.path().unwrap().to_string());
        assert_eq!(resolved.canonicalize().unwrap(), new.canonicalize().unwrap());
    }

    #[test]
    fn refresh_repairs_the_receipt_if_interrupted_after_the_bundle_move() {
        let home = tempfile::tempdir().unwrap();
        let (storage, applications, host, installed) = install_fixture(home.path());
        let destination = legacy_destination(&applications, &installed).unwrap();
        rename_exclusive(&installed.application, &destination).unwrap();
        assert_eq!(recorded_entries(&storage)[0].application, installed.application);
        refresh_entries(&storage, &applications, &host);
        assert_eq!(recorded_entries(&storage)[0].application, destination);
        assert_eq!(installed_status(&storage, &installed.entry, &host), Ok(true));
    }

    #[test]
    fn migration_keeps_the_original_path_when_the_record_cannot_be_replaced() {
        let home = tempfile::tempdir().unwrap();
        let (storage, applications, host, mut installed) = install_fixture(home.path());
        let original = installed.application.clone();
        let destination = legacy_destination(&applications, &installed).unwrap();
        let record = record_path(&storage, &installed.entry);
        std::fs::remove_file(&record).unwrap();
        std::fs::create_dir(&record).unwrap();
        migrate_legacy(&storage, &applications, &host, &mut installed, |_| false);
        assert_eq!(installed.application, original);
        assert!(original.is_dir());
        assert!(!destination.exists());
        assert!(record.is_dir());
    }

    #[test]
    fn status_distinguishes_absence_from_unreadable_or_invalid_receipts_without_writes() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().join("entries");
        let host = directory.path().join("host.app");
        let entry = Entry {
            version: 1,
            instance: Instance::Local { instance_id: None },
            session_id: "show:one".into(),
            show: Show::Owner {
                session_id: "show:one".into(),
            },
            title: "Synthetic".into(),
        };
        assert_eq!(installed_status(&root, &entry, &host), Ok(false));
        assert!(!root.exists());
        std::fs::create_dir(&root).unwrap();
        let record = root.join(format!("{}.json", entry.key()));
        std::fs::create_dir(&record).unwrap();
        assert_eq!(
            installed_status(&root, &entry, &host),
            Err("entry_status_unavailable".into())
        );
        assert!(record.is_dir());
        std::fs::remove_dir(&record).unwrap();
        std::fs::write(&record, "invalid").unwrap();
        assert_eq!(installed_status(&root, &entry, &host), Err("entry_invalid".into()));
        assert_eq!(std::fs::read_to_string(&record).unwrap(), "invalid");
        let mut other = entry.clone();
        other.instance = Instance::Local {
            instance_id: Some("another-instance".into()),
        };
        let receipt = serde_json::to_vec(&Installed {
            entry: other,
            application: directory.path().join("entry.app"),
        })
        .unwrap();
        std::fs::write(&record, &receipt).unwrap();
        assert_eq!(installed_status(&root, &entry, &host), Err("entry_invalid".into()));
        assert_eq!(std::fs::read(&record).unwrap(), receipt);
    }
}

/// Launcher lifetime rules (#4972, docs/plans/4972-show-launcher-running.md).
#[cfg(test)]
mod launcher_lifetime {
    use super::*;

    fn pending(key: &str) -> Arc<Pending> {
        let entry = Entry {
            version: 1,
            instance: Instance::Local { instance_id: None },
            session_id: "show:one".into(),
            show: Show::Owner {
                session_id: "show:one".into(),
            },
            title: "Synthetic".into(),
        };
        Arc::new(Pending {
            key: key.into(),
            delivery: Mutex::new(Delivery {
                installed: Installed {
                    entry,
                    application: PathBuf::from("/synthetic/Show.app"),
                },
                received: Instant::now(),
                serial: None,
            }),
        })
    }

    #[test]
    fn two_windows_of_one_show_keep_the_launcher_until_the_last_closes() {
        let mut followed = Followed::default();
        assert!(followed.follow("k", "showpage-a").is_empty());
        assert!(followed.follow("k", "showpage-b").is_empty());
        assert!(followed.detach("showpage-a").is_empty());
        assert!(followed.has("k"));
        assert_eq!(followed.detach("showpage-b"), vec!["k".to_owned()]);
        assert!(!followed.has("k"));
        // A window that never followed an entry ends nothing.
        assert!(followed.detach("showpage-c").is_empty());
    }

    #[test]
    fn an_instance_switch_that_closes_every_window_ends_every_launcher() {
        let mut followed = Followed::default();
        assert!(followed.follow("one", "showpage-a").is_empty());
        assert!(followed.follow("two", "showpage-b").is_empty());
        let mut emptied: Vec<_> = ["showpage-a", "showpage-b"]
            .into_iter()
            .flat_map(|label| followed.detach(label))
            .collect();
        emptied.sort();
        assert_eq!(emptied, vec!["one".to_owned(), "two".to_owned()]);
    }

    #[test]
    fn activation_focuses_the_latest_window_and_never_needs_a_new_one() {
        let mut followed = Followed::default();
        assert!(
            followed.candidates("k").is_empty(),
            "no window: ordinary delivery opens one"
        );
        assert!(followed.follow("k", "showpage-a").is_empty());
        assert!(followed.follow("k", "showpage-b").is_empty());
        assert_eq!(followed.candidates("k"), vec!["showpage-b", "showpage-a"]);
        // Bringing a window forward makes it the next activation's target.
        assert!(followed.follow("k", "showpage-a").is_empty());
        assert_eq!(followed.candidates("k"), vec!["showpage-a", "showpage-b"]);
        // A window shows one Show: another entry claiming it takes it over.
        assert!(followed.follow("other", "showpage-a").is_empty());
        assert_eq!(followed.candidates("k"), vec!["showpage-b"]);
        // Taking an entry's last window leaves that entry's launcher unwanted,
        // e.g. an old and a new receipt with different keys for one Show.
        assert_eq!(followed.follow("other", "showpage-b"), vec!["k".to_owned()]);
        assert!(!followed.has("k"));
    }

    #[test]
    fn a_launcher_is_kept_only_for_a_followed_window_or_its_pending_delivery() {
        let mut state = State::default();
        assert!(state.unwanted("k"), "failed, expired or replaced delivery: quit");
        state.pending = Some(pending("k"));
        assert!(!state.unwanted("k"), "still opening: keep");
        assert!(state.unwanted("other"));
        state.pending = None;
        assert!(state.followed.follow("k", "showpage-a").is_empty());
        assert!(!state.unwanted("k"), "window open: keep");
        // Quitting the launcher from the Dock detaches it only: Avibe's window
        // and its following stay, so the next Dock click focuses that window.
        assert_eq!(state.followed.candidates("k"), vec!["showpage-a"]);
        state.followed.detach("showpage-a");
        assert!(state.unwanted("k"), "last window closed: quit");
    }
}
