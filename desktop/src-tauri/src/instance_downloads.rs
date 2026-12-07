//! Fence WebView2's existing native download UI without replacing its owner.
//!
//! Wry's on_download handler sets Handled=true on Windows, which suppresses the
//! normal download UI. Subscribe at the native edge instead.

#[cfg(any(windows, target_os = "macos"))]
use tauri::Manager;
#[cfg(any(windows, target_os = "macos"))]
use url::Url;

#[cfg(any(windows, target_os = "macos"))]
mod actions;
#[cfg(any(windows, target_os = "macos"))]
pub(crate) use actions::{document_changed, view_destroyed};

#[cfg(any(windows, target_os = "macos"))]
pub(crate) const MARKER: &str = "if (window.self === window.top) { \
      Object.defineProperty(window, '__AVIBE_ATTACHMENT_PROGRESS__', { value: 1 }); \
      Object.defineProperty(window, '__AVIBE_ATTACHMENT_ACTIONS__', { value: 1 }); \
    }";

/// An opt-in correlation tag, not permission to start a download.
#[cfg(any(windows, target_os = "macos"))]
fn attempt_id(current: &Url, target: &Url) -> Option<String> {
    if current.origin() != target.origin()
        || !target.username().is_empty()
        || target.password().is_some()
        || !target
            .path()
            .strip_prefix("/api/media/")
            .is_some_and(|id| !id.is_empty() && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-'))
        || !target.query_pairs().any(|(k, v)| k == "download" && v == "1")
    {
        return None;
    }
    let mut ids = target.query_pairs().filter(|(key, _)| key == "avibe_attempt");
    let (_, id) = ids.next()?;
    (ids.next().is_none() && id.len() == 32 && id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)))
        .then(|| id.into_owned())
}

#[cfg(any(windows, target_os = "macos"))]
#[derive(Clone)]
struct Attempt {
    id: String,
    origin: String,
    document: crate::app_windows::DownloadDocument,
    action_runtime: Option<crate::instance_client::AppRuntime>,
}

#[cfg(any(windows, target_os = "macos"))]
impl Attempt {
    fn capture(view: &tauri::Webview, current: &Url, target: &Url) -> Option<Self> {
        Some(Self {
            id: attempt_id(current, target)?,
            origin: current.origin().ascii_serialization(),
            document: crate::app_windows::DownloadDocument::capture(view)?,
            action_runtime: crate::device_description::workbench_route(current.path())
                .then(|| crate::instance_client::app_runtime_at(view.app_handle(), view.label(), current))
                .flatten(),
        })
    }

    fn script(&self, kind: &str, fields: serde_json::Value) -> Option<String> {
        if !self.document.current() {
            return None;
        }
        Some(event_script(&self.origin, &self.id, kind, fields))
    }
}

#[cfg(any(windows, target_os = "macos"))]
fn event_script(origin: &str, id: &str, kind: &str, mut detail: serde_json::Value) -> String {
    detail["id"] = serde_json::json!(id);
    detail["kind"] = serde_json::json!(kind);
    let origin = serde_json::json!(origin);
    format!(
        "((d) => {{ if (location.origin === {origin} && window.__avibeOwnsAttachmentAttempt?.(d.id) === true) \
          window.dispatchEvent(new CustomEvent('avibe:attachment-progress', {{detail:d}})); }})({detail});"
    )
}

#[cfg(all(test, any(windows, target_os = "macos")))]
mod tests {
    use super::*;

    #[test]
    fn attempt_is_only_the_opted_in_attachment_at_the_current_origin() {
        let current = Url::parse("https://one.example/chat/session").unwrap();
        let id = "1234567890abcdef1234567890abcdef";
        let path = format!("/api/media/token-1?download=1&avibe_attempt={id}");
        assert_eq!(attempt_id(&current, &current.join(&path).unwrap()).as_deref(), Some(id));
        for path in [
            format!("https://other.example{path}"),
            format!("https://name@one.example{path}"),
            format!("{path}&avibe_attempt={id}"),
            format!("/api/media/token/meta?download=1&avibe_attempt={id}"),
            format!("/api/media/token?avibe_attempt={id}"),
            "/api/media/token?download=1".into(),
        ] {
            assert_eq!(attempt_id(&current, &current.join(&path).unwrap()), None);
        }
    }
}

#[cfg(target_os = "macos")]
pub(crate) mod macos;

#[cfg(windows)]
mod windows_native {
    use std::{
        cell::RefCell,
        time::{Duration, Instant},
    };

    use avibe_runtime_host::instance_client::transport::Epoch;
    use tauri::{AppHandle, Manager, Webview};
    use webview2_com::{
        take_pwstr, BytesReceivedChangedEventHandler, DownloadStartingEventHandler,
        Microsoft::Web::WebView2::Win32::{
            ICoreWebView2, ICoreWebView2DownloadOperation, ICoreWebView2_4, ICoreWebView2_9,
            COREWEBVIEW2_DOWNLOAD_INTERRUPT_REASON, COREWEBVIEW2_DOWNLOAD_INTERRUPT_REASON_USER_CANCELED,
            COREWEBVIEW2_DOWNLOAD_STATE, COREWEBVIEW2_DOWNLOAD_STATE_COMPLETED,
            COREWEBVIEW2_DOWNLOAD_STATE_IN_PROGRESS,
        },
        NavigationStartingEventHandler, StateChangedEventHandler,
    };
    use windows::core::{Interface, PWSTR};

    use super::{actions, Attempt};

    struct Download {
        operation: ICoreWebView2DownloadOperation,
        view: ICoreWebView2_9,
        epoch: Epoch,
        reporter: Option<Reporter>,
        state_token: i64,
        bytes_token: Option<i64>,
    }
    struct Reporter {
        receiver: Webview,
        attempt: Attempt,
        last_update: Option<Instant>,
    }
    impl Reporter {
        fn report(&self, kind: &str, fields: serde_json::Value) {
            if let Some(script) = self.attempt.script(kind, fields) {
                let _ = self.receiver.eval(script);
            }
        }
    }
    impl Download {
        // Always outside the RefCell borrow: a COM call can be reentrant.
        unsafe fn unsubscribe(&self) {
            let _ = self.operation.remove_StateChanged(self.state_token);
            if let Some(token) = self.bytes_token {
                let _ = self.operation.remove_BytesReceivedChanged(token);
            }
        }
    }
    // These COM objects never leave their WebView2 UI apartment.
    thread_local! {
        static ACTIVE: RefCell<Vec<Download>> = const { RefCell::new(Vec::new()) };
    }

    fn take(pointer: usize) -> Option<Download> {
        ACTIVE.with_borrow_mut(|active| {
            let index = active
                .iter()
                .position(|entry| entry.operation.as_raw() as usize == pointer)?;
            Some(active.swap_remove(index))
        })
    }

    unsafe fn bytes_changed(pointer: usize, operation: &ICoreWebView2DownloadOperation) {
        let mut received = 0;
        if unsafe { operation.BytesReceived(&mut received) }.is_err() || received <= 0 {
            return;
        }
        let mut total = -1;
        let _ = unsafe { operation.TotalBytesToReceive(&mut total) };
        let delivery = ACTIVE.with_borrow_mut(|active| {
            let entry = active
                .iter_mut()
                .find(|entry| entry.operation.as_raw() as usize == pointer)?;
            entry.epoch.check().ok()?;
            let reporter = entry.reporter.as_mut()?;
            let now = Instant::now();
            if reporter
                .last_update
                .is_some_and(|last| now.duration_since(last) < Duration::from_millis(100))
            {
                return None;
            }
            reporter.last_update = Some(now);
            Some((reporter.receiver.clone(), reporter.attempt.clone()))
        });
        if let Some((view, attempt)) = delivery {
            if let Some(script) = attempt.script("progress", serde_json::json!({"received": received, "total": total}))
            {
                let _ = view.eval(script);
            }
        }
    }

    unsafe fn terminal(entry: Download, state: COREWEBVIEW2_DOWNLOAD_STATE) {
        unsafe { entry.unsubscribe() };
        if entry.epoch.check().is_err() {
            return;
        }
        let Some(report) = entry.reporter else { return };
        if state == COREWEBVIEW2_DOWNLOAD_STATE_COMPLETED {
            let mut path = PWSTR::null();
            let read = unsafe { entry.operation.ResultFilePath(&mut path) }.is_ok();
            let _allocation = webview2_com::CoTaskMemPWSTR::from(path);
            let result = (read && !path.is_null())
                .then(|| String::from_utf16(unsafe { path.as_wide() }).ok())
                .flatten()
                .filter(|path| !path.is_empty())
                .map(std::path::PathBuf::from);
            let retained = result.as_ref().map_or(serde_json::Value::Null, |path| {
                actions::remember(&report.attempt, &report.receiver, path.clone(), None)
            });
            report.report("saved", actions::windows_saved_fields(result.as_deref(), retained));
        } else {
            let mut reason = COREWEBVIEW2_DOWNLOAD_INTERRUPT_REASON::default();
            let cancelled = unsafe { entry.operation.InterruptReason(&mut reason) }.is_ok()
                && reason == COREWEBVIEW2_DOWNLOAD_INTERRUPT_REASON_USER_CANCELED;
            report.report(
                if cancelled { "cancelled" } else { "failed" },
                serde_json::json!({"reason": "interrupted"}),
            );
        }
    }

    unsafe fn install_actions(view: &ICoreWebView2, window: Webview) -> windows::core::Result<()> {
        unsafe {
            view.add_NavigationStarting(
                &NavigationStartingEventHandler::create(Box::new(move |sender, args| {
                    let (Some(sender), Some(args)) = (sender, args) else {
                        return Ok(());
                    };
                    let mut target = PWSTR::null();
                    args.Uri(&mut target)?;
                    let Ok(target) = take_pwstr(target).parse() else {
                        return Ok(());
                    };
                    if !actions::action_url(&target) {
                        return Ok(());
                    }
                    args.SetCancel(true)?;
                    let mut source = PWSTR::null();
                    sender.Source(&mut source)?;
                    let Ok(current) = take_pwstr(source).parse() else {
                        return Ok(());
                    };
                    let mut user = windows::core::BOOL(0);
                    let mut redirected = windows::core::BOOL(0);
                    args.IsUserInitiated(&mut user)?;
                    args.IsRedirected(&mut redirected)?;
                    actions::request(&window, &current, &target, user.as_bool() && !redirected.as_bool());
                    Ok(())
                })),
                &mut 0,
            )
        }
    }

    pub fn install(window: &Webview) -> tauri::Result<()> {
        let app = window.app_handle().clone();
        let label = window.label().to_owned();
        let window = window.clone();
        window.clone().with_webview(move |platform| {
            // SAFETY: Tauri runs this closure and all subscribed callbacks on
            // the WebView2 apartment. The interface owns each event argument.
            let result = unsafe {
                (|| -> windows::core::Result<()> {
                    let native = platform.controller().CoreWebView2()?;
                    install_actions(&native, window)?;
                    native.cast::<ICoreWebView2_4>()?.add_DownloadStarting(
                        &DownloadStartingEventHandler::create(Box::new({
                            let app = app.clone();
                            let label = label.clone();
                            move |sender, args| {
                                let Some(args) = args else {
                                    return Ok(());
                                };
                                if !crate::instance_client::enabled(&app) {
                                    return Ok(());
                                }
                                args.SetCancel(true)?;
                                let operation = args.DownloadOperation()?;
                                let mut uri = PWSTR::null();
                                operation.Uri(&mut uri)?;
                                let uri = take_pwstr(uri);
                                let Some(window) = app.get_webview(&label) else {
                                    return Ok(());
                                };
                                let (Ok(current), Ok(target)) = (window.url(), uri.parse()) else {
                                    return Ok(());
                                };
                                let Some(epoch) =
                                    crate::instance_client::download_epoch(&app, &label, &current, &target)
                                else {
                                    args.SetCancel(true)?;
                                    return Ok(());
                                };
                                let Some(sender) = sender else {
                                    args.SetCancel(true)?;
                                    return Ok(());
                                };
                                let view = sender.cast::<ICoreWebView2_9>()?;
                                let pointer = operation.as_raw() as usize;
                                let mut state_token = 0;
                                operation.add_StateChanged(
                                    &StateChangedEventHandler::create(Box::new(move |operation, _| {
                                        let Some(operation) = operation else {
                                            return Ok(());
                                        };
                                        let mut state = COREWEBVIEW2_DOWNLOAD_STATE::default();
                                        operation.State(&mut state)?;
                                        if state != COREWEBVIEW2_DOWNLOAD_STATE_IN_PROGRESS {
                                            if let Some(entry) = take(pointer) {
                                                terminal(entry, state);
                                            }
                                        }
                                        Ok(())
                                    })),
                                    &mut state_token,
                                )?;
                                let reporter = Attempt::capture(&window, &current, &target).map(|attempt| Reporter {
                                    receiver: window,
                                    attempt,
                                    last_update: None,
                                });
                                // Failure to register progress must not change the native download.
                                let bytes_token = reporter.as_ref().and_then(|_| {
                                    let mut token = 0;
                                    operation
                                        .add_BytesReceivedChanged(
                                            &BytesReceivedChangedEventHandler::create(Box::new(move |operation, _| {
                                                if let Some(operation) = operation {
                                                    bytes_changed(pointer, &operation);
                                                }
                                                Ok(())
                                            })),
                                            &mut token,
                                        )
                                        .ok()
                                        .map(|()| token)
                                });
                                let entry = Download {
                                    operation,
                                    view,
                                    epoch,
                                    reporter,
                                    state_token,
                                    bytes_token,
                                };
                                if entry.epoch.check().is_err() {
                                    entry.unsubscribe();
                                    return Ok(());
                                }
                                if let Some(report) = &entry.reporter {
                                    report.report("started", serde_json::json!({}));
                                }
                                ACTIVE.with(|active| active.borrow_mut().push(entry));
                                // Leave Handled untouched: the existing WebView2
                                // download UI remains responsible for presentation.
                                args.SetCancel(false)
                            }
                        })),
                        &mut 0,
                    )
                })()
            };
            if let Err(error) = result {
                eprintln!("desktop download guard: {error}");
                if crate::instance_client::enabled(&app) {
                    if let Some(window) = app.get_webview(&label) {
                        let _ = window.close();
                    }
                }
            }
        })
    }

    pub fn invalidate(app: &AppHandle) {
        let _ = app.run_on_main_thread(|| {
            let stale = ACTIVE.with(|active| {
                let mut active = active.borrow_mut();
                let mut stale = vec![];
                let mut current = vec![];
                for download in active.drain(..) {
                    if download.epoch.check().is_err() {
                        stale.push(download);
                    } else {
                        current.push(download);
                    }
                }
                *active = current;
                stale
            });
            for download in stale {
                // Release the RefCell before COM can reenter StateChanged.
                unsafe {
                    download.unsubscribe();
                    let _ = download.operation.Cancel();
                    let _ = download.view.CloseDefaultDownloadDialog();
                }
            }
        });
        let owner = app.clone();
        let _ = app.run_on_main_thread(move || actions::invalidate(&owner));
    }
}

#[cfg(windows)]
pub(crate) use windows_native::{install, invalidate};

#[cfg(target_os = "macos")]
pub(crate) use macos::invalidate;

#[cfg(not(any(windows, target_os = "macos")))]
pub(crate) fn invalidate(_: &tauri::AppHandle) {}
