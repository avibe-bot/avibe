//! macOS system entries reuse the existing native instance and window owners.
//! A launcher carries a registry key, never a URL, token or selected-instance default.
use avibe_runtime_host::show_entry::{self as model, Entry, Instance, Show};
use serde::{Deserialize, Serialize};
#[cfg(target_os = "macos")]
use serde_json::json;
use serde_json::Value;
use std::{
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

struct Delivery {
    installed: Installed,
    received: Instant,
    serial: Option<u64>,
}

#[derive(Default)]
struct State {
    pending: Option<Arc<Mutex<Delivery>>>,
    running: bool,
    dirty: bool,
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
            entries.state.lock().expect("entries").pending = Some(Arc::new(Mutex::new(Delivery {
                installed,
                received: Instant::now(),
                serial,
            })));
            wake(app);
        }
        Err(error) => {
            clear(app);
            fail(app, &error);
        }
    }
    true
}

pub(crate) fn clear(app: &AppHandle) {
    if let Some(client) = app.try_state::<crate::instance_client::Client>() {
        client.coordinator.cancel_show();
    }
    if let Some(entries) = app.try_state::<Entries>() {
        entries.state.lock().expect("entries").pending = None;
    }
}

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
                if let (Some(serial), Some(client)) = (
                    delivery.lock().expect("delivery").serial,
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

async fn advance(app: &AppHandle, delivery: &Arc<Mutex<Delivery>>) -> Result<bool, String> {
    let Some(client) = app.try_state::<crate::instance_client::Client>() else {
        return Ok(false);
    };
    let (entry, serial) = {
        let mut d = delivery.lock().expect("delivery");
        if d.received.elapsed() > Duration::from_secs(5 * 60) {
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
    match crate::app_windows::open_system_entry(&view, request, opened.receipt).await {
        crate::app_windows::Status::Opened => {
            client.coordinator.finish_show(opened.receipt);
            Ok(true)
        }
        crate::app_windows::Status::Stale => Ok(false),
        crate::app_windows::Status::Fallback => Err("entry_open_failed".into()),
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
    use std::{io::ErrorKind, process::Command};
    let bytes = match std::fs::read(storage.join(format!("{}.json", entry.key()))) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(false),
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
    match std::fs::metadata(&installed.application) {
        Ok(metadata) if metadata.is_dir() => {}
        Ok(_) => return Err("entry_invalid".into()),
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(false),
        Err(_) => return Err("entry_status_unavailable".into()),
    }
    // Check the same key, host, bundle identity and seal used by the existing
    // installer's existing-entry branch, without executing or rewriting it.
    let output = Command::new("/usr/bin/plutil")
        .args(["-convert", "json", "-o", "-", "--"])
        .arg(installed.application.join("Contents/Info.plist"))
        .output()
        .map_err(|_| "entry_status_unavailable")?;
    if !output.status.success() {
        return Err("entry_status_unavailable".into());
    }
    let info: Value = serde_json::from_slice(&output.stdout).map_err(|_| "entry_invalid")?;
    if info["AvibeShowEntryKey"].as_str() != Some(entry.key().as_str())
        || info["CFBundleIdentifier"].as_str() != Some(entry.bundle_identifier().as_str())
        || info["AvibeHostApplication"].as_str() != host.to_str()
    {
        return Err("entry_invalid".into());
    }
    let verified = Command::new("/usr/bin/codesign")
        .args(["--verify", "--strict"])
        .arg(&installed.application)
        .output()
        .map_err(|_| "entry_status_unavailable")?;
    if !verified.status.success() {
        return Err("entry_invalid".into());
    }
    Ok(true)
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
fn application_basename(entry: &Entry) -> String {
    let suffix = format!(" ({}).app", &entry.key()[..12]);
    let mut name = String::new();
    // Keep existing short/ASCII names while budgeting the complete component.
    for c in entry.title.chars().take(80) {
        let c = if matches!(c, '/' | ':' | '\\') { '-' } else { c };
        if name.len() + c.len_utf8() + suffix.len() > 255 {
            break;
        }
        name.push(c);
    }
    name.push_str(&suffix);
    name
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
    let record = storage.join(format!("{}.json", entry.key()));
    let application = if let Ok(bytes) = std::fs::read(&record) {
        let installed: Installed = serde_json::from_slice(&bytes).map_err(|_| "entry_invalid")?;
        if installed.entry.key() != entry.key() {
            return Err("entry_invalid".into());
        }
        installed.application
    } else {
        home.join("Applications/Avibe Shows").join(application_basename(&entry))
    };
    let installed = Installed {
        entry: entry.clone(),
        application: application.clone(),
    };
    let reveal = request.reveal;
    let payload = json!({
        "key": entry.key(), "title": entry.title, "hostApplication": host, "destination": application,
        "icon": metadata["icon"],
        "failureTitle": crate::product_text("chat.showPage.macAppOpenFailedTitle").unwrap_or_else(|| "Avibe".into()),
        "failureBody": crate::product_text("chat.showPage.macAppOpenFailedBody").unwrap_or_default(),
        "acknowledge": crate::product_text("common.ok").unwrap_or_else(|| "OK".into()),
    });
    tokio::task::spawn_blocking(move || -> Result<(), String> {
        use std::{
            io::Write,
            os::unix::fs::PermissionsExt,
            process::{Command, Stdio},
        };
        let temporary = tempfile::tempdir().map_err(|_| "entry_storage_unavailable")?;
        let launcher = temporary.path().join("show-entry");
        std::fs::write(&launcher, include_bytes!(concat!(env!("OUT_DIR"), "/show-entry")))
            .map_err(|_| "entry_write_failed")?;
        std::fs::set_permissions(&launcher, std::fs::Permissions::from_mode(0o700))
            .map_err(|_| "entry_write_failed")?;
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
            .write_all(&serde_json::to_vec(&payload).expect("payload"))
            .map_err(|_| "entry_install_failed")?;
        let output = child.wait_with_output().map_err(|_| "entry_install_failed")?;
        if !output.status.success() {
            return Err("entry_install_failed".into());
        }
        std::fs::create_dir_all(&storage).map_err(|_| "entry_write_failed")?;
        let mut file = tempfile::NamedTempFile::new_in(&storage).map_err(|_| "entry_write_failed")?;
        file.write_all(&serde_json::to_vec(&installed).expect("receipt"))
            .map_err(|_| "entry_write_failed")?;
        file.persist(&record).map_err(|_| "entry_write_failed")?;
        if reveal {
            let status = Command::new("/usr/bin/open")
                .arg("-R")
                .arg(&application)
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

    #[test]
    fn basename_budgets_utf8_after_sanitizing_without_changing_identity_or_suffix() {
        let mut entry = Entry {
            version: 1,
            instance: Instance::Local { instance_id: None },
            session_id: "show:one".into(),
            show: Show::Owner {
                session_id: "show:one".into(),
            },
            title: "Short Show".into(),
        };
        let key = entry.key();
        let suffix = format!(" ({}).app", &key[..12]);
        let boundary = format!("{}aa", "测".repeat(78));
        let cases = [
            ("Short Show".to_owned(), "Short Show".to_owned()),
            ("a".repeat(100), "a".repeat(80)),
            ("A/B:C\\D".to_owned(), "A-B-C-D".to_owned()),
            ("测".repeat(79), "测".repeat(78)),
            ("测".repeat(170), "测".repeat(78)),
            ("🧪".repeat(59), "🧪".repeat(59)),
            ("🧪".repeat(60), "🧪".repeat(59)),
            (boundary.clone(), boundary.clone()),
            (format!("{boundary}测"), boundary),
            (format!("{}a测", "测".repeat(78)), format!("{}a", "测".repeat(78))),
        ];
        for (title, expected) in cases {
            entry.title = title.clone();
            assert!(entry.validate());
            let name = application_basename(&entry);
            assert_eq!(name, format!("{expected}{suffix}"));
            assert!(name.len() <= 255);
            assert!(name.ends_with(&suffix));
            assert_eq!(entry.title, title);
            assert_eq!(entry.key(), key);
        }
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
