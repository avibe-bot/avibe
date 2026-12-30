use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use avibe_runtime_host::notifications::{
    run_notifications, AnswerRequest, HttpNotificationTransport, NotificationDecision, NotificationDecisionLog,
    NotificationFilter, NotificationGate, NotificationIntent, NotificationObservation, NotificationReceipt,
    NotificationRegistry, NotificationSink, NotificationSnapshot, NOTIFICATION_DECISION_LOG_NAME,
};
use avibe_runtime_host::LoopbackOrigin;
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Manager, Webview};

use crate::{native_catalog_for_locales, pet, updater, MAIN_WINDOW};

#[cfg(target_os = "macos")]
mod answer;
mod inspection;
#[cfg(target_os = "macos")]
pub(crate) mod macos;
mod native;

pub const MENU_ID: &str = "notifications";
pub const SETTINGS_EVENT: &str = "avibe:desktop-notifications";
// The Runtime expires an unacknowledged request after ten seconds. This
// fallback stays below that deadline while SSE remains the normal path.
const REMOTE_REQUEST_POLL_INTERVAL: Duration = Duration::from_secs(5);

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct NativeNotificationCatalog {
    pub toggle: String,
    approval_requested: NotificationCopy,
    run_succeeded: NotificationCopy,
    run_failed: NotificationCopy,
    run_canceled: NotificationCopy,
    answer_requested: NotificationCopy,
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    remote_access_paused: NotificationCopy,
    // Answering from a notification exists on macOS only.
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    answer: AnswerCatalog,
}

/// The words of an answerable notification and of an answer that did not go through.
#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub(crate) struct AnswerCatalog {
    pub reply: String,
    pub send: String,
    pub placeholder: String,
    pub not_sent: String,
    pub not_delivered: String,
    pub answer_again: String,
    pub already_choice: String,
    pub already_text: String,
    pub stale: String,
    pub gone: String,
    pub unavailable: String,
}

#[derive(Clone, Deserialize)]
struct NotificationCopy {
    title: String,
    /// The second line macOS draws under the title; other systems leave it out.
    #[serde(default)]
    #[cfg_attr(not(target_os = "macos"), allow(dead_code))]
    subtitle: Option<String>,
    body: String,
}

impl NativeNotificationCatalog {
    fn copy(&self, intent: NotificationIntent) -> NotificationCopy {
        match intent {
            NotificationIntent::ApprovalRequested => &self.approval_requested,
            NotificationIntent::RunSucceeded => &self.run_succeeded,
            NotificationIntent::RunFailed => &self.run_failed,
            NotificationIntent::RunCanceled => &self.run_canceled,
            NotificationIntent::AnswerRequested => &self.answer_requested,
        }
        .clone()
    }

    /// An answerable reply: its source as the title, a neutral reply label
    /// under it, and the message itself as the body.
    fn render_question(&self, source: Option<String>, preview: Option<String>) -> NotificationCopy {
        let copy = &self.answer_requested;
        NotificationCopy {
            title: source.clone().unwrap_or_else(|| copy.title.clone()),
            subtitle: source.map(|_| copy.title.clone()),
            body: preview.unwrap_or_else(|| copy.body.clone()),
        }
    }

    /// With a known source the banner reads like a mail notification: where it
    /// happened as the title, the outcome as the body. Without one it keeps the
    /// generic sentence, which is all the shell can honestly say.
    fn render(&self, intent: NotificationIntent, source: Option<String>) -> NotificationCopy {
        let copy = self.copy(intent);
        match source {
            Some(source) => NotificationCopy {
                title: source,
                subtitle: None,
                body: copy.title,
            },
            None => copy,
        }
    }
}

#[derive(Deserialize, Serialize)]
struct Preference {
    enabled: bool,
}

fn read_preference(path: &Path) -> std::io::Result<bool> {
    match std::fs::read(path) {
        Ok(bytes) => serde_json::from_slice::<Preference>(&bytes)
            .map(|preference| preference.enabled)
            .map_err(std::io::Error::other),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(true),
        Err(error) => Err(error),
    }
}

fn write_preference(path: &Path, enabled: bool) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let bytes = serde_json::to_vec(&Preference { enabled })?;
    let temporary = path.with_extension("tmp");
    let result = std::fs::write(&temporary, bytes).and_then(|()| std::fs::rename(&temporary, path));
    if result.is_err() {
        let _ = std::fs::remove_file(&temporary);
    }
    result
}

struct Connection {
    origin: LoopbackOrigin,
    task: tauri::async_runtime::JoinHandle<()>,
    remote_request_poll: tauri::async_runtime::JoinHandle<()>,
}

pub struct Notifications {
    preference_path: PathBuf,
    state_directory: PathBuf,
    decision_log: NotificationDecisionLog,
    enabled: Arc<AtomicBool>,
    generation: Arc<AtomicU64>,
    connection: Mutex<Option<Connection>>,
    filter: Arc<Mutex<NotificationFilter>>,
    registry: Arc<Mutex<NotificationRegistry>>,
}

impl Notifications {
    pub fn new(preference_path: PathBuf) -> Self {
        let enabled = read_preference(&preference_path).unwrap_or_else(|_| {
            eprintln!("Desktop notifications disabled: the notification preference could not be read.");
            false
        });
        let state_directory = preference_path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from("."));
        Self {
            preference_path,
            decision_log: NotificationDecisionLog::at(state_directory.join(NOTIFICATION_DECISION_LOG_NAME)),
            state_directory,
            enabled: Arc::new(AtomicBool::new(enabled)),
            generation: Arc::new(AtomicU64::new(0)),
            connection: Mutex::new(None),
            filter: Arc::new(Mutex::new(NotificationFilter::default())),
            registry: Arc::new(Mutex::new(NotificationRegistry::default())),
        }
    }

    pub fn enabled(&self) -> bool {
        self.enabled.load(Ordering::SeqCst)
    }

    pub fn set_enabled(&self, enabled: bool) -> Result<bool, String> {
        write_preference(&self.preference_path, enabled)
            .map_err(|error| format!("The desktop notification preference could not be saved: {error}"))?;
        self.enabled.store(enabled, Ordering::SeqCst);
        Ok(enabled)
    }

    pub fn toggle(&self) -> Result<bool, String> {
        self.set_enabled(!self.enabled())
    }

    pub fn start(&self, app: &AppHandle, origin: LoopbackOrigin) {
        let mut connection = self.connection.lock().expect("notification connection lock");
        if connection.as_ref().is_some_and(|current| current.origin == origin) {
            return;
        }
        let observed_generation = self.generation.fetch_add(1, Ordering::SeqCst) + 1;
        if let Some(previous) = connection.take() {
            previous.task.abort();
            previous.remote_request_poll.abort();
        }
        let Ok(transport) = HttpNotificationTransport::new(origin.clone()) else {
            eprintln!("The desktop notification connection could not be initialized.");
            return;
        };
        let sink = NativeSink {
            app: app.clone(),
            enabled: self.enabled.clone(),
            generation: self.generation.clone(),
            observed_generation,
            registry: self.registry.clone(),
            decision_log: self.decision_log.clone(),
        };
        let filter = self.filter.clone();
        let poll_sink = sink.clone();
        *connection = Some(Connection {
            origin,
            task: tauri::async_runtime::spawn(async move {
                run_notifications(Arc::new(transport), filter, Arc::new(sink)).await;
            }),
            remote_request_poll: tauri::async_runtime::spawn(async move {
                loop {
                    poll_sink.desktop_update_requested();
                    tokio::time::sleep(REMOTE_REQUEST_POLL_INTERVAL).await;
                }
            }),
        });
    }

    pub fn stop(&self) {
        let mut connection = self.connection.lock().expect("notification connection lock");
        self.generation.fetch_add(1, Ordering::SeqCst);
        if let Some(connection) = connection.take() {
            connection.task.abort();
            connection.remote_request_poll.abort();
        }
    }

    fn state_directory(&self) -> &Path {
        &self.state_directory
    }

    #[cfg(target_os = "macos")]
    fn decision_log(&self) -> &NotificationDecisionLog {
        &self.decision_log
    }
}

#[derive(Clone)]
struct NativeSink {
    app: AppHandle,
    enabled: Arc<AtomicBool>,
    generation: Arc<AtomicU64>,
    observed_generation: u64,
    registry: Arc<Mutex<NotificationRegistry>>,
    decision_log: NotificationDecisionLog,
}

impl NativeSink {
    /// Rechecked when the OS lets a deferred post out (the first post waits on
    /// the permission question): the receipt not retired, the same
    /// presentation, and the same focus and switch gate.
    fn still_wanted(
        &self,
        receipt: &Arc<NotificationReceipt>,
        presentation_generation: u64,
    ) -> Box<dyn Fn() -> bool + Send + Sync> {
        let (sink, receipt) = (self.clone(), receipt.clone());
        Box::new(move || {
            !receipt.retired()
                && !receipt.superseded()
                && sink.presentation_generation() == presentation_generation
                && sink.gate().allows()
        })
    }

    fn post(&self, posted: Result<native::Posted, String>, receipt: &Arc<NotificationReceipt>) {
        match posted {
            Ok(native::Posted::Now) => {
                receipt.posted();
                self.record_receipt(receipt, NotificationDecision::Delivered, "system_accepted");
            }
            Ok(native::Posted::Later) => {}
            Err(_) => {
                self.record_receipt(receipt, NotificationDecision::Suppressed, "system_submission_failed");
                self.registry
                    .lock()
                    .expect("notification registry lock")
                    .forget(receipt.id());
                eprintln!("The desktop notification could not be submitted to the operating system.");
            }
        }
    }

    fn record_receipt(&self, receipt: &Arc<NotificationReceipt>, decision: NotificationDecision, reason: &'static str) {
        if let Some(observation) = receipt.observation() {
            self.decision_log.record(observation, decision, reason);
        }
    }

    fn stopped_reason(&self, receipt: &NotificationReceipt) -> &'static str {
        if receipt.superseded() {
            "answer_notification"
        } else if receipt.retired() {
            "already_read"
        } else {
            "desktop_gate_closed"
        }
    }
}

impl NotificationSink for NativeSink {
    fn supports_answer_actions(&self) -> bool {
        #[cfg(target_os = "macos")]
        return macos::available();
        #[cfg(not(target_os = "macos"))]
        false
    }

    fn registry(&self) -> &Mutex<NotificationRegistry> {
        &self.registry
    }

    fn record_decision(
        &self,
        observation: &Arc<NotificationObservation>,
        decision: NotificationDecision,
        reason: &'static str,
    ) {
        self.decision_log.record(observation, decision, reason);
    }

    fn presentation_generation(&self) -> u64 {
        crate::instance_client::epoch(&self.app).unwrap_or(0)
    }

    fn gate(&self) -> NotificationGate {
        let window = self.app.get_window(MAIN_WINDOW);
        NotificationGate {
            enabled: self.enabled.load(Ordering::SeqCst)
                && self.generation.load(Ordering::SeqCst) == self.observed_generation
                && crate::instance_client::local_selected(&self.app)
                && crate::instance_client::foreground_local(&self.app),
            focused: window
                .as_ref()
                .is_some_and(|window| window.is_focused().unwrap_or(true)),
            visible: window
                .as_ref()
                .is_some_and(|window| window.is_visible().unwrap_or(true)),
        }
    }

    fn deliver(
        &self,
        intent: NotificationIntent,
        source: Option<String>,
        presentation_generation: u64,
        receipt: Arc<NotificationReceipt>,
    ) {
        let sink = self.clone();
        let cleanup = receipt.clone();
        let queued = self.app.run_on_main_thread(move || {
            if receipt.retired()
                || receipt.superseded()
                || sink.presentation_generation() != presentation_generation
                || !sink.gate().allows()
            {
                let decision = if receipt.superseded() {
                    NotificationDecision::Coalesced
                } else {
                    NotificationDecision::Suppressed
                };
                let reason = sink.stopped_reason(&receipt);
                sink.record_receipt(&receipt, decision, reason);
                sink.registry
                    .lock()
                    .expect("notification registry lock")
                    .forget(receipt.id());
                return;
            }
            let copy = native_catalog_for_locales(sys_locale::get_locales())
                .notifications
                .render(intent, source);
            let wanted = sink.still_wanted(&receipt, presentation_generation);
            sink.post(
                native::show(
                    &sink.app,
                    &receipt,
                    copy,
                    sink.registry.clone(),
                    sink.decision_log.clone(),
                    wanted,
                ),
                &receipt,
            );
        });
        if queued.is_err() {
            self.record_receipt(&cleanup, NotificationDecision::Suppressed, "main_thread_unavailable");
            self.registry
                .lock()
                .expect("notification registry lock")
                .forget(cleanup.id());
        }
    }

    fn withdraw(&self, snapshot: NotificationSnapshot, unread: HashMap<String, u64>, presentation_generation: u64) {
        let sink = self.clone();
        let _ = self.app.run_on_main_thread(move || {
            if sink.generation.load(Ordering::SeqCst) != sink.observed_generation
                || sink.presentation_generation() != presentation_generation
            {
                return;
            }
            let receipts = {
                let mut registry = sink.registry.lock().expect("notification registry lock");
                registry.reconcile(snapshot, &unread);
                registry.posted_snapshot()
            };
            if receipts.is_empty() {
                return;
            }
            if native::withdraw(&sink.app, receipts, sink.registry.clone()).is_err() {
                eprintln!("The desktop notifications could not be withdrawn from the operating system.");
            }
        });
    }

    fn deliver_answer_request(
        &self,
        request: AnswerRequest,
        source: Option<String>,
        presentation_generation: u64,
        receipt: Arc<NotificationReceipt>,
    ) {
        let sink = self.clone();
        let cleanup = receipt.clone();
        let queued = self.app.run_on_main_thread(move || {
            if receipt.retired() || sink.presentation_generation() != presentation_generation || !sink.gate().allows() {
                let reason = sink.stopped_reason(&receipt);
                sink.record_receipt(&receipt, NotificationDecision::Suppressed, reason);
                sink.registry
                    .lock()
                    .expect("notification registry lock")
                    .forget(receipt.id());
                return;
            }
            let catalog = native_catalog_for_locales(sys_locale::get_locales()).notifications;
            let copy = catalog.render_question(source.clone(), request.preview.clone());
            let wanted = sink.still_wanted(&receipt, presentation_generation);
            #[cfg(target_os = "macos")]
            if macos::available() {
                macos::show_question(
                    &receipt,
                    copy,
                    &request,
                    source,
                    &catalog.answer,
                    (sink.registry.clone(), sink.decision_log.clone()),
                    wanted,
                );
                return;
            }
            let _ = (&request, source);
            sink.post(
                native::show(
                    &sink.app,
                    &receipt,
                    copy,
                    sink.registry.clone(),
                    sink.decision_log.clone(),
                    wanted,
                ),
                &receipt,
            );
        });
        if queued.is_err() {
            self.record_receipt(&cleanup, NotificationDecision::Suppressed, "main_thread_unavailable");
            self.registry
                .lock()
                .expect("notification registry lock")
                .forget(cleanup.id());
        }
    }

    fn show_unread(&self, total: u64, presentation_generation: u64) {
        let sink = self.clone();
        let _ = self.app.run_on_main_thread(move || {
            // A total read for a connection that has since stopped or moved to
            // another Runtime describes nothing on screen.
            if sink.generation.load(Ordering::SeqCst) == sink.observed_generation
                && sink.presentation_generation() == presentation_generation
                && crate::instance_client::local_selected(&sink.app)
                && crate::instance_client::foreground_local(&sink.app)
            {
                paint_badge(&sink.app, total);
            }
        });
    }

    fn desktop_update_requested(&self) {
        if self.generation.load(Ordering::SeqCst) == self.observed_generation {
            updater::handle_remote_update_request(&self.app);
            updater::handle_control_request(&self.app);
        }
    }
}

/// The Badging API's rule: zero clears. macOS would otherwise draw a literal
/// "0". Windows has no badge count, so the call is a no-op error there.
fn badge_count(total: u64) -> Option<i64> {
    (total > 0).then(|| i64::try_from(total).unwrap_or(i64::MAX))
}

fn paint_badge(app: &AppHandle, total: u64) {
    if let Some(window) = app.get_window(MAIN_WINDOW) {
        let _ = window.set_badge_count(badge_count(total));
    }
}

/// A one-off notice from the shell itself (not a Runtime event). It honors the
/// shell's notification switch and nothing withdraws it. Its callers (Ask
/// Vibey, notification answers) exist on macOS only.
#[cfg(target_os = "macos")]
pub(crate) fn notice(app: &AppHandle, title: String, body: String) {
    notice_copy(
        app,
        NotificationCopy {
            title,
            subtitle: None,
            body,
        },
        None,
    );
}

#[cfg(target_os = "macos")]
fn notice_copy(app: &AppHandle, copy: NotificationCopy, opens: Option<String>) {
    let Some(notifications) = app.try_state::<Notifications>() else {
        return;
    };
    let observation = NotificationObservation::shell_notice();
    if !notifications.enabled() {
        notifications.decision_log().record(
            &observation,
            NotificationDecision::Suppressed,
            "desktop_notifications_disabled",
        );
        return;
    }
    let result = native::notice(
        app,
        copy,
        opens,
        notifications.decision_log().clone(),
        observation.clone(),
    );
    match result {
        Ok(native::Posted::Now) => {
            notifications
                .decision_log()
                .record(&observation, NotificationDecision::Delivered, "system_accepted")
        }
        Ok(native::Posted::Later) => {}
        Err(_) => {
            notifications.decision_log().record(
                &observation,
                NotificationDecision::Suppressed,
                "system_submission_failed",
            );
            eprintln!("The desktop notification could not be submitted to the operating system.");
        }
    }
}

#[cfg(target_os = "macos")]
pub(crate) fn show_remote_access_paused_notice(
    app: &AppHandle,
    identifier: String,
    on_refused: Box<dyn Fn() + Send + Sync>,
) {
    let Some(notifications) = app.try_state::<Notifications>() else {
        on_refused();
        return;
    };
    let observation = NotificationObservation::shell_notice();
    if !notifications.enabled() {
        on_refused();
        notifications.decision_log().record(
            &observation,
            NotificationDecision::Suppressed,
            "desktop_notifications_disabled",
        );
        return;
    }
    let copy = native_catalog_for_locales(sys_locale::get_locales())
        .notifications
        .remote_access_paused;
    if macos::available() {
        macos::post_removable_notice(
            identifier,
            copy,
            Some(crate::REMOTE_ACCESS_DEVICES_DEEP_LINK.to_owned()),
            Some(macos::ACTION_UNLOCK_REMOTE_ACCESS.to_owned()),
            notifications.decision_log().clone(),
            observation,
            on_refused,
        );
    } else if native::notice(
        app,
        copy,
        Some(crate::REMOTE_ACCESS_DEVICES_DEEP_LINK.to_owned()),
        notifications.decision_log().clone(),
        observation,
    )
    .is_err()
    {
        on_refused();
    }
}

#[cfg(target_os = "macos")]
pub(crate) fn withdraw_remote_access_paused_notice(identifier: String) {
    macos::withdraw_identifier(identifier);
}

#[cfg(not(target_os = "macos"))]
pub(crate) fn show_remote_access_paused_notice(
    _app: &AppHandle,
    _identifier: String,
    on_refused: Box<dyn Fn() + Send + Sync>,
) {
    on_refused();
}

#[cfg(not(target_os = "macos"))]
pub(crate) fn withdraw_remote_access_paused_notice(_identifier: String) {}

pub(crate) fn is_enabled(app: &AppHandle) -> bool {
    app.try_state::<Notifications>()
        .is_some_and(|notifications| notifications.enabled())
}

pub(crate) fn state_directory_path(app: &AppHandle) -> Option<PathBuf> {
    app.try_state::<Notifications>()
        .map(|notifications| notifications.state_directory().to_path_buf())
}

/// Only a focused window showing THIS local Mac's instance suppresses the local
/// remote-access pause notification (matching `NativeSink::gate`). Focusing a
/// remote instance must not hide the local Mac's Keychain pause notice.
pub(crate) fn main_window_is_focused(app: &AppHandle) -> bool {
    crate::instance_client::local_selected(app)
        && crate::instance_client::foreground_local(app)
        && app
            .get_window(MAIN_WINDOW)
            .is_some_and(|window| window.is_visible().unwrap_or(false) && window.is_focused().unwrap_or(false))
}

pub fn start(app: &AppHandle, origin: LoopbackOrigin) {
    app.state::<Notifications>().start(app, origin);
}

pub fn start_inspection(app: &AppHandle) {
    let directory = app.state::<Notifications>().state_directory().to_path_buf();
    inspection::start(directory);
}

/// Presentation changes retire queued output, not the local control transport.
pub fn clear_badge(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || paint_badge(&handle, 0));
}

pub(crate) fn clear_badge_on_invalidation(app: &AppHandle, generation: u64) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        if crate::instance_client::epoch_matches(&handle, generation) {
            paint_badge(&handle, 0);
        }
    });
}

fn dispatch(window: &Webview, enabled: bool) {
    let script = format!(
        "window.dispatchEvent(new CustomEvent({}, {{ detail: {} }}));",
        serde_json::to_string(SETTINGS_EVENT).expect("event name JSON"),
        serde_json::json!({ "enabled": enabled }),
    );
    let _ = window.eval(script);
}

fn notify_workbench(app: &AppHandle, enabled: bool) {
    if let Some(window) = crate::instance_client::active_webview(app).filter(pet::is_workbench) {
        dispatch(&window, enabled);
    }
}

/// A retained local settings page does not remount after account closure.
/// Replay the current preference only after its existing admission is restored.
pub(crate) fn reconcile(app: &AppHandle) {
    if let Some(notifications) = app.try_state::<Notifications>() {
        notify_workbench(app, notifications.enabled());
    }
}

pub(crate) fn sync_native_menu(app: &AppHandle, enabled: bool) {
    if let Some(menus) = app.try_state::<crate::NativeMenus>() {
        if menus.notifications.set_checked(enabled).is_err() {
            eprintln!("failed to refresh the desktop notification menu");
        }
    }
}

fn publish_enabled(app: &AppHandle, enabled: bool) {
    sync_native_menu(app, enabled);
    notify_workbench(app, enabled);
}

pub fn toggle(app: &AppHandle) {
    let notifications = app.state::<Notifications>();
    match notifications.toggle() {
        Ok(enabled) => publish_enabled(app, enabled),
        Err(error) => {
            eprintln!("{error}");
            sync_native_menu(app, notifications.enabled());
        }
    }
}

pub fn set_enabled(app: &AppHandle, enabled: bool) -> Result<bool, String> {
    let saved = app.state::<Notifications>().set_enabled(enabled)?;
    publish_enabled(app, saved);
    Ok(saved)
}

fn ensure_workbench(window: &Webview) -> Result<(), String> {
    if pet::is_workbench(window) {
        Ok(())
    } else {
        Err("This command is only available to the Avibe Workbench.".to_owned())
    }
}

#[tauri::command]
pub fn desktop_notifications_state(window: Webview, app: AppHandle) -> Result<bool, String> {
    ensure_workbench(&window)?;
    Ok(app.state::<Notifications>().enabled())
}

#[tauri::command]
pub fn desktop_notifications_set_enabled(window: Webview, app: AppHandle, enabled: bool) -> Result<bool, String> {
    ensure_workbench(&window)?;
    set_enabled(&app, enabled)
}

/// What macOS currently allows Avibe to post: `authorized`, `denied`,
/// `not_determined` (asked by the first post), or `unavailable` where this
/// shell has no system notification permission to report.
#[tauri::command]
pub async fn desktop_notifications_authorization(window: Webview) -> Result<String, String> {
    ensure_workbench(&window)?;
    #[cfg(target_os = "macos")]
    let authorization = macos::authorization().await;
    #[cfg(not(target_os = "macos"))]
    let authorization = "unavailable";
    Ok(authorization.to_owned())
}

/// Opens Avibe's own page in System Settings › Notifications. No URL comes from the page.
#[tauri::command]
pub fn desktop_notifications_open_settings(window: Webview, app: AppHandle) -> Result<(), String> {
    ensure_workbench(&window)?;
    #[cfg(target_os = "macos")]
    tauri_plugin_opener::open_url(macos::settings_url(&app.config().identifier), None::<&str>)
        .map_err(|error| error.to_string())?;
    #[cfg(not(target_os = "macos"))]
    let _ = app;
    Ok(())
}

/// A stopped connection leaves no count it can vouch for. The clear queues
/// behind any paint already dispatched, which the generation bump voids.
pub fn stop(app: &AppHandle) {
    app.state::<Notifications>().stop();
    clear_badge(app);
}

#[cfg(all(target_os = "macos", feature = "app-lock-e2e"))]
pub(crate) fn e2e_answer(
    app: &tauri::AppHandle,
    question: serde_json::Value,
    action: &str,
    typed: Option<String>,
    opens: Option<String>,
) -> Result<Option<String>, String> {
    macos::e2e_answer(app, question, action, typed, opens)
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TestDirectory(PathBuf);

    impl TestDirectory {
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let directory = std::env::temp_dir().join(format!(
                "avibe-notification-preference-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::SeqCst)
            ));
            std::fs::create_dir(&directory).unwrap();
            Self(directory)
        }
    }

    impl Drop for TestDirectory {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn zero_clears_the_badge_and_totals_saturate() {
        assert_eq!(badge_count(0), None);
        assert_eq!(badge_count(1), Some(1));
        assert_eq!(badge_count(42), Some(42));
        assert_eq!(badge_count(u64::MAX), Some(i64::MAX));
    }

    #[test]
    fn preference_defaults_on_and_persists_the_tray_choice_across_restarts() {
        let directory = TestDirectory::new();
        let path = directory.0.join("notifications.json");
        let state = Notifications::new(path.clone());
        assert!(state.enabled());
        state.set_enabled(false).unwrap();
        assert!(!state.enabled());
        let restarted = Notifications::new(path.clone());
        assert!(!restarted.enabled());
        restarted.set_enabled(true).unwrap();
        assert!(Notifications::new(path).enabled());
    }

    #[test]
    fn unreadable_preferences_fail_closed_and_failed_writes_preserve_the_choice() {
        let directory = TestDirectory::new();
        let path = directory.0.join("notifications.json");
        std::fs::write(&path, "invalid").unwrap();
        assert!(!Notifications::new(path.clone()).enabled());
        std::fs::remove_file(&path).unwrap();
        let state = Notifications::new(path.clone());
        std::fs::create_dir(&path).unwrap();
        assert!(state.set_enabled(false).is_err());
        assert!(state.enabled());
        assert!(!path.with_extension("tmp").exists());
    }

    #[test]
    fn every_intent_uses_only_native_catalog_copy_in_both_locales() {
        for locale in ["en-US", "zh-CN"] {
            let catalog = native_catalog_for_locales([locale.to_owned()]).notifications;
            assert!(!catalog.toggle.is_empty());
            for intent in [
                NotificationIntent::ApprovalRequested,
                NotificationIntent::RunSucceeded,
                NotificationIntent::RunFailed,
                NotificationIntent::RunCanceled,
                NotificationIntent::AnswerRequested,
            ] {
                let copy = catalog.copy(intent);
                assert!(!copy.title.is_empty() && !copy.body.is_empty());
                assert!(!copy.body.contains("{{"));
                let sourced = catalog.render(intent, Some("avibe-app · 发布检查".into()));
                assert_eq!(sourced.title, "avibe-app · 发布检查");
                assert_eq!(sourced.body, copy.title);
                let generic = catalog.render(intent, None);
                assert_eq!((generic.title, generic.body), (copy.title, copy.body));
            }
        }
    }

    #[test]
    fn answerable_replies_keep_their_preview_with_neutral_catalog_titles() {
        for (locale, lang) in [("en-US", "en"), ("zh-CN", "zh")] {
            let title = crate::locked_i18n_copy(&format!("notifications.answerRequested.title.{lang}"));
            let fallback = crate::locked_i18n_copy(&format!("notifications.answerRequested.body.{lang}"));
            let catalog = native_catalog_for_locales([locale.to_owned()]).notifications;
            let preview = "The report is ready. 报告已完成。";
            let sourced = catalog.render_question(Some("Project · Session".into()), Some(preview.into()));
            assert_eq!(sourced.title, "Project · Session");
            assert_eq!(sourced.subtitle.as_deref(), Some(title.as_str()));
            assert_eq!(sourced.body, preview);
            let generic = catalog.render_question(None, Some(preview.into()));
            assert_eq!(generic.title, title);
            assert!(generic.subtitle.is_none());
            assert_eq!(generic.body, preview);
            assert_eq!(catalog.render_question(None, None).body, fallback);
        }
    }

    #[test]
    fn stopping_invalidates_dispatched_intents_and_aborts_the_connection_task() {
        let directory = TestDirectory::new();
        let state = Notifications::new(directory.0.join("notifications.json"));
        let task = tauri::async_runtime::spawn(std::future::pending());
        *state.connection.lock().unwrap() = Some(Connection {
            origin: LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap(),
            task,
            remote_request_poll: tauri::async_runtime::spawn(std::future::pending()),
        });
        let previous = state.generation.load(Ordering::SeqCst);
        state.stop();
        assert!(state.connection.lock().unwrap().is_none());
        assert_ne!(state.generation.load(Ordering::SeqCst), previous);
        assert!(state.enabled());
        state.stop();
        assert!(state.connection.lock().unwrap().is_none());
    }
}
