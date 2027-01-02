//! The Avibe desktop shell.
//!
//! The shell is deliberately thin. It owns one window, runs the bootstrap state
//! machine from [`avibe_runtime_host`], and navigates that window to the
//! Workbench once the Runtime answers the combined readiness endpoint.
//!
//! Two boundaries are load-bearing:
//!
//! * **Normal lifecycle does not stop the Runtime.** Closing or recreating a
//!   window leaves it running. Only confirmed lifecycle actions invoke
//!   the Runtime's own graceful stop command.
//! * **Runtime management stays local.** `capabilities/bootstrap.json` grants
//!   the two bootstrap commands to the shell's own local page only. Once the
//!   window navigates to the Workbench origin the capability no longer matches,
//!   and [`ensure_shell_ui`] rejects the call a second time regardless. Only
//!   the two built-in window drag commands are granted to the Workbench.

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicU8, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

pub mod app_lock;
mod app_windows;
pub mod desktop_voice;
mod device_description;
pub mod direct;
pub mod instance_client;
mod instance_credentials;
mod instance_downloads;
mod instance_passkeys;
pub mod instance_store;
mod login_launch;
mod mic_authorization;
mod migration;
mod native_frame;
mod notifications;
mod paste_code;
mod pet;
mod pet_native;
#[cfg(any(windows, target_os = "macos"))]
mod pet_occlusion;
mod show_entry;
mod show_links;
mod show_share;
mod show_window_title;
mod update_install;
mod update_popover;
pub mod updater;
mod window_return;

#[cfg(target_os = "macos")]
mod compose;
#[cfg(target_os = "macos")]
mod computer_use;
#[cfg(all(target_os = "windows", target_arch = "x86_64"))]
#[path = "computer_use/windows.rs"]
mod computer_use;
#[cfg(all(target_os = "windows", target_arch = "x86_64"))]
#[path = "computer_use/windows_process.rs"]
mod computer_use_process;
#[cfg(target_os = "macos")]
mod macos_deep_link;
#[cfg(target_os = "macos")]
mod macos_edit_history;
#[cfg(target_os = "macos")]
pub mod macos_first_responder;
#[cfg(target_os = "macos")]
mod macos_new_context;
#[cfg(target_os = "macos")]
mod macos_services;
#[cfg(target_os = "macos")]
mod macos_show_share;
#[cfg(target_os = "macos")]
mod macos_show_titlebar;
#[cfg(target_os = "macos")]
mod macos_terminate;
#[cfg(target_os = "macos")]
mod macos_title_bar;
#[cfg(target_os = "macos")]
mod macos_vault_window;
#[cfg(acceptance_web_inspector)]
mod macos_web_inspector;
#[cfg(target_os = "macos")]
mod passkey_question;
#[cfg(target_os = "macos")]
mod store_routes;
#[cfg(target_os = "macos")]
mod vault_page;

use avibe_runtime_host::deep_link::{DeepLinkNavigation, DeepLinks};
#[cfg(not(feature = "bundled-runtime"))]
use avibe_runtime_host::default_runtime_host;
#[cfg(feature = "bundled-runtime")]
use avibe_runtime_host::{bundled_runtime_host, RemovalOutcome, BOOTSTRAP_LOG_NAME};
use avibe_runtime_host::{
    is_shell_ui_url, wait_for_shell_ui_url, BootstrapLog, BootstrapNotice, BootstrapNoticeCode, BootstrapPhase,
    BootstrapStatus, BootstrapTrigger, CliOutcome, LoopbackOrigin, RuntimeHost, StatusSink, SHELL_UI_URL_TIMEOUT,
};
use serde::Deserialize;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, MenuItemKind, PredefinedMenuItem, Submenu};
use tauri::plugin::Builder as PluginBuilder;
use tauri::tray::TrayIconBuilder;
use tauri::{AppHandle, Emitter, Manager, Runtime, Webview, WebviewWindow, WebviewWindowBuilder};
use tauri::{RunEvent, WindowEvent};
use tauri_plugin_autostart::ManagerExt;
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind, MessageDialogResult};
use url::Url;

/// The shell's only window. Matches `app.windows[0].label` in `tauri.conf.json`
/// and the `windows` list in `capabilities/bootstrap.json`.
const MAIN_WINDOW: &str = "main";

/// Event carrying a [`BootstrapStatus`] to the bootstrap page.
const STATUS_EVENT: &str = "bootstrap-status";

/// Fixed destination for the bootstrap's missing-Runtime help action.
const INSTALL_DOCS_URL: &str = "https://docs.avibe.bot/get-started/install";

/// Fixed destination for the bootstrap's support mail link.
const SUPPORT_MAIL_URL: &str = "mailto:support@avibe.bot";

/// How often the shell checks a Runtime after handing the window to it.
const MONITOR_INTERVAL: Duration = Duration::from_secs(2);

/// How often the shell passively checks whether an externally managed service
/// returned while the `ExternalServiceUnavailable` card is shown.
const EXTERNAL_RECONNECT_INTERVAL: Duration = Duration::from_secs(5);

/// How often the shell passively checks whether Avibe answers `/ready` again
/// after a failed bootstrap/recovery so it reattaches by itself without
/// starting a second service.
const RECOVERY_RECONNECT_INTERVAL: Duration = Duration::from_secs(30);

/// How long an outage must stay unanswered before passive recovery escalates
/// to a replacement `vibe start` (without `AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI`)
/// so a permanently hung UI process is replaced automatically.
const RECOVERY_REPLACE_INITIAL_DELAY: Duration = Duration::from_secs(5 * 60);

/// Upper bound on the growing pause between subsequent replacement recovery
/// attempts during a prolonged outage.
const RECOVERY_REPLACE_MAX_DELAY: Duration = Duration::from_secs(60 * 60);

/// Error code returned to a detached local Workbench that asks the shell for a
/// native action while the shell is not attached and is reconnecting.
pub(crate) const DESKTOP_SHELL_RECONNECTING_ERROR: &str = "desktop_shell_reconnecting";

/// A single missed probe may be a reload or a short scheduler pause. Requiring
/// three misses avoids replacing a healthy Workbench on transient failure.
const READINESS_FAILURE_THRESHOLD: u8 = 3;

const ACTIVITY_IDLE: u8 = 0;
const ACTIVITY_BOOTSTRAP: u8 = 1;
const ACTIVITY_MONITOR: u8 = 2;
const ACTIVITY_STOP: u8 = 4;
const ACTIVITY_ROLLBACK_WAIT: u8 = 5;

const TRAY_ID: &str = "avibe-runtime";
const OPEN_MENU_ID: &str = "open-avibe";
const STOP_MENU_ID: &str = "stop-runtime";
const QUIT_MENU_ID: &str = "quit-avibe";
const LOGIN_MENU_ID: &str = "start-at-login";
const SETTINGS_MENU_ID: &str = "open-settings";
#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
const COMPUTER_USE_MENU_ID: &str = "computer-use";
/// Where Settings leads: the Workbench deep link, whose destination
/// `parse_deep_link` owns. It is delivered as a page load only when the window
/// has no Workbench able to open Settings in place.
const SETTINGS_DEEP_LINK: &str = "avibe://settings";
const SHORTCUT_SETTINGS_DEEP_LINK: &str = "avibe://settings/shortcuts";
/// The in-page request to open Settings, read by `ui/src/lib/desktopShell.ts`.
/// A Workbench that handles it cancels it; an uncancelled one falls back to
/// loading the deep link's destination.
const OPEN_SETTINGS_EVENT: &str = "avibe:desktop-open-settings";
const OPEN_SHORTCUT_SETTINGS_EVENT: &str = "avibe:desktop-open-shortcut-settings";
/// Fixed update-event delivery shared with executable Workbench listener tests.
const OPEN_UPDATES_SCRIPT: &str = include_str!("open_updates.js");
/// Internal shell-only target used when an adopted Workbench has no listener
/// for `OPEN_UPDATES_EVENT`. It is intercepted before any page can navigate.
pub(crate) const OPEN_UPDATES_FALLBACK_URL: &str = "avibe://updates-fallback";
/// Where a relaunch after a guide-driven Screen Recording grant returns.
#[cfg(target_os = "macos")]
const COMPUTER_USE_SETUP_DEEP_LINK: &str = "avibe://settings/computer-use";
#[cfg(feature = "bundled-runtime")]
const ACTIVITY_UNINSTALL: u8 = 3;

#[cfg(feature = "bundled-runtime")]
const UNINSTALL_MENU_ID: &str = "uninstall-private-runtime";

const EN_PRODUCT_CATALOG: &str = include_str!("../../../ui/src/i18n/en.json");
const ZH_PRODUCT_CATALOG: &str = include_str!("../../../ui/src/i18n/zh.json");

#[derive(Default)]
struct PendingDesktopUpdateOpen(Mutex<PendingUpdateRequest>);

#[derive(Default)]
struct PendingUpdateRequest {
    serial: u64,
    pending: Option<u64>,
}

impl PendingDesktopUpdateOpen {
    fn request(&self) -> u64 {
        let mut state = self.0.lock().expect("pending update request");
        if let Some(id) = state.pending {
            return id;
        }
        state.serial = state.serial.wrapping_add(1).max(1);
        let id = state.serial;
        state.pending = Some(id);
        id
    }

    fn current(&self) -> Option<u64> {
        self.0.lock().expect("pending update request").pending
    }

    fn finish_delivery(&self, id: u64, handled: bool) {
        let mut state = self.0.lock().expect("pending update request");
        if handled && state.pending == Some(id) {
            state.pending = None;
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct ProductCatalog {
    desktop_bootstrap: DesktopBootstrapCatalog,
}

#[derive(Deserialize)]
struct DesktopBootstrapCatalog {
    tray: NativeTrayCatalog,
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    #[serde(rename = "computerUse")]
    computer_use: NativeComputerUseCatalog,
    updater: updater::Catalog,
    notifications: notifications::NativeNotificationCatalog,
    pet: pet::NativePetCatalog,
    #[serde(rename = "providerCallback")]
    provider_callback: NativeProviderCallbackCatalog,
    #[cfg(feature = "bundled-runtime")]
    uninstall: NativeUninstallCatalog,
    #[cfg(target_os = "macos")]
    #[serde(rename = "askVibey")]
    ask_vibey: NativeAskVibeyCatalog,
}

/// The two notices Ask Vibey (macOS Services) can post.
#[cfg(target_os = "macos")]
#[derive(Clone, Deserialize)]
struct NativeAskVibeyCatalog {
    kept: String,
    unavailable: String,
}

#[cfg(target_os = "macos")]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum AskVibeyNotice {
    /// No Workbench is current; the selection waits on this Mac.
    Kept,
    /// The instance could not open Vibey's conversation; nothing was added.
    Unavailable,
}

#[cfg(target_os = "macos")]
pub(crate) fn ask_vibey_notice(notice: AskVibeyNotice) -> String {
    let catalog = native_catalog_for_locales(sys_locale::get_locales()).ask_vibey;
    match notice {
        AskVibeyNotice::Kept => catalog.kept,
        AskVibeyNotice::Unavailable => catalog.unavailable,
    }
}

/// The browser's last page after a Google, GitHub or Apple sign-in.
type NativeProviderCallbackCatalog = avibe_runtime_host::instance_client::loopback::CallbackCopy;

#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
struct NativeTrayCatalog {
    open: String,
    starting: String,
    serving: String,
    unreachable: String,
    stopped: String,
    stopping: String,
    stop: String,
    quit: String,
    login: String,
    settings: String,
    stop_title: String,
    stop_message: String,
    stop_action: String,
    quit_title: String,
    quit_message: String,
    quit_stop: String,
    quit_keep: String,
    cancel: String,
    busy_title: String,
    busy_message: String,
    failure_title: String,
    login_failure: String,
}

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
struct NativeComputerUseCatalog {
    off: String,
    starting: String,
    retrying: String,
    ready: String,
    needs_permission: String,
    needs_permission_accessibility: String,
    needs_permission_screen_recording: String,
    needs_runtime: String,
    runtime_unavailable: String,
    runtime_too_old: String,
    error: String,
    error_reasons: HashMap<String, String>,
    invalid_state: String,
    unavailable: String,
    initialization_failed: String,
    save_failed: String,
}

#[cfg(feature = "bundled-runtime")]
#[derive(Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
struct NativeUninstallCatalog {
    menu_label: String,
    confirm_title: String,
    confirm_message: String,
    confirm_action: String,
    cancel_action: String,
    busy_title: String,
    busy_message: String,
    success_title: String,
    success_message: String,
    failure_title: String,
    failure_message: String,
    blocked_title: String,
    blocked_message: String,
    unverified_title: String,
    unverified_message: String,
    unverified_delete: String,
    unverified_keep: String,
}

/// The product's English or Chinese copy, whichever the locales prefer.
fn product_catalog_source(locales: impl IntoIterator<Item = String>) -> &'static str {
    let use_chinese = locales
        .into_iter()
        .find_map(|locale| {
            let normalized = locale.to_lowercase();
            if normalized.starts_with("zh") {
                Some(true)
            } else if normalized.starts_with("en") {
                Some(false)
            } else {
                None
            }
        })
        .unwrap_or(false);
    if use_chinese {
        ZH_PRODUCT_CATALOG
    } else {
        EN_PRODUCT_CATALOG
    }
}

fn native_catalog_for_locales(locales: impl IntoIterator<Item = String>) -> DesktopBootstrapCatalog {
    let source = product_catalog_source(locales);
    serde_json::from_str::<ProductCatalog>(source)
        .expect("the checked product locale catalog must be valid")
        .desktop_bootstrap
}

/// One string of the product's copy, at a dotted key, in the system's language.
pub(crate) fn product_text(key: &str) -> Option<String> {
    let catalog: serde_json::Value = serde_json::from_str(product_catalog_source(sys_locale::get_locales())).ok()?;
    key.split('.')
        .try_fold(&catalog, |node, part| node.get(part))?
        .as_str()
        .map(str::to_owned)
}

fn native_tray_catalog() -> NativeTrayCatalog {
    native_catalog_for_locales(sys_locale::get_locales()).tray
}

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
fn computer_use_label(catalog: &NativeComputerUseCatalog, view: &computer_use::MenuView) -> String {
    if view.save_failed {
        return catalog.save_failed.clone();
    }
    if view.invalid_state {
        return catalog.invalid_state.clone();
    }
    if view.initialization_error {
        return catalog.initialization_failed.clone();
    }
    if view.asset_error {
        return catalog.unavailable.clone();
    }
    #[cfg(target_os = "windows")]
    if !view.available {
        return catalog.unavailable.clone();
    }
    if view.runtime_refused || view.phase == avibe_runtime_host::computer_use::ComputerUsePhase::NeedsRuntime {
        return match view.reason.as_deref() {
            Some("runtime_unavailable") => catalog.runtime_unavailable.clone(),
            Some("runtime_too_old") => catalog.runtime_too_old.clone(),
            _ => catalog.needs_runtime.clone(),
        };
    }
    match view.phase {
        avibe_runtime_host::computer_use::ComputerUsePhase::Off => catalog.off.clone(),
        avibe_runtime_host::computer_use::ComputerUsePhase::NeedsPermission => match view.reason.as_deref() {
            Some("accessibility") => catalog.needs_permission_accessibility.clone(),
            Some("screen_recording") => catalog.needs_permission_screen_recording.clone(),
            _ => catalog.needs_permission.clone(),
        },
        avibe_runtime_host::computer_use::ComputerUsePhase::Starting => {
            if view.reason.is_some() {
                catalog.retrying.clone()
            } else {
                catalog.starting.clone()
            }
        }
        avibe_runtime_host::computer_use::ComputerUsePhase::Ready => catalog.ready.clone(),
        avibe_runtime_host::computer_use::ComputerUsePhase::Error => view
            .reason
            .as_deref()
            .and_then(|reason| catalog.error_reasons.get(reason))
            .cloned()
            .unwrap_or_else(|| catalog.error.clone()),
        avibe_runtime_host::computer_use::ComputerUsePhase::Stopped => catalog.off.clone(),
        avibe_runtime_host::computer_use::ComputerUsePhase::NeedsRuntime => catalog.needs_runtime.clone(),
    }
}

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
fn computer_use_control_enabled(view: &computer_use::MenuView) -> bool {
    #[cfg(target_os = "windows")]
    if !view.available || (!view.enabled && (view.asset_error || view.save_failed)) {
        return false;
    }
    // An enabled feature must keep its OFF route even if assets/state fail.
    // A recovered invalid record is already rewritten off and may be enabled.
    !view.initialization_error
}

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
fn computer_use_menu_state(view: &computer_use::MenuView) -> (bool, bool) {
    (computer_use_control_enabled(view), view.enabled)
}

#[cfg(feature = "bundled-runtime")]
fn native_uninstall_catalog_for_locales(locales: impl IntoIterator<Item = String>) -> NativeUninstallCatalog {
    native_catalog_for_locales(locales).uninstall
}

#[cfg(feature = "bundled-runtime")]
fn native_uninstall_catalog() -> NativeUninstallCatalog {
    native_uninstall_catalog_for_locales(sys_locale::get_locales())
}

/// Shared shell state. Everything is an `Arc` so a bootstrap run can hold what it
/// needs without borrowing from the managed state across an await point.
struct Shell {
    host: Arc<RuntimeHost>,
    diagnostics: BootstrapLog,
    latest: Arc<Mutex<Option<BootstrapStatus>>>,
    activity: Arc<AtomicU8>,
    active_origin: Arc<Mutex<Option<LoopbackOrigin>>>,
    window_generation: Arc<AtomicU64>,
    monitor_generation: Arc<AtomicU64>,
    reconnecting: Arc<AtomicBool>,
    connection_sync_pending: Arc<AtomicBool>,
    connection_sync_retry_running: Arc<AtomicBool>,
    connection_store: Mutex<Option<avibe_runtime_host::update_status::ShellConnectionStore>>,
    dialog_pending: AtomicBool,
    exit_authorized: AtomicBool,
    exit_cleanup_started: AtomicBool,
    bootstrap_url: Arc<Mutex<Option<Url>>>,
}

impl Shell {
    fn new(host: RuntimeHost, diagnostics: BootstrapLog) -> Self {
        Self {
            host: Arc::new(host),
            diagnostics,
            latest: Arc::new(Mutex::new(None)),
            activity: Arc::new(AtomicU8::new(ACTIVITY_IDLE)),
            active_origin: Arc::new(Mutex::new(None)),
            window_generation: Arc::new(AtomicU64::new(0)),
            monitor_generation: Arc::new(AtomicU64::new(0)),
            reconnecting: Arc::new(AtomicBool::new(false)),
            connection_sync_pending: Arc::new(AtomicBool::new(false)),
            connection_sync_retry_running: Arc::new(AtomicBool::new(false)),
            connection_store: Mutex::new(None),
            dialog_pending: AtomicBool::new(false),
            exit_authorized: AtomicBool::new(false),
            exit_cleanup_started: AtomicBool::new(false),
            bootstrap_url: Arc::new(Mutex::new(None)),
        }
    }

    fn set_bootstrap_url(&self, bootstrap_url: Url) -> bool {
        self.bootstrap_url
            .lock()
            .map(|mut current| {
                *current = Some(bootstrap_url);
            })
            .is_ok()
    }

    fn is_bootstrap_ready(&self) -> bool {
        self.bootstrap_url
            .lock()
            .map(|current| current.is_some())
            .unwrap_or(false)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum TrayRuntimeState {
    Starting,
    Serving(LoopbackOrigin),
    Unreachable,
    Stopped,
    Stopping,
}

impl TrayRuntimeState {
    fn from_status(status: &BootstrapStatus) -> Self {
        match status.phase {
            BootstrapPhase::Probing | BootstrapPhase::Starting => Self::Starting,
            BootstrapPhase::Ready => LoopbackOrigin::parse(&status.origin)
                .map(Self::Serving)
                .unwrap_or(Self::Unreachable),
            BootstrapPhase::Failed if status.notice.code == BootstrapNoticeCode::RuntimeStopped => Self::Stopped,
            BootstrapPhase::Failed => Self::Unreachable,
        }
    }

    fn label(&self, catalog: &NativeTrayCatalog) -> String {
        match self {
            Self::Starting => catalog.starting.clone(),
            Self::Serving(origin) => catalog
                .serving
                .replace("{{address}}", origin.as_str().trim_start_matches("http://")),
            Self::Unreachable => catalog.unreachable.clone(),
            Self::Stopped => catalog.stopped.clone(),
            Self::Stopping => catalog.stopping.clone(),
        }
    }

    #[cfg(target_os = "macos")]
    fn icon(&self) -> tauri::image::Image<'static> {
        // tray-icon preserves aspect ratio: 38x36px becomes 19x18pt on macOS.
        // The V1 artwork is 16pt tall within that canvas; templates use its alpha.
        match self {
            Self::Starting | Self::Stopping => tauri::include_image!("icons/tray/starting@2x.png"),
            Self::Serving(_) => tauri::include_image!("icons/tray/serving@2x.png"),
            Self::Unreachable => tauri::include_image!("icons/tray/unreachable@2x.png"),
            Self::Stopped => tauri::include_image!("icons/tray/stopped@2x.png"),
        }
    }

    #[cfg(not(target_os = "macos"))]
    fn icon(&self) -> tauri::image::Image<'static> {
        let color = match self {
            Self::Starting | Self::Stopping => [210, 135, 10, 255],
            Self::Serving(_) => [28, 160, 90, 255],
            Self::Unreachable => [216, 64, 64, 255],
            Self::Stopped => [125, 125, 125, 255],
        };
        let mut pixels = vec![0; 32 * 32 * 4];
        for row in 0..32_i32 {
            for column in 0..32_i32 {
                let distance = (row - 16).pow(2) + (column - 16).pow(2);
                let ring = (110..=210).contains(&distance);
                let mark = match self {
                    Self::Serving(_) => distance < 38,
                    Self::Starting | Self::Stopping => (14..=17).contains(&column) && (7..=17).contains(&row),
                    Self::Unreachable => (column - row).abs() <= 2 && (9..=23).contains(&row),
                    Self::Stopped => (12..=20).contains(&row) && (12..=20).contains(&column),
                };
                if ring || mark {
                    let offset = ((row * 32 + column) * 4) as usize;
                    pixels[offset..offset + 4].copy_from_slice(&color);
                }
            }
        }
        tauri::image::Image::new_owned(pixels, 32, 32)
    }
}

struct NativeMenus {
    tray: Menu<tauri::Wry>,
    application: Option<Submenu<tauri::Wry>>,
    status: MenuItem<tauri::Wry>,
    stop: MenuItem<tauri::Wry>,
    settings: MenuItem<tauri::Wry>,
    login: CheckMenuItem<tauri::Wry>,
    notifications: CheckMenuItem<tauri::Wry>,
    auxiliary_note: Option<MenuItem<tauri::Wry>>,
    auxiliary_visible: AtomicBool,
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    computer_use: CheckMenuItem<tauri::Wry>,
    stop_present: AtomicBool,
    displayed: Mutex<Option<(TrayRuntimeState, bool, bool)>>,
}

fn install_native_tray(app: &AppHandle) -> tauri::Result<()> {
    let catalog = native_tray_catalog();
    let open = MenuItem::with_id(app, OPEN_MENU_ID, &catalog.open, true, None::<&str>)?;
    let status = MenuItem::with_id(app, "runtime-status", &catalog.starting, false, None::<&str>)?;
    let stop = MenuItem::with_id(app, STOP_MENU_ID, &catalog.stop, true, None::<&str>)?;
    // Enabled by `refresh_runtime_tray` once the window shows a Workbench.
    let settings = MenuItem::with_id(app, SETTINGS_MENU_ID, &catalog.settings, false, Some("CmdOrCtrl+,"))?;
    let login_state = app
        .autolaunch()
        .is_enabled()
        .map(|enabled| login_launch::effective_start_at_login(&app.package_info().name, enabled));
    let login_unavailable = login_state.is_err();
    let login_enabled = login_state.unwrap_or(false);
    #[cfg(target_os = "macos")]
    login_launch::sync_macos_relaunch_on_login(app, login_enabled);
    let login = CheckMenuItem::with_id(app, LOGIN_MENU_ID, &catalog.login, true, login_enabled, None::<&str>)?;
    let quit = quit_menu_item(app, &catalog.quit)?;
    let notifications = CheckMenuItem::with_id(
        app,
        notifications::MENU_ID,
        native_catalog_for_locales(sys_locale::get_locales())
            .notifications
            .toggle,
        true,
        app.state::<notifications::Notifications>().enabled(),
        None::<&str>,
    )?;
    let (pet_toggle, pet_shortcut_settings) = pet::tray_items(app)?;
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    let computer_use_view = app.state::<computer_use::Controller>().view();
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    let (computer_use_enabled, computer_use_checked) = computer_use_menu_state(&computer_use_view);
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    let computer_use = CheckMenuItem::with_id(
        app,
        COMPUTER_USE_MENU_ID,
        computer_use_label(
            &native_catalog_for_locales(sys_locale::get_locales()).computer_use,
            &computer_use_view,
        ),
        computer_use_enabled,
        computer_use_checked,
        None::<&str>,
    )?;
    let updater = app.state::<updater::Updater>();
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    let tray = Menu::with_items(
        app,
        &[
            &open,
            &status,
            &PredefinedMenuItem::separator(app)?,
            &computer_use,
            &settings,
            &updater.menu,
            &updater.channel_menu,
            &login,
            &notifications,
            &pet_toggle,
            &pet_shortcut_settings,
            &PredefinedMenuItem::separator(app)?,
            &quit,
        ],
    )?;
    #[cfg(not(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64"))))]
    let tray = Menu::with_items(
        app,
        &[
            &open,
            &status,
            &PredefinedMenuItem::separator(app)?,
            &settings,
            &updater.menu,
            &updater.channel_menu,
            &login,
            &notifications,
            &pet_toggle,
            &pet_shortcut_settings,
            &PredefinedMenuItem::separator(app)?,
            &quit,
        ],
    )?;
    let application_menu = application_menu(app, &quit)?;
    let application = application_menu.items()?.into_iter().find_map(|item| match item {
        MenuItemKind::Submenu(submenu) => Some(submenu),
        _ => None,
    });
    if let Some(submenu) = &application {
        // `Menu::default` opens the macOS app submenu with About and a separator;
        // Settings takes its own group right below, where the platform puts it.
        // Elsewhere the first submenu is File, and Settings leads it.
        let settings_position = if cfg!(target_os = "macos") { 2 } else { 0 };
        submenu.insert_items(&[&settings, &PredefinedMenuItem::separator(app)?], settings_position)?;
        submenu.insert_items(&[&updater.menu, &updater.channel_menu], settings_position + 1)?;
        #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
        submenu.insert(&computer_use, 0)?;
        submenu.insert_items(&[&open, &status, &login, &PredefinedMenuItem::separator(app)?], 0)?;
    }
    let auxiliary_note = instance_client::native_copy("auxiliaryIncomplete")
        .filter(|_| instance_client::enabled(app))
        .map(|label| MenuItem::with_id(app, "instance-auxiliary-limitation", label, false, None::<&str>))
        .transpose()?;
    if instance_client::enabled(app) {
        let connection = direct::shell::menu(app)?;
        append_account_items(app, &tray, application.as_ref(), connection.as_ref())?;
    }
    app.set_menu(application_menu)?;
    TrayIconBuilder::with_id(TRAY_ID)
        .icon_templated(TrayRuntimeState::Starting.icon())
        .tooltip(&catalog.starting)
        .menu(&tray)
        .build(app)?;
    app.manage(NativeMenus {
        tray,
        application,
        status,
        stop,
        settings,
        login,
        notifications,
        auxiliary_note,
        auxiliary_visible: AtomicBool::new(false),
        #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
        computer_use,
        stop_present: AtomicBool::new(false),
        displayed: Mutex::new(None),
    });
    if login_unavailable {
        app.dialog()
            .message(catalog.login_failure)
            .title(catalog.failure_title)
            .kind(MessageDialogKind::Error)
            .show(|_| {});
    }
    Ok(())
}

/// The account's items, at the end of the tray menu and of the application
/// submenu. `connection` is this computer's choice of path, right after
/// "Switch instance" (ui/design: desktop/connection-choice/menu-*).
fn append_account_items<R: Runtime>(
    app: &AppHandle<R>,
    tray: &Menu<R>,
    application: Option<&Submenu<R>>,
    connection: Option<&Submenu<R>>,
) -> tauri::Result<()> {
    for item in account_items(connection.is_some()) {
        match (item, connection) {
            (AccountItem::Copy { id, key }, _) => {
                if let Some(label) = instance_client::native_copy(key) {
                    let item = MenuItem::with_id(app, id, label, true, None::<&str>)?;
                    tray.append(&item)?;
                    if let Some(submenu) = application {
                        submenu.append(&item)?;
                    }
                }
            }
            (AccountItem::Connection, Some(connection)) => {
                tray.append(connection)?;
                if let Some(submenu) = application {
                    submenu.append(connection)?;
                }
            }
            (AccountItem::Connection, None) => {}
        }
    }
    Ok(())
}

/// One of the account's items, before it is built.
#[derive(Debug, PartialEq, Eq)]
enum AccountItem {
    /// An item of the account's own, with the key of its text.
    Copy { id: &'static str, key: &'static str },
    /// The 「连接方式」 submenu.
    Connection,
}

/// The account's items in order, on every system. With a `connection`
/// submenu, it comes right after "Switch instance".
fn account_items(connection: bool) -> Vec<AccountItem> {
    let mut items = vec![
        AccountItem::Copy {
            id: "desktop-client-account",
            key: "accountService",
        },
        AccountItem::Copy {
            id: "desktop-client-instances",
            key: "switchInstance",
        },
    ];
    if connection {
        items.push(AccountItem::Connection);
    }
    items.push(AccountItem::Copy {
        id: "desktop-client-sign-out",
        key: "signOut",
    });
    items
}

fn stop_is_available(owned: bool, activity: u8) -> bool {
    owned && matches!(activity, ACTIVITY_IDLE | ACTIVITY_MONITOR)
}

/// Settings live in the Workbench, so they open only while the window shows one:
/// the shell is monitoring the listener it navigated to. During bootstrap, stop,
/// or removal there is nothing to open, and a queued request would land later.
fn settings_is_available(activity: u8, workbench_origin: bool) -> bool {
    activity == ACTIVITY_MONITOR && workbench_origin
}

/// Settings opens inside the Workbench already on screen, through the same
/// navigation its own Settings control takes, so leaving Settings returns to the
/// surface it covered — project, session and unsent draft included. A page load
/// would discard all of that. Only a window that shows no Workbench goes through
/// the deep-link path instead, which waits for one.
fn open_workbench_settings(app: &AppHandle) {
    let Some(shell) = app.try_state::<Shell>() else {
        return;
    };
    let Some(origin) = shell.active_origin.lock().ok().and_then(|origin| origin.clone()) else {
        return;
    };
    if !settings_is_available(shell.activity.load(Ordering::SeqCst), true) {
        return;
    }
    let shown = instance_client::active_webview(app)
        .filter(|window| window.url().is_ok_and(|url| origin.matches_url_origin(&url)));
    if let Some(window) = shown {
        focus_or_restore_main_window(app);
        if window.eval(open_settings_script()).is_ok() {
            return;
        }
    }
    receive_native_deep_link(app, [SETTINGS_DEEP_LINK]);
}

fn open_workbench_shortcut_settings(app: &AppHandle) {
    let Some(shell) = app.try_state::<Shell>() else {
        return;
    };
    let Some(origin) = shell.active_origin.lock().ok().and_then(|origin| origin.clone()) else {
        return;
    };
    if !settings_is_available(shell.activity.load(Ordering::SeqCst), true) {
        return;
    }
    let shown = instance_client::active_webview(app)
        .filter(|window| window.url().is_ok_and(|url| origin.matches_url_origin(&url)));
    if let Some(window) = shown {
        focus_or_restore_main_window(app);
        if window
            .eval(format!(
                "if (window.dispatchEvent(new Event('{OPEN_SHORTCUT_SETTINGS_EVENT}', {{ cancelable: true }}))) \
                 window.location.assign('/settings/shortcuts');"
            ))
            .is_ok()
        {
            return;
        }
    }
    receive_native_deep_link(app, [SHORTCUT_SETTINGS_DEEP_LINK]);
}

/// Asks the page to open Settings, and loads the deep link's destination when
/// nothing in the page takes the request: an older Workbench, or a route outside
/// the app shell. The destination is a same-origin path, so the load stays on the
/// adopted Runtime.
fn open_settings_script() -> String {
    let path = avibe_runtime_host::deep_link::parse_deep_link(SETTINGS_DEEP_LINK)
        .expect("the Settings deep link is part of the frozen grammar")
        .path()
        .to_owned();
    format!(
        "if (window.dispatchEvent(new Event('{OPEN_SETTINGS_EVENT}', {{ cancelable: true }}))) window.location.assign('{path}');"
    )
}

fn open_updates_script(request_id: u64, legacy_fallback: bool) -> String {
    // Decimal strings keep request identity exact in JavaScript beyond 2^53.
    format!("({})(\"{}\", {});", OPEN_UPDATES_SCRIPT, request_id, legacy_fallback)
}

/// A user action owns focus. Deferred delivery never calls this entry point.
fn open_desktop_updates(app: &AppHandle) -> bool {
    request_desktop_updates(app);
    focus_or_restore_main_window(app);
    present_pending_desktop_updates(app)
}

/// Existing non-Workbench presentation remains owned by its guarded route.
/// A local bootstrap page is not a receiver: wait for the Workbench handshake.
fn present_pending_desktop_updates(app: &AppHandle) -> bool {
    let pending = app.state::<PendingDesktopUpdateOpen>();
    let Some(id) = pending.current() else {
        return true;
    };
    let Some(window) = instance_client::active_webview(app) else {
        return false;
    };
    if !pet::is_workbench(&window) {
        if ensure_shell_ui(&window).is_ok() {
            return false;
        }
        if instance_client::present_guarded(app, "updates") {
            // The existing guarded presentation queue now owns this intent.
            pending.finish_delivery(id, true);
            return true;
        }
        return false;
    }
    deliver_desktop_update_request(&window, true)
}

/// Submission is not consumption. Only the listener's synchronous receipt can
/// complete the matching request; failures await another real readiness signal.
fn deliver_desktop_update_request(window: &Webview, legacy_fallback: bool) -> bool {
    let app = window.app_handle();
    let Some(id) = app.state::<PendingDesktopUpdateOpen>().current() else {
        return true;
    };
    let handle = app.clone();
    window
        .eval_with_callback(open_updates_script(id, legacy_fallback), move |result| {
            handle
                .state::<PendingDesktopUpdateOpen>()
                .finish_delivery(id, result.trim() == "\"handled\"");
        })
        .is_ok()
}

/// A local Workbench calls this only after its update listener and native state
/// are usable. It grants no navigation, installation, or window-focus authority.
#[tauri::command]
fn desktop_update_panel_ready(window: Webview) -> Result<(), String> {
    pet::ensure_workbench(&window)?;
    let _ = deliver_desktop_update_request(&window, false);
    Ok(())
}

fn request_desktop_updates(app: &AppHandle) {
    app.state::<PendingDesktopUpdateOpen>().request();
}

fn refresh_runtime_tray(app: &AppHandle, state: TrayRuntimeState) {
    refresh_native_controls(app, Some(state));
}

/// The Runtime status the native controls show next. `None` keeps the status
/// already shown: a page load says what the window shows, not whether the
/// Runtime is healthy. With nothing shown yet there is nothing to keep, and the
/// first status refresh sets every control.
fn next_tray_state(
    requested: Option<TrayRuntimeState>,
    shown: Option<&TrayRuntimeState>,
    activity: u8,
) -> Option<TrayRuntimeState> {
    let state = requested.or_else(|| shown.cloned())?;
    Some(if activity == ACTIVITY_STOP {
        TrayRuntimeState::Stopping
    } else {
        state
    })
}

/// Brings every native control in line with the shell's current activity and
/// window, so availability is decided in one place whoever asks.
fn refresh_native_controls(app: &AppHandle, requested: Option<TrayRuntimeState>) {
    // The shown instance, the account or a window may have changed.
    direct::shell::poke(app);
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let Some(menus) = handle.try_state::<NativeMenus>() else {
            return;
        };
        let local = instance_client::local_selected(&handle);
        let _ = menus.notifications.set_enabled(local);
        pet::set_native_available(&handle, local);
        if let Some(note) = &menus.auxiliary_note {
            if menus.auxiliary_visible.swap(!local, Ordering::SeqCst) == local {
                if local {
                    let _ = menus.tray.remove(note);
                } else {
                    let _ = menus.tray.append(note);
                }
            }
        }
        let shell = handle.state::<Shell>();
        let activity = shell.activity.load(Ordering::SeqCst);
        let owned = stop_is_available(shell.host.has_owned_runtime(), activity);
        let workbench_origin = shell.active_origin.lock().is_ok_and(|origin| origin.is_some());
        let settings = settings_is_available(activity, workbench_origin);
        let mut displayed = menus.displayed.lock().expect("native tray state lock");
        let Some(state) = next_tray_state(requested, displayed.as_ref().map(|(shown, _, _)| shown), activity) else {
            return;
        };
        if displayed.as_ref() == Some(&(state.clone(), owned, settings)) {
            return;
        }
        let update = || -> tauri::Result<()> {
            let label = state.label(&native_tray_catalog());
            menus.status.set_text(&label)?;
            menus.settings.set_enabled(settings)?;
            if owned != menus.stop_present.load(Ordering::SeqCst) {
                if owned {
                    menus.tray.insert(&menus.stop, 2)?;
                    if let Some(submenu) = &menus.application {
                        submenu.insert(&menus.stop, 2)?;
                    }
                } else {
                    menus.tray.remove(&menus.stop)?;
                    if let Some(submenu) = &menus.application {
                        submenu.remove(&menus.stop)?;
                    }
                }
                menus.stop_present.store(owned, Ordering::SeqCst);
            }
            if let Some(tray) = handle.tray_by_id(TRAY_ID) {
                tray.set_tooltip(Some(&label))?;
                // Plain set_icon resets the template flag on macOS. set_icon_templated
                // updates both atomically on macOS and falls back to set_icon elsewhere.
                tray.set_icon_templated(Some(state.icon()))?;
            }
            Ok(())
        };
        if update().is_ok() {
            *displayed = Some((state, owned, settings));
        } else {
            eprintln!("failed to refresh native Runtime controls");
        }
    });
}

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
fn refresh_computer_use_control(app: &AppHandle) {
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || {
        let Some(menus) = handle.try_state::<NativeMenus>() else {
            return;
        };
        let Some(controller) = handle.try_state::<computer_use::Controller>() else {
            return;
        };
        let view = controller.view();
        let (enabled, checked) = computer_use_menu_state(&view);
        let catalog = native_catalog_for_locales(sys_locale::get_locales()).computer_use;
        if menus
            .computer_use
            .set_text(computer_use_label(&catalog, &view))
            .and_then(|()| menus.computer_use.set_enabled(enabled))
            .and_then(|()| menus.computer_use.set_checked(checked))
            .is_err()
        {
            eprintln!("failed to refresh native Computer Use control");
        }
    });
}

fn refresh_latest_tray(app: &AppHandle) {
    let state = app
        .state::<Shell>()
        .latest
        .lock()
        .ok()
        .and_then(|latest| latest.as_ref().map(TrayRuntimeState::from_status))
        .unwrap_or(TrayRuntimeState::Starting);
    refresh_runtime_tray(app, state);
}

fn show_lifecycle_busy(app: &AppHandle) {
    let catalog = native_tray_catalog();
    if app_lock::show_lifecycle_busy(app, &catalog) {
        return;
    }
    app.dialog()
        .message(catalog.busy_message)
        .title(catalog.busy_title)
        .show(|_| {});
}

fn lifecycle_allows(activity: u8, quit: bool) -> bool {
    matches!(activity, ACTIVITY_IDLE | ACTIVITY_MONITOR) || (quit && activity == ACTIVITY_ROLLBACK_WAIT)
}

fn claim_lifecycle_stop(activity: &AtomicU8, quit: bool) -> bool {
    loop {
        let current = activity.load(Ordering::SeqCst);
        if !lifecycle_allows(current, quit) {
            return false;
        }
        if activity
            .compare_exchange(current, ACTIVITY_STOP, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            return true;
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
enum QuitChoice {
    Stop,
    Keep,
    Cancel,
}

/// The quit question's buttons, in display order. The first is the default
/// action (Return on macOS), so it is the one that interrupts nothing: keeping
/// the Runtime lets Agent turns, Watches, scheduled Tasks, IM and remote access
/// carry on after the window closes. Stopping stays one explicit click away.
/// [`quit_choice`] maps positional results by this same order.
fn quit_dialog_buttons(catalog: &NativeTrayCatalog) -> MessageDialogButtons {
    MessageDialogButtons::YesNoCancelCustom(
        catalog.quit_keep.clone(),
        catalog.quit_stop.clone(),
        catalog.cancel.clone(),
    )
}

fn quit_choice(result: MessageDialogResult, catalog: &NativeTrayCatalog) -> QuitChoice {
    match result {
        MessageDialogResult::Yes => QuitChoice::Keep,
        MessageDialogResult::No => QuitChoice::Stop,
        MessageDialogResult::Custom(label) if label == catalog.quit_stop => QuitChoice::Stop,
        MessageDialogResult::Custom(label) if label == catalog.quit_keep => QuitChoice::Keep,
        _ => QuitChoice::Cancel,
    }
}

fn exit_shell(app: &AppHandle) {
    if !claim_exit_cleanup(app) {
        return;
    }
    authorize_exit(app);
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    {
        let app = app.clone();
        tauri::async_runtime::spawn(async move {
            shutdown_computer_use(&app).await;
            app.exit(0);
        });
    }
    #[cfg(not(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64"))))]
    app.exit(0);
}

fn exit_shell_with_code(app: &AppHandle, code: i32) {
    if !claim_exit_cleanup(app) {
        return;
    }
    authorize_exit(app);
    app.exit(code);
}

fn claim_exit_cleanup(app: &AppHandle) -> bool {
    claim_exit_cleanup_flag(&app.state::<Shell>().exit_cleanup_started)
}

fn claim_exit_cleanup_flag(started: &AtomicBool) -> bool {
    !started.swap(true, Ordering::SeqCst)
}

pub(crate) fn is_exiting(app: &AppHandle) -> bool {
    app.try_state::<Shell>()
        .is_some_and(|s| s.exit_authorized.load(Ordering::SeqCst) || s.exit_cleanup_started.load(Ordering::SeqCst))
}

fn desktop_state_dir(app: &AppHandle) -> Option<std::path::PathBuf> {
    #[cfg(target_os = "macos")]
    {
        computer_use::state_dir(app).ok()
    }
    #[cfg(not(target_os = "macos"))]
    {
        if let Some(override_dir) = std::env::var_os("AVIBE_COMPUTER_USE_STATE_DIR").filter(|value| !value.is_empty()) {
            return Some(std::path::PathBuf::from(override_dir));
        }
        app.path().app_data_dir().ok()
    }
}

fn init_shell_connection_store(app: &AppHandle) {
    let Some(dir) = desktop_state_dir(app) else {
        return;
    };
    let store = avibe_runtime_host::update_status::ShellConnectionStore::new(
        dir.join(avibe_runtime_host::update_status::SHELL_CONNECTION_FILE),
    );
    let clear_failed = store.clear().is_err();
    let needs_retry = {
        let shell = app.state::<Shell>();
        let mut needs_retry = false;
        if let Ok(mut guard) = shell.connection_store.lock() {
            *guard = Some(store);
            if clear_failed && !shell.reconnecting.load(Ordering::SeqCst) {
                shell.connection_sync_pending.store(true, Ordering::SeqCst);
                needs_retry = true;
            }
        }
        needs_retry
    };
    if needs_retry {
        ensure_shell_connection_sync_retry(app);
    }
}

fn apply_shell_connection_marker(
    reconnecting: &AtomicBool,
    sync_pending: &AtomicBool,
    effective: bool,
    write: impl FnOnce() -> std::io::Result<()>,
    clear: impl FnOnce() -> std::io::Result<()>,
) -> bool {
    let previous = reconnecting.swap(effective, Ordering::SeqCst);
    if previous == effective && effective && !sync_pending.load(Ordering::SeqCst) {
        return true;
    }
    let result = if effective { write() } else { clear() };
    match result {
        Ok(()) => {
            sync_pending.store(false, Ordering::SeqCst);
            true
        }
        Err(error) => {
            sync_pending.store(true, Ordering::SeqCst);
            eprintln!("desktop shell connection state: {error}");
            false
        }
    }
}

fn set_shell_reconnecting(app: &AppHandle, reconnecting: bool) {
    let needs_retry = {
        let Some(shell) = app.try_state::<Shell>() else {
            return;
        };
        let Ok(guard) = shell.connection_store.lock() else {
            return;
        };
        let effective = reconnecting && !is_exiting(app);
        if let Some(store) = guard.as_ref() {
            !apply_shell_connection_marker(
                &shell.reconnecting,
                &shell.connection_sync_pending,
                effective,
                || store.set_reconnecting(),
                || store.clear(),
            )
        } else {
            shell.reconnecting.store(effective, Ordering::SeqCst);
            false
        }
    };
    if needs_retry {
        ensure_shell_connection_sync_retry(app);
    }
}

fn clear_shell_reconnecting_if_generation(app: &AppHandle, observed_generation: u64) {
    let needs_retry = {
        let Some(shell) = app.try_state::<Shell>() else {
            return;
        };
        let Ok(guard) = shell.connection_store.lock() else {
            return;
        };
        if shell.monitor_generation.load(Ordering::SeqCst) != observed_generation {
            return;
        }
        if let Some(store) = guard.as_ref() {
            !apply_shell_connection_marker(
                &shell.reconnecting,
                &shell.connection_sync_pending,
                false,
                || store.set_reconnecting(),
                || store.clear(),
            )
        } else {
            shell.reconnecting.store(false, Ordering::SeqCst);
            false
        }
    };
    if needs_retry {
        ensure_shell_connection_sync_retry(app);
    }
}

fn reconcile_shell_connection_marker(
    reconnecting: &AtomicBool,
    sync_pending: &AtomicBool,
    write: impl FnOnce() -> std::io::Result<()>,
    clear: impl FnOnce() -> std::io::Result<()>,
) -> bool {
    if !sync_pending.load(Ordering::SeqCst) {
        return false;
    }
    let result = if reconnecting.load(Ordering::SeqCst) {
        write()
    } else {
        clear()
    };
    match result {
        Ok(()) => {
            sync_pending.store(false, Ordering::SeqCst);
            true
        }
        Err(error) => {
            sync_pending.store(true, Ordering::SeqCst);
            eprintln!("desktop shell connection state: {error}");
            false
        }
    }
}

fn retry_pending_shell_connection_sync(app: &AppHandle) {
    let Some(shell) = app.try_state::<Shell>() else {
        return;
    };
    if !shell.connection_sync_pending.load(Ordering::SeqCst) {
        return;
    }
    let Ok(guard) = shell.connection_store.lock() else {
        return;
    };
    if let Some(store) = guard.as_ref() {
        let _ = reconcile_shell_connection_marker(
            &shell.reconnecting,
            &shell.connection_sync_pending,
            || store.set_reconnecting(),
            || store.clear(),
        );
    }
}

async fn run_shell_connection_sync_retry_loop(
    interval: Duration,
    sync_pending: Arc<AtomicBool>,
    retry_running: Arc<AtomicBool>,
    mut retry_once: impl FnMut(),
) {
    loop {
        tokio::time::sleep(interval).await;
        retry_once();
        if !sync_pending.load(Ordering::SeqCst) {
            retry_running.store(false, Ordering::SeqCst);
            if sync_pending.load(Ordering::SeqCst)
                && retry_running
                    .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
                    .is_ok()
            {
                continue;
            }
            break;
        }
    }
}

/// Ensures one deduplicated background task retries a failed `shell-connection.json`
/// write or removal independently of runtime monitor and reconnect watchers (for
/// example after user Stop cancels all watchers and returns to idle).
fn ensure_shell_connection_sync_retry(app: &AppHandle) {
    let (sync_pending, retry_running) = {
        let Some(shell) = app.try_state::<Shell>() else {
            return;
        };
        if !shell.connection_sync_pending.load(Ordering::SeqCst) {
            return;
        }
        if shell
            .connection_sync_retry_running
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return;
        }
        (
            shell.connection_sync_pending.clone(),
            shell.connection_sync_retry_running.clone(),
        )
    };
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        run_shell_connection_sync_retry_loop(MONITOR_INTERVAL, sync_pending, retry_running, || {
            retry_pending_shell_connection_sync(&app);
        })
        .await;
    });
}

/// Everything the shell does before it ends, however the end is carried out.
fn authorize_exit(app: &AppHandle) {
    instance_client::retire_claim_presentation(app);
    notifications::stop(app);
    app_windows::close_all(app);
    if let Some(shell) = app.try_state::<Shell>() {
        shell.monitor_generation.fetch_add(1, Ordering::SeqCst);
        shell.exit_authorized.store(true, Ordering::SeqCst);
    }
    set_shell_reconnecting(app, false);
}

#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
pub(crate) async fn shutdown_computer_use(app: &AppHandle) {
    if let Some(controller) = app.try_state::<computer_use::Controller>() {
        controller.shutdown().await;
    }
}

#[cfg(target_os = "macos")]
pub(crate) fn restart_after_computer_use_shutdown(
    app: AppHandle,
    target: Option<std::path::PathBuf>,
    drain: Option<avibe_runtime_host::update_drain::UpdateDrain>,
) {
    if !claim_exit_cleanup(&app) {
        return;
    }
    authorize_exit(&app);
    tauri::async_runtime::spawn(async move {
        let _ = tokio::time::timeout(Duration::from_secs(5), shutdown_computer_use(&app)).await;
        let Some(target) = target else { app.restart() };
        let mut drain = drain;
        release_single_instance_for_restart(&app);
        let selector = drain.as_ref().and_then(|d| d.selector()).map(str::to_owned);
        let opened = tauri::async_runtime::spawn_blocking(move || {
            update_install::spawn_macos_update_successor(&target, selector.as_deref())
        })
        .await;
        if let Some(error) = match opened {
            Ok(Ok(())) => None,
            Ok(Err(error)) => Some(error.to_string()),
            Err(error) => Some(error.to_string()),
        } {
            if let Some(shell) = app.try_state::<Shell>() {
                shell.diagnostics.record("update.restart_failed", &[("error", error)]);
            }
            drop(drain);
            app.restart();
        }
        if let Some(mut drain) = drain.take().filter(|d| d.selector().is_some()) {
            let _ = tauri::async_runtime::spawn_blocking(move || {
                if drain.has_lease() {
                    let deadline = std::time::Instant::now() + Duration::from_secs(10);
                    while std::time::Instant::now() < deadline {
                        if drain.finish_if_successor_signalled() {
                            return;
                        }
                        use avibe_runtime_host::update_drain::DrainOutcome;
                        if matches!(drain.renew(), DrainOutcome::Refused | DrainOutcome::Unsupported) {
                            break;
                        }
                        std::thread::sleep(Duration::from_millis(500));
                    }
                }
                // A cold successor can read the identity even after we release
                // the lease; a missing ticket would still open the shell.
                drain.leave_ticket_for_launched_successor();
            })
            .await;
        }
        std::thread::spawn(|| {
            std::thread::sleep(MACOS_RESTART_EXIT_WATCHDOG);
            std::process::exit(0);
        });
        app.exit(0);
    });
}

/// Upper bound for waiting on Computer Use teardown before spawning `/usr/bin/open`
/// after a macOS rollback swap.
#[cfg(any(target_os = "macos", test))]
const MACOS_ROLLBACK_SHUTDOWN_LIMIT: Duration = Duration::from_secs(5);

#[cfg(target_os = "macos")]
const MACOS_RESTART_EXIT_WATCHDOG: Duration = Duration::from_secs(3);

/// Releases single-instance ownership before spawning the restored app after
/// rollback. Unregistering `"single-instance"` BEFORE removing the socket
/// guarantees our own later `RunEvent::Exit` cannot delete the successor's socket.
#[cfg(target_os = "macos")]
fn release_single_instance_for_restart<R: Runtime>(app: &AppHandle<R>) {
    app.remove_plugin("single-instance");
    tauri_plugin_single_instance::destroy(app);
}

#[cfg(any(target_os = "macos", test))]
async fn run_rollback_restart_steps<ShutdownFut>(
    shutdown_limit: Duration,
    shutdown: impl FnOnce() -> ShutdownFut,
    release_single_instance: impl FnOnce(),
    spawn_open: impl FnOnce() -> Result<(), String>,
) -> (bool, Result<(), String>)
where
    ShutdownFut: std::future::Future<Output = ()>,
{
    let shutdown_timed_out = tokio::time::timeout(shutdown_limit, shutdown()).await.is_err();
    release_single_instance();
    let spawn_result = spawn_open();
    (shutdown_timed_out, spawn_result)
}

/// Restarts the restored bundle after macOS rollback without waiting for
/// `/usr/bin/open` to return, so a macOS prompt cannot hold the old app alive.
#[cfg(target_os = "macos")]
pub(crate) fn restart_after_rollback(app: AppHandle, bundle: std::path::PathBuf) {
    if !claim_exit_cleanup(&app) {
        return;
    }
    authorize_exit(&app);
    tauri::async_runtime::spawn(async move {
        let shutdown_app = app.clone();
        let release_app = app.clone();
        let (shutdown_timed_out, spawn_result) = run_rollback_restart_steps(
            MACOS_ROLLBACK_SHUTDOWN_LIMIT,
            move || async move {
                shutdown_computer_use(&shutdown_app).await;
            },
            || release_single_instance_for_restart(&release_app),
            || update_install::spawn_macos_bundle_for_rollback(&bundle).map_err(|e| e.to_string()),
        )
        .await;
        if shutdown_timed_out {
            if let Some(shell) = app.try_state::<Shell>() {
                shell.diagnostics.record(
                    "update.restart_shutdown_timeout",
                    &[("limit_s", MACOS_ROLLBACK_SHUTDOWN_LIMIT.as_secs().to_string())],
                );
            }
        }
        if let Some(shell) = app.try_state::<Shell>() {
            match spawn_result {
                Ok(()) => shell
                    .diagnostics
                    .record("update.restart", &[("outcome", "spawned".to_owned())]),
                Err(error) => shell.diagnostics.record("update.restart_failed", &[("error", error)]),
            }
        }
        app.exit(0);
        std::thread::spawn(|| {
            std::thread::sleep(MACOS_RESTART_EXIT_WATCHDOG);
            std::process::exit(0);
        });
    });
}

/// How long logout, restart or shutdown waits for this app's Runtime to stop.
/// A stop has taken up to about 15 s with the tunnel connector up. macOS
/// allows an app two minutes to answer a held quit, and loginwindow gives an
/// app about 45 s before it reports the logout as interrupted.
#[cfg(target_os = "macos")]
const SESSION_END_STOP_LIMIT: Duration = Duration::from_secs(30);

/// Logout, restart and shutdown cannot wait on the quit question, and nothing
/// of the session outlives them. When this app owns the Runtime and nothing
/// else holds the lifecycle, the shell stops it with the stop "Quit and stop
/// Runtime" runs, within [`SESSION_END_STOP_LIMIT`]. Otherwise there is nothing
/// for the shell to stop, and it ends at once. Either way the exit is authorized
/// now, and the session end proceeds whatever the stop returns.
///
/// On macOS this matters because loginwindow kills a background process
/// outright, leaving the Runtime no chance to drain. Windows ends a session's
/// processes with `TerminateProcess`, which is what `vibe stop` does there, so
/// the shell adds nothing and does not hold the session end.
#[cfg(target_os = "macos")]
fn stop_for_session_end(app: &AppHandle) -> Option<impl std::future::Future<Output = ()>> {
    let shell = app.state::<Shell>();
    let takeover_in_progress = app
        .try_state::<migration::MigrationController>()
        .is_some_and(|controller| controller.is_in_progress());
    let stop = shell.host.has_owned_runtime() && claim_lifecycle_stop(&shell.activity, true);
    let host = shell.host.clone();
    let cleanup = claim_exit_cleanup(app);
    let app = app.clone();
    authorize_exit(&app);
    if !cleanup && !stop && !takeover_in_progress {
        return None;
    }
    Some(async move {
        let _ = tokio::time::timeout(SESSION_END_STOP_LIMIT, async {
            if takeover_in_progress {
                let wait = app
                    .try_state::<migration::MigrationController>()
                    .and_then(|controller| controller.wait_until_idle());
                if let Some(wait) = wait {
                    wait.await;
                }
            }
            if cleanup {
                shutdown_computer_use(&app).await;
            }
            if stop
                || (takeover_in_progress
                    && host.has_owned_runtime()
                    && claim_lifecycle_stop(&app.state::<Shell>().activity, true))
            {
                let _ = host.stop_owned_runtime().await;
            }
        })
        .await;
    })
}

/// The answer a quit gets without the question, if any. The Computer Use
/// guide's Screen Recording step ends in macOS's "Quit & Reopen", which reaches
/// the shell as an ordinary quit; the relaunched shell adopts a Runtime that
/// kept running, so stopping it would only interrupt every Agent turn in
/// flight. While that relaunch is pending, a quit keeps the Runtime.
fn unasked_quit_choice(setup_relaunch_pending: bool) -> Option<QuitChoice> {
    setup_relaunch_pending.then_some(QuitChoice::Keep)
}

fn setup_relaunch_pending(app: &AppHandle) -> bool {
    #[cfg(target_os = "macos")]
    {
        computer_use::setup_resume_pending(app)
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = app;
        false
    }
}

fn carry_out_quit(app: &AppHandle, choice: QuitChoice) {
    match choice {
        QuitChoice::Stop => stop_runtime(app.clone(), true),
        QuitChoice::Keep => {
            if claim_lifecycle_stop(&app.state::<Shell>().activity, true) {
                exit_shell(app);
            } else {
                show_lifecycle_busy(app);
            }
        }
        QuitChoice::Cancel => {}
    }
}

fn request_runtime_lifecycle(app: AppHandle, quit: bool) {
    let shell = app.state::<Shell>();
    if !lifecycle_allows(shell.activity.load(Ordering::SeqCst), quit) {
        show_lifecycle_busy(&app);
        return;
    }
    if shell.dialog_pending.swap(true, Ordering::SeqCst) {
        return;
    }
    if quit && app_windows::any_open(&app) {
        // A quit closes every App window, so each one with unsaved page state
        // is asked first, exactly as its own close would be. A cancel ends the
        // quit before the Runtime question; the shell and Runtime keep going.
        tauri::async_runtime::spawn(async move {
            if app_windows::confirm_discard_all(&app).await {
                continue_runtime_lifecycle(app, quit);
            } else {
                app.state::<Shell>().dialog_pending.store(false, Ordering::SeqCst);
            }
        });
        return;
    }
    continue_runtime_lifecycle(app, quit);
}

/// The rest of a lifecycle request, once `dialog_pending` is claimed and any
/// App window page state may be discarded.
fn continue_runtime_lifecycle(app: AppHandle, quit: bool) {
    let shell = app.state::<Shell>();
    if !lifecycle_allows(shell.activity.load(Ordering::SeqCst), quit) {
        shell.dialog_pending.store(false, Ordering::SeqCst);
        show_lifecycle_busy(&app);
        return;
    }
    if quit && !shell.host.has_owned_runtime() {
        if claim_lifecycle_stop(&shell.activity, true) {
            exit_shell(&app);
        } else {
            shell.dialog_pending.store(false, Ordering::SeqCst);
            show_lifecycle_busy(&app);
        }
        return;
    }
    if !shell.host.has_owned_runtime() {
        shell.dialog_pending.store(false, Ordering::SeqCst);
        return;
    }
    if quit {
        if let Some(choice) = unasked_quit_choice(setup_relaunch_pending(&app)) {
            carry_out_quit(&app, choice);
            shell.dialog_pending.store(false, Ordering::SeqCst);
            return;
        }
    }
    let catalog = native_tray_catalog();
    if quit {
        let callback_app = app.clone();
        let callback_catalog = catalog.clone();
        if app_lock::show_quit_question(&app, &catalog, move |result| {
            carry_out_quit(&callback_app, quit_choice(result, &callback_catalog));
            callback_app
                .state::<Shell>()
                .dialog_pending
                .store(false, Ordering::SeqCst);
        }) {
            return;
        }
        let callback_app = app.clone();
        app.dialog()
            .message(catalog.quit_message.clone())
            .title(catalog.quit_title.clone())
            .buttons(quit_dialog_buttons(&catalog))
            .show_with_result(move |result| {
                carry_out_quit(&callback_app, quit_choice(result, &catalog));
                callback_app
                    .state::<Shell>()
                    .dialog_pending
                    .store(false, Ordering::SeqCst);
            });
    } else {
        let callback_app = app.clone();
        app.dialog()
            .message(catalog.stop_message)
            .title(catalog.stop_title)
            .kind(MessageDialogKind::Warning)
            .buttons(MessageDialogButtons::OkCancelCustom(
                catalog.stop_action,
                catalog.cancel,
            ))
            .show(move |confirmed| {
                if confirmed {
                    stop_runtime(callback_app.clone(), false);
                }
                callback_app
                    .state::<Shell>()
                    .dialog_pending
                    .store(false, Ordering::SeqCst);
            });
    }
}

fn claim_stop_and_cancel_reconnect(
    activity: &AtomicU8,
    monitor_generation: &AtomicU64,
    quit: bool,
    clear_reconnecting: impl FnOnce(),
) -> bool {
    if !claim_lifecycle_stop(activity, quit) {
        return false;
    }
    // Invalidate any passive reconnect watcher immediately so a user-initiated
    // Stop never gets undone by an earlier failed recovery's watcher.
    monitor_generation.fetch_add(1, Ordering::SeqCst);
    clear_reconnecting();
    true
}

#[cfg(feature = "bundled-runtime")]
fn claim_removal_and_cancel_reconnect(
    activity: &AtomicU8,
    monitor_generation: &AtomicU64,
    clear_reconnecting: impl FnOnce(),
) -> bool {
    if !claim_runtime_removal(activity) {
        return false;
    }
    monitor_generation.fetch_add(1, Ordering::SeqCst);
    clear_reconnecting();
    true
}

fn stop_runtime(app: AppHandle, quit: bool) {
    let (host, activity, monitor_generation, previous_status) = {
        let shell = app.state::<Shell>();
        (
            shell.host.clone(),
            shell.activity.clone(),
            shell.monitor_generation.clone(),
            shell.latest.lock().ok().and_then(|latest| latest.clone()),
        )
    };
    if !claim_stop_and_cancel_reconnect(&activity, &monitor_generation, quit, || {
        set_shell_reconnecting(&app, false);
    }) {
        show_lifecycle_busy(&app);
        return;
    }
    refresh_runtime_tray(&app, TrayRuntimeState::Stopping);
    notifications::stop(&app);
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    if let Some(controller) = app.try_state::<computer_use::Controller>() {
        controller.runtime_stopped();
    }
    tauri::async_runtime::spawn(async move {
        let outcome = host.stop_owned_runtime().await;
        if quit && outcome == CliOutcome::Completed {
            exit_shell(&app);
            return;
        }
        // Whatever the stop did, the Workbench no longer reflects a Runtime the
        // shell vouches for. The bootstrap page says what happened, and Try
        // again re-checks the origin.
        let (code, focus) = match outcome {
            CliOutcome::Completed => (BootstrapNoticeCode::RuntimeStopped, false),
            CliOutcome::Refused { .. } => (BootstrapNoticeCode::RuntimeOwnershipLost, true),
            CliOutcome::Failed { .. } | CliOutcome::Unrunnable => (BootstrapNoticeCode::RuntimeStopFailed, true),
        };
        let _ = return_to_bootstrap(&app);
        // Whether or not the window could leave the Workbench, the shell no
        // longer vouches for the Runtime it showed.
        let _ = set_active_origin(&app, None);
        let mut status = BootstrapStatus::rejected(code, true);
        if let Some(previous) = previous_status {
            status.origin = previous.origin;
        }
        updater::on_bootstrap_failed(&app);
        activity.store(ACTIVITY_IDLE, Ordering::SeqCst);
        WindowSink {
            app: app.clone(),
            latest: app.state::<Shell>().latest.clone(),
        }
        .publish(status);
        if focus {
            focus_or_restore_main_window(&app);
        }
    });
}

fn toggle_start_at_login(app: &AppHandle) {
    let requested = migration::clear_pending_desktop_autostart_for_current_home(app).and_then(|()| {
        app.autolaunch()
            .is_enabled()
            .map(|enabled| !login_launch::effective_start_at_login(&app.package_info().name, enabled))
            .map_err(|error| error.to_string())
    });
    set_start_at_login(app, requested);
}

/// Writes Start at Login under the policy below. The menu toggle and an
/// uninstall putting back the registration it cleared both come here; the
/// uninstall's own disable does not, because its failure already fails that
/// uninstall closed. Returns whether the requested state now holds.
fn set_start_at_login(app: &AppHandle, requested: Result<bool, String>) -> bool {
    apply_start_at_login(app, requested, true)
}

/// Enables Start at Login after a completed CLI take-over through the same
/// write/read-back/menu-update policy as the tray toggle, without showing a
/// failure dialog (the caller records refusal in diagnostics).
pub(crate) fn enable_start_at_login_for_takeover(app: &AppHandle) -> bool {
    apply_start_at_login(app, Ok(true), false)
}

fn apply_start_at_login(app: &AppHandle, requested: Result<bool, String>, show_failure_dialog: bool) -> bool {
    let manager = app.autolaunch();
    settle_start_at_login(
        requested,
        |enabled| {
            let written = if enabled { manager.enable() } else { manager.disable() };
            written.map_err(|error| error.to_string())
        },
        || {
            let enabled = manager.is_enabled().map_err(|error| error.to_string())?;
            Ok(login_launch::effective_start_at_login(
                &app.package_info().name,
                enabled,
            ))
        },
        |checked| {
            if let Some(menus) = app.try_state::<NativeMenus>() {
                let _ = menus.login.set_checked(checked);
            }
            #[cfg(target_os = "macos")]
            login_launch::sync_macos_relaunch_on_login(app, checked);
        },
        || {
            if show_failure_dialog {
                let catalog = native_tray_catalog();
                app.dialog()
                    .message(catalog.login_failure)
                    .title(catalog.failure_title)
                    .kind(MessageDialogKind::Error)
                    .show(|_| {});
            }
        },
    )
}

/// Start at Login's terminal policy. The requested state is written once and
/// read back, and the checkbox is drawn from what was read, so the menu shows
/// the registration the OS actually holds. A failed write, a failed read, or a
/// read that disagrees with the request is reported with the one login failure
/// message. Nothing is retried: the checkbox already shows what the OS holds,
/// so the user can act on it.
fn settle_start_at_login(
    requested: Result<bool, String>,
    write: impl FnOnce(bool) -> Result<(), String>,
    observe: impl FnOnce() -> Result<bool, String>,
    render: impl FnOnce(bool),
    report_failure: impl FnOnce(),
) -> bool {
    let requested_enable = matches!(requested, Ok(true));
    let written = requested.and_then(|enabled| write(enabled).map(|()| enabled));
    let observed = observe();
    // If enabling itself failed (for example, a locked pre-existing file or a
    // half-written plist), show OFF rather than trusting a stale file on disk.
    let displayed = if requested_enable && written.is_err() {
        false
    } else {
        observed.as_ref().copied().unwrap_or(false)
    };
    render(displayed);
    let settled = matches!((&written, &observed), (Ok(requested), Ok(observed)) if requested == observed);
    if !settled {
        report_failure();
    }
    settled
}

#[derive(Default)]
struct ReadinessLoss {
    consecutive_failures: u8,
}

impl ReadinessLoss {
    fn observe(&mut self, ready: bool) -> bool {
        if ready {
            self.consecutive_failures = 0;
            return false;
        }
        self.consecutive_failures = self.consecutive_failures.saturating_add(1);
        self.consecutive_failures >= READINESS_FAILURE_THRESHOLD
    }

    fn begin_recovery(
        &mut self,
        ready: bool,
        host: &RuntimeHost,
        activity: &AtomicU8,
        generation: &AtomicU64,
        observed_generation: u64,
    ) -> bool {
        if generation.load(Ordering::SeqCst) != observed_generation
            || activity.load(Ordering::SeqCst) != ACTIVITY_MONITOR
            || !self.observe(ready)
            || activity
                .compare_exchange(ACTIVITY_MONITOR, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
                .is_err()
        {
            return false;
        }
        // A window recreation can advance the generation between the initial
        // fence and the activity claim. Leave recovery ownership with the new
        // bootstrap instead of mutating the host for the stale monitor.
        if generation.load(Ordering::SeqCst) != observed_generation {
            return false;
        }
        // Three serving misses do not prove the process exited, so a pending
        // helper keeps its launch fence.
        host.release_after_readiness_loss();
        true
    }
}

/// Publishes bootstrap progress to the bootstrap page, and keeps the latest value
/// so a page that loads mid-run can catch up.
struct WindowSink {
    app: AppHandle,
    latest: Arc<Mutex<Option<BootstrapStatus>>>,
}

impl StatusSink for WindowSink {
    fn publish(&self, status: BootstrapStatus) {
        publish_bootstrap_status_into(&self.app, &self.latest, status);
    }
}

/// Publishes one [`BootstrapStatus`] to `DeepLinks`, `Shell.latest`, the tray,
/// and the main window's `bootstrap-status` event stream.
pub(crate) fn publish_bootstrap_status(app: &AppHandle, status: BootstrapStatus) {
    let latest = app.state::<Shell>().latest.clone();
    publish_bootstrap_status_into(app, &latest, status);
}

fn publish_bootstrap_status_into(app: &AppHandle, latest: &Mutex<Option<BootstrapStatus>>, status: BootstrapStatus) {
    if let Ok(mut links) = app.state::<Mutex<DeepLinks>>().lock() {
        links.observe_bootstrap(&status);
    }
    if let Ok(mut guard) = latest.lock() {
        *guard = Some(status.clone());
    }
    refresh_runtime_tray(app, TrayRuntimeState::from_status(&status));
    // Addressed to the shell's window specifically: a broadcast would also
    // reach the Workbench after navigation.
    let _ = app.emit_to(MAIN_WINDOW, STATUS_EVENT, status);
}

/// Rejects any caller that is not the shell's own bootstrap page.
///
/// The capability file is the enforcing boundary. This is the second layer, so
/// that widening a capability by mistake cannot alone expose the shell to a page
/// served by the Runtime.
fn ensure_shell_ui<R: Runtime>(window: &Webview<R>) -> Result<(), String> {
    match window.url() {
        Ok(url) if instance_client::is_current_runtime(window) && is_bootstrap_page_url(&url) => Ok(()),
        _ => Err("This command is only available to the Avibe desktop shell.".to_owned()),
    }
}

/// The bundled bootstrap page, and nothing else from the bundle.
fn is_bootstrap_page_url(url: &Url) -> bool {
    let page = match url.path() {
        "/" | "/index.html" => true,
        // macOS loads the bundled page as `tauri://localhost`, and WebKit keeps
        // that URL as loaded: a non-special scheme has an empty path. Only that
        // exact origin may omit the path; Windows always reports
        // `http://tauri.localhost/`.
        "" => url.scheme() == "tauri",
        _ => false,
    };
    // The bundled origins carry no credentials and no port; only the debug
    // dev server (`http://localhost:1420`) has one, and `is_shell_ui_url`
    // fixes it.
    let authority = url.username().is_empty()
        && url.password().is_none()
        && (url.port().is_none() || (url.scheme() == "http" && url.host_str() == Some("localhost")));
    page && authority && is_shell_ui_url(url) && url.query().is_none() && url.fragment().is_none()
}

/// The shell's navigation rule for every web view it builds: wry hands it
/// each navigation as a bare URL, frames included, after the native
/// policy (`macos_new_context` on macOS) has answered the cases only it can
/// tell apart.
fn shell_navigation(webview: &Webview, url: &Url) -> bool {
    if let Some(allowed) = app_windows::navigation(webview, url) {
        return allowed;
    }
    if webview.label() == pet::PET_WINDOW {
        return pet::navigation_allowed(webview.app_handle(), url);
    }
    if webview.label() == update_popover::UPDATE_POPOVER {
        return instance_client::bundle(webview.app_handle())
            .is_some_and(|bundle| update_popover::navigation_allowed(url, &bundle));
    }
    if instance_client::enabled(webview.app_handle())
        && instance_client::is_main_view(webview.app_handle(), webview.label())
    {
        if instance_client::presentation_request(webview.app_handle(), webview.label(), || webview.url().ok(), url) {
            return false;
        }
        if let Some(allowed) = instance_client::navigation(webview.app_handle(), webview.label(), url) {
            return allowed;
        }
    }
    if instance_client::is_current_runtime(webview) && url.as_str() == updater::OPEN_URL {
        let _ = open_desktop_updates(webview.app_handle());
        return false;
    }
    if instance_client::is_current_runtime(webview) && url.as_str() == OPEN_UPDATES_FALLBACK_URL {
        updater::check(webview.app_handle().clone(), true);
        return false;
    }
    let active_origin = webview
        .try_state::<Shell>()
        .and_then(|shell| shell.active_origin.lock().ok().and_then(|active| active.clone()));
    if app_windows::is_app_window(webview.label()) {
        return app_windows::child_navigation(webview, url);
    }
    if navigation_is_allowed(url, active_origin.as_ref()) {
        return true;
    }
    if instance_client::is_current_runtime(webview) && is_runtime_rebind_target(url) {
        if let Some(origin) = active_origin {
            rediscover_after_runtime_rebind(webview.app_handle().clone(), origin);
        }
    }
    false
}

/// The bundled bootstrap may always navigate within its own origin. Once the
/// Runtime is ready, unprivileged pages may route only below the exact listener
/// that proved readiness; a settings rebind or hostile link cannot move the
/// shell onto another local or remote service.
fn navigation_is_allowed(url: &Url, active_origin: Option<&LoopbackOrigin>) -> bool {
    is_shell_ui_url(url) || active_origin.is_some_and(|origin| origin.matches_url_origin(url))
}

type OpenAppWindowRequest = app_windows::Request;

#[tauri::command]
async fn open_app_window(window: Webview, request: OpenAppWindowRequest) -> Result<(), String> {
    pet::ensure_workbench(&window)?;
    app_windows::open_legacy(&window, request).await
}

/// The Console settings page expresses a UI rebind as a navigation to a bare
/// HTTP origin. The desktop shell must rediscover the Python-owned companion
/// listener instead of following that configured LAN address.
fn is_runtime_rebind_target(url: &Url) -> bool {
    url.scheme() == "http"
        && url.host().is_some()
        && url.port().is_some()
        && url.username().is_empty()
        && url.password().is_none()
        && matches!(url.path(), "" | "/")
        && url.query().is_none()
        && url.fragment().is_none()
}

/// Records the Runtime the Workbench shows, or that it shows none. This is the
/// only writer, so the pet, which follows it, is reconciled here.
fn set_active_origin(app: &AppHandle, origin: Option<LoopbackOrigin>) -> bool {
    let changed = match app.state::<Shell>().active_origin.lock() {
        Ok(mut active) => {
            let changed = *active != origin;
            *active = origin.clone();
            changed
        }
        Err(_) => return false,
    };
    if changed {
        app_windows::close_all(app);
    }
    instance_client::local_origin(app, origin);
    pet::reconcile(app);
    true
}

/// The current bootstrap status, or `null` before the first one is published.
#[tauri::command]
fn bootstrap_status(window: Webview, app: AppHandle) -> Result<Option<BootstrapStatus>, String> {
    ensure_shell_ui(&window)?;
    let latest = app.state::<Shell>().latest.clone();
    let status = latest
        .lock()
        .map_err(|_| "Bootstrap state is unavailable.".to_owned())?;
    Ok(status.clone())
}

/// Starts another bootstrap run after a failure. Returns as soon as the run is
/// scheduled; progress arrives through [`STATUS_EVENT`].
///
/// When no pending take-over journal exists for the CURRENT `AVIBE_HOME` (fresh
/// install, upgraded home, or ordinary recovery — even if another home has a
/// stale journal), executes the exact `spawn_bootstrap(..., Retry)` path
/// without touching `desktop-migration.json`. When THIS home has an unrecovered
/// take-over journal, reconciles that journal first (`takeover_recovering`)
/// before handing off to bootstrap or re-showing `takeover_unrecovered`.
#[tauri::command]
fn bootstrap_retry(window: Webview, app: AppHandle) -> Result<bool, String> {
    ensure_shell_ui(&window)?;
    dispatch_bootstrap_retry(app, true)
}

fn dispatch_bootstrap_retry(app: AppHandle, allow_recovery: bool) -> Result<bool, String> {
    if allow_recovery && migration::has_pending_journal_for_current_home(&app) {
        return Ok(spawn_retry_journal_recovery_and_bootstrap(app));
    }
    Ok(spawn_bootstrap(app, BootstrapTrigger::Retry))
}

fn spawn_retry_journal_recovery_and_bootstrap(app: AppHandle) -> bool {
    if !app.state::<Shell>().is_bootstrap_ready() {
        return false;
    }
    let activity = app.state::<Shell>().activity.clone();
    if activity
        .compare_exchange(ACTIVITY_IDLE, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return false;
    }
    tauri::async_runtime::spawn(async move {
        match migration::recover_pending_journal_for_current_home(&app).await {
            migration::StartupRecoveryResult::Unrecovered(code) => {
                publish_bootstrap_status(&app, BootstrapStatus::takeover_unrecovered(code));
                let _ = app.state::<Shell>().activity.compare_exchange(
                    ACTIVITY_BOOTSTRAP,
                    ACTIVITY_IDLE,
                    Ordering::SeqCst,
                    Ordering::SeqCst,
                );
                refresh_latest_tray(&app);
            }
            // Positive reconciliation cleared the temporary startup-recovery fence
            // and proved a live service is running; Recovery adopts either `Mine`
            // or `Unmanaged` without forcing a handover.
            migration::StartupRecoveryResult::Recovered => {
                spawn_owned_bootstrap(app, BootstrapTrigger::Recovery);
            }
            // If the current home's journal vanished between the fast check and
            // recovery, release activity and preserve the exact original Retry trigger.
            migration::StartupRecoveryResult::NonePending => {
                let _ = app.state::<Shell>().activity.compare_exchange(
                    ACTIVITY_BOOTSTRAP,
                    ACTIVITY_IDLE,
                    Ordering::SeqCst,
                    Ordering::SeqCst,
                );
                let _ = dispatch_bootstrap_retry(app, false);
            }
        }
    });
    true
}

/// Opens installation guidance in the system browser.
///
/// The URL is deliberately not an argument: even the privileged bootstrap page
/// cannot turn this into an arbitrary protocol or URL opener.
#[tauri::command]
fn open_install_docs(window: Webview) -> Result<(), String> {
    ensure_shell_ui(&window)?;
    tauri_plugin_opener::open_url(INSTALL_DOCS_URL, None::<&str>)
        .map_err(|_| "Installation help could not be opened.".to_owned())
}

/// Opens the fixed Avibe support address in the system mail client.
///
/// The address is deliberately not an argument: even the privileged bootstrap
/// page cannot turn this into an arbitrary `mailto:` or protocol opener.
#[tauri::command]
fn open_support_mail(window: Webview) -> Result<(), String> {
    ensure_shell_ui(&window)?;
    tauri_plugin_opener::open_url(SUPPORT_MAIL_URL, None::<&str>)
        .map_err(|_| "Support mail could not be opened.".to_owned())
}

/// The Computer Use guide's "Turn on": the tray toggle's on half.
#[tauri::command]
fn computer_use_enable(window: Webview) -> Result<(), String> {
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    {
        computer_use_guide_controller(&window)?.turn_on()
    }
    #[cfg(not(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64"))))]
    {
        let _ = window;
        Err(COMPUTER_USE_UNSUPPORTED.to_owned())
    }
}

/// Turns Computer Use off through the tray's lifecycle owner. Unlike Enable,
/// completion acknowledges state publication AND owned-process teardown.
#[tauri::command]
async fn computer_use_disable(window: Webview) -> Result<(), String> {
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    {
        computer_use_guide_controller(&window)?.disable().await
    }
    #[cfg(not(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64"))))]
    {
        let _ = window;
        Err(COMPUTER_USE_UNSUPPORTED.to_owned())
    }
}

/// The Computer Use guide's "Open Settings" for one privacy pane, named by
/// `pane` (`accessibility` or `screen_recording`). The page never supplies a
/// URL, so this cannot become a general System Settings opener.
#[tauri::command]
fn computer_use_open_permission(window: Webview, pane: String) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        let pane = computer_use::PermissionPane::parse(&pane).ok_or_else(|| "Not a permission pane.".to_owned())?;
        computer_use_guide_controller(&window)?.open_permission(pane)
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (window, pane);
        Err(COMPUTER_USE_UNSUPPORTED.to_owned())
    }
}

#[cfg(not(target_os = "macos"))]
const COMPUTER_USE_UNSUPPORTED: &str = "This Computer Use action is unavailable on this platform.";

/// The capability (`main-computer-use.json`) limits these commands to the main
/// window on a loopback page; this also requires the Runtime the shell adopted,
/// so a same-window page on another loopback port cannot drive them.
#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
fn computer_use_guide_controller(window: &Webview) -> Result<tauri::State<'_, computer_use::Controller>, String> {
    if !pet::is_workbench(window) {
        if pet::is_detached_reconnecting_workbench(window) {
            return Err(DESKTOP_SHELL_RECONNECTING_ERROR.to_owned());
        }
        return Err("This command is only available to the Avibe Workbench.".to_owned());
    }
    window
        .try_state::<computer_use::Controller>()
        .ok_or_else(|| "Computer Use is unavailable.".to_owned())
}

/// Runs the bootstrap state machine once, unless one is already running.
///
/// The return value is part of the retry contract: the bootstrap page must not
/// hide its Retry action when another run still owns the activity.
fn spawn_bootstrap(app: AppHandle, trigger: BootstrapTrigger) -> bool {
    if !app.state::<Shell>().is_bootstrap_ready() {
        return false;
    }
    let activity = app.state::<Shell>().activity.clone();
    if activity
        .compare_exchange(ACTIVITY_IDLE, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return false;
    }
    spawn_owned_bootstrap(app, trigger);
    true
}

/// Reveals the hidden main window on a terminal bootstrap failure ONLY when
/// Desktop started hidden at login and has not yet been revealed. Recovery
/// failures and manual sessions that were closed to the tray stay quiet.
fn should_reveal_on_bootstrap_failure(
    gate: &native_frame::InitialMainWindowGate,
    phase: BootstrapPhase,
    trigger: BootstrapTrigger,
) -> bool {
    phase == BootstrapPhase::Failed
        && !matches!(trigger, BootstrapTrigger::Recovery | BootstrapTrigger::RecoveryReplace)
        && gate.is_background_startup()
}

/// Pause before the `attempt`-th (0-based) escalating replacement recovery:
/// 5 min, 10 min, 20 min, 40 min, capped at 60 min.
fn recovery_replace_delay(attempt: u32) -> Duration {
    let factor = 1_u32.checked_shl(attempt.min(4)).unwrap_or(u32::MAX);
    RECOVERY_REPLACE_INITIAL_DELAY
        .saturating_mul(factor)
        .min(RECOVERY_REPLACE_MAX_DELAY)
}

#[derive(Clone, Copy, Debug)]
struct RecoveryEscalation {
    started_at: std::time::Instant,
    replace_attempts: u32,
}

impl RecoveryEscalation {
    fn new(now: std::time::Instant) -> Self {
        Self {
            started_at: now,
            replace_attempts: 0,
        }
    }

    fn next_replace_deadline(&self, trigger: BootstrapTrigger, failure_now: std::time::Instant) -> std::time::Instant {
        match trigger {
            // Five minutes from when readiness loss started so a 3-minute
            // transient freeze always reattaches passively without replacement,
            // while a permanently hung UI is replaced well under 8 minutes.
            BootstrapTrigger::Recovery => self.started_at + recovery_replace_delay(0),
            // After an escalated replacement itself fails, back off from this
            // failure (`10m -> 20m -> 40m -> 60m` capped) while continuing
            // passive 30s `/ready` polling in between.
            BootstrapTrigger::RecoveryReplace => failure_now + recovery_replace_delay(self.replace_attempts),
            _ => failure_now + recovery_replace_delay(0),
        }
    }

    fn next_attempt(&self) -> Self {
        Self {
            started_at: self.started_at,
            replace_attempts: self.replace_attempts.saturating_add(1),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ReconnectWatcherKind {
    External,
    Recovery,
}

/// Which passive reconnect watcher, if any, should keep polling `/ready` after
/// a terminal bootstrap failure so the shell reattaches by itself once Avibe
/// answers again. User stops, ownership conflicts, and hard configuration/disk
/// refusals return `None`.
fn reconnect_watcher_kind(status: &BootstrapStatus) -> Option<ReconnectWatcherKind> {
    if status.phase != BootstrapPhase::Failed {
        return None;
    }
    match status.notice.code {
        BootstrapNoticeCode::ExternalServiceUnavailable => Some(ReconnectWatcherKind::External),
        BootstrapNoticeCode::ReadyTimeout
        | BootstrapNoticeCode::DatabaseMigrationTimeout
        | BootstrapNoticeCode::LauncherExited
        | BootstrapNoticeCode::RuntimeSpawnFailed
        | BootstrapNoticeCode::RuntimeDiscoveryFailed
        | BootstrapNoticeCode::RuntimeStopFailed => Some(ReconnectWatcherKind::Recovery),
        _ => None,
    }
}

fn finish_failed_bootstrap_and_release_activity(
    activity: &AtomicU8,
    monitor_generation: &AtomicU64,
    will_watch: bool,
    is_exiting: impl Fn() -> bool,
    set_reconnecting: impl FnOnce(bool),
) -> Option<u64> {
    let arm = will_watch && !is_exiting();
    let observed_generation = arm.then(|| monitor_generation.fetch_add(1, Ordering::SeqCst) + 1);
    // Publish reconnect state BEFORE releasing `ACTIVITY_BOOTSTRAP` -> `ACTIVITY_IDLE`
    // so a subsequent user Stop / Quit / Retry cannot run ahead of us and have its
    // clear overwritten by this failed bootstrap task.
    set_reconnecting(arm);
    let released = activity
        .compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst)
        .is_ok();
    if released && !is_exiting() {
        observed_generation
    } else {
        None
    }
}

/// Yields bootstrap ownership to `ACTIVITY_ROLLBACK_WAIT` between rollback
/// rounds so Quit (and session-end stop) can interrupt the wait without letting
/// a second bootstrap, Stop Runtime, or uninstall steal ownership.
#[cfg(any(target_os = "macos", target_os = "windows"))]
async fn pause_between_rollback_rounds(app: &AppHandle, activity: &AtomicU8, wait: Duration) -> bool {
    if is_exiting(app) {
        let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
        return false;
    }
    if activity
        .compare_exchange(
            ACTIVITY_BOOTSTRAP,
            ACTIVITY_ROLLBACK_WAIT,
            Ordering::SeqCst,
            Ordering::SeqCst,
        )
        .is_err()
    {
        return false;
    }
    let deadline = std::time::Instant::now() + wait;
    loop {
        if is_exiting(app) || activity.load(Ordering::SeqCst) != ACTIVITY_ROLLBACK_WAIT {
            let _ = activity.compare_exchange(
                ACTIVITY_ROLLBACK_WAIT,
                ACTIVITY_IDLE,
                Ordering::SeqCst,
                Ordering::SeqCst,
            );
            return false;
        }
        if std::time::Instant::now() >= deadline && !app.state::<Shell>().dialog_pending.load(Ordering::SeqCst) {
            if activity
                .compare_exchange(
                    ACTIVITY_ROLLBACK_WAIT,
                    ACTIVITY_BOOTSTRAP,
                    Ordering::SeqCst,
                    Ordering::SeqCst,
                )
                .is_err()
            {
                return false;
            }
            if app.state::<Shell>().dialog_pending.load(Ordering::SeqCst) {
                let _ = activity.compare_exchange(
                    ACTIVITY_BOOTSTRAP,
                    ACTIVITY_ROLLBACK_WAIT,
                    Ordering::SeqCst,
                    Ordering::SeqCst,
                );
                tokio::time::sleep(Duration::from_millis(250)).await;
                continue;
            }
            break;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    if is_exiting(app) {
        let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
        return false;
    }
    true
}

/// Runs bootstrap after the caller has atomically acquired bootstrap activity.
///
/// Only the app-launch run and the user's Try again may hand over from a
/// predecessor Runtime; every run the shell starts by itself is a recovery.
fn spawn_owned_bootstrap(app: AppHandle, trigger: BootstrapTrigger) {
    spawn_owned_bootstrap_with_recovery(app, trigger, RecoveryEscalation::new(std::time::Instant::now()));
}

fn spawn_owned_bootstrap_with_recovery(
    app: AppHandle,
    trigger: BootstrapTrigger,
    recovery_escalation: RecoveryEscalation,
) {
    let (host, latest, activity, monitor_generation) = {
        let shell = app.state::<Shell>();
        (
            shell.host.clone(),
            shell.latest.clone(),
            shell.activity.clone(),
            shell.monitor_generation.clone(),
        )
    };
    monitor_generation.fetch_add(1, Ordering::SeqCst);

    tauri::async_runtime::spawn(async move {
        let sink = WindowSink {
            app: app.clone(),
            latest,
        };
        #[cfg(any(target_os = "macos", target_os = "windows"))]
        let status = {
            use avibe_runtime_host::bootstrap::PostPauseRetryState;
            use avibe_runtime_host::update_rollback::RollbackDecision as D;
            let (mut collected_pending, mut retried) = (false, false);
            let mut handover_retry: Option<(LoopbackOrigin, BootstrapStatus)> = None;
            loop {
                let status = if let Some((checked_origin, previous_status)) = handover_retry.take() {
                    match host.bootstrap_after_handover_pause(&sink, &checked_origin).await {
                        Some(status) => status,
                        None => {
                            sink.publish(previous_status.clone());
                            break previous_status;
                        }
                    }
                } else {
                    host.bootstrap(&sink, trigger).await
                };
                if status.phase == BootstrapPhase::Ready {
                    break status;
                }
                finish_forward_update_handoff(&app, false).await;
                match updater::handle_launch_failure(&app, &host, trigger, &status).await {
                    D::RolledBack => return,
                    D::NewRuntimeReady => break host.bootstrap(&sink, BootstrapTrigger::Recovery).await,
                    D::WaitPendingLaunch if !collected_pending => {
                        collected_pending = true;
                        if !pause_between_rollback_rounds(&app, &activity, Duration::ZERO).await {
                            return;
                        }
                    }
                    D::RetryBeforeRollback if !retried => {
                        retried = true;
                        collected_pending = false;
                        sink.publish(LoopbackOrigin::parse(&status.origin).map_or_else(
                            |_| BootstrapStatus::preparing(),
                            |o| BootstrapStatus::starting(&o, status.attempt),
                        ));
                        if !pause_between_rollback_rounds(&app, &activity, Duration::from_secs(30)).await {
                            return;
                        }
                        if status.notice.code == BootstrapNoticeCode::RuntimeStopFailed {
                            let parsed_origin = LoopbackOrigin::parse(&status.origin).ok();
                            let home = avibe_runtime_host::current_avibe_home();
                            match host
                                .post_pause_retry_state(parsed_origin.as_ref(), home.as_deref())
                                .await
                            {
                                PostPauseRetryState::Proceed => {
                                    if let Some(checked_origin) = parsed_origin {
                                        // Consume the pending-collection slot for this code-2 retry so a
                                        // slow ordinary receipt failure on helper #2 cannot re-enter
                                        // bootstrap() and spawn a third helper.
                                        collected_pending = true;
                                        handover_retry = Some((checked_origin, status));
                                    } else {
                                        sink.publish(status.clone());
                                        break status;
                                    }
                                }
                                PostPauseRetryState::AdoptReady => {
                                    if let Some(origin) = parsed_origin.as_ref() {
                                        if let Some(ready) = host.adopt_ready_without_launch(&sink, origin).await {
                                            break ready;
                                        }
                                    }
                                    sink.publish(status.clone());
                                    break status;
                                }
                                PostPauseRetryState::Abstain => {
                                    sink.publish(status.clone());
                                    break status;
                                }
                            }
                        }
                    }
                    _ => break status,
                }
            }
        };
        #[cfg(not(any(target_os = "macos", target_os = "windows")))]
        let status = host.bootstrap(&sink, trigger).await;
        finish_forward_update_handoff(&app, status.phase == BootstrapPhase::Ready).await;
        if status.phase == BootstrapPhase::Ready {
            open_workbench(&app, &status, activity);
        } else {
            updater::on_bootstrap_failed(&app);
            let watcher_kind = match reconnect_watcher_kind(&status) {
                Some(ReconnectWatcherKind::Recovery) if host.has_external_adoption() => {
                    Some(ReconnectWatcherKind::External)
                }
                other => other,
            };
            let watcher_origin = match watcher_kind {
                Some(ReconnectWatcherKind::External) => LoopbackOrigin::parse(&status.origin)
                    .ok()
                    .or_else(|| host.last_known_origin()),
                Some(ReconnectWatcherKind::Recovery) => LoopbackOrigin::parse(&status.origin)
                    .ok()
                    .or_else(|| host.last_known_origin()),
                None => None,
            };
            let watcher_target = watcher_kind.zip(watcher_origin);
            let observed_generation = finish_failed_bootstrap_and_release_activity(
                &activity,
                &monitor_generation,
                watcher_target.is_some(),
                || is_exiting(&app),
                |reconnecting| set_shell_reconnecting(&app, reconnecting),
            );
            if let (Some((kind, origin)), Some(observed_generation)) = (watcher_target, observed_generation) {
                match kind {
                    ReconnectWatcherKind::External => {
                        start_external_reconnect_watcher(app.clone(), origin, activity, observed_generation);
                    }
                    ReconnectWatcherKind::Recovery => {
                        let escalate_at = recovery_escalation.next_replace_deadline(trigger, std::time::Instant::now());
                        start_recovery_reconnect_watcher(
                            app.clone(),
                            origin,
                            activity,
                            observed_generation,
                            recovery_escalation,
                            escalate_at,
                        );
                    }
                }
            }
            if app
                .try_state::<native_frame::InitialMainWindowGate>()
                .is_some_and(|gate| should_reveal_on_bootstrap_failure(&gate, status.phase, trigger))
            {
                focus_or_restore_main_window(&app);
            }
        }
        refresh_latest_tray(&app);
    });
}

async fn finish_forward_update_handoff(app: &AppHandle, ready: bool) {
    let handoff = app
        .try_state::<Mutex<Option<avibe_runtime_host::update_drain::UpdateSuccessor>>>()
        .and_then(|state| state.lock().ok()?.take());
    if let Some(handoff) = handoff {
        let _ = tokio::task::spawn_blocking(move || {
            if ready {
                handoff.ready();
            }
            drop(handoff);
        })
        .await;
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ReconnectProbe {
    NotReady,
    Ready,
    Disarm,
}

#[allow(clippy::too_many_arguments)]
async fn run_passive_reconnect_loop<ProbeFn, ProbeFut, ReattachFn, ReattachFut>(
    interval: Duration,
    activity: Arc<AtomicU8>,
    generation: Arc<AtomicU64>,
    observed_generation: u64,
    escalate_at: Option<std::time::Instant>,
    is_exiting: impl Fn() -> bool,
    is_bootstrap_ready: impl Fn() -> bool,
    mut probe: ProbeFn,
    mut on_disarm: impl FnMut(),
    mut reattach: ReattachFn,
    mut on_reattached: impl FnMut(BootstrapStatus, Arc<AtomicU8>),
    mut on_escalate: impl FnMut(Arc<AtomicU8>),
) where
    ProbeFn: FnMut() -> ProbeFut,
    ProbeFut: std::future::Future<Output = ReconnectProbe>,
    ReattachFn: FnMut() -> ReattachFut,
    ReattachFut: std::future::Future<Output = Option<BootstrapStatus>>,
{
    loop {
        tokio::time::sleep(interval).await;
        if is_exiting()
            || activity.load(Ordering::SeqCst) != ACTIVITY_IDLE
            || generation.load(Ordering::SeqCst) != observed_generation
        {
            break;
        }
        match probe().await {
            ReconnectProbe::NotReady => {
                // The clock the pauses above run on, which a test can hold still.
                if escalate_at.is_some_and(|deadline| tokio::time::Instant::now().into_std() >= deadline) {
                    if is_exiting() || generation.load(Ordering::SeqCst) != observed_generation {
                        break;
                    }
                    if !is_bootstrap_ready() {
                        continue;
                    }
                    if activity
                        .compare_exchange(ACTIVITY_IDLE, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
                        .is_err()
                    {
                        break;
                    }
                    if is_exiting() || generation.load(Ordering::SeqCst) != observed_generation {
                        let _ = activity.compare_exchange(
                            ACTIVITY_BOOTSTRAP,
                            ACTIVITY_IDLE,
                            Ordering::SeqCst,
                            Ordering::SeqCst,
                        );
                        break;
                    }
                    on_escalate(activity);
                    break;
                }
                continue;
            }
            ReconnectProbe::Disarm => {
                if generation.load(Ordering::SeqCst) == observed_generation {
                    on_disarm();
                }
                break;
            }
            ReconnectProbe::Ready => {}
        }
        if is_exiting() || generation.load(Ordering::SeqCst) != observed_generation {
            break;
        }
        if !is_bootstrap_ready() {
            continue;
        }
        if activity
            .compare_exchange(ACTIVITY_IDLE, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            break;
        }
        if is_exiting() || generation.load(Ordering::SeqCst) != observed_generation {
            let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
            break;
        }
        if let Some(status) = reattach().await {
            if is_exiting() || generation.load(Ordering::SeqCst) != observed_generation {
                let _ =
                    activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
                break;
            }
            on_reattached(status, activity);
            break;
        }
        let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
    }
}

/// Passively polls `origin` at a slow cadence after a failed bootstrap/recovery
/// so the shell reattaches automatically as soon as Avibe answers `/ready`,
/// without launching a second service or bringing any window to the front.
/// If the service stays unanswered past `escalate_at` (e.g. a permanently hung
/// UI process), escalates once to `BootstrapTrigger::RecoveryReplace` with
/// growing backoff pauses while continuing passive polling between attempts.
fn start_recovery_reconnect_watcher(
    app: AppHandle,
    origin: LoopbackOrigin,
    activity: Arc<AtomicU8>,
    observed_generation: u64,
    recovery_escalation: RecoveryEscalation,
    escalate_at: std::time::Instant,
) {
    let (host, latest, generation) = {
        let shell = app.state::<Shell>();
        (
            shell.host.clone(),
            shell.latest.clone(),
            shell.monitor_generation.clone(),
        )
    };

    tauri::async_runtime::spawn(async move {
        let probe_app = app.clone();
        let probe_host = host.clone();
        let probe_origin = origin.clone();
        let reattach_host = host.clone();
        let reattach_origin = origin.clone();
        let reattach_app = app.clone();
        let reattach_latest = latest.clone();
        let done_app = app.clone();
        let escalate_app = app.clone();
        run_passive_reconnect_loop(
            RECOVERY_RECONNECT_INTERVAL,
            activity,
            generation,
            observed_generation,
            Some(escalate_at),
            || is_exiting(&app),
            || app.state::<Shell>().is_bootstrap_ready(),
            move || {
                retry_pending_shell_connection_sync(&probe_app);
                let host = probe_host.clone();
                let origin = probe_origin.clone();
                async move {
                    if host.is_recovery_origin_ready(&origin).await {
                        ReconnectProbe::Ready
                    } else {
                        ReconnectProbe::NotReady
                    }
                }
            },
            || {},
            move || {
                let host = reattach_host.clone();
                let origin = reattach_origin.clone();
                let sink = WindowSink {
                    app: reattach_app.clone(),
                    latest: reattach_latest.clone(),
                };
                async move { host.reattach_ready(&sink, &origin).await }
            },
            move |status, activity| {
                done_app
                    .state::<Shell>()
                    .diagnostics
                    .record("runtime.reconnect", &[("outcome", "Ready".to_owned())]);
                open_workbench(&done_app, &status, activity);
                refresh_latest_tray(&done_app);
            },
            move |_activity| {
                let next_escalation = recovery_escalation.next_attempt();
                escalate_app.state::<Shell>().diagnostics.record(
                    "runtime.reconnect.escalate",
                    &[("attempt", next_escalation.replace_attempts.to_string())],
                );
                spawn_owned_bootstrap_with_recovery(
                    escalate_app.clone(),
                    BootstrapTrigger::RecoveryReplace,
                    next_escalation,
                );
            },
        )
        .await;
    });
}

/// Passively polls an adopted externally managed Runtime origin at a slow
/// cadence while the `ExternalServiceUnavailable` card stays on screen so
/// running `vibe start` in a terminal reconnects automatically without ever
/// resolving endpoints, preparing a launch, or spawning Desktop's own Runtime.
fn start_external_reconnect_watcher(
    app: AppHandle,
    origin: LoopbackOrigin,
    activity: Arc<AtomicU8>,
    observed_generation: u64,
) {
    let (host, latest, generation) = {
        let shell = app.state::<Shell>();
        (
            shell.host.clone(),
            shell.latest.clone(),
            shell.monitor_generation.clone(),
        )
    };

    tauri::async_runtime::spawn(async move {
        let probe_app = app.clone();
        let probe_host = host.clone();
        let probe_origin = origin.clone();
        let disarm_app = app.clone();
        let reattach_host = host.clone();
        let reattach_origin = origin.clone();
        let reattach_app = app.clone();
        let reattach_latest = latest.clone();
        let done_app = app.clone();
        run_passive_reconnect_loop(
            EXTERNAL_RECONNECT_INTERVAL,
            activity,
            generation,
            observed_generation,
            None,
            || is_exiting(&app),
            || app.state::<Shell>().is_bootstrap_ready(),
            move || {
                retry_pending_shell_connection_sync(&probe_app);
                let host = probe_host.clone();
                let origin = probe_origin.clone();
                async move {
                    if host.is_external_origin_ready(&origin).await {
                        ReconnectProbe::Ready
                    } else if !host.has_external_adoption() {
                        ReconnectProbe::Disarm
                    } else {
                        ReconnectProbe::NotReady
                    }
                }
            },
            move || clear_shell_reconnecting_if_generation(&disarm_app, observed_generation),
            move || {
                let host = reattach_host.clone();
                let origin = reattach_origin.clone();
                let sink = WindowSink {
                    app: reattach_app.clone(),
                    latest: reattach_latest.clone(),
                };
                async move { host.reattach_external(&sink, &origin).await }
            },
            move |status, activity| {
                done_app
                    .state::<Shell>()
                    .diagnostics
                    .record("runtime.reconnect", &[("outcome", "Ready".to_owned())]);
                open_workbench(&done_app, &status, activity);
                refresh_latest_tray(&done_app);
            },
            |_| {},
        )
        .await;
    });
}

#[derive(Debug, PartialEq, Eq)]
enum WorkbenchHandoff {
    Monitor,
    RetryCurrentWindow,
    LostOwnership,
}

/// Promotes a ready bootstrap to monitoring only if the window it navigated is
/// still the current generation. A recreation that happened during the handoff
/// returns ownership to bootstrap so the caller can navigate the replacement.
fn complete_workbench_handoff(
    activity: &AtomicU8,
    window_generation: &AtomicU64,
    observed_generation: u64,
) -> WorkbenchHandoff {
    if activity
        .compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return WorkbenchHandoff::LostOwnership;
    }
    if window_generation.load(Ordering::SeqCst) == observed_generation {
        return WorkbenchHandoff::Monitor;
    }
    if activity
        .compare_exchange(ACTIVITY_MONITOR, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
        .is_ok()
    {
        WorkbenchHandoff::RetryCurrentWindow
    } else {
        WorkbenchHandoff::LostOwnership
    }
}

/// Hands the window to the Workbench. Reached only from a `Ready` status, so the
/// Runtime has already proved both UI and Controller readiness at this origin.
fn open_workbench(app: &AppHandle, ready: &BootstrapStatus, activity: Arc<AtomicU8>) {
    updater::on_bootstrap_ready(app);
    let client_enabled = instance_client::enabled(app);
    let _client_navigation = instance_client::bootstrap_navigation(app);
    if client_enabled && _client_navigation.is_none() {
        if let Ok(origin) = LoopbackOrigin::parse(&ready.origin) {
            if set_active_origin(app, Some(origin.clone())) {
                activity.store(ACTIVITY_MONITOR, Ordering::SeqCst);
                #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
                if let Some(controller) = app.try_state::<computer_use::Controller>() {
                    controller.runtime_ready(origin.clone(), true);
                }
                start_runtime_monitor(app.clone(), origin, activity);
                return;
            }
        }
        set_shell_reconnecting(app, false);
        let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
        return;
    }
    // Validated once more at the point of use: navigation is the one irreversible
    // step, and it must never be reachable with an unvalidated string.
    let Ok(origin) = LoopbackOrigin::parse(&ready.origin) else {
        set_shell_reconnecting(app, false);
        let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
        return;
    };
    let window_generation = app.state::<Shell>().window_generation.clone();
    loop {
        let observed_generation = window_generation.load(Ordering::SeqCst);
        let Some(window) = instance_client::active_webview(app) else {
            set_shell_reconnecting(app, false);
            let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
            if instance_client::active_webview(app).is_some() {
                let _ = spawn_bootstrap(app.clone(), BootstrapTrigger::Recovery);
            }
            return;
        };
        if window_generation.load(Ordering::SeqCst) != observed_generation {
            continue;
        }
        let Some(navigation) =
            app.state::<Mutex<DeepLinks>>().lock().ok().and_then(|mut links| {
                links.bootstrap_navigation_owned(ready, instance_client::presentation_owner(app))
            })
        else {
            set_shell_reconnecting(app, false);
            let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
            return;
        };
        // A recreated window clears the previous navigation grant. Restore the
        // exact ready origin for each generation immediately before navigating
        // that generation's window.
        if !set_active_origin(app, Some(origin.clone())) {
            set_shell_reconnecting(app, false);
            let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
            return;
        }
        if window.navigate(navigation.url().clone()).is_err() {
            if window_generation.load(Ordering::SeqCst) != observed_generation {
                continue;
            }
            let _ = set_active_origin(app, None);
            set_shell_reconnecting(app, false);
            let _ = activity.compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
            WindowSink {
                app: app.clone(),
                latest: app.state::<Shell>().latest.clone(),
            }
            .publish(workbench_navigation_failure_status(ready, &origin));
            return;
        }
        app.state::<Shell>()
            .diagnostics
            .record("runtime.start.navigation", &[("outcome", "success".to_owned())]);
        match complete_workbench_handoff(&activity, &window_generation, observed_generation) {
            WorkbenchHandoff::Monitor => {
                commit_deep_link_navigation(app, &navigation, true, observed_generation);
                apply_pending_deep_link(app);
                #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
                if let Some(controller) = app.try_state::<computer_use::Controller>() {
                    controller.runtime_ready(origin.clone(), true);
                }
                start_runtime_monitor(app.clone(), origin, activity);
                return;
            }
            WorkbenchHandoff::RetryCurrentWindow => continue,
            WorkbenchHandoff::LostOwnership => return,
        }
    }
}

fn workbench_navigation_failure_status(ready: &BootstrapStatus, origin: &LoopbackOrigin) -> BootstrapStatus {
    BootstrapStatus::failed(
        origin,
        ready.attempt,
        BootstrapNotice::new(BootstrapNoticeCode::WorkbenchNavigationFailed),
        true,
    )
}

/// Watches the exact origin that bootstrap proved ready. The caller owns the
/// shell's single monitor activity until this task exits or begins recovery.
///
/// This is also the notification connection's only opener, and it is the rule
/// the whole lifetime hangs off: every caller arrives holding monitor ownership
/// of a navigation that actually happened, and the stop sites give the
/// connection up only where a hand-off away actually happened. Opening it
/// anywhere earlier — before a navigation is known to have succeeded — leaves a
/// live connection behind on every path that then fails.
fn start_runtime_monitor(app: AppHandle, origin: LoopbackOrigin, activity: Arc<AtomicU8>) {
    set_shell_reconnecting(&app, false);
    migration::note_managed_runtime_active(&app);
    notifications::start(&app, origin.clone());
    let host = app.state::<Shell>().host.clone();
    let generation = app.state::<Shell>().monitor_generation.clone();
    let observed_generation = generation.fetch_add(1, Ordering::SeqCst) + 1;

    tauri::async_runtime::spawn(async move {
        let mut readiness_loss = ReadinessLoss::default();

        loop {
            tokio::time::sleep(MONITOR_INTERVAL).await;
            if activity.load(Ordering::SeqCst) != ACTIVITY_MONITOR
                || generation.load(Ordering::SeqCst) != observed_generation
            {
                break;
            }
            retry_pending_shell_connection_sync(&app);
            let ready = host.is_serving(&origin).await;
            // Window recreation or a stop can take over while the probe is
            // pending. The host has already dropped the probe's observation;
            // the superseded monitor must not touch the tray or start a
            // recovery either.
            if activity.load(Ordering::SeqCst) != ACTIVITY_MONITOR
                || generation.load(Ordering::SeqCst) != observed_generation
            {
                break;
            }
            refresh_runtime_tray(
                &app,
                if ready {
                    TrayRuntimeState::Serving(origin.clone())
                } else {
                    TrayRuntimeState::Unreachable
                },
            );
            if readiness_loss.begin_recovery(ready, &host, &activity, &generation, observed_generation) {
                #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
                if let Some(controller) = app.try_state::<computer_use::Controller>() {
                    controller.runtime_lost();
                }
                if recover_after_readiness_loss(
                    || restore_bootstrap_view(&app),
                    || notifications::stop(&app),
                    || {
                        set_shell_reconnecting(&app, true);
                        spawn_owned_bootstrap(app.clone(), BootstrapTrigger::Recovery);
                    },
                    || {
                        activity
                            .compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR, Ordering::SeqCst, Ordering::SeqCst)
                            .is_ok()
                    },
                ) {
                    break;
                }
            } else if ready {
                if let Some(client) = app.try_state::<instance_client::Client>() {
                    client.coordinator.refresh_local().await;
                }
                #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
                if let Some(controller) = app.try_state::<computer_use::Controller>() {
                    controller.runtime_ready(origin.clone(), false);
                }
            }
        }
    });
}

/// Readiness loss has one decision: the notification connection is given up
/// only on the branch where the hand-off back to bootstrap actually happened. A
/// native navigation failure keeps the connection, so the monitor that retains
/// ownership still has one to recover with instead of running mute for the rest
/// of the session. Answers whether the monitor should stop.
fn recover_after_readiness_loss(
    hand_off: impl FnOnce() -> bool,
    stop_notifications: impl FnOnce(),
    spawn_bootstrap: impl FnOnce(),
    retain_ownership: impl FnOnce() -> bool,
) -> bool {
    if hand_off() {
        stop_notifications();
        spawn_bootstrap();
        return true;
    }
    // A transient native navigation failure must not silently abandon
    // recovery. Keep the monitor ownership and try again.
    !retain_ownership()
}

/// Hands the shell back to bootstrap and, only once that succeeded, gives up
/// the notification connection the abandoned origin owned.
fn return_to_bootstrap(app: &AppHandle) -> bool {
    if !restore_bootstrap_view(app) {
        return false;
    }
    notifications::stop(app);
    true
}

/// Navigates the main window to the shell's bootstrap page for live take-over
/// progress, returning `true` ONLY when `window.navigate(bootstrap_url)`
/// actually ran and succeeded (unlike `restore_bootstrap_view`, never returns
/// `true` without navigating when `instance_client` withholds window ownership).
pub(crate) fn return_to_bootstrap_page(app: &AppHandle) -> bool {
    let client_enabled = instance_client::enabled(app);
    let _client_navigation = instance_client::bootstrap_navigation(app);
    if client_enabled && _client_navigation.is_none() {
        return false;
    }
    let (Some(bootstrap_url), latest) = ({
        let shell = app.state::<Shell>();
        (
            shell.bootstrap_url.lock().ok().and_then(|url| url.clone()),
            shell.latest.clone(),
        )
    }) else {
        return false;
    };
    if !is_shell_ui_url(&bootstrap_url) {
        return false;
    }
    let Some(window) = instance_client::active_webview(app) else {
        return false;
    };
    if let Ok(mut latest) = latest.lock() {
        *latest = None;
    }
    if window.navigate(bootstrap_url).is_err() {
        return false;
    }
    let _ = set_active_origin(app, None);
    notifications::stop(app);
    true
}

/// Restores the exact bootstrap URL captured before the first navigation. It is
/// a bundled Tauri page in production and the fixed Vite dev URL in development.
fn restore_bootstrap_view(app: &AppHandle) -> bool {
    let client_enabled = instance_client::enabled(app);
    let _client_navigation = instance_client::bootstrap_navigation(app);
    if client_enabled && _client_navigation.is_none() {
        return set_active_origin(app, None);
    }
    let (Some(bootstrap_url), latest) = ({
        let shell = app.state::<Shell>();
        (
            shell.bootstrap_url.lock().ok().and_then(|url| url.clone()),
            shell.latest.clone(),
        )
    }) else {
        return false;
    };
    if !is_shell_ui_url(&bootstrap_url) {
        return false;
    }
    let Some(window) = instance_client::active_webview(app) else {
        return false;
    };
    if let Ok(mut latest) = latest.lock() {
        *latest = None;
    }
    if window.navigate(bootstrap_url).is_err() {
        return false;
    }
    let _ = set_active_origin(app, None);
    true
}

/// Re-enters endpoint discovery after the Workbench asks to move to a newly
/// configured UI origin. The requested URL itself is never loaded.
fn rediscover_after_runtime_rebind(app: AppHandle, origin: LoopbackOrigin) {
    let activity = app.state::<Shell>().activity.clone();
    if activity
        .compare_exchange(ACTIVITY_MONITOR, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }

    tauri::async_runtime::spawn(async move {
        if return_to_bootstrap(&app) {
            spawn_owned_bootstrap(app, BootstrapTrigger::Recovery);
            return;
        }
        if activity
            .compare_exchange(ACTIVITY_BOOTSTRAP, ACTIVITY_MONITOR, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            start_runtime_monitor(app, origin, activity);
        }
    });
}

/// Returns the shell's window, building it when there is none. Its
/// `tauri.conf.json` entry is `create: false`; startup and client selection share
/// the builder below so every replacement keeps the same native boundaries.
fn ensure_main_window(app: &AppHandle) -> Option<Webview> {
    if app.get_window(MAIN_WINDOW).is_some() {
        return instance_client::active_webview(app);
    }
    build_main_window(app, None, false, None).map(|window| window.as_ref().clone())
}

fn build_main_window(
    app: &AppHandle,
    staging: Option<Url>,
    disposable: bool,
    directory: Option<std::path::PathBuf>,
) -> Option<WebviewWindow> {
    let mut config = app
        .config()
        .app
        .windows
        .iter()
        .find(|config| config.label == MAIN_WINDOW)?
        .clone();
    if staging.is_some() {
        config.url = tauri::WebviewUrl::External("about:blank".parse().ok()?);
        config.visible = false;
    }
    let app_document = app_windows::document(app, MAIN_WINDOW);
    let navigation_document = app_document.clone();
    let navigation_app = app.clone();
    let builder = WebviewWindowBuilder::from_config(app, &config)
        .ok()?
        .incognito(disposable)
        .initialization_script(DESKTOP_SHELL_MARKER)
        .initialization_script(DESKTOP_APP_WINDOWS_MARKER);
    // Only the native owner answers a launch request. A `devUrl` build runs
    // without it, so the page keeps its immediate in-page fallback instead of
    // waiting on a request nothing will answer.
    let builder = if instance_client::enabled(app) {
        builder.initialization_script(app_windows::PROTOCOL_SCRIPT)
    } else {
        builder
    };
    #[cfg(any(windows, target_os = "macos"))]
    let builder = if instance_client::enabled(app) {
        builder
            .initialization_script(instance_downloads::MARKER)
            .initialization_script(pet_occlusion::MARKER)
    } else {
        builder
    };
    let builder = builder
        .initialization_script(pet::DESKTOP_PET_MARKER)
        .initialization_script(pet::DESKTOP_PET_SETTINGS_MARKER)
        .initialization_script(DESKTOP_NOTIFICATIONS_MARKER)
        .initialization_script(show_share::marker())
        .initialization_script(show_entry::marker())
        .initialization_script(app_lock::MARKER)
        .initialization_script(app_lock::VOICE_MARKER)
        .initialization_script(desktop_voice::MARKER)
        .initialization_script(mic_authorization::marker_script())
        .initialization_script(window_return::DESKTOP_FOCUS_MARKER)
        .initialization_script(format!(
            "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', {{ value: {} }});",
            serde_json::to_string(&app.package_info().version.to_string()).expect("version JSON")
        ))
        .on_navigation(move |url| app_windows::navigation_for(&navigation_app, MAIN_WINDOW, &navigation_document, url))
        .on_new_window(|url, _features| handle_new_window_request(url));
    let document_window = instance_client::window_created(app);
    let generation = instance_client::epoch(app);
    let builder = builder.on_page_load(move |webview, payload| {
        app_windows::document_load(
            webview.as_ref(),
            &app_document,
            payload.event() == tauri::webview::PageLoadEvent::Started,
        );
        if payload.event() == tauri::webview::PageLoadEvent::Started {
            desktop_voice::stop_for_webview(webview.app_handle(), webview.label(), "background");
            // The document that opened a Vault sandbox window is gone.
            #[cfg(target_os = "macos")]
            macos_vault_window::opener_navigated(webview.as_ref());
            if let Some(window) = document_window {
                instance_client::document_started(webview.app_handle(), window, payload.url());
            }
        }
        if payload.event() == tauri::webview::PageLoadEvent::Finished {
            if let Some(generation) = generation {
                instance_client::navigation_loaded(webview.app_handle(), webview.label(), generation, payload.url());
            }
        }
    });
    let builder = if let Some(directory) = directory {
        builder.data_directory(directory)
    } else {
        builder
    };
    let builder = if let Some(script) = instance_client::initial_script(app) {
        builder.initialization_script(script)
    } else {
        builder
    };
    // macOS draws the page under a transparent native title bar (`tauri.conf.json`).
    #[cfg(target_os = "macos")]
    let builder = builder.initialization_script(macos_title_bar::inset_script(app.config()));
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    let builder = builder.initialization_script(DESKTOP_COMPUTER_USE_MARKER);
    let window = builder.build().ok()?;
    #[cfg(windows)]
    if instance_downloads::install(window.as_ref()).is_err() {
        let _ = window.destroy();
        return None;
    }
    #[cfg(target_os = "macos")]
    {
        #[cfg(acceptance_web_inspector)]
        macos_web_inspector::enable_workbench(window.as_ref());
        macos_new_context::install(window.as_ref());
        macos_vault_window::install(window.as_ref());
    }
    Some(window)
}

/// A Runtime replacement owns a WebView, never another physical main window.
/// Its native role is assigned by the instance owner only after publication.
#[allow(clippy::too_many_arguments)]
fn build_main_child(
    app: &AppHandle,
    label: &str,
    disposable: bool,
    directory: Option<std::path::PathBuf>,
    generation: u64,
    destination: &Url,
    direct_route: Option<(direct::shell::AtCreation, tokio::sync::oneshot::Sender<bool>)>,
    unsent: Option<String>,
) -> Option<tauri::Webview> {
    let physical = app.get_window(MAIN_WINDOW)?;
    let config = app
        .config()
        .app
        .windows
        .iter()
        .find(|config| config.label == MAIN_WINDOW)?;
    let app_document = app_windows::document(app, label);
    let navigation_document = app_document.clone();
    let navigation_app = app.clone();
    let navigation_label = label.to_owned();
    let mut builder =
        tauri::webview::WebviewBuilder::new(label, tauri::WebviewUrl::External("about:blank".parse().ok()?))
            .incognito(disposable)
            .auto_resize()
            // As `dragDropEnabled: false` for the first document: with Tauri's
            // handler on, no drop reaches the page, a file's or its own.
            .disable_drag_drop_handler()
            .initialization_script(DESKTOP_SHELL_MARKER)
            .initialization_script(DESKTOP_APP_WINDOWS_MARKER)
            .initialization_script(app_windows::PROTOCOL_SCRIPT)
            .initialization_script(pet::DESKTOP_PET_MARKER)
            .initialization_script(pet::DESKTOP_PET_SETTINGS_MARKER)
            .initialization_script(DESKTOP_NOTIFICATIONS_MARKER)
            .initialization_script(show_share::marker())
            .initialization_script(show_entry::marker())
            .initialization_script(app_lock::MARKER)
            .initialization_script(app_lock::VOICE_MARKER)
            .initialization_script(desktop_voice::MARKER)
            .initialization_script(mic_authorization::marker_script())
            .initialization_script(window_return::DESKTOP_FOCUS_MARKER)
            .initialization_script(format!(
        "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', {{ value: {} }});",
        serde_json::to_string(&app.package_info().version.to_string()).ok()?
    ))
            .on_navigation(move |url| {
                app_windows::navigation_for(&navigation_app, &navigation_label, &navigation_document, url)
            })
            .on_new_window(|url, _features| handle_new_window_request(url))
            .on_page_load(move |view, payload| {
                app_windows::document_load(
                    &view,
                    &app_document,
                    payload.event() == tauri::webview::PageLoadEvent::Started,
                );
                if payload.event() == tauri::webview::PageLoadEvent::Started {
                    desktop_voice::stop_for_webview(view.app_handle(), view.label(), "background");
                    // The document that opened a Vault sandbox window is gone.
                    #[cfg(target_os = "macos")]
                    macos_vault_window::opener_navigated(&view);
                    instance_client::runtime_document_started(view.app_handle(), view.label(), payload.url());
                } else {
                    instance_client::navigation_loaded(view.app_handle(), view.label(), generation, payload.url());
                }
            });
    if let Some(unsent) = unsent {
        builder = builder.initialization_script(unsent);
    }
    if let Some(directory) = directory {
        builder = builder.data_directory(directory);
    }
    if let Some(proxy) = &config.proxy_url {
        builder = builder.proxy_url(proxy.clone());
    }
    // Another computer's instance on Windows asks for no notifications
    // permission, so its page never registers a push worker.
    if disposable && cfg!(windows) {
        builder = builder.on_permission_request(|_, kind| direct::shell::remote_instance_permission(kind));
    }
    if let Some(arguments) = direct_route.as_ref().and_then(|(route, _)| route.arguments.as_deref()) {
        builder = builder.additional_browser_args(arguments);
    }
    // Its page is told this window's path, and may ask for a hand-over.
    if disposable {
        if let Some(script) = direct::shell::page_script(app, label, destination) {
            builder = builder.initialization_script(script);
        }
    }
    if let Some(script) = instance_client::initial_script(app) {
        builder = builder.initialization_script(script);
    }
    #[cfg(target_os = "macos")]
    {
        builder = builder.initialization_script(macos_title_bar::inset_script(app.config()));
    }
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    {
        builder = builder.initialization_script(DESKTOP_COMPUTER_USE_MARKER);
    }
    #[cfg(any(windows, target_os = "macos"))]
    {
        builder = builder
            .initialization_script(instance_downloads::MARKER)
            .initialization_script(pet_occlusion::MARKER);
    }
    let size = physical
        .inner_size()
        .ok()?
        .to_logical::<f64>(physical.scale_factor().ok()?);
    let view = physical
        .add_child(builder, tauri::LogicalPosition::new(0., 0.), size)
        .ok()?;
    let _ = view.hide();
    #[cfg(windows)]
    if instance_downloads::install(&view).is_err() {
        let _ = view.close();
        return None;
    }
    if let Some((route, ack)) = direct_route {
        direct::shell::window_created(app, label, route, ack);
    }
    #[cfg(target_os = "macos")]
    {
        // Another computer's page draws the same drag strip from its own origin.
        if disposable {
            macos_title_bar::grant_remote_drag(app, label, destination);
            desktop_voice::grant_remote_voice(app, label, destination);
        }
        #[cfg(acceptance_web_inspector)]
        macos_web_inspector::enable_workbench(&view);
        macos_new_context::install(&view);
        // wry keeps Command chords from a child's page; Undo and Redo hand
        // it theirs.
        macos_edit_history::adopt(&view);
        // A Workbench in a replacement web view opens the Vault sandbox's
        // window as the first one does.
        macos_vault_window::install(&view);
    }
    Some(view)
}

fn start_bootstrap_when_shell_url_ready(
    app: AppHandle,
    window: Webview,
    #[cfg(feature = "bundled-runtime")] bootstrap_log: BootstrapLog,
) {
    tauri::async_runtime::spawn_blocking(move || {
        let result = wait_for_shell_ui_url(|| window.url().map_err(|error| error.to_string()), SHELL_UI_URL_TIMEOUT);
        match result {
            Ok(bootstrap_url) => {
                if !app.state::<Shell>().set_bootstrap_url(bootstrap_url) {
                    eprintln!("the Avibe desktop shell could not store its bundled bootstrap URL");
                    exit_shell_with_code(&app, 101);
                    return;
                }
                updater::check(app.clone(), false);
                if app
                    .state::<Shell>()
                    .activity
                    .compare_exchange(ACTIVITY_IDLE, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
                    .is_ok()
                {
                    tauri::async_runtime::spawn(async move {
                        match migration::recover_pending_journals_on_startup(&app).await {
                            migration::StartupRecoveryResult::Unrecovered(code) => {
                                publish_bootstrap_status(&app, BootstrapStatus::takeover_unrecovered(code));
                                let _ = app.state::<Shell>().activity.compare_exchange(
                                    ACTIVITY_BOOTSTRAP,
                                    ACTIVITY_IDLE,
                                    Ordering::SeqCst,
                                    Ordering::SeqCst,
                                );
                                refresh_latest_tray(&app);
                                if app
                                    .try_state::<native_frame::InitialMainWindowGate>()
                                    .is_some_and(|gate| gate.is_background_startup())
                                {
                                    focus_or_restore_main_window(&app);
                                }
                            }
                            migration::StartupRecoveryResult::NonePending
                            | migration::StartupRecoveryResult::Recovered => {
                                let trigger = BootstrapTrigger::Launch;
                                spawn_owned_bootstrap(app, trigger);
                            }
                        }
                    });
                }
            }
            Err(error) => {
                #[cfg(feature = "bundled-runtime")]
                bootstrap_log.record("shell.bootstrap_url", &[("error", error.to_string())]);
                eprintln!("{error}");
                exit_shell_with_code(&app, 101);
            }
        }
    });
}

/// Tells the Workbench, before any of its scripts run, that it is rendered by
/// this shell rather than a browser tab or a PWA: it hides what the shell cannot
/// do (a pre-opened `about:blank` tab never exists here). Top-level document only;
/// WebView2 runs initialization scripts in subframes too, hence the frame check.
const DESKTOP_SHELL_MARKER: &str =
    "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { value: true });";

/// Tells the Workbench that the shell exposes the native desktop notification
/// preference commands. Older shells keep the menu-bar hint without rendering
/// a switch that cannot persist.
const DESKTOP_NOTIFICATIONS_MARKER: &str =
    "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_NOTIFICATIONS__', { value: true });";

/// Tells the Workbench that this shell can create standalone native app windows.
/// App windows deliberately do not receive this marker or any shell command
/// capability; only the main Workbench may start another native window.
const DESKTOP_APP_WINDOWS_MARKER: &str =
    "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_DESKTOP_APP_WINDOWS__', { value: true });";

/// Tells the Workbench that this shell answers the Computer Use guide's
/// actions (`computer_use_enable`, `computer_use_open_permission`). The separate
/// disable marker is present only when `computer_use_disable` is implemented.
/// Read by `ui/src/lib/desktopShell.ts`; older shells never advertise Off.
#[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
const DESKTOP_COMPUTER_USE_MARKER: &str =
    "if (window.self === window.top) { Object.defineProperty(window, '__AVIBE_DESKTOP_COMPUTER_USE__', { value: true }); Object.defineProperty(window, '__AVIBE_DESKTOP_COMPUTER_USE_DISABLE__', { value: true }); }";

/// What happens to a browsing context the page asks for.
#[derive(Debug, PartialEq, Eq)]
enum NewWindowDecision {
    OpenInSystemBrowser,
    Deny,
}

/// A web destination the page wanted in a new context (a `target="_blank"` link
/// or `window.open(url)`) is read in the user's own browser. Anything else,
/// `about:blank` included, has no destination the shell can hand over and is
/// dropped, which is also what the platform does when no handler is registered.
fn new_window_decision(url: &Url) -> NewWindowDecision {
    match url.scheme() {
        "http" | "https" => NewWindowDecision::OpenInSystemBrowser,
        _ => NewWindowDecision::Deny,
    }
}

/// wry never builds the page a second webview. On macOS a returned webview must
/// share the opener's `WKWebViewConfiguration`, and wry registers each webview's
/// init scripts and IPC handler on that shared content controller: every such
/// window would add a copy of the scripts to this one and, when dropped, remove
/// this window's IPC handler, leaving the bootstrap page unable to reach the
/// shell. The one window the shell does open, the Vault sandbox's on macOS, is
/// built by `macos_vault_window` before a request reaches this handler.
pub(crate) fn handle_new_window_request(url: Url) -> tauri::webview::NewWindowResponse<tauri::Wry> {
    if new_window_decision(&url) == NewWindowDecision::OpenInSystemBrowser {
        // Off the main thread: this runs inside the webview's own delegate callback.
        tauri::async_runtime::spawn_blocking(move || {
            if tauri_plugin_opener::open_url(url.as_str(), None::<&str>).is_err() {
                eprintln!("failed to open a Workbench link in the system browser");
            }
        });
    }
    tauri::webview::NewWindowResponse::Deny
}

/// Transfers a recreated window from an idle or stale monitor owner to a fresh
/// bootstrap run. An already-running bootstrap will publish into the new page.
fn claim_recreated_window_bootstrap(activity: &AtomicU8) -> bool {
    loop {
        let current = activity.load(Ordering::SeqCst);
        match current {
            ACTIVITY_BOOTSTRAP => return false,
            ACTIVITY_IDLE | ACTIVITY_MONITOR => {
                if activity
                    .compare_exchange(current, ACTIVITY_BOOTSTRAP, Ordering::SeqCst, Ordering::SeqCst)
                    .is_ok()
                {
                    return true;
                }
            }
            _ => return false,
        }
    }
}

/// Brings the existing window forward, or recreates it and re-enters bootstrap.
pub(crate) fn focus_or_restore_main_window(app: &AppHandle) {
    if app_lock::defer(app, focus_or_restore_main_window) {
        return;
    }
    focus_or_restore_main_window_unlocked(app);
}

fn focus_or_restore_main_window_unlocked(app: &AppHandle) {
    if let Some(gate) = app.try_state::<native_frame::InitialMainWindowGate>() {
        gate.mark_revealed();
    }
    let created = app.get_window(MAIN_WINDOW).is_none();
    let Some(window) = ensure_main_window(app) else {
        return;
    };
    // Show and focus what is on screen, not the message receiver: a shown
    // account page that is reloading still covers the Workbench.
    let window = instance_client::displayed_webview(app).unwrap_or(window);
    let _ = window.window().unminimize();
    let _ = native_frame::clamp(&window.window());
    let _ = window.window().show();
    let _ = window.show();
    let _ = window.set_focus();
    let stopped = app
        .state::<Shell>()
        .latest
        .lock()
        .ok()
        .and_then(|latest| latest.clone())
        .filter(|status| {
            matches!(
                status.notice.code,
                BootstrapNoticeCode::RuntimeStopped
                    | BootstrapNoticeCode::RuntimeOwnershipLost
                    | BootstrapNoticeCode::RuntimeStopFailed
            )
        });
    if let Some(status) = stopped {
        if window.url().is_ok_and(|url| !is_shell_ui_url(&url)) {
            let _ = return_to_bootstrap(app);
        }
        WindowSink {
            app: app.clone(),
            latest: app.state::<Shell>().latest.clone(),
        }
        .publish(status);
        return;
    }
    if created {
        let (activity, latest, window_generation) = {
            let shell = app.state::<Shell>();
            (
                shell.activity.clone(),
                shell.latest.clone(),
                shell.window_generation.clone(),
            )
        };
        // Increment before inspecting activity. A bootstrap-to-monitor handoff
        // that races this recreation will observe the generation change and
        // navigate this replacement window before it starts monitoring.
        window_generation.fetch_add(1, Ordering::SeqCst);
        let _ = set_active_origin(app, None);
        if claim_recreated_window_bootstrap(&activity) {
            if let Ok(mut latest) = latest.lock() {
                *latest = None;
            }
            spawn_owned_bootstrap(app.clone(), BootstrapTrigger::Recovery);
        }
    }
}

fn main_document_finished(webview: &tauri::Webview) {
    // The native frame is independent of the Runtime UI version;
    // older adopted Workbench pages must not restore a title bar.
    #[cfg(target_os = "macos")]
    macos_title_bar::sync(webview);
    instance_client::page_loaded(webview.app_handle());
    #[cfg(any(windows, target_os = "macos"))]
    pet_occlusion::changed(webview.app_handle());
    if instance_client::enabled(webview.app_handle())
        && !webview
            .url()
            .is_ok_and(|url| instance_client::caller_can_present(webview.app_handle(), webview.label(), &url))
    {
        return;
    }
    apply_pending_deep_link(webview.app_handle());
    // Document completion is not update-panel readiness. VersionBadge reports
    // readiness after its listener and updater state are both available.
    // Preserve the existing guarded account/remote route, whose native owner
    // handles its own admission; never replay into a loading local Workbench.
    if instance_client::active_webview(webview.app_handle()).is_some_and(|window| !pet::is_workbench(&window)) {
        let _ = present_pending_desktop_updates(webview.app_handle());
    }
    // Settings become available the moment a Workbench is on
    // screen, not at the monitor's first tick. The shared
    // rule still decides, so a bootstrap page enables nothing.
    refresh_native_controls(webview.app_handle(), None);
}

#[cfg(target_os = "macos")]
fn startup_arguments(mut arguments: Vec<String>, resume: bool) -> Vec<String> {
    // The parser consumes the first valid explicit link; setup resume is only a fallback.
    if resume {
        arguments.push(COMPUTER_USE_SETUP_DEEP_LINK.to_owned());
    }
    arguments
}

fn receive_startup_arguments(app: &AppHandle, arguments: Vec<String>) {
    let pending = arguments.clone();
    let has_link = arguments.iter().any(|a| {
        a == updater::OPEN_URL
            || avibe_runtime_host::deep_link::parse_deep_link(a).is_some()
            || avibe_runtime_host::show_entry::parse_link(a).is_some()
    });
    if !has_link || !app_lock::queue_if_locked(app, move |app| receive_native_deep_link(app, pending)) {
        if arguments.iter().any(|a| a == updater::OPEN_URL) {
            request_desktop_updates(app);
        }
        let arguments = arguments
            .into_iter()
            .filter(|a| !show_entry::receive(app, a))
            .collect::<Vec<_>>();
        if let Ok(mut links) = app.state::<Mutex<DeepLinks>>().lock() {
            links.receive(arguments.into_iter().filter(|a| a != updater::OPEN_URL));
        }
    }
}

fn receive_native_deep_link(app: &AppHandle, arguments: impl IntoIterator<Item = impl AsRef<str>>) {
    let arguments: Vec<String> = arguments.into_iter().map(|a| a.as_ref().to_owned()).collect();
    let Some(arguments) = login_launch::single_instance_forward_args(arguments) else {
        return;
    };
    let deferred = arguments.clone();
    let kind = if arguments.iter().any(|argument| {
        argument == updater::OPEN_URL
            || avibe_runtime_host::deep_link::parse_deep_link(argument).is_some()
            || avibe_runtime_host::show_entry::parse_link(argument).is_some()
    }) {
        app_lock::EntryKind::Navigation
    } else {
        app_lock::EntryKind::Action
    };
    if app_lock::defer_kind(app, kind, move |app| receive_native_deep_link(app, deferred)) {
        return;
    }
    // Result pages only restore the existing account surface; they cannot navigate it.
    if arguments.iter().all(|argument| argument == "avibe://open") && !arguments.is_empty() {
        if let Some(gate) = app.try_state::<native_frame::InitialMainWindowGate>() {
            gate.mark_revealed();
        }
        if app.try_state::<Shell>().is_some() {
            focus_or_restore_main_window(app);
        }
        return;
    }
    let mut updates_requested = false;
    let mut workbench_arguments = Vec::new();
    // Only launcher activations that brought their Show window forward: the
    // main window must not flash in front of it.
    let mut focused_only = !arguments.is_empty();
    for argument in arguments {
        let argument: &str = argument.as_ref();
        if show_entry::focus(app, argument) {
            continue;
        }
        focused_only = false;
        if show_entry::receive(app, argument) {
            continue;
        } else if argument == updater::OPEN_URL {
            updates_requested = true;
        } else {
            if avibe_runtime_host::deep_link::parse_deep_link(argument).is_some() {
                show_entry::clear(app);
            }
            workbench_arguments.push(argument.to_owned());
        }
    }
    if focused_only {
        return;
    }
    if updates_requested {
        request_desktop_updates(app);
    }
    if let Ok(mut links) = app.state::<Mutex<DeepLinks>>().lock() {
        links.receive_owned(workbench_arguments, instance_client::presentation_owner(app));
    }
    if let Some(gate) = app.try_state::<native_frame::InitialMainWindowGate>() {
        gate.mark_revealed();
    }
    if app.try_state::<Shell>().is_none() {
        return;
    }
    focus_or_restore_main_window(app);
    if updates_requested {
        let _ = present_pending_desktop_updates(app);
    }
    apply_pending_deep_link(app);
}

fn apply_pending_deep_link(app: &AppHandle) {
    // NativeView completion can arrive from an async worker. Serialize its
    // navigation/consumption with actual receive and Finished event delivery.
    let handle = app.clone();
    let _ = app.run_on_main_thread(move || apply_pending_deep_link_on_main(&handle));
}

fn apply_pending_deep_link_on_main(app: &AppHandle) {
    if app_lock::is_locked(app) {
        return;
    }
    show_entry::wake(app);
    if !app.try_state::<Mutex<DeepLinks>>().is_some_and(|links| {
        links
            .lock()
            .is_ok_and(|links| links.pending_for_owner(instance_client::presentation_owner(app)))
    }) || instance_client::presentation_busy(app)
    {
        return;
    }
    if !instance_client::foreground_local(app) {
        instance_client::return_local_for_link(app);
        return;
    }
    let _client_navigation = instance_client::bootstrap_navigation(app);
    if instance_client::enabled(app) && _client_navigation.is_none() {
        return;
    }
    let Some(shell) = app.try_state::<Shell>() else {
        return;
    };
    if shell.activity.load(Ordering::SeqCst) != ACTIVITY_MONITOR {
        return;
    }
    let observed_generation = shell.window_generation.load(Ordering::SeqCst);
    let Some(window) = instance_client::active_webview(app) else {
        return;
    };
    let Some(origin) = shell.active_origin.lock().ok().and_then(|origin| origin.clone()) else {
        return;
    };
    let Ok(current_url) = window.url() else {
        return;
    };
    let navigation = app
        .state::<Mutex<DeepLinks>>()
        .lock()
        .ok()
        .and_then(|links| links.workbench_navigation(&origin, &current_url));
    if let Some(navigation) = navigation {
        if shell.window_generation.load(Ordering::SeqCst) != observed_generation {
            return;
        }
        if let Some(session) = navigation.show_session().map(str::to_owned) {
            if !app
                .state::<Mutex<DeepLinks>>()
                .lock()
                .is_ok_and(|mut links| links.claim_app_launch(&navigation))
            {
                return;
            }
            // Release the A5 serializer before joining the App owner's launch
            // serializer. The owner captures this exact Runtime document now.
            drop(_client_navigation);
            let Some(launch) = app_windows::prepare_show(&window, &session, navigation.clone()) else {
                // This document cannot launch now; the next page load retries.
                release_show_delivery(app, &navigation);
                return;
            };
            let app = app.clone();
            tauri::async_runtime::spawn(async move {
                let current = app.state::<Mutex<DeepLinks>>().lock().is_ok_and(|links| {
                    links.owns_app_launch(&navigation)
                        && links.pending_for_owner(instance_client::presentation_owner(&app))
                });
                if !current {
                    return;
                }
                if app_windows::open_show(launch).await == app_windows::Status::Stale {
                    // The Workbench document changed under the launch (a reload
                    // does not advance the window generation). Nothing opened
                    // and nothing was deposited, so the link stays pending for
                    // the replacement document instead of being consumed.
                    release_show_delivery(&app, &navigation);
                } else {
                    commit_deep_link_navigation(&app, &navigation, true, observed_generation);
                }
                // A successor may have arrived while fallback deposit held A5.
                // Its receipt stays pending until this delivery releases all
                // guards and commits only its own Arc.
                apply_pending_deep_link(&app);
            });
        } else {
            let succeeded = window.navigate(navigation.url().clone()).is_ok();
            commit_deep_link_navigation(app, &navigation, succeeded, observed_generation);
        }
    }
}

fn release_show_delivery(app: &AppHandle, navigation: &DeepLinkNavigation) {
    if let Ok(mut links) = app.state::<Mutex<DeepLinks>>().lock() {
        links.release_app_launch(navigation);
    }
}

fn commit_deep_link_navigation(
    app: &AppHandle,
    navigation: &DeepLinkNavigation,
    navigation_succeeded: bool,
    issuing_generation: u64,
) {
    let shell = app.state::<Shell>();
    if let Ok(mut links) = app.state::<Mutex<DeepLinks>>().lock() {
        if !links.pending_for_owner(instance_client::presentation_owner(app)) {
            return;
        }
        links.commit_navigation(
            navigation,
            navigation_succeeded,
            issuing_generation,
            shell.window_generation.load(Ordering::SeqCst),
        );
    }
}

/// Quit, shared by the tray and the application menu. It carries the
/// platform's Quit chord, so every Quit the menus offer asks about the Runtime.
fn quit_menu_item<R: Runtime>(app: &AppHandle<R>, label: &str) -> tauri::Result<MenuItem<R>> {
    MenuItem::with_id(app, QUIT_MENU_ID, label, true, Some("CmdOrCtrl+Q"))
}

/// Stop and Quit, from any menu or chord, run the Runtime lifecycle flow.
/// `Some(true)` quits.
fn runtime_lifecycle_request(id: &str) -> Option<bool> {
    match id {
        STOP_MENU_ID => Some(false),
        QUIT_MENU_ID => Some(true),
        _ => None,
    }
}

fn application_menu<R: Runtime>(app: &AppHandle<R>, quit: &MenuItem<R>) -> tauri::Result<Menu<R>> {
    let menu = Menu::default(app)?;
    let first_submenu = menu.items()?.into_iter().find_map(|item| match item {
        MenuItemKind::Submenu(submenu) => Some(submenu),
        _ => None,
    });
    if let Some(submenu) = first_submenu {
        // `Menu::default` ends this submenu (the macOS app menu, or File) with
        // a predefined Quit that ends the process without `ExitRequested`, so
        // it would leave this app's Runtime running. `quit` takes its place.
        let predefined_quit = PredefinedMenuItem::quit(app, None)?.text()?;
        for item in submenu.items()? {
            if let MenuItemKind::Predefined(predefined) = &item {
                if predefined.text()? == predefined_quit {
                    submenu.remove(predefined)?;
                }
            }
        }
        #[cfg(feature = "bundled-runtime")]
        {
            let catalog = native_uninstall_catalog();
            let separator = PredefinedMenuItem::separator(app)?;
            let uninstall = MenuItem::with_id(app, UNINSTALL_MENU_ID, catalog.menu_label, true, None::<&str>)?;
            submenu.append_items(&[&separator, &uninstall])?;
        }
        submenu.append(quit)?;
    }
    #[cfg(target_os = "macos")]
    macos_edit_history::replace_items(app, &menu)?;
    Ok(menu)
}

#[cfg(feature = "bundled-runtime")]
fn claim_runtime_removal(activity: &AtomicU8) -> bool {
    loop {
        let current = activity.load(Ordering::SeqCst);
        match current {
            ACTIVITY_IDLE | ACTIVITY_MONITOR => {
                if activity
                    .compare_exchange(current, ACTIVITY_UNINSTALL, Ordering::SeqCst, Ordering::SeqCst)
                    .is_ok()
                {
                    return true;
                }
            }
            ACTIVITY_BOOTSTRAP | ACTIVITY_UNINSTALL => return false,
            _ => return false,
        }
    }
}

#[cfg(feature = "bundled-runtime")]
fn recover_after_runtime_removal_failure(app: &AppHandle, activity: Arc<AtomicU8>) {
    let _ = activity.compare_exchange(ACTIVITY_UNINSTALL, ACTIVITY_IDLE, Ordering::SeqCst, Ordering::SeqCst);
    if return_to_bootstrap(app) {
        let _ = spawn_bootstrap(app.clone(), BootstrapTrigger::Recovery);
    }
}

#[cfg(feature = "bundled-runtime")]
fn report_runtime_removal_failure(
    app: &AppHandle,
    activity: Arc<AtomicU8>,
    catalog: &NativeUninstallCatalog,
    failure: UninstallFailure,
) {
    recover_after_runtime_removal_failure(app, activity);
    let (title, message, kind) = match failure {
        // The user chose to keep the files; there is nothing to report.
        UninstallFailure::Declined => return,
        UninstallFailure::Blocked => (
            &catalog.blocked_title,
            &catalog.blocked_message,
            MessageDialogKind::Warning,
        ),
        UninstallFailure::Failed => (
            &catalog.failure_title,
            &catalog.failure_message,
            MessageDialogKind::Error,
        ),
    };
    app.dialog()
        .message(message.clone())
        .title(title.clone())
        .kind(kind)
        .show(|_| {});
}

/// Why a confirmed uninstall kept the installation.
#[cfg(feature = "bundled-runtime")]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum UninstallFailure {
    /// Something still running may use the files, so every file was kept.
    Blocked,
    /// Removal failed or could not begin. Part of the files may remain.
    Failed,
    /// The user kept the files rather than delete them unverified.
    Declined,
}

/// Removes this app's private Runtime for a confirmed uninstall.
///
/// When the Runtime's own CLI cannot run to prove its installs stopped, and
/// nothing is seen running, only the user's explicit choice deletes the files
/// anyway. Every other outcome that keeps the files has no override.
#[cfg(feature = "bundled-runtime")]
async fn remove_private_runtime_with_consent<Consent>(
    host: &RuntimeHost,
    origin: Option<&LoopbackOrigin>,
    confirm_unverified: impl FnOnce() -> Consent,
) -> Result<(), UninstallFailure>
where
    Consent: std::future::Future<Output = bool>,
{
    let outcome = match host.remove_private_runtime(origin).await {
        RemovalOutcome::Unverified => {
            if !confirm_unverified().await {
                return Err(UninstallFailure::Declined);
            }
            host.remove_unverified_private_runtime(origin).await
        }
        outcome => outcome,
    };
    match outcome {
        RemovalOutcome::Removed | RemovalOutcome::NotPrivate => Ok(()),
        RemovalOutcome::Kept => Err(UninstallFailure::Blocked),
        RemovalOutcome::Unverified | RemovalOutcome::Failed => Err(UninstallFailure::Failed),
    }
}

/// Asks whether to delete the private files although nothing proved that the
/// Runtime's installs have stopped. Dismissing the dialog keeps them.
#[cfg(feature = "bundled-runtime")]
async fn confirm_unverified_removal(app: AppHandle, catalog: NativeUninstallCatalog) -> bool {
    tauri::async_runtime::spawn_blocking(move || {
        app.dialog()
            .message(catalog.unverified_message)
            .title(catalog.unverified_title)
            .kind(MessageDialogKind::Warning)
            .buttons(MessageDialogButtons::OkCancelCustom(
                catalog.unverified_delete,
                catalog.unverified_keep,
            ))
            .blocking_show()
    })
    .await
    .unwrap_or(false)
}

/// The confirmed uninstall's one decision: an opt-in login registration is
/// cleared before the private Runtime is deleted, so the OS never keeps
/// launching an application the user just removed. Failing to inspect or to
/// clear that registration is an uninstall failure — the Runtime stays and the
/// caller reports it — rather than a silently stale entry. Clearing it is also
/// undone when the removal it authorized does not happen: the application is
/// still installed, so it must keep launching the way the user configured it.
/// That restore goes through Start at Login's one write policy; when it fails,
/// the outcome says so and both failures are reported, never an uninstall that
/// quietly finished with the registration gone.
#[cfg(feature = "bundled-runtime")]
async fn remove_runtime_after_login_cleanup<Removal>(
    login_enabled: Result<bool, String>,
    disable_login: impl FnOnce() -> Result<(), String>,
    remove_runtime: impl FnOnce() -> Removal,
    restore_login: impl FnOnce() -> bool,
    report_failure: impl FnOnce(UninstallFailure),
) -> UninstallOutcome
where
    Removal: std::future::Future<Output = Result<(), UninstallFailure>>,
{
    let cleared = match login_enabled {
        Ok(true) => disable_login().map(|()| true),
        Ok(false) => Ok(false),
        Err(error) => Err(error),
    };
    let Ok(cleared) = cleared else {
        report_failure(UninstallFailure::Failed);
        return UninstallOutcome::Kept;
    };
    let Err(failure) = remove_runtime().await else {
        return UninstallOutcome::Removed;
    };
    let outcome = if cleared && !restore_login() {
        UninstallOutcome::KeptWithoutLogin
    } else {
        UninstallOutcome::Kept
    };
    report_failure(failure);
    outcome
}

/// How a confirmed uninstall ended. Only `Removed` reached the success dialog
/// and the shell exit; the other two left the installation in place and
/// reported why, unless the user chose to keep the files.
#[cfg(feature = "bundled-runtime")]
#[derive(Debug, PartialEq, Eq)]
enum UninstallOutcome {
    Removed,
    Kept,
    /// The login registration this uninstall cleared could not be put back.
    KeptWithoutLogin,
}

#[cfg(feature = "bundled-runtime")]
fn request_private_runtime_removal(app: AppHandle) {
    if app.state::<Shell>().dialog_pending.swap(true, Ordering::SeqCst) {
        return;
    }
    let catalog = native_uninstall_catalog();
    let confirmation_app = app.clone();
    app.dialog()
        .message(catalog.confirm_message.clone())
        .title(catalog.confirm_title.clone())
        .kind(MessageDialogKind::Warning)
        .buttons(MessageDialogButtons::OkCancelCustom(
            catalog.confirm_action.clone(),
            catalog.cancel_action.clone(),
        ))
        .show(move |confirmed| {
            confirmation_app
                .state::<Shell>()
                .dialog_pending
                .store(false, Ordering::SeqCst);
            if !confirmed {
                return;
            }
            let (host, activity, monitor_generation, active_origin) = {
                let shell = confirmation_app.state::<Shell>();
                (
                    shell.host.clone(),
                    shell.activity.clone(),
                    shell.monitor_generation.clone(),
                    shell.active_origin.lock().ok().and_then(|origin| origin.clone()),
                )
            };
            if !claim_removal_and_cancel_reconnect(&activity, &monitor_generation, || {
                set_shell_reconnecting(&confirmation_app, false);
            }) {
                confirmation_app
                    .dialog()
                    .message(catalog.busy_message.clone())
                    .title(catalog.busy_title.clone())
                    .kind(MessageDialogKind::Info)
                    .show(|_| {});
                return;
            }

            let removal_catalog = catalog.clone();
            let login_app = confirmation_app.clone();
            let restore_app = confirmation_app.clone();
            let failure_app = confirmation_app.clone();
            tauri::async_runtime::spawn(async move {
                remove_runtime_after_login_cleanup(
                    login_app.autolaunch().is_enabled().map_err(|error| error.to_string()),
                    || login_app.autolaunch().disable().map_err(|error| error.to_string()),
                    || async move {
                        notifications::stop(&confirmation_app);
                        let consent_app = confirmation_app.clone();
                        let consent_catalog = removal_catalog.clone();
                        remove_private_runtime_with_consent(&host, active_origin.as_ref(), || {
                            confirm_unverified_removal(consent_app, consent_catalog)
                        })
                        .await?;
                        let exit_app = confirmation_app.clone();
                        confirmation_app
                            .dialog()
                            .message(removal_catalog.success_message.clone())
                            .title(removal_catalog.success_title.clone())
                            .kind(MessageDialogKind::Info)
                            .show(move |_| exit_shell(&exit_app));
                        Ok(())
                    },
                    || set_start_at_login(&restore_app, Ok(true)),
                    |failure| report_runtime_removal_failure(&failure_app, activity, &catalog, failure),
                )
                .await;
            });
        });
}

// Reconcile system-toggled checkmarks from effective state without executing a command.
fn render_saved_checkmarks(app: &AppHandle) {
    direct::shell::restore_deferred_menu(app);
    if let Some(menus) = app.try_state::<NativeMenus>() {
        #[cfg(all(target_os = "macos", feature = "app-lock-e2e"))]
        let login = app
            .try_state::<checkmark_peer::Login>()
            .map(|state| state.0)
            .unwrap_or_else(|| {
                login_launch::effective_start_at_login(
                    &app.package_info().name,
                    app.autolaunch().is_enabled().unwrap_or(false),
                )
            });
        #[cfg(not(all(target_os = "macos", feature = "app-lock-e2e")))]
        let login = login_launch::effective_start_at_login(
            &app.package_info().name,
            app.autolaunch().is_enabled().unwrap_or(false),
        );
        let _ = menus.login.set_checked(login);
        if let Some(notifications) = app.try_state::<notifications::Notifications>() {
            notifications::sync_native_menu(app, notifications.enabled());
        }
    }
    #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
    refresh_computer_use_control(app);
    pet::refresh_menu(app);
    updater::refresh_channel_menu(app);
}

#[cfg(all(target_os = "macos", feature = "app-lock-e2e"))]
#[path = "../tests/app_lock/checkmarks.rs"]
mod checkmark_peer;

fn handle_menu(app: &AppHandle, id: &str) {
    // An edit command acts on the keyboard holder of the moment and is never
    // kept for later. While the app is locked that is the lock's cover, which
    // gets the system's action as before, never a page's key press.
    #[cfg(target_os = "macos")]
    if let Some(redo) = macos_edit_history::command(id) {
        macos_edit_history::perform(app, redo, !app_lock::is_locked(app));
        return;
    }
    if id != QUIT_MENU_ID {
        let pending = id.to_owned();
        let kind = if id == OPEN_MENU_ID {
            app_lock::EntryKind::Action
        } else {
            app_lock::EntryKind::Command
        };
        if app_lock::defer_kind(app, kind, move |app| handle_menu(app, &pending)) {
            render_saved_checkmarks(app);
            return;
        }
    }
    if let Some(quit) = runtime_lifecycle_request(id) {
        request_runtime_lifecycle(app.clone(), quit);
    }
    if direct::shell::menu_event(app, id) {
        return;
    }
    match id {
        OPEN_MENU_ID => focus_or_restore_main_window(app),
        SETTINGS_MENU_ID => open_workbench_settings(app),
        updater::MENU_ID => {
            let _ = open_desktop_updates(app);
        }
        updater::CHANNEL_ID => updater::toggle_channel(app),
        LOGIN_MENU_ID => toggle_start_at_login(app),
        "desktop-client-account" | "desktop-client-instances" | "desktop-client-sign-out" => {
            focus_or_restore_main_window(app);
            instance_client::menu_present(
                app,
                match id {
                    "desktop-client-account" => "account",
                    "desktop-client-instances" => "instances",
                    _ => "sign-out",
                },
            );
        }
        notifications::MENU_ID => {
            notifications::toggle(app);
        }
        pet::MENU_ID => pet::toggle(app),
        pet::SHORTCUT_SETTINGS_MENU_ID => open_workbench_shortcut_settings(app),
        pet::HIDE_MENU_ID => pet::toggle(app),
        #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
        COMPUTER_USE_MENU_ID => {
            app.state::<computer_use::Controller>().toggle();
        }
        _ => {}
    }
    #[cfg(feature = "bundled-runtime")]
    if id == UNINSTALL_MENU_ID {
        request_private_runtime_removal(app.clone());
    }
}

#[cfg(all(feature = "show-window-probe", not(debug_assertions)))]
compile_error!("show-window-probe must never ship in release builds");

#[cfg(all(target_os = "macos", feature = "show-window-probe"))]
pub fn run_show_window_probe() {
    app_windows::run_probe();
}

fn desktop_context() -> tauri::Context<tauri::Wry> {
    tauri::generate_context!()
}

pub fn run() {
    let context = desktop_context();
    let mut startup_args: Vec<String> = std::env::args_os()
        .skip(1)
        .filter_map(|a| a.into_string().ok())
        .collect();
    let update_selector = avibe_runtime_host::update_drain::take_update_selector(&mut startup_args);
    let start_hidden = login_launch::take_login_launch_at_startup(&context.package_info().name, &startup_args);
    #[cfg(windows)]
    let autostart_plugin = tauri_plugin_autostart::Builder::new()
        .arg(login_launch::LOGIN_ARG)
        .build();
    #[cfg(not(windows))]
    let autostart_plugin = tauri_plugin_autostart::Builder::new().build();
    let builder = tauri::Builder::default()
        .manage(Mutex::new(DeepLinks::default()))
        .manage(show_entry::Entries::default())
        .manage(PendingDesktopUpdateOpen::default())
        .manage(native_frame::InitialMainWindowGate::new(start_hidden))
        // Registered first, as the plugin documents: a second launch is handed to
        // the running shell instead of starting a competing Runtime.
        .plugin(tauri_plugin_single_instance::init(|app, argv, _cwd| {
            receive_native_deep_link(app, argv.iter().skip(1));
        }))
        .plugin(tauri_plugin_deep_link::init());
    #[cfg(target_os = "macos")]
    let builder = builder
        .manage(login_launch::MacosRelaunchSync::default())
        .activate_ignoring_other_apps(login_launch::should_activate_ignoring_other_apps(start_hidden));
    #[cfg(target_os = "macos")]
    let builder = builder.plugin(macos_deep_link::init());
    #[cfg(target_os = "macos")]
    let builder = builder.plugin(notifications::macos::init());
    #[cfg(target_os = "macos")]
    let builder = builder.plugin(computer_use::activation_plugin());
    builder
        .plugin(
            tauri_plugin_window_state::Builder::new()
                .with_state_flags(native_frame::state_flags())
                .with_filter(|label| label == MAIN_WINDOW)
                .build(),
        )
        .plugin(native_frame::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(autostart_plugin)
        .plugin(tauri_plugin_notification::init())
        // Desktop Mini owns two global shortcuts. The native state machine
        // distinguishes voice press/release from the show/hide toggle and
        // filters OS auto-repeat before the page sees an intent.
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, shortcut, event| pet::handle_shortcut(app, shortcut, event.state()))
                .build(),
        )
        .on_menu_event(|app, event| handle_menu(app, event.id().as_ref()))
        .plugin(
            PluginBuilder::<_, ()>::new("shell-run-events")
                .on_page_load(|webview, payload| {
                    direct::shell::page_loaded(webview);
                    if payload.event() == tauri::webview::PageLoadEvent::Finished { app_lock::voice_document_ready(webview); }
                    if webview.label() == pet::PET_WINDOW && payload.event() == tauri::webview::PageLoadEvent::Started {
                        desktop_voice::stop_for_webview(webview.app_handle(), webview.label(), "background");
                        pet::page_loading(webview.app_handle());
                    }
                    if instance_client::is_main_view(webview.app_handle(), webview.label()) && payload.event() == tauri::webview::PageLoadEvent::Finished {
                        main_document_finished(webview);
                    }
                })
                .on_navigation(shell_navigation)
                .on_event(|app, event| {
                    if matches!(event, RunEvent::WindowEvent { .. }) { app_lock::sync_windows(app); }
                    if matches!(event, RunEvent::Ready) { app_lock::ready(app); }
                    #[cfg(target_os = "macos")]
                    if matches!(event, RunEvent::Exit) {
                        desktop_voice::stop_all(app, "interrupted");
                        macos_services::remove();
                    }
                    #[cfg(target_os = "macos")]
                    if let RunEvent::WindowEvent { label, event: WindowEvent::Resized(_) | WindowEvent::ScaleFactorChanged { .. } | WindowEvent::Focused(true), .. } = event {
                        if label == MAIN_WINDOW {
                            if let Some(window) = app.get_window(MAIN_WINDOW) { macos_title_bar::sync_window(&window); }
                        }
                    }
                    if let RunEvent::WindowEvent { label, event: WindowEvent::Destroyed, .. } = event {
                        desktop_voice::stop_for_webview(app, label, "background");
                        #[cfg(any(windows, target_os = "macos"))]
                        instance_downloads::view_destroyed(label);
                        if label == MAIN_WINDOW {
                            desktop_voice::stop_all(app, "background");
                            instance_client::window_destroyed(app);
                        }
                    }
                    if let RunEvent::WindowEvent {
                        label,
                        event: WindowEvent::CloseRequested { api, .. },
                        ..
                    } = event
                    {
                        if label == MAIN_WINDOW {
                            api.prevent_close();
                            if let Some(window) = app.get_window(MAIN_WINDOW) {
                                instance_client::retire_claim_presentation(app);
                                instance_client::retire_pending_account_presentation(app);
                                if let Some(gate) = app.try_state::<native_frame::InitialMainWindowGate>() {
                                    gate.mark_closed_to_tray();
                                }
                                let _ = window.hide();
                                instance_client::retire_claim_presentation(app);
                            }
                        }
                        if label == pet::PET_WINDOW {
                            api.prevent_close();
                            pet::hide(app);
                        }
                    }
                    if let RunEvent::WindowEvent {
                        label,
                        event: WindowEvent::Moved(_) | WindowEvent::ScaleFactorChanged { .. },
                        ..
                    } = event
                    {
                        if label == pet::PET_WINDOW {
                            pet::window_moved(app);
                        }
                    }
                    #[cfg(any(windows, target_os = "macos"))]
                    if let RunEvent::WindowEvent { label, event: WindowEvent::Moved(_) | WindowEvent::Resized(_) | WindowEvent::ScaleFactorChanged { .. } | WindowEvent::Focused(_) | WindowEvent::Destroyed, .. } = event {
                        if label == MAIN_WINDOW || label == pet::PET_WINDOW {
                            pet_occlusion::changed(app);
                        }
                    }
                    if let RunEvent::ExitRequested { api, code, .. } = event {
                        if instance_client::replacing_window_exit(app, *code) {
                            api.prevent_exit();
                        } else if let Some(shell) = app.try_state::<Shell>() {
                            if !shell.exit_authorized.load(Ordering::SeqCst) {
                                api.prevent_exit();
                                request_runtime_lifecycle(app.clone(), true);
                            }
                        }
                    }
                    // A Dock click always brings the Workbench forward. No
                    // visibility test can decide it: `main` stays "visible"
                    // while a standalone App window (Show, Editor, Terminal)
                    // covers it, and AppKit's own activation keeps that window
                    // in front; the pet is visible beside it too. Restoring a
                    // hidden or minimized `main` is the same call. Cmd-Tab
                    // sends no reopen and keeps the window last worked in.
                    #[cfg(target_os = "macos")]
                    if let RunEvent::Reopen { .. } = event {
                        focus_or_restore_main_window(app);
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            app_lock::app_lock_status,
            app_lock::app_lock_set_policy,
            instance_client::desktop_client_request,
            instance_client::desktop_claim_review,
            instance_client::desktop_account_recovery,
            instance_client::desktop_read_paste_code,
            update_popover::update_popover_fit,
            bootstrap_status,
            bootstrap_retry,
            open_install_docs,
            open_support_mail,
            open_app_window,
            computer_use_enable,
            computer_use_disable,
            computer_use_open_permission,
            desktop_update_panel_ready,
            updater::desktop_update_state,
            updater::desktop_update_check,
            updater::desktop_update_install,
            updater::desktop_update_skip,
            pet::pet_settings,
            pet::pet_set_enabled,
            pet::pet_set_shortcut,
            pet::pet_reset_shortcuts,
            pet::pet_set_voice_mode,
            notifications::desktop_notifications_state,
            notifications::desktop_notifications_set_enabled,
            notifications::desktop_notifications_authorization,
            notifications::desktop_notifications_open_settings,
            updater::desktop_update_prereleases_set,
            updater::desktop_update_auto_update_set,
            updater::desktop_update_rollback_dismiss,
            updater::desktop_update_remote_decline,
            pet::pet_ready,
            pet::pet_context_menu,
            pet::pet_set_expanded,
            pet::pet_drag,
            pet::pet_frame_drawn,
            pet::pet_pointer,
            pet::pet_settle,
            pet::pet_hit_regions,
            pet::pet_set_dismissed,
            pet::pet_reset_voice_shortcut,
            pet::pet_bind,
            pet::pet_unbind,
            pet::pet_open,
            window_return::focus_main_window,
            show_share::desktop_show_share,
            show_entry::desktop_show_install,
            show_entry::desktop_show_status,
            desktop_voice::desktop_voice_permission,
            desktop_voice::desktop_voice_prepare,
            desktop_voice::desktop_voice_start,
            desktop_voice::desktop_voice_adopt,
            desktop_voice::desktop_voice_stop,
            desktop_voice::desktop_voice_list_devices,
            migration::desktop_migration_status,
            migration::desktop_migration_dismiss,
            migration::desktop_migration_start,
            migration::desktop_migration_ack_outcome
        ])
        .setup(move |app| {
            // Plugins have elected the primary shell. A secondary launch must
            // exit without claiming the ticket or taking the Controller lease.
            let handoff = update_selector.and_then(|selector| {
                if !cfg!(any(target_os = "macos", target_os = "windows")) {
                    return None;
                }
                avibe_runtime_host::update_drain::UpdateSuccessor::attach(
                    &app.path().app_local_data_dir().ok()?,
                    &selector,
                    &app.package_info().version.to_string(),
                    &std::env::current_exe().ok()?,
                )
            });
            app.manage(Mutex::new(handoff));
            show_entry::refresh_installed(app.handle());
            #[cfg(feature = "bundled-runtime")]
            let bootstrap_log = BootstrapLog::at(app.path().app_local_data_dir()?.join(BOOTSTRAP_LOG_NAME));
            let host = {
                #[cfg(feature = "bundled-runtime")]
                {
                    bundled_runtime_host(
                        app.path().resource_dir()?.join("runtime"),
                        app.path().app_local_data_dir()?.join("runtime"),
                        app.path().app_local_data_dir()?.join("backends"),
                        bootstrap_log.clone(),
                    )?
                }
                #[cfg(not(feature = "bundled-runtime"))]
                {
                    default_runtime_host()?
                }
            };
            #[cfg(not(feature = "bundled-runtime"))]
            let bootstrap_log = BootstrapLog::disabled();
            app.manage(Shell::new(host, bootstrap_log.clone()));
            init_shell_connection_store(app.handle());
            app.manage(migration::MigrationController::new(
                app.path().app_local_data_dir()?.join("desktop-migration.json"),
            ));
            app.manage(desktop_voice::DesktopVoice::new());
            #[cfg(target_os = "macos")]
            app_lock::init(app.handle())?;
            #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
            app.manage(computer_use::Controller::start(app.handle()));
            app.manage(notifications::Notifications::new(
                app.path().app_local_data_dir()?.join("notifications.json"),
            ));
            notifications::start_inspection(app.handle());
            app.manage(pet::Pet::new(app.path().app_local_data_dir()?.join("pet.json")));
            show_share::setup(app.handle());
            direct::shell::init(app.handle());
            #[cfg(target_os = "macos")]
            {
                app.manage(compose::Queue::default());
                macos_services::install(app.handle());
            }
            #[cfg(target_os = "macos")]
            macos_terminate::install(app.handle());
            let arguments = startup_args;
            #[cfg(target_os = "macos")]
            let arguments = startup_arguments(arguments, computer_use::take_setup_resume(app.handle()));
            if login_launch::has_interactive_startup_arg(&arguments) {
                app.state::<native_frame::InitialMainWindowGate>().mark_revealed();
            }
            #[cfg(windows)]
            login_launch::upgrade_legacy_windows_run_entry(&app.package_info().name);
            let arguments: Vec<String> = arguments
                .into_iter()
                .filter(|arg| arg != login_launch::LOGIN_ARG)
                .collect();
            receive_startup_arguments(app.handle(), arguments);
            updater::init(app.handle())?;
            if let Ok(data_dir) = app.path().app_local_data_dir() {
                instance_store::sweep_stale_stores_on_startup(data_dir.join(instance_store::INSTANCE_STORES_DIR));
            }
            let bundled_origin = if cfg!(windows) {
                "http://tauri.localhost/"
            } else {
                "tauri://localhost/"
            };
            if app.config().build.dev_url.is_none() || !tauri::is_dev() {
                if let Err(error) = instance_client::init(app.handle(), &bundled_origin.parse()?) {
                    eprintln!("desktop client initialization: {}", error.code);
                }
            }
            let window = ensure_main_window(app.handle()).ok_or_else(|| {
                std::io::Error::new(std::io::ErrorKind::NotFound, "the Avibe desktop window is missing")
            })?;

            install_native_tray(app.handle())?;
            pet::apply_shortcuts(app.handle());
            #[cfg(any(target_os = "macos", all(target_os = "windows", target_arch = "x86_64")))]
            refresh_computer_use_control(app.handle());
            #[cfg(feature = "bundled-runtime")]
            start_bootstrap_when_shell_url_ready(app.handle().clone(), window, bootstrap_log);
            #[cfg(not(feature = "bundled-runtime"))]
            start_bootstrap_when_shell_url_ready(app.handle().clone(), window);
            Ok(())
        })
        .run(context)
        .expect("failed to start the Avibe desktop shell");
}

#[cfg(test)]
pub(crate) fn locked_i18n_copy(id: &str) -> String {
    let manifest: serde_json::Value =
        serde_json::from_str(include_str!("../../../tests/fixtures/desktop_i18n_locked_copy.json"))
            .expect("desktop locked i18n copy manifest");
    manifest["entries"]
        .as_array()
        .expect("locked copy entries")
        .iter()
        .find(|entry| entry["id"].as_str() == Some(id))
        .and_then(|entry| entry["expected"].as_str())
        .unwrap_or_else(|| panic!("missing locked copy entry {id:?}"))
        .to_owned()
}

#[cfg(test)]
mod tests {
    use super::*;
    use async_trait::async_trait;
    use avibe_runtime_host::{
        HealthProbe, LaunchError, LaunchExit, LaunchWatch, LaunchedRuntime, Presence, ResolvedRuntimeLauncher,
        RuntimeLauncher,
    };
    use std::sync::atomic::AtomicUsize;

    #[test]
    fn settings_open_only_while_the_window_shows_a_workbench() {
        for activity in 0..=u8::MAX {
            assert!(!settings_is_available(activity, false));
            assert_eq!(settings_is_available(activity, true), activity == ACTIVITY_MONITOR);
        }
        assert!(avibe_runtime_host::deep_link::parse_deep_link(SETTINGS_DEEP_LINK).is_some());
        assert!(avibe_runtime_host::deep_link::parse_deep_link(SHORTCUT_SETTINGS_DEEP_LINK).is_some());
    }

    #[test]
    fn the_settings_request_falls_back_to_the_deep_link_destination() {
        assert_eq!(
            open_settings_script(),
            "if (window.dispatchEvent(new Event('avibe:desktop-open-settings', { cancelable: true }))) \
             window.location.assign('/settings/general');"
        );
    }

    #[test]
    fn the_updates_request_keeps_its_exact_identity_and_fallback_mode() {
        let script = open_updates_script(u64::MAX, false);
        assert!(script.ends_with("(\"18446744073709551615\", false);"));
        assert!(open_updates_script(1, true).ends_with("(\"1\", true);"));
        assert!(OPEN_UPDATES_SCRIPT.contains("avibe:desktop-open-updates"));
        assert!(OPEN_UPDATES_SCRIPT.contains(OPEN_UPDATES_FALLBACK_URL));
    }

    #[test]
    fn a_pending_update_open_survives_unhandled_delivery_until_the_listener_accepts_it() {
        let pending = PendingDesktopUpdateOpen::default();
        assert_eq!(pending.current(), None);
        let first = pending.request();
        assert_ne!(first, 0);
        assert_eq!(pending.request(), first, "repeated requests coalesce while pending");
        pending.finish_delivery(first, false);
        assert_eq!(pending.current(), Some(first), "loading is not consumption");
        pending.finish_delivery(first, true);
        assert_eq!(pending.current(), None);

        let next = pending.request();
        assert_ne!(next, first);
        pending.finish_delivery(first, true);
        assert_eq!(
            pending.current(),
            Some(next),
            "a stale callback cannot consume a new request"
        );
        pending.finish_delivery(next, true);
        pending.finish_delivery(next, true);
        assert_eq!(pending.current(), None);
    }

    #[test]
    fn a_control_refresh_without_a_status_keeps_the_status_already_shown() {
        let unreachable = TrayRuntimeState::Unreachable;
        // A page load must not turn an unreachable Runtime back into a serving one.
        assert_eq!(
            next_tray_state(None, Some(&unreachable), ACTIVITY_MONITOR),
            Some(TrayRuntimeState::Unreachable)
        );
        assert_eq!(next_tray_state(None, None, ACTIVITY_MONITOR), None);
        assert_eq!(
            next_tray_state(Some(TrayRuntimeState::Starting), Some(&unreachable), ACTIVITY_BOOTSTRAP),
            Some(TrayRuntimeState::Starting)
        );
        for requested in [None, Some(TrayRuntimeState::Starting)] {
            assert_eq!(
                next_tray_state(requested, Some(&unreachable), ACTIVITY_STOP),
                Some(TrayRuntimeState::Stopping)
            );
        }
    }

    #[test]
    fn stop_authority_requires_ownership_and_exclusive_idle_or_monitor_activity() {
        for activity in 0..=u8::MAX {
            assert!(!stop_is_available(false, activity));
            let expected = matches!(activity, ACTIVITY_IDLE | ACTIVITY_MONITOR);
            assert_eq!(stop_is_available(true, activity), expected);
            let state = AtomicU8::new(activity);
            assert_eq!(claim_lifecycle_stop(&state, false), expected);
            assert_eq!(
                state.load(Ordering::SeqCst),
                if expected { ACTIVITY_STOP } else { activity }
            );
            assert!(!claim_lifecycle_stop(&state, false));
            assert!(!claim_recreated_window_bootstrap(&AtomicU8::new(ACTIVITY_STOP)));
        }
    }

    #[test]
    fn quit_is_allowed_during_rollback_wait_while_stop_bootstrap_and_uninstall_stay_blocked() {
        for activity in 0..=u8::MAX {
            let allow_quit = matches!(activity, ACTIVITY_IDLE | ACTIVITY_MONITOR | ACTIVITY_ROLLBACK_WAIT);
            assert_eq!(lifecycle_allows(activity, true), allow_quit);
            assert_eq!(
                lifecycle_allows(activity, false),
                matches!(activity, ACTIVITY_IDLE | ACTIVITY_MONITOR)
            );
            let state = AtomicU8::new(activity);
            assert_eq!(claim_lifecycle_stop(&state, true), allow_quit);
            assert_eq!(
                state.load(Ordering::SeqCst),
                if allow_quit { ACTIVITY_STOP } else { activity }
            );
        }
        assert!(!stop_is_available(true, ACTIVITY_ROLLBACK_WAIT));
        assert!(!claim_recreated_window_bootstrap(&AtomicU8::new(
            ACTIVITY_ROLLBACK_WAIT
        )));
        #[cfg(feature = "bundled-runtime")]
        assert!(!claim_runtime_removal(&AtomicU8::new(ACTIVITY_ROLLBACK_WAIT)));
        assert_eq!(
            next_tray_state(Some(TrayRuntimeState::Starting), None, ACTIVITY_ROLLBACK_WAIT),
            Some(TrayRuntimeState::Starting)
        );
    }

    #[test]
    fn quit_results_require_an_explicit_stop_or_keep_choice_in_each_locale() {
        for locale in ["en-US", "zh-CN"] {
            let catalog = native_catalog_for_locales([locale.to_owned()]).tray;
            assert_eq!(
                quit_choice(MessageDialogResult::Custom(catalog.quit_stop.clone()), &catalog),
                QuitChoice::Stop
            );
            assert_eq!(
                quit_choice(MessageDialogResult::Custom(catalog.quit_keep.clone()), &catalog),
                QuitChoice::Keep
            );
            for result in [
                MessageDialogResult::Cancel,
                MessageDialogResult::Ok,
                MessageDialogResult::Custom(catalog.cancel.clone()),
                MessageDialogResult::Custom("unknown".to_owned()),
            ] {
                assert_eq!(quit_choice(result, &catalog), QuitChoice::Cancel);
            }
        }
    }

    #[test]
    fn quit_dialog_defaults_to_keeping_the_runtime_and_maps_positions_by_label() {
        for locale in ["en-US", "zh-CN"] {
            let catalog = native_catalog_for_locales([locale.to_owned()]).tray;
            let MessageDialogButtons::YesNoCancelCustom(first, second, third) = quit_dialog_buttons(&catalog) else {
                panic!("the quit question offers three custom buttons");
            };
            assert_eq!(first, catalog.quit_keep, "the default button keeps the Runtime");
            // A platform may answer by position or by label; both must agree.
            for (position, label) in [
                (MessageDialogResult::Yes, first),
                (MessageDialogResult::No, second),
                (MessageDialogResult::Cancel, third),
            ] {
                assert_eq!(
                    quit_choice(position, &catalog),
                    quit_choice(MessageDialogResult::Custom(label), &catalog)
                );
            }
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn computer_use_native_labels_localize_permission_and_error_reasons() {
        let catalog = native_catalog_for_locales(["en-US".to_owned()]).computer_use;
        let accessibility = computer_use::MenuView {
            reason: Some("accessibility".to_owned()),
            phase: avibe_runtime_host::computer_use::ComputerUsePhase::NeedsPermission,
            ..Default::default()
        };
        let screen_recording = computer_use::MenuView {
            reason: Some("screen_recording".to_owned()),
            phase: avibe_runtime_host::computer_use::ComputerUsePhase::NeedsPermission,
            ..Default::default()
        };
        let known_error = computer_use::MenuView {
            reason: Some("state_unwritable".to_owned()),
            phase: avibe_runtime_host::computer_use::ComputerUsePhase::Error,
            ..Default::default()
        };
        let runtime_unavailable = computer_use::MenuView {
            reason: Some("runtime_unavailable".to_owned()),
            phase: avibe_runtime_host::computer_use::ComputerUsePhase::NeedsRuntime,
            ..Default::default()
        };
        let runtime_too_old = computer_use::MenuView {
            reason: Some("runtime_too_old".to_owned()),
            phase: avibe_runtime_host::computer_use::ComputerUsePhase::NeedsRuntime,
            ..Default::default()
        };
        let unknown_error = computer_use::MenuView {
            reason: Some("future_reason".to_owned()),
            phase: avibe_runtime_host::computer_use::ComputerUsePhase::Error,
            ..Default::default()
        };

        let accessibility_label = computer_use_label(&catalog, &accessibility);
        let screen_recording_label = computer_use_label(&catalog, &screen_recording);
        let known_error_label = computer_use_label(&catalog, &known_error);
        let runtime_unavailable_label = computer_use_label(&catalog, &runtime_unavailable);
        let runtime_too_old_label = computer_use_label(&catalog, &runtime_too_old);
        let unknown_error_label = computer_use_label(&catalog, &unknown_error);

        assert!(accessibility_label.contains("Accessibility"));
        assert!(screen_recording_label.contains("Screen & System Audio Recording"));
        assert_ne!(accessibility_label, screen_recording_label);
        assert!(!known_error_label.contains("state_unwritable"));
        for reason in [
            "bundle_identity",
            "ax_capability",
            "capture_failed",
            "driver_health_failed",
        ] {
            let view = computer_use::MenuView {
                reason: Some(reason.to_owned()),
                phase: avibe_runtime_host::computer_use::ComputerUsePhase::Error,
                ..Default::default()
            };
            let label = computer_use_label(&catalog, &view);
            assert_eq!(label, catalog.error_reasons[reason]);
            assert!(!label.contains(reason));
        }
        assert!(runtime_unavailable_label.contains("waiting"));
        assert!(runtime_too_old_label.contains("restart"));
        assert_ne!(runtime_unavailable_label, runtime_too_old_label);
        assert_eq!(unknown_error_label, catalog.error);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn computer_use_restarting_label_yields_to_ready_without_error_copy() {
        for locale in ["en-US", "zh-CN"] {
            let catalog = native_catalog_for_locales([locale.to_owned()]).computer_use;
            let mut view = computer_use::MenuView {
                enabled: true,
                phase: avibe_runtime_host::computer_use::ComputerUsePhase::Starting,
                reason: Some("health_timeout".to_owned()),
                ..Default::default()
            };
            assert_eq!(computer_use_label(&catalog, &view), catalog.retrying);
            view.phase = avibe_runtime_host::computer_use::ComputerUsePhase::Ready;
            view.reason = None;
            assert_eq!(computer_use_label(&catalog, &view), catalog.ready);
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn computer_use_initialization_failure_keeps_a_disabled_native_control() {
        let catalog = native_catalog_for_locales(["en-US".to_owned()]).computer_use;
        let view = computer_use::MenuView {
            initialization_error: true,
            ..Default::default()
        };

        assert!(!computer_use_control_enabled(&view));
        assert_eq!(computer_use_menu_state(&view), (false, false));
        assert_eq!(computer_use_label(&catalog, &view), catalog.initialization_failed);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn computer_use_menu_state_keeps_enabled_and_checked_independent() {
        let off = computer_use::MenuView::default();
        assert_eq!(computer_use_menu_state(&off), (true, false));

        let on = computer_use::MenuView {
            enabled: true,
            ..Default::default()
        };
        assert_eq!(computer_use_menu_state(&on), (true, true));

        let failed_on = computer_use::MenuView {
            enabled: true,
            initialization_error: true,
            ..Default::default()
        };
        assert_eq!(computer_use_menu_state(&failed_on), (false, true));
    }

    #[test]
    fn exit_cleanup_is_claimed_once_across_quit_and_restart_paths() {
        let started = AtomicBool::new(false);
        assert!(claim_exit_cleanup_flag(&started));
        assert!(!claim_exit_cleanup_flag(&started));
    }

    #[tokio::test]
    async fn bounded_rollback_restart_proceeds_when_computer_use_shutdown_hangs() {
        assert!(MACOS_ROLLBACK_SHUTDOWN_LIMIT >= Duration::from_secs(3));
        let released = Arc::new(AtomicBool::new(false));
        let spawned = Arc::new(AtomicBool::new(false));
        let released_c = released.clone();
        let spawned_c = spawned.clone();
        let (timed_out, spawn_result) = run_rollback_restart_steps(
            Duration::from_millis(25),
            std::future::pending::<()>,
            move || released_c.store(true, Ordering::SeqCst),
            move || {
                spawned_c.store(true, Ordering::SeqCst);
                Ok(())
            },
        )
        .await;

        assert!(timed_out);
        assert!(released.load(Ordering::SeqCst));
        assert!(spawned.load(Ordering::SeqCst));
        assert_eq!(spawn_result, Ok(()));

        // Spawn failure is surfaced cleanly without hanging.
        let (err_timed_out, err_result) = run_rollback_restart_steps(
            Duration::from_secs(1),
            || async {},
            || {},
            || Err("open not found".to_owned()),
        )
        .await;
        assert!(!err_timed_out);
        assert_eq!(err_result, Err("open not found".to_owned()));
    }

    #[cfg(target_os = "macos")]
    #[tokio::test]
    async fn single_instance_release_gap_leaves_one_app_and_service_untouched() {
        use std::io::{Read, Write};
        use std::os::unix::net::{UnixListener, UnixStream};

        struct SocketCleanup(std::path::PathBuf);
        impl Drop for SocketCleanup {
            fn drop(&mut self) {
                let _ = std::fs::remove_file(&self.0);
            }
        }

        let suffix = &uuid::Uuid::new_v4().simple().to_string()[..8];
        let identifier = format!("bot.avibe.test.si.{}.{suffix}", std::process::id());
        let sock = std::path::PathBuf::from(format!("/tmp/{}_si.sock", identifier.replace(['.', '-'], "_")));
        let _cleanup = SocketCleanup(sock.clone());
        let _ = std::fs::remove_file(&sock);

        let (ready_tx, ready_rx) = tokio::sync::oneshot::channel::<(
            AppHandle<tauri::test::MockRuntime>,
            WebviewWindow<tauri::test::MockRuntime>,
        )>();
        let (exit_tx, exit_rx) = tokio::sync::oneshot::channel::<()>();
        let id_thread = identifier.clone();
        let app_thread = std::thread::spawn(move || {
            let mut ctx = tauri::test::mock_context(tauri::test::noop_assets());
            ctx.config_mut().identifier = id_thread;
            let app_a = tauri::test::mock_builder()
                .plugin(tauri_plugin_single_instance::init(|_, _, _| {}))
                .build(ctx)
                .expect("build mock app with real single-instance plugin");
            let window_a = WebviewWindowBuilder::new(&app_a, "main", Default::default())
                .build()
                .expect("build dummy window for MockRuntime exit");
            let handle_a = app_a.handle().clone();
            let mut ready_pair = Some((ready_tx, handle_a, window_a));
            let mut exit_tx = Some(exit_tx);
            let _ = app_a.run_return(move |_, event| match event {
                RunEvent::Ready => {
                    if let Some((tx, h, w)) = ready_pair.take() {
                        let _ = tx.send((h, w));
                    }
                }
                RunEvent::Exit => {
                    if let Some(tx) = exit_tx.take() {
                        let _ = tx.send(());
                    }
                }
                _ => {}
            });
        });

        let (handle_a, window_a) = tokio::time::timeout(Duration::from_secs(5), ready_rx)
            .await
            .expect("app_a should reach RunEvent::Ready")
            .expect("ready channel");

        let bind_deadline = std::time::Instant::now() + Duration::from_secs(5);
        while UnixStream::connect(&sock).is_err() {
            assert!(
                std::time::Instant::now() < bind_deadline,
                "real single-instance plugin did not bind {}",
                sock.display()
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        }

        let runtime_activity = Arc::new(AtomicU8::new(ACTIVITY_MONITOR));
        let interloper_handle: Arc<Mutex<Option<std::thread::JoinHandle<Vec<String>>>>> = Arc::new(Mutex::new(None));
        let c_forwarded = Arc::new(AtomicBool::new(false));

        let handle_release = handle_a.clone();
        let sock_release = sock.clone();
        let sock_relaunch = sock.clone();
        let interloper_slot = interloper_handle.clone();
        let c_forwarded_c = c_forwarded.clone();

        let (shutdown_timed_out, spawn_result) = run_rollback_restart_steps(
            Duration::from_secs(1),
            || async {},
            move || {
                // Exercise the REAL production single-instance release boundary.
                release_single_instance_for_restart(&handle_release);
                assert!(!sock_release.exists(), "production release must unlink old A's socket");

                // Right in the gap before A opens C, interloper B (second click or Start at Login)
                // binds the same single-instance socket path.
                let listener_b = UnixListener::bind(&sock_release).expect("interloper B binds socket in release gap");
                *interloper_slot.lock().unwrap() = Some(std::thread::spawn(move || {
                    let mut received = Vec::new();
                    for _ in 0..2 {
                        let (mut stream, _) = listener_b.accept().expect("B accepts forwarded launch");
                        let mut msg = String::new();
                        stream.read_to_string(&mut msg).expect("read forwarded payload");
                        received.push(msg);
                    }
                    received
                }));
            },
            move || {
                // Restart-launched C connects to the socket held by B, forwards, and exits.
                let mut stream = UnixStream::connect(&sock_relaunch).expect("C forwards to interloper B");
                stream.write_all(b"c-from-restart").expect("write C launch payload");
                drop(stream);
                c_forwarded_c.store(true, Ordering::SeqCst);
                Ok(())
            },
        )
        .await;

        assert!(!shutdown_timed_out);
        assert_eq!(spawn_result, Ok(()));
        window_a.close().expect("close dummy window to trigger RunEvent::Exit");

        tokio::time::timeout(Duration::from_secs(5), exit_rx)
            .await
            .expect("app_a should deliver RunEvent::Exit promptly")
            .expect("exit signal");
        app_thread.join().expect("app_a thread exit");

        assert!(c_forwarded.load(Ordering::SeqCst));
        // If production release_single_instance_for_restart omitted remove_plugin("single-instance"),
        // app_a's real RunEvent::Exit above would invoke single-instance's on_event(Exit) -> destroy()
        // and unlink interloper B's live socket here.
        assert!(
            sock.exists(),
            "old A's real RunEvent::Exit must not unlink interloper B's live socket"
        );
        let mut later_d = UnixStream::connect(&sock).expect("subsequent launch D must still reach B");
        later_d.write_all(b"d-later").expect("write D launch payload");
        drop(later_d);

        let received = interloper_handle
            .lock()
            .unwrap()
            .take()
            .unwrap()
            .join()
            .expect("B accepted both forwarded launches");
        assert_eq!(received, vec!["c-from-restart", "d-later"]);
        assert_eq!(runtime_activity.load(Ordering::SeqCst), ACTIVITY_MONITOR);
    }

    #[test]
    fn stop_and_quit_run_the_runtime_lifecycle_from_every_menu() {
        assert_eq!(runtime_lifecycle_request(STOP_MENU_ID), Some(false));
        assert_eq!(runtime_lifecycle_request(QUIT_MENU_ID), Some(true));
        assert_eq!(runtime_lifecycle_request(OPEN_MENU_ID), None);
    }

    // muda builds macOS menus only on the main thread, which a test never runs
    // on. The guest acceptance run covers the macOS app menu and its ⌘Q.
    #[cfg(windows)]
    #[test]
    fn the_application_menu_quits_only_through_the_runtime_lifecycle() {
        use tauri::menu::ContextMenu;
        use windows_sys::Win32::UI::WindowsAndMessaging::{GetMenuItemCount, GetMenuStringW, HMENU, MF_BYPOSITION};

        let app = tauri::test::mock_app();
        let handle = app.handle();
        let quit = quit_menu_item(handle, "Quit Avibe").expect("quit item");
        let menu = application_menu(handle, &quit).expect("application menu");
        let predefined_quit = PredefinedMenuItem::quit(handle, None)
            .and_then(|item| item.text())
            .expect("predefined quit text");
        let submenus: Vec<_> = menu
            .items()
            .expect("menu items")
            .into_iter()
            .filter_map(|item| match item {
                MenuItemKind::Submenu(submenu) => Some(submenu),
                _ => None,
            })
            .collect();
        for submenu in &submenus {
            for item in submenu.items().expect("submenu items") {
                if let MenuItemKind::Predefined(predefined) = item {
                    assert_ne!(predefined.text().expect("predefined text"), predefined_quit);
                }
            }
        }
        let first = submenus.first().expect("File submenu");
        let Some(MenuItemKind::MenuItem(last)) = first.items().expect("File items").pop() else {
            panic!("File must end with this app's Quit");
        };
        assert_eq!(runtime_lifecycle_request(last.id().as_ref()), Some(true));

        // muda keeps an accelerator only in the native item text.
        let hmenu = first.hpopupmenu().expect("File HMENU") as HMENU;
        let mut text = [0u16; 64];
        let len = unsafe {
            let last = u32::try_from(GetMenuItemCount(hmenu) - 1).expect("File has items");
            GetMenuStringW(hmenu, last, text.as_mut_ptr(), text.len() as i32, MF_BYPOSITION)
        };
        let len = usize::try_from(len).expect("menu string");
        assert_eq!(String::from_utf16_lossy(&text[..len]), "Quit Avibe\tCtrl+Q");
    }

    #[test]
    fn tray_status_is_a_projection_of_bootstrap_and_the_proved_listener() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:6123").expect("test listener");
        let catalog = native_catalog_for_locales(["en".to_owned()]).tray;
        for code in [BootstrapNoticeCode::Ready, BootstrapNoticeCode::Adopted] {
            let status = BootstrapStatus::ready(&origin, 1, code);
            let state = TrayRuntimeState::from_status(&status);
            assert_eq!(state, TrayRuntimeState::Serving(origin.clone()));
            assert_eq!(state.label(&catalog), locked_i18n_copy("tray.serving.en"));
        }
        assert_eq!(
            TrayRuntimeState::from_status(&BootstrapStatus::probing(&origin, 1)),
            TrayRuntimeState::Starting
        );
        assert_eq!(
            TrayRuntimeState::from_status(&BootstrapStatus::rejected(BootstrapNoticeCode::RuntimeStopped, true)),
            TrayRuntimeState::Stopped
        );
        assert_eq!(
            TrayRuntimeState::from_status(&BootstrapStatus::rejected(BootstrapNoticeCode::ReadyTimeout, true)),
            TrayRuntimeState::Unreachable
        );
        let states = [
            TrayRuntimeState::Serving(origin),
            TrayRuntimeState::Starting,
            TrayRuntimeState::Unreachable,
            TrayRuntimeState::Stopped,
        ];
        for (index, state) in states.iter().enumerate() {
            for other in &states[index + 1..] {
                assert_ne!(state.icon().rgba(), other.icon().rgba(), "{state:?} vs {other:?}");
            }
        }
        assert_eq!(
            TrayRuntimeState::Starting.icon().rgba(),
            TrayRuntimeState::Stopping.icon().rgba()
        );
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn tray_templates_have_transparent_monochrome_pixels_at_both_export_sizes() {
        // Protect the shipped image boundary, including visible size: excessive
        // transparent padding made the original cloud much smaller than its peers.
        let origin = LoopbackOrigin::parse("http://127.0.0.1:6123").expect("test listener");
        let images = [
            (18, tauri::include_image!("icons/tray/serving.png")),
            (18, tauri::include_image!("icons/tray/starting.png")),
            (18, tauri::include_image!("icons/tray/unreachable.png")),
            (18, tauri::include_image!("icons/tray/stopped.png")),
            (36, TrayRuntimeState::Serving(origin).icon()),
            (36, TrayRuntimeState::Starting.icon()),
            (36, TrayRuntimeState::Unreachable.icon()),
            (36, TrayRuntimeState::Stopped.icon()),
        ];
        for (size, image) in images {
            let width = if size == 36 { 38 } else { 20 };
            let vertical_margin = size / 18;
            assert_eq!((image.width(), image.height()), (width, size));
            assert_eq!(image.rgba().len(), (width * size * 4) as usize);
            let pixels = image.rgba().as_chunks::<4>().0;
            assert!(pixels.iter().all(|pixel| pixel[..3] == [0, 0, 0]));
            assert!(pixels.iter().any(|pixel| pixel[3] > 0), "visible silhouette");
            assert!(pixels.iter().any(|pixel| pixel[3] == 0), "transparent background");
            let visible = pixels
                .iter()
                .enumerate()
                .filter(|(_, pixel)| pixel[3] >= 16)
                .map(|(index, _)| (index as u32 % image.width(), index as u32 / image.width()));
            let (left, top, right, bottom) = visible.fold(
                (image.width(), image.height(), 0, 0),
                |(left, top, right, bottom), (x, y)| (left.min(x), top.min(y), right.max(x), bottom.max(y)),
            );
            assert_eq!(
                (left, top, right, bottom),
                (1, vertical_margin, width - 2, size - vertical_margin - 1),
                "the cloud must be 16pt tall, with a 1px horizontal guard"
            );
            assert!(
                pixels.iter().enumerate().all(|(index, pixel)| {
                    let x = index as u32 % width;
                    let y = index as u32 / width;
                    (x > 0 && x < width - 1 && y >= vertical_margin && y < size - vertical_margin) || pixel[3] == 0
                }),
                "the guard pixels must be fully transparent at both resolutions"
            );
        }
    }

    #[test]
    fn readiness_recovers_only_after_consecutive_failures() {
        let mut loss = ReadinessLoss::default();
        assert!(!loss.observe(false));
        assert!(!loss.observe(false));
        assert!(loss.observe(false));
    }

    struct RecoveryProbe(Mutex<std::collections::VecDeque<Presence>>);

    #[async_trait]
    impl HealthProbe for RecoveryProbe {
        async fn presence(&self, _origin: &LoopbackOrigin, _expected: Option<&str>) -> Presence {
            self.0.lock().unwrap().pop_front().unwrap_or(Presence::Absent)
        }
    }

    struct RecoveryLauncher {
        watches: Mutex<std::collections::VecDeque<LaunchWatch>>,
        launches: Arc<AtomicUsize>,
        stops: Arc<Mutex<Vec<String>>>,
    }

    struct RecoveryExecutable {
        watch: LaunchWatch,
        launches: Arc<AtomicUsize>,
        stops: Arc<Mutex<Vec<String>>>,
    }

    const RECOVERY_RUNTIME_ID: &str = "4d";

    impl RuntimeLauncher for RecoveryLauncher {
        fn resolve(&self) -> Result<Arc<dyn ResolvedRuntimeLauncher>, LaunchError> {
            Ok(Arc::new(RecoveryExecutable {
                watch: self.watches.lock().unwrap().pop_front().expect("expected resolution"),
                launches: self.launches.clone(),
                stops: self.stops.clone(),
            }))
        }
    }

    impl ResolvedRuntimeLauncher for RecoveryExecutable {
        fn endpoint(&self) -> Result<LoopbackOrigin, LaunchError> {
            Ok(LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap())
        }

        fn expected_runtime_id(&self) -> Option<&str> {
            Some(RECOVERY_RUNTIME_ID)
        }

        fn launch(&self, _hand_over: bool) -> Result<LaunchedRuntime, LaunchError> {
            self.launches.fetch_add(1, Ordering::SeqCst);
            Ok(LaunchedRuntime {
                pid: 1,
                watch: self.watch.clone(),
            })
        }

        fn stop(&self, runtime_id: &str) -> CliOutcome {
            self.stops.lock().unwrap().push(runtime_id.to_owned());
            CliOutcome::Completed
        }
    }

    #[test]
    fn monitor_recovery_preserves_started_authority_and_pending_helper_exclusion() {
        use avibe_runtime_host::{DiscardStatus, RuntimeHostSettings};

        let mine = Presence::Mine { ready: true };
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap();

        for pending in [false, true] {
            // Start -> ready -> three monitor misses -> recovery -> ready.
            let probe = Arc::new(RecoveryProbe(Mutex::new(
                [
                    Presence::Absent,
                    mine.clone(),
                    Presence::Absent,
                    Presence::Absent,
                    Presence::Absent,
                    Presence::Absent,
                    mine.clone(),
                ]
                .into(),
            )));
            let launcher = Arc::new(RecoveryLauncher {
                watches: Mutex::new(
                    [
                        if pending {
                            LaunchWatch::default()
                        } else {
                            LaunchWatch::exited(LaunchExit::Started)
                        },
                        LaunchWatch::exited(LaunchExit::Started),
                    ]
                    .into(),
                ),
                launches: Arc::default(),
                stops: Arc::default(),
            });
            let host = RuntimeHost::new(
                probe,
                launcher.clone(),
                RuntimeHostSettings {
                    poll_interval: Duration::from_millis(1),
                    ready_timeout: Duration::from_secs(1),
                    ..RuntimeHostSettings::default()
                },
            );
            runtime.block_on(async {
                let ready = host.bootstrap(&DiscardStatus, BootstrapTrigger::Launch).await;
                assert_eq!(ready.phase, BootstrapPhase::Ready);
                let origin = LoopbackOrigin::parse(&ready.origin).unwrap();
                let activity = AtomicU8::new(ACTIVITY_MONITOR);
                let generation = AtomicU64::new(7);
                let mut loss = ReadinessLoss::default();
                // A stale monitor or a stop activity cannot release this helper.
                for current in [ACTIVITY_MONITOR, ACTIVITY_STOP] {
                    activity.store(current, Ordering::SeqCst);
                    for _ in 0..3 {
                        assert!(!loss.begin_recovery(
                            false,
                            &host,
                            &activity,
                            &generation,
                            if current == ACTIVITY_MONITOR { 6 } else { 7 }
                        ));
                    }
                    assert!(host.has_launched());
                }
                activity.store(ACTIVITY_MONITOR, Ordering::SeqCst);
                let mut loss = ReadinessLoss::default();
                for miss in 1..=3 {
                    let ready = host.is_serving(&origin).await;
                    assert!(!ready);
                    assert_eq!(loss.begin_recovery(ready, &host, &activity, &generation, 7), miss == 3);
                }
                // Nothing answers, so stop authority is gone, but a pending
                // helper keeps its launch fence.
                assert_eq!(host.has_launched(), pending);
                assert!(!host.has_owned_runtime());
                assert!(!stop_is_available(
                    host.has_owned_runtime(),
                    activity.load(Ordering::SeqCst)
                ));
                let recovered = host.bootstrap(&DiscardStatus, BootstrapTrigger::Recovery).await;
                assert_eq!(recovered.phase, BootstrapPhase::Ready);
                let window_generation = AtomicU64::new(1);
                assert_eq!(
                    complete_workbench_handoff(&activity, &window_generation, 1),
                    WorkbenchHandoff::Monitor
                );
                // The recovered Controller carries this app's identity again.
                assert!(stop_is_available(
                    host.has_owned_runtime(),
                    activity.load(Ordering::SeqCst)
                ));
                assert_eq!(launcher.launches.load(Ordering::SeqCst), if pending { 1 } else { 2 });
                if pending {
                    assert_eq!(
                        host.stop_owned_runtime().await,
                        CliOutcome::Failed {
                            part: "launch_pending".to_owned()
                        }
                    );
                    assert!(launcher.stops.lock().unwrap().is_empty());
                } else {
                    assert_eq!(host.stop_owned_runtime().await, CliOutcome::Completed);
                    assert_eq!(
                        launcher.stops.lock().unwrap().as_slice(),
                        [RECOVERY_RUNTIME_ID.to_owned()]
                    );
                    assert!(!host.has_owned_runtime());
                }
            });
        }
    }

    #[test]
    fn a_successful_probe_resets_the_failure_streak() {
        let mut loss = ReadinessLoss::default();
        assert!(!loss.observe(false));
        assert!(!loss.observe(false));
        assert!(!loss.observe(true));
        assert!(!loss.observe(false));
        assert!(!loss.observe(false));
        assert!(loss.observe(false));
    }

    #[test]
    fn a_recreated_window_transfers_monitor_ownership_to_bootstrap() {
        let activity = AtomicU8::new(ACTIVITY_MONITOR);

        assert!(claim_recreated_window_bootstrap(&activity));
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
    }

    #[test]
    fn a_recreated_window_does_not_duplicate_an_active_bootstrap() {
        let activity = AtomicU8::new(ACTIVITY_BOOTSTRAP);

        assert!(!claim_recreated_window_bootstrap(&activity));
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_claims_idle_or_monitor_activity_exclusively() {
        for current in [ACTIVITY_IDLE, ACTIVITY_MONITOR] {
            let activity = AtomicU8::new(current);
            assert!(claim_runtime_removal(&activity));
            assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_UNINSTALL);
            assert!(!claim_runtime_removal(&activity));
        }
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_waits_for_an_active_bootstrap() {
        let activity = AtomicU8::new(ACTIVITY_BOOTSTRAP);

        assert!(!claim_runtime_removal(&activity));
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
    }

    /// Every effect the confirmed uninstall can produce. `RemoveRuntime` stands
    /// for the whole success branch the shell wires into it — stopping
    /// notifications, deleting the private Runtime, the success dialog and the
    /// shell exit — so a run without it is a run that reported failure and left
    /// the installation intact. `RestoreLogin`, `RenderLogin` and
    /// `ReportLoginFailure` are the restore's write, checkbox and login failure
    /// message, produced by the real `settle_start_at_login` policy.
    #[cfg(feature = "bundled-runtime")]
    #[derive(Debug, PartialEq, Eq)]
    enum UninstallEffect {
        DisableLogin,
        RemoveRuntime,
        RestoreLogin,
        RenderLogin(bool),
        ReportLoginFailure,
        ReportFailure(UninstallFailure),
    }

    /// A confirmed uninstall whose restore, when it runs, writes `restore_write`
    /// and then reads `restore_observed` back.
    #[cfg(feature = "bundled-runtime")]
    fn uninstall_run(
        login_enabled: Result<bool, String>,
        disable_login: Result<(), String>,
        removed: Result<(), UninstallFailure>,
        restore_write: Result<(), String>,
        restore_observed: Result<bool, String>,
    ) -> (UninstallOutcome, Vec<UninstallEffect>) {
        let effects = std::cell::RefCell::new(Vec::new());
        let outcome = tokio::runtime::Builder::new_current_thread().build().unwrap().block_on(
            remove_runtime_after_login_cleanup(
                login_enabled,
                || {
                    effects.borrow_mut().push(UninstallEffect::DisableLogin);
                    disable_login
                },
                || async {
                    effects.borrow_mut().push(UninstallEffect::RemoveRuntime);
                    removed
                },
                || {
                    settle_start_at_login(
                        Ok(true),
                        |enabled| {
                            assert!(enabled, "a restore only ever puts the registration back");
                            effects.borrow_mut().push(UninstallEffect::RestoreLogin);
                            restore_write
                        },
                        || restore_observed,
                        |checked| effects.borrow_mut().push(UninstallEffect::RenderLogin(checked)),
                        || effects.borrow_mut().push(UninstallEffect::ReportLoginFailure),
                    )
                },
                |failure| effects.borrow_mut().push(UninstallEffect::ReportFailure(failure)),
            ),
        );
        (outcome, effects.into_inner())
    }

    /// The same uninstall with a restore that succeeds.
    #[cfg(feature = "bundled-runtime")]
    fn uninstall_effects(
        login_enabled: Result<bool, String>,
        disable_login: Result<(), String>,
        removed: Result<(), UninstallFailure>,
    ) -> Vec<UninstallEffect> {
        uninstall_run(login_enabled, disable_login, removed, Ok(()), Ok(true)).1
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_clears_an_enabled_login_item_before_removing_the_private_runtime() {
        assert_eq!(
            uninstall_run(Ok(true), Ok(()), Ok(()), Ok(()), Ok(true)),
            (
                UninstallOutcome::Removed,
                vec![UninstallEffect::DisableLogin, UninstallEffect::RemoveRuntime],
            ),
        );
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_leaves_an_already_disabled_login_item_alone() {
        assert_eq!(
            uninstall_effects(Ok(false), Ok(()), Ok(())),
            vec![UninstallEffect::RemoveRuntime]
        );
        // The removal failed, but this uninstall never disabled anything, so
        // there is no registration of its own to put back.
        assert_eq!(
            uninstall_effects(Ok(false), Ok(()), Err(UninstallFailure::Blocked)),
            vec![
                UninstallEffect::RemoveRuntime,
                UninstallEffect::ReportFailure(UninstallFailure::Blocked)
            ],
        );
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_restores_the_login_item_it_cleared_when_the_removal_does_not_happen() {
        // The application is still installed, so the login registration this
        // uninstall cleared has to come back before the failure is reported,
        // including when the user chose to keep the files.
        for failure in [
            UninstallFailure::Blocked,
            UninstallFailure::Failed,
            UninstallFailure::Declined,
        ] {
            assert_eq!(
                uninstall_run(Ok(true), Ok(()), Err(failure), Ok(()), Ok(true)),
                (
                    UninstallOutcome::Kept,
                    vec![
                        UninstallEffect::DisableLogin,
                        UninstallEffect::RemoveRuntime,
                        UninstallEffect::RestoreLogin,
                        UninstallEffect::RenderLogin(true),
                        UninstallEffect::ReportFailure(failure),
                    ],
                ),
            );
        }
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_reports_a_login_item_it_could_not_restore() {
        // Clearing succeeded, the removal did not happen, and putting the
        // registration back failed too. The checkbox shows what the OS now
        // holds, the login failure is reported, the uninstall failure is still
        // reported, and nothing reaches the success dialog or the exit.
        let lost = vec![
            UninstallEffect::DisableLogin,
            UninstallEffect::RemoveRuntime,
            UninstallEffect::RestoreLogin,
            UninstallEffect::RenderLogin(false),
            UninstallEffect::ReportLoginFailure,
            UninstallEffect::ReportFailure(UninstallFailure::Failed),
        ];
        assert_eq!(
            uninstall_run(
                Ok(true),
                Ok(()),
                Err(UninstallFailure::Failed),
                Err("enable failed".to_owned()),
                Ok(false)
            ),
            (UninstallOutcome::KeptWithoutLogin, lost),
        );
        // A write that claims success but reads back disabled is the same loss.
        assert_eq!(
            uninstall_run(Ok(true), Ok(()), Err(UninstallFailure::Failed), Ok(()), Ok(false)).0,
            UninstallOutcome::KeptWithoutLogin,
        );
        // So is a write whose result cannot be read back; the checkbox then
        // falls back to unchecked.
        let (outcome, effects) = uninstall_run(
            Ok(true),
            Ok(()),
            Err(UninstallFailure::Failed),
            Ok(()),
            Err("state unavailable".to_owned()),
        );
        assert_eq!(outcome, UninstallOutcome::KeptWithoutLogin);
        assert!(effects.contains(&UninstallEffect::RenderLogin(false)));
        assert!(effects.ends_with(&[
            UninstallEffect::ReportLoginFailure,
            UninstallEffect::ReportFailure(UninstallFailure::Failed)
        ]));
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn uninstall_fails_closed_when_the_login_item_cannot_be_cleared() {
        // Clearing failed, so the Runtime is never touched: no success dialog,
        // no exit, and the user is told the uninstall failed. Nothing was
        // disabled, so nothing is restored either.
        assert_eq!(
            uninstall_effects(Ok(true), Err("disable failed".to_owned()), Ok(())),
            vec![
                UninstallEffect::DisableLogin,
                UninstallEffect::ReportFailure(UninstallFailure::Failed)
            ],
        );
        // The registration could not even be inspected — same answer, and
        // nothing is disabled on a state the shell could not read.
        assert_eq!(
            uninstall_effects(Err("state unavailable".to_owned()), Ok(()), Ok(())),
            vec![UninstallEffect::ReportFailure(UninstallFailure::Failed)],
        );
        assert_eq!(
            uninstall_run(Ok(true), Err("disable failed".to_owned()), Ok(()), Ok(()), Ok(true)).0,
            UninstallOutcome::Kept,
        );
    }

    #[derive(Debug, PartialEq, Eq)]
    enum LoginEffect {
        Write(bool),
        Render(bool),
        ReportFailure,
    }

    fn settle_login(
        requested: Result<bool, String>,
        write: Result<(), String>,
        observed: Result<bool, String>,
    ) -> (bool, Vec<LoginEffect>) {
        let effects = std::cell::RefCell::new(Vec::new());
        let settled = settle_start_at_login(
            requested,
            |enabled| {
                effects.borrow_mut().push(LoginEffect::Write(enabled));
                write
            },
            || observed,
            |checked| effects.borrow_mut().push(LoginEffect::Render(checked)),
            || effects.borrow_mut().push(LoginEffect::ReportFailure),
        );
        (settled, effects.into_inner())
    }

    #[test]
    fn start_at_login_writes_once_and_draws_the_state_it_reads_back() {
        for enabled in [true, false] {
            assert_eq!(
                settle_login(Ok(enabled), Ok(()), Ok(enabled)),
                (true, vec![LoginEffect::Write(enabled), LoginEffect::Render(enabled)]),
            );
        }
    }

    #[test]
    fn start_at_login_reports_every_unsettled_write_once_without_retrying() {
        // The write failed: the checkbox shows the registration that remains.
        assert_eq!(
            settle_login(Ok(true), Err("enable failed".to_owned()), Ok(false)),
            (
                false,
                vec![
                    LoginEffect::Write(true),
                    LoginEffect::Render(false),
                    LoginEffect::ReportFailure,
                ],
            ),
        );
        // A failed enable (e.g. locked pre-existing file) shows OFF even if a
        // stale file still reads back true on disk.
        assert_eq!(
            settle_login(Ok(true), Err("enable failed".to_owned()), Ok(true)),
            (
                false,
                vec![
                    LoginEffect::Write(true),
                    LoginEffect::Render(false),
                    LoginEffect::ReportFailure,
                ],
            ),
        );
        // The write claimed success but the OS reads back the other state.
        assert_eq!(
            settle_login(Ok(false), Ok(()), Ok(true)),
            (
                false,
                vec![
                    LoginEffect::Write(false),
                    LoginEffect::Render(true),
                    LoginEffect::ReportFailure,
                ],
            ),
        );
        // The state cannot be read back, so the checkbox falls back to unchecked.
        assert_eq!(
            settle_login(Ok(true), Ok(()), Err("state unavailable".to_owned())),
            (
                false,
                vec![
                    LoginEffect::Write(true),
                    LoginEffect::Render(false),
                    LoginEffect::ReportFailure,
                ],
            ),
        );
        // The toggle could not learn what to request: nothing is written, and
        // the checkbox is still redrawn from a fresh read.
        assert_eq!(
            settle_login(Err("state unavailable".to_owned()), Ok(()), Ok(true)),
            (false, vec![LoginEffect::Render(true), LoginEffect::ReportFailure]),
        );
    }

    #[test]
    fn terminal_failure_reveals_only_hidden_login_startup_once() {
        // Manual launch (closed to tray): a failed launch or recovery opens NOTHING.
        let manual = native_frame::InitialMainWindowGate::new(false);
        assert!(!should_reveal_on_bootstrap_failure(
            &manual,
            BootstrapPhase::Failed,
            BootstrapTrigger::Launch
        ));
        assert!(!should_reveal_on_bootstrap_failure(
            &manual,
            BootstrapPhase::Failed,
            BootstrapTrigger::Recovery
        ));
        assert!(!should_reveal_on_bootstrap_failure(
            &manual,
            BootstrapPhase::Ready,
            BootstrapTrigger::Launch
        ));

        // Hidden login launch: reveals on initial launch failure once, NEVER on later recovery.
        let login = native_frame::InitialMainWindowGate::new(true);
        assert!(!login.should_show_on_ready());
        assert!(!should_reveal_on_bootstrap_failure(
            &login,
            BootstrapPhase::Ready,
            BootstrapTrigger::Launch
        ));
        assert!(!should_reveal_on_bootstrap_failure(
            &login,
            BootstrapPhase::Failed,
            BootstrapTrigger::Recovery
        ));
        assert!(!should_reveal_on_bootstrap_failure(
            &login,
            BootstrapPhase::Failed,
            BootstrapTrigger::RecoveryReplace
        ));
        assert!(should_reveal_on_bootstrap_failure(
            &login,
            BootstrapPhase::Failed,
            BootstrapTrigger::Launch
        ));
        login.mark_revealed();
        assert!(!should_reveal_on_bootstrap_failure(
            &login,
            BootstrapPhase::Failed,
            BootstrapTrigger::Launch
        ));

        // Hidden login launch already opened by the user and later closed to tray: opens NOTHING.
        let opened_then_closed = native_frame::InitialMainWindowGate::new(true);
        assert!(!opened_then_closed.should_show_on_ready());
        opened_then_closed.mark_revealed();
        assert!(!should_reveal_on_bootstrap_failure(
            &opened_then_closed,
            BootstrapPhase::Failed,
            BootstrapTrigger::Launch
        ));
    }

    #[test]
    fn reconnect_watcher_kind_watches_recoverable_failures_and_never_user_stops() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        assert_eq!(
            reconnect_watcher_kind(&BootstrapStatus::ready(&origin, 1, BootstrapNoticeCode::Ready)),
            None
        );
        assert_eq!(
            reconnect_watcher_kind(&BootstrapStatus::failed(
                &origin,
                1,
                BootstrapNotice::new(BootstrapNoticeCode::ExternalServiceUnavailable),
                true,
            )),
            Some(ReconnectWatcherKind::External)
        );
        for recoverable in [
            BootstrapNoticeCode::ReadyTimeout,
            BootstrapNoticeCode::DatabaseMigrationTimeout,
            BootstrapNoticeCode::LauncherExited,
            BootstrapNoticeCode::RuntimeSpawnFailed,
            BootstrapNoticeCode::RuntimeDiscoveryFailed,
            BootstrapNoticeCode::RuntimeStopFailed,
        ] {
            assert_eq!(
                reconnect_watcher_kind(&BootstrapStatus::failed(
                    &origin,
                    1,
                    BootstrapNotice::new(recoverable),
                    true,
                )),
                Some(ReconnectWatcherKind::Recovery),
                "{recoverable:?} must start passive recovery watcher"
            );
        }
        // User Stop, ownership conflicts, and hard refusals must NOT auto-reconnect.
        for terminal in [
            BootstrapNoticeCode::RuntimeStopped,
            BootstrapNoticeCode::RuntimeOwnershipLost,
            BootstrapNoticeCode::InvalidOrigin,
            BootstrapNoticeCode::RuntimeNotFound,
            BootstrapNoticeCode::RuntimeInstallFailed,
            BootstrapNoticeCode::InsufficientDiskSpace,
            BootstrapNoticeCode::DatabaseDiskFull,
            BootstrapNoticeCode::TakeoverUnrecoveredCli,
        ] {
            assert_eq!(
                reconnect_watcher_kind(&BootstrapStatus::rejected(terminal, true)),
                None,
                "{terminal:?} must never start passive reconnect watcher"
            );
        }
    }

    #[tokio::test(start_paused = true)]
    async fn passive_reconnect_loop_reattaches_once_origin_becomes_ready() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        let activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
        let generation = Arc::new(AtomicU64::new(7));
        let probes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let reattach_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let handed_off = Arc::new(Mutex::new(Vec::<BootstrapStatus>::new()));

        let probes_c = probes.clone();
        let reattach_calls_c = reattach_calls.clone();
        let handed_off_c = handed_off.clone();
        let ready_origin = origin.clone();

        run_passive_reconnect_loop(
            Duration::from_millis(5),
            activity.clone(),
            generation.clone(),
            7,
            None,
            || false,
            || true,
            move || {
                let attempt = probes_c.fetch_add(1, Ordering::SeqCst);
                async move {
                    if attempt < 2 {
                        ReconnectProbe::NotReady
                    } else {
                        ReconnectProbe::Ready
                    }
                }
            },
            || {},
            move || {
                reattach_calls_c.fetch_add(1, Ordering::SeqCst);
                let ready = BootstrapStatus::ready(&ready_origin, 1, BootstrapNoticeCode::Ready);
                async move { Some(ready) }
            },
            move |status, activity| {
                assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
                handed_off_c.lock().unwrap().push(status);
            },
            |_| {},
        )
        .await;

        assert_eq!(probes.load(Ordering::SeqCst), 3);
        assert_eq!(reattach_calls.load(Ordering::SeqCst), 1);
        let statuses = handed_off.lock().unwrap();
        assert_eq!(statuses.len(), 1);
        assert_eq!(statuses[0].phase, BootstrapPhase::Ready);
        assert_eq!(statuses[0].origin, origin.as_str());
    }

    #[tokio::test(start_paused = true)]
    async fn explicit_stop_cancels_active_reconnect_wait_even_when_origin_later_becomes_ready() {
        let dir = tempfile::tempdir().expect("tempdir");
        let marker_path = dir
            .path()
            .join(avibe_runtime_host::update_status::SHELL_CONNECTION_FILE);
        let store = avibe_runtime_host::update_status::ShellConnectionStore::new(marker_path.clone());
        store.set_reconnecting().expect("write reconnecting state");
        assert!(marker_path.exists());

        let activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
        let generation = Arc::new(AtomicU64::new(3));
        let ready = Arc::new(AtomicBool::new(false));
        let first_poll = Arc::new(tokio::sync::Notify::new());
        let reattach_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let handed_off = Arc::new(std::sync::atomic::AtomicUsize::new(0));

        let ready_c = ready.clone();
        let first_poll_c = first_poll.clone();
        let reattach_calls_c = reattach_calls.clone();
        let handed_off_c = handed_off.clone();
        let watcher = tokio::spawn(run_passive_reconnect_loop(
            Duration::from_millis(10),
            activity.clone(),
            generation.clone(),
            3,
            None,
            || false,
            || true,
            move || {
                first_poll_c.notify_one();
                let is_ready = ready_c.load(Ordering::SeqCst);
                async move {
                    if is_ready {
                        ReconnectProbe::Ready
                    } else {
                        ReconnectProbe::NotReady
                    }
                }
            },
            || {},
            move || {
                reattach_calls_c.fetch_add(1, Ordering::SeqCst);
                let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
                async move { Some(BootstrapStatus::ready(&origin, 1, BootstrapNoticeCode::Ready)) }
            },
            move |_, _| {
                handed_off_c.fetch_add(1, Ordering::SeqCst);
            },
            |_| {},
        ));

        // Let the passive reconnect watcher run at least one NotReady poll.
        first_poll.notified().await;

        // Perform user-initiated Stop while the watcher is waiting, then
        // return activity to IDLE (as `stop_runtime` does once stop finishes)
        // and let the service become ready again later.
        assert!(claim_stop_and_cancel_reconnect(&activity, &generation, false, || {
            store.clear().expect("clear marker");
        }));
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_STOP);
        assert!(!marker_path.exists());

        activity.store(ACTIVITY_IDLE, Ordering::SeqCst);
        ready.store(true, Ordering::SeqCst);

        tokio::time::timeout(Duration::from_secs(2), watcher)
            .await
            .expect("watcher exits promptly after Stop")
            .expect("watcher task succeeds");

        assert_eq!(reattach_calls.load(Ordering::SeqCst), 0);
        assert_eq!(handed_off.load(Ordering::SeqCst), 0);
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_IDLE);
        assert!(!marker_path.exists());
    }

    #[tokio::test(start_paused = true)]
    async fn failed_bootstrap_arms_reconnecting_before_releasing_activity_so_stop_cannot_be_overwritten() {
        let dir = tempfile::tempdir().expect("tempdir");
        let marker_path = dir
            .path()
            .join(avibe_runtime_host::update_status::SHELL_CONNECTION_FILE);
        let store = avibe_runtime_host::update_status::ShellConnectionStore::new(marker_path.clone());
        let activity = Arc::new(AtomicU8::new(ACTIVITY_BOOTSTRAP));
        let generation = Arc::new(AtomicU64::new(4));

        let activity_during_arm = activity.clone();
        let generation_during_arm = generation.clone();
        let observed_generation = finish_failed_bootstrap_and_release_activity(
            &activity,
            &generation,
            true,
            || false,
            |reconnecting| {
                assert!(reconnecting);
                // Reconnect state MUST be published while bootstrap still owns
                // activity, so Stop Runtime cannot run ahead of us and later
                // have its clear overwritten.
                assert_eq!(activity_during_arm.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
                assert!(!claim_stop_and_cancel_reconnect(
                    &activity_during_arm,
                    &generation_during_arm,
                    false,
                    || {},
                ));
                store.set_reconnecting().expect("write reconnecting marker");
            },
        )
        .expect("arms passive reconnect generation");

        assert_eq!(observed_generation, 5);
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_IDLE);
        assert!(marker_path.exists());

        // Immediately after release, user clicks Stop Runtime before the watcher even starts.
        assert!(claim_stop_and_cancel_reconnect(&activity, &generation, false, || {
            store.clear().expect("clear marker on stop");
        }));
        assert_eq!(generation.load(Ordering::SeqCst), 6);
        assert!(!marker_path.exists());
        activity.store(ACTIVITY_IDLE, Ordering::SeqCst);

        // Even if the watcher is now spawned with the pre-Stop generation and
        // the origin is ready, it exits immediately and leaves the marker absent.
        let reattach_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let reattach_c = reattach_calls.clone();
        run_passive_reconnect_loop(
            Duration::from_millis(5),
            activity.clone(),
            generation.clone(),
            observed_generation,
            None,
            || false,
            || true,
            || async { ReconnectProbe::Ready },
            || {},
            move || {
                reattach_c.fetch_add(1, Ordering::SeqCst);
                let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
                async move { Some(BootstrapStatus::ready(&origin, 1, BootstrapNoticeCode::Ready)) }
            },
            |_, _| {},
            |_| {},
        )
        .await;

        assert_eq!(reattach_calls.load(Ordering::SeqCst), 0);
        assert!(!marker_path.exists());

        // Non-recoverable failure clears before releasing activity and returns None.
        store.set_reconnecting().expect("seed marker");
        activity.store(ACTIVITY_BOOTSTRAP, Ordering::SeqCst);
        let cleared_while_bootstrap = Arc::new(AtomicBool::new(false));
        let cleared_c = cleared_while_bootstrap.clone();
        let act_c = activity.clone();
        assert_eq!(
            finish_failed_bootstrap_and_release_activity(
                &activity,
                &generation,
                false,
                || false,
                |reconnecting| {
                    assert!(!reconnecting);
                    assert_eq!(act_c.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
                    store.clear().expect("clear marker");
                    cleared_c.store(true, Ordering::SeqCst);
                },
            ),
            None
        );
        assert!(cleared_while_bootstrap.load(Ordering::SeqCst));
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_IDLE);
        assert!(!marker_path.exists());
    }

    #[tokio::test(start_paused = true)]
    async fn explicit_stop_during_inflight_probe_and_runtime_removal_cancel_reconnect_wait() {
        // Case 1: Stop runs while a reconnect `/ready` probe is already in flight
        // and finishes back to IDLE before the probe returns Ready.
        let activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
        let generation = Arc::new(AtomicU64::new(11));
        let probe_entered = Arc::new(tokio::sync::Notify::new());
        let probe_release = Arc::new(tokio::sync::Notify::new());
        let reattach_calls = Arc::new(std::sync::atomic::AtomicUsize::new(0));

        let entered_c = probe_entered.clone();
        let release_c = probe_release.clone();
        let reattach_c = reattach_calls.clone();
        let watcher = tokio::spawn(run_passive_reconnect_loop(
            Duration::from_millis(5),
            activity.clone(),
            generation.clone(),
            11,
            None,
            || false,
            || true,
            move || {
                let entered = entered_c.clone();
                let release = release_c.clone();
                async move {
                    entered.notify_one();
                    release.notified().await;
                    ReconnectProbe::Ready
                }
            },
            || {},
            move || {
                reattach_c.fetch_add(1, Ordering::SeqCst);
                let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
                async move { Some(BootstrapStatus::ready(&origin, 1, BootstrapNoticeCode::Ready)) }
            },
            |_, _| {},
            |_| {},
        ));

        probe_entered.notified().await;
        let cleared = Arc::new(AtomicBool::new(false));
        let cleared_c = cleared.clone();
        assert!(claim_stop_and_cancel_reconnect(&activity, &generation, false, || {
            cleared_c.store(true, Ordering::SeqCst);
        }));
        assert!(cleared.load(Ordering::SeqCst));
        activity.store(ACTIVITY_IDLE, Ordering::SeqCst);
        probe_release.notify_one();

        tokio::time::timeout(Duration::from_secs(2), watcher)
            .await
            .expect("watcher exits after in-flight probe sees cancelled generation")
            .expect("watcher task succeeds");
        assert_eq!(reattach_calls.load(Ordering::SeqCst), 0);

        // Case 2: Runtime removal also cancels an active reconnect wait.
        #[cfg(feature = "bundled-runtime")]
        {
            let removal_activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
            let removal_generation = Arc::new(AtomicU64::new(20));
            let removal_reattach = Arc::new(std::sync::atomic::AtomicUsize::new(0));
            let removal_entered = Arc::new(tokio::sync::Notify::new());
            let removal_release = Arc::new(tokio::sync::Notify::new());

            let r_entered = removal_entered.clone();
            let r_release = removal_release.clone();
            let r_reattach = removal_reattach.clone();
            let removal_watcher = tokio::spawn(run_passive_reconnect_loop(
                Duration::from_millis(5),
                removal_activity.clone(),
                removal_generation.clone(),
                20,
                None,
                || false,
                || true,
                move || {
                    let entered = r_entered.clone();
                    let release = r_release.clone();
                    async move {
                        entered.notify_one();
                        release.notified().await;
                        ReconnectProbe::Ready
                    }
                },
                || {},
                move || {
                    r_reattach.fetch_add(1, Ordering::SeqCst);
                    let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
                    async move { Some(BootstrapStatus::ready(&origin, 1, BootstrapNoticeCode::Ready)) }
                },
                |_, _| {},
                |_| {},
            ));

            removal_entered.notified().await;
            assert!(claim_removal_and_cancel_reconnect(
                &removal_activity,
                &removal_generation,
                || {}
            ));
            removal_activity.store(ACTIVITY_IDLE, Ordering::SeqCst);
            removal_release.notify_one();

            tokio::time::timeout(Duration::from_secs(2), removal_watcher)
                .await
                .expect("removal cancels active reconnect watcher")
                .expect("removal watcher task succeeds");
            assert_eq!(removal_reattach.load(Ordering::SeqCst), 0);
        }
    }

    #[test]
    fn recovery_replace_delay_grows_and_caps_at_one_hour() {
        assert_eq!(recovery_replace_delay(0), Duration::from_secs(5 * 60));
        assert_eq!(recovery_replace_delay(1), Duration::from_secs(10 * 60));
        assert_eq!(recovery_replace_delay(2), Duration::from_secs(20 * 60));
        assert_eq!(recovery_replace_delay(3), Duration::from_secs(40 * 60));
        assert_eq!(recovery_replace_delay(4), Duration::from_secs(60 * 60));
        assert_eq!(recovery_replace_delay(10), Duration::from_secs(60 * 60));

        let start = std::time::Instant::now();
        let failed_at = start + Duration::from_secs(150);
        let initial = RecoveryEscalation::new(start);
        assert_eq!(
            initial.next_replace_deadline(BootstrapTrigger::Recovery, failed_at),
            start + Duration::from_secs(5 * 60)
        );
        let after_first_replace = initial.next_attempt();
        assert_eq!(
            after_first_replace.next_replace_deadline(BootstrapTrigger::RecoveryReplace, failed_at),
            failed_at + Duration::from_secs(10 * 60)
        );
        assert_eq!(
            initial.next_replace_deadline(BootstrapTrigger::Retry, failed_at),
            failed_at + Duration::from_secs(5 * 60)
        );
    }

    #[tokio::test(start_paused = true)]
    async fn passive_reconnect_loop_escalates_to_replacement_after_deadline_and_respects_stop() {
        // Case 1: unanswered past deadline escalates once, claiming ACTIVITY_BOOTSTRAP.
        let activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
        let generation = Arc::new(AtomicU64::new(31));
        let probes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let escalations = Arc::new(std::sync::atomic::AtomicUsize::new(0));

        let probes_c = probes.clone();
        let escalations_c = escalations.clone();
        let deadline = tokio::time::Instant::now().into_std() + Duration::from_millis(25);
        run_passive_reconnect_loop(
            Duration::from_millis(5),
            activity.clone(),
            generation.clone(),
            31,
            Some(deadline),
            || false,
            || true,
            move || {
                probes_c.fetch_add(1, Ordering::SeqCst);
                async { ReconnectProbe::NotReady }
            },
            || {},
            || async { unreachable!("origin never became ready") },
            |_, _| unreachable!("origin never became ready"),
            move |act| {
                assert_eq!(act.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
                escalations_c.fetch_add(1, Ordering::SeqCst);
            },
        )
        .await;

        // Every 5 ms, and the fifth finds the deadline reached.
        assert_eq!(probes.load(Ordering::SeqCst), 5);
        assert_eq!(escalations.load(Ordering::SeqCst), 1);
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);

        // Case 2: explicit Stop during an in-flight NotReady probe past the
        // deadline cancels escalation too.
        let stop_activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
        let stop_generation = Arc::new(AtomicU64::new(41));
        let stop_escalations = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let probe_entered = Arc::new(tokio::sync::Notify::new());
        let probe_release = Arc::new(tokio::sync::Notify::new());

        let entered_c = probe_entered.clone();
        let release_c = probe_release.clone();
        let stop_esc_c = stop_escalations.clone();
        let watcher = tokio::spawn(run_passive_reconnect_loop(
            Duration::from_millis(5),
            stop_activity.clone(),
            stop_generation.clone(),
            41,
            Some(tokio::time::Instant::now().into_std()),
            || false,
            || true,
            move || {
                let entered = entered_c.clone();
                let release = release_c.clone();
                async move {
                    entered.notify_one();
                    release.notified().await;
                    ReconnectProbe::NotReady
                }
            },
            || {},
            || async { None },
            |_, _| {},
            move |_| {
                stop_esc_c.fetch_add(1, Ordering::SeqCst);
            },
        ));

        probe_entered.notified().await;
        assert!(claim_stop_and_cancel_reconnect(
            &stop_activity,
            &stop_generation,
            false,
            || {}
        ));
        stop_activity.store(ACTIVITY_IDLE, Ordering::SeqCst);
        probe_release.notify_one();

        tokio::time::timeout(Duration::from_secs(2), watcher)
            .await
            .expect("watcher exits without escalating after Stop")
            .expect("watcher task succeeds");
        assert_eq!(stop_escalations.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn failed_shell_connection_marker_writes_and_clears_are_retried() {
        let dir = tempfile::tempdir().expect("tempdir");
        let marker_path = dir
            .path()
            .join(avibe_runtime_host::update_status::SHELL_CONNECTION_FILE);
        let store = avibe_runtime_host::update_status::ShellConnectionStore::new(marker_path.clone());

        let reconnecting = AtomicBool::new(false);
        let sync_pending = AtomicBool::new(false);

        // 1. Initial write fails due to transient filesystem error: reconnecting
        //    becomes true, sync_pending stays true, and a subsequent
        //    apply_shell_connection_marker(..., true, ...) retries the write
        //    instead of short-circuiting on `previous == true`.
        assert!(!apply_shell_connection_marker(
            &reconnecting,
            &sync_pending,
            true,
            || Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "disk busy")),
            || unreachable!("should not clear while arming"),
        ));
        assert!(reconnecting.load(Ordering::SeqCst));
        assert!(sync_pending.load(Ordering::SeqCst));
        assert!(!marker_path.exists());

        assert!(apply_shell_connection_marker(
            &reconnecting,
            &sync_pending,
            true,
            || store.set_reconnecting(),
            || unreachable!("should not clear while arming"),
        ));
        assert!(!sync_pending.load(Ordering::SeqCst));
        assert!(marker_path.exists());

        // 2. Passive watcher tick retry also recovers a failed write.
        store.clear().expect("remove marker");
        sync_pending.store(true, Ordering::SeqCst);
        assert!(reconcile_shell_connection_marker(
            &reconnecting,
            &sync_pending,
            || store.set_reconnecting(),
            || unreachable!("reconnecting is true"),
        ));
        assert!(!sync_pending.load(Ordering::SeqCst));
        assert!(marker_path.exists());

        // 3. Clearing fails once while attaching: sync_pending stays true and
        //    reconcile_shell_connection_marker retries while attached.
        assert!(!apply_shell_connection_marker(
            &reconnecting,
            &sync_pending,
            false,
            || unreachable!("should not write while clearing"),
            || Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "transient sharing violation",
            )),
        ));
        assert!(!reconnecting.load(Ordering::SeqCst));
        assert!(sync_pending.load(Ordering::SeqCst));
        assert!(marker_path.exists());

        assert!(reconcile_shell_connection_marker(
            &reconnecting,
            &sync_pending,
            || unreachable!("reconnecting is false"),
            || store.clear(),
        ));
        assert!(!sync_pending.load(Ordering::SeqCst));
        assert!(!marker_path.exists());

        // 4. Subsequent ticks are a fast no-op once synced.
        assert!(!reconcile_shell_connection_marker(
            &reconnecting,
            &sync_pending,
            || unreachable!("no disk I/O once synced"),
            || unreachable!("no disk I/O once synced"),
        ));
    }

    #[tokio::test(start_paused = true)]
    async fn failed_marker_removal_during_stop_retries_independently_of_cancelled_watchers() {
        let dir = tempfile::tempdir().expect("tempdir");
        let marker_path = dir
            .path()
            .join(avibe_runtime_host::update_status::SHELL_CONNECTION_FILE);
        let store = avibe_runtime_host::update_status::ShellConnectionStore::new(marker_path.clone());
        store.set_reconnecting().expect("seed marker");

        let activity = Arc::new(AtomicU8::new(ACTIVITY_IDLE));
        let generation = Arc::new(AtomicU64::new(5));
        let reconnecting = Arc::new(AtomicBool::new(true));
        let sync_pending = Arc::new(AtomicBool::new(false));
        let retry_running = Arc::new(AtomicBool::new(true));
        let attempts = Arc::new(std::sync::atomic::AtomicUsize::new(0));

        // Stop cancels watchers and attempts to clear the marker, hitting a
        // transient I/O error.
        let rec_stop = reconnecting.clone();
        let pend_stop = sync_pending.clone();
        assert!(claim_stop_and_cancel_reconnect(&activity, &generation, false, || {
            assert!(!apply_shell_connection_marker(
                &rec_stop,
                &pend_stop,
                false,
                || unreachable!("clearing on stop"),
                || Err(std::io::Error::new(
                    std::io::ErrorKind::PermissionDenied,
                    "transient busy during stop",
                )),
            ));
        }));
        activity.store(ACTIVITY_IDLE, Ordering::SeqCst);
        assert!(!reconnecting.load(Ordering::SeqCst));
        assert!(sync_pending.load(Ordering::SeqCst));
        assert!(marker_path.exists());

        // With NO monitor and NO reconnect watcher running (activity == IDLE),
        // the independent retry loop retries until clear succeeds and exits.
        let rec_loop = reconnecting.clone();
        let pend_loop = sync_pending.clone();
        let attempts_loop = attempts.clone();
        let store_loop = store.clone();
        run_shell_connection_sync_retry_loop(
            Duration::from_millis(5),
            sync_pending.clone(),
            retry_running.clone(),
            move || {
                let n = attempts_loop.fetch_add(1, Ordering::SeqCst);
                let _ = reconcile_shell_connection_marker(
                    &rec_loop,
                    &pend_loop,
                    || unreachable!("reconnecting is false after stop"),
                    || {
                        if n == 0 {
                            Err(std::io::Error::new(std::io::ErrorKind::PermissionDenied, "still busy"))
                        } else {
                            store_loop.clear()
                        }
                    },
                );
            },
        )
        .await;

        assert_eq!(attempts.load(Ordering::SeqCst), 2);
        assert!(!sync_pending.load(Ordering::SeqCst));
        assert!(!retry_running.load(Ordering::SeqCst));
        assert!(!marker_path.exists());
    }

    #[derive(Debug, PartialEq, Eq)]
    enum RecoveryEffect {
        HandOff,
        StopNotifications,
        SpawnBootstrap,
        RetainOwnership,
    }

    fn readiness_recovery_effects(handed_off: bool, retained: bool) -> (bool, Vec<RecoveryEffect>) {
        let effects = std::cell::RefCell::new(Vec::new());
        let stop = recover_after_readiness_loss(
            || {
                effects.borrow_mut().push(RecoveryEffect::HandOff);
                handed_off
            },
            || effects.borrow_mut().push(RecoveryEffect::StopNotifications),
            || effects.borrow_mut().push(RecoveryEffect::SpawnBootstrap),
            || {
                effects.borrow_mut().push(RecoveryEffect::RetainOwnership);
                retained
            },
        );
        (stop, effects.into_inner())
    }

    #[test]
    fn readiness_recovery_gives_up_notifications_only_after_the_hand_off_succeeds() {
        assert_eq!(
            readiness_recovery_effects(true, false),
            (
                true,
                vec![
                    RecoveryEffect::HandOff,
                    RecoveryEffect::StopNotifications,
                    RecoveryEffect::SpawnBootstrap,
                ]
            ),
        );
    }

    #[test]
    fn a_failed_hand_off_keeps_the_notification_connection_and_the_monitor() {
        // Navigation failed, so the shell is still on the abandoned origin. The
        // monitor takes its ownership back and keeps watching with a live
        // connection instead of running mute for the rest of the session.
        let (stop, effects) = readiness_recovery_effects(false, true);
        assert!(!stop);
        assert_eq!(effects, vec![RecoveryEffect::HandOff, RecoveryEffect::RetainOwnership]);
        // Ownership that cannot be retaken belongs to another run, so this
        // monitor exits — still without tearing down that run's connection.
        let (stop, effects) = readiness_recovery_effects(false, false);
        assert!(stop);
        assert_eq!(effects, vec![RecoveryEffect::HandOff, RecoveryEffect::RetainOwnership]);
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn an_unverified_removal_deletes_the_private_files_only_with_consent() {
        let unique = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let root = std::env::temp_dir().join(format!("avibe-shell-consent-{}-{unique}", std::process::id()));
        let installs = root.join("installs");
        let backends = root.join("backends");
        std::fs::create_dir_all(installs.join("1.0.0")).unwrap();
        std::fs::create_dir_all(backends.join("opencode")).unwrap();
        std::fs::write(installs.join("1.0.0").join("python"), b"runtime bytes").unwrap();
        std::fs::write(backends.join("opencode").join("bin"), b"backend bytes").unwrap();
        std::fs::write(root.join("unrelated"), b"unrelated state").unwrap();
        // The bundle is missing, so the Runtime's own CLI can never run to
        // confirm that its installs stopped.
        let host = bundled_runtime_host(
            root.join("missing-bundle"),
            installs.clone(),
            backends.clone(),
            BootstrapLog::disabled(),
        )
        .unwrap();
        let files_remain = || installs.join("1.0.0").join("python").exists() && backends.join("opencode").exists();
        let asked = std::cell::Cell::new(0);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();

        runtime.block_on(async {
            // Keeping the files is the answer unless the user says otherwise.
            let declined = remove_private_runtime_with_consent(&host, None, || {
                asked.set(asked.get() + 1);
                async { false }
            })
            .await;
            assert_eq!(declined, Err(UninstallFailure::Declined));
            assert_eq!(asked.get(), 1);
            assert!(files_remain());

            // Something answering at the origin keeps every file, and the user
            // is never offered the override.
            let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let answering = LoopbackOrigin::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
            std::thread::spawn(move || listener.incoming().for_each(drop));
            let blocked = remove_private_runtime_with_consent(&host, Some(&answering), || {
                asked.set(asked.get() + 1);
                async { true }
            })
            .await;
            assert_eq!(blocked, Err(UninstallFailure::Blocked));
            assert_eq!(asked.get(), 1);
            assert!(files_remain());

            let removed = remove_private_runtime_with_consent(&host, None, || async { true }).await;
            assert_eq!(removed, Ok(()));
        });
        assert!(!installs.exists() && !backends.exists());
        assert_eq!(std::fs::read(root.join("unrelated")).unwrap(), b"unrelated state");
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(feature = "bundled-runtime")]
    #[test]
    fn native_uninstall_copy_uses_the_first_supported_system_locale() {
        let chinese =
            native_uninstall_catalog_for_locales(["fr-FR", "zh-Hant-TW", "en-US"].into_iter().map(str::to_owned));
        let english =
            native_uninstall_catalog_for_locales(["fr-FR", "en-US", "zh-Hans-CN"].into_iter().map(str::to_owned));

        assert_ne!(chinese.menu_label, english.menu_label);
        assert_ne!(chinese.confirm_message, english.confirm_message);
        for catalog in [&chinese, &english] {
            for copy in [
                &catalog.failure_message,
                &catalog.blocked_title,
                &catalog.blocked_message,
                &catalog.unverified_title,
                &catalog.unverified_message,
                &catalog.unverified_delete,
                &catalog.unverified_keep,
            ] {
                assert!(!copy.is_empty());
            }
        }
        assert_ne!(chinese.blocked_message, english.blocked_message);
        assert_ne!(chinese.unverified_message, english.unverified_message);
    }

    #[test]
    fn a_navigation_failure_is_retryable_without_losing_the_ready_origin() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").expect("a loopback origin");
        let ready = BootstrapStatus::ready(&origin, 4, BootstrapNoticeCode::Ready);
        let mut links = DeepLinks::default();
        links.receive(["avibe://session/retry"]);
        let navigation = links.bootstrap_navigation(&ready).unwrap();

        let failed = workbench_navigation_failure_status(&ready, &origin);
        links.observe_bootstrap(&failed);

        assert_eq!(failed.phase, BootstrapPhase::Failed);
        assert_eq!(failed.origin, origin.as_str());
        assert_eq!(failed.attempt, ready.attempt);
        assert_eq!(failed.notice.code, BootstrapNoticeCode::WorkbenchNavigationFailed);
        assert!(failed.retryable);
        assert_eq!(links.bootstrap_navigation(&ready).unwrap().url(), navigation.url());
    }

    #[test]
    fn a_recreated_window_keeps_bootstrap_ownership_during_handoff() {
        let activity = AtomicU8::new(ACTIVITY_BOOTSTRAP);
        let generation = AtomicU64::new(2);
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").unwrap();
        let ready = BootstrapStatus::ready(&origin, 1, BootstrapNoticeCode::Ready);
        let mut links = DeepLinks::default();
        links.receive(["avibe://session/recreated"]);
        let navigation = links.bootstrap_navigation(&ready).unwrap();

        assert_eq!(
            complete_workbench_handoff(&activity, &generation, 1),
            WorkbenchHandoff::RetryCurrentWindow
        );
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_BOOTSTRAP);
        assert!(!links.commit_navigation(&navigation, true, 1, generation.load(Ordering::SeqCst)));
        let replacement = links.bootstrap_navigation(&ready).unwrap();
        assert_eq!(replacement.url(), navigation.url());
        assert_eq!(
            complete_workbench_handoff(&activity, &generation, 2),
            WorkbenchHandoff::Monitor
        );
        assert!(links.commit_navigation(&replacement, true, 2, generation.load(Ordering::SeqCst)));
        assert_eq!(links.bootstrap_navigation(&ready).unwrap().url().path(), "/");
    }

    #[test]
    fn an_unchanged_window_enters_monitoring_after_handoff() {
        let activity = AtomicU8::new(ACTIVITY_BOOTSTRAP);
        let generation = AtomicU64::new(2);

        assert_eq!(
            complete_workbench_handoff(&activity, &generation, 2),
            WorkbenchHandoff::Monitor
        );
        assert_eq!(activity.load(Ordering::SeqCst), ACTIVITY_MONITOR);
    }

    #[test]
    fn the_bootstrap_page_is_recognized_as_each_platform_loads_it() {
        for raw in [
            // macOS, as WKWebView reports the bundled page.
            "tauri://localhost",
            "tauri://localhost/",
            "tauri://localhost/index.html",
            // Windows (WebView2).
            "http://tauri.localhost/",
            "http://tauri.localhost/index.html",
        ] {
            assert!(is_bootstrap_page_url(&Url::parse(raw).expect("test URL")), "{raw}");
        }
        for raw in [
            "tauri://localhost/account/index.html",
            "tauri://localhost/account",
            "tauri://localhost?view=instances",
            "tauri://localhost/?view=instances",
            "tauri://localhost#x",
            "tauri://example.com",
            "tauri://example.com/",
            "tauri://localhost:443",
            "tauri://localhost:8080/",
            "tauri://user@localhost",
            "tauri://user:pass@localhost/",
            "http://tauri.localhost:5123/",
            "http://user@tauri.localhost/",
            "avibe://localhost",
            "http://tauri.localhost/account/index.html",
            "https://tauri.localhost/",
            "http://127.0.0.1:5123",
            "http://127.0.0.1:5123/",
            "about:blank",
        ] {
            assert!(!is_bootstrap_page_url(&Url::parse(raw).expect("test URL")), "{raw}");
        }
    }

    /// `bootstrap_status`, Try again (`bootstrap_retry`) and Installation help
    /// (`open_install_docs`) all pass this gate first. On macOS it refused the
    /// page as WKWebView loads it, so all three failed there.
    #[test]
    fn the_bootstrap_commands_admit_the_main_window_on_each_platform_url() {
        use tauri::{WebviewUrl, WebviewWindowBuilder};

        let app = tauri::test::mock_app();
        let window = |label: &str, raw: &str| {
            WebviewWindowBuilder::new(&app, label, WebviewUrl::External(Url::parse(raw).expect("test URL")))
                .build()
                .expect("mock window");
            app.get_webview(label).expect("mock webview")
        };
        let main = window(MAIN_WINDOW, "tauri://localhost");
        assert_eq!(ensure_shell_ui(&main), Ok(()));
        for raw in ["tauri://localhost/index.html", "http://tauri.localhost/"] {
            main.navigate(Url::parse(raw).expect("test URL")).expect("navigate");
            assert_eq!(ensure_shell_ui(&main), Ok(()), "{raw}");
        }
        for raw in ["http://127.0.0.1:5123/", "tauri://localhost/account/index.html"] {
            main.navigate(Url::parse(raw).expect("test URL")).expect("navigate");
            assert!(ensure_shell_ui(&main).is_err(), "{raw}");
        }
        let other = window("pet", "tauri://localhost");
        assert!(ensure_shell_ui(&other).is_err(), "only the main window");
    }

    #[test]
    fn navigation_is_confined_to_the_shell_or_the_active_runtime_listener() {
        let origin = LoopbackOrigin::parse("http://127.0.0.1:5123").expect("a loopback origin");

        assert!(navigation_is_allowed(
            &Url::parse("tauri://localhost/index.html").expect("shell URL"),
            None
        ));
        assert!(navigation_is_allowed(
            &Url::parse("http://127.0.0.1:5123/show/session/").expect("Workbench URL"),
            Some(&origin)
        ));
        for raw in [
            "http://127.0.0.1:5124/",
            "http://192.168.1.10:5123/",
            "https://avibe.bot/",
            // The Vault sandbox loads only as a frame, which the native
            // policy answers before this rule (`macos_vault_window`).
            "https://sandbox.avibe.bot/v/31abc4f6/index.html",
        ] {
            assert!(
                !navigation_is_allowed(&Url::parse(raw).expect("test URL"), Some(&origin)),
                "{raw} must not leave the active listener"
            );
        }
    }

    #[test]
    fn only_bare_http_origins_are_treated_as_runtime_rebinds() {
        for raw in [
            "http://192.168.1.10:5123/",
            "http://localhost:5123",
            "http://[2001:db8::1]:5123/",
        ] {
            assert!(is_runtime_rebind_target(&Url::parse(raw).expect("test URL")), "{raw}");
        }
        for raw in [
            "https://192.168.1.10:5123/",
            "http://192.168.1.10/",
            "http://192.168.1.10:5123/settings",
            "http://user@192.168.1.10:5123/",
            "http://192.168.1.10:5123/?next=remote",
        ] {
            assert!(!is_runtime_rebind_target(&Url::parse(raw).expect("test URL")), "{raw}");
        }
    }

    #[test]
    fn only_web_destinations_leave_for_the_system_browser() {
        for raw in [
            "https://auth.openai.com/oauth/authorize?client_id=avibe&state=s",
            "http://127.0.0.1:5123/show/page",
        ] {
            assert_eq!(
                new_window_decision(&Url::parse(raw).expect("test URL")),
                NewWindowDecision::OpenInSystemBrowser,
                "{raw}"
            );
        }
        for raw in [
            "about:blank",
            "javascript:alert(1)",
            "data:text/html,<p>hi</p>",
            "blob:http://127.0.0.1:5123/7f1c",
            "file:///etc/hosts",
            "mailto:someone@example.com",
            "avibe://open",
            "tauri://localhost/index.html",
        ] {
            assert_eq!(
                new_window_decision(&Url::parse(raw).expect("test URL")),
                NewWindowDecision::Deny,
                "{raw}"
            );
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn the_computer_use_guide_marker_and_resume_link_match_their_readers() {
        assert!(DESKTOP_COMPUTER_USE_MARKER.starts_with("if (window.self === window.top)"));
        assert!(DESKTOP_COMPUTER_USE_MARKER.contains("'__AVIBE_DESKTOP_COMPUTER_USE__'"));
        let ui = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../ui/src");
        let shell = std::fs::read_to_string(ui.join("lib/desktopShell.ts")).unwrap();
        assert!(shell.contains("window.__AVIBE_DESKTOP_COMPUTER_USE__ !== true"));
        for command in ["'computer_use_enable'", "'computer_use_open_permission'"] {
            assert!(shell.contains(command), "the Workbench must invoke {command}");
        }
        let target = avibe_runtime_host::deep_link::parse_deep_link(COMPUTER_USE_SETUP_DEEP_LINK).unwrap();
        assert_eq!(target.path(), "/settings/computer-use");
        assert!(std::fs::read_to_string(ui.join("lib/applicationRoutes.ts"))
            .unwrap()
            .contains("'/settings/computer-use'"));
    }
}
