//! Login-launch detection and tray-only startup policy across macOS and Windows.
//!
//! - **macOS:** launchd sets `XPC_SERVICE_NAME` to the LaunchAgent's `<key>Label</key>`
//!   (`package_info().name`, `"Avibe"`), whereas Finder/Dock opens carry
//!   `"application.<bundle-id>..."` and terminal opens carry `"0"` or unset.
//!   This detects both new and earlier (`rc13`/3.2.15) `Avibe.plist` entries
//!   without rewriting the plist or triggering macOS background-item notices.
//! - **Windows:** Start at Login passes [`LOGIN_ARG`] (`--login`) in the `Run`
//!   registry command. On startup, an existing `Run\Avibe` entry whose value is
//!   an exact match for the current executable without `--login` is upgraded
//!   once in place without touching `StartupApproved\Run`.

#[cfg(any(target_os = "macos", test))]
use std::path::Path;

use crate::updater;

pub(crate) const LOGIN_ARG: &str = "--login";

#[cfg(target_os = "macos")]
const XPC_SERVICE_NAME_ENV: &str = "XPC_SERVICE_NAME";

/// What an Agent's shell carries (`core/caller_context.py`; `tests/test_local_caller.py` compares the two lists).
const CALLER_MARKS: [&str; 15] = [
    "AVIBE_SESSION_ID",
    "AVIBE_RUN_ID",
    "AVIBE_CALLER_SOURCE",
    "AVIBE_CALLER_BACKEND",
    "AVIBE_NATIVE_SESSION_ID",
    "AVIBE_CALLER_PLATFORM",
    "AVIBE_CALLER_USER_ID",
    "AVIBE_CALLER_CHANNEL_ID",
    "AVIBE_CALLER_SESSION_KEY",
    "AVIBE_CALLER_MESSAGE_ID",
    "AVIBE_CALLER_WORKSPACE_ID",
    "AVIBE_CALLER_REMOTE",
    "AVIBE_CALLER_RESOURCE_CONTEXT",
    "AVIBE_SPEECH_CALL",
    "AVIBE_OPENCODE_CALLER_CONTEXT_PATH",
];

#[cfg(target_os = "macos")]
const MAX_PLIST_BYTES: u64 = 64 * 1024;

/// Tracks whether this process currently holds one macOS
/// `NSApplication.disableRelaunchOnLogin` count (0 or 1).
///
/// Updates store the latest desired state atomically and converge on the main
/// thread so startup, tray toggles, take-over hand-over, and failed writes stay
/// strictly balanced and cannot invert order across threads.
#[cfg(any(target_os = "macos", test))]
#[derive(Default)]
pub(crate) struct MacosRelaunchSync {
    desired_disabled: std::sync::atomic::AtomicBool,
    applied_disabled: std::sync::atomic::AtomicBool,
}

#[cfg(any(target_os = "macos", test))]
impl MacosRelaunchSync {
    pub(crate) fn set_desired(&self, start_at_login_enabled: bool) {
        self.desired_disabled
            .store(start_at_login_enabled, std::sync::atomic::Ordering::SeqCst);
    }

    pub(crate) fn apply_on_main(&self, disable_relaunch: impl FnOnce(), enable_relaunch: impl FnOnce()) {
        let desired = self.desired_disabled.load(std::sync::atomic::Ordering::SeqCst);
        let previous = self.applied_disabled.swap(desired, std::sync::atomic::Ordering::SeqCst);
        match (previous, desired) {
            (false, true) => disable_relaunch(),
            (true, false) => enable_relaunch(),
            (false, false) | (true, true) => {}
        }
    }
}

#[cfg(target_os = "macos")]
fn apply_macos_relaunch_on_main(app: &tauri::AppHandle) {
    use objc2::MainThreadMarker;
    use objc2_app_kit::NSApplication;
    use tauri::Manager;

    let Some(mtm) = MainThreadMarker::new() else {
        return;
    };
    let Some(sync) = app.try_state::<MacosRelaunchSync>() else {
        return;
    };
    let ns_app = NSApplication::sharedApplication(mtm);
    sync.apply_on_main(|| ns_app.disableRelaunchOnLogin(), || ns_app.enableRelaunchOnLogin());
}

#[cfg(target_os = "macos")]
pub(crate) fn sync_macos_relaunch_on_login(app: &tauri::AppHandle, start_at_login_enabled: bool) {
    use tauri::Manager;

    let Some(sync) = app.try_state::<MacosRelaunchSync>() else {
        return;
    };
    sync.set_desired(start_at_login_enabled);
    if objc2::MainThreadMarker::new().is_some() {
        apply_macos_relaunch_on_main(app);
    } else {
        let handle = app.clone();
        let _ = app.run_on_main_thread(move || apply_macos_relaunch_on_main(&handle));
    }
}

/// Validates the XML LaunchAgent plist written by `tauri-plugin-autostart` so
/// 0-byte, half-written, disabled, wrong-label, or dangling-executable files
/// never display as ON.
#[cfg(any(target_os = "macos", test))]
pub(crate) fn is_valid_macos_launch_agent_plist(
    raw: &str,
    expected_label: &str,
    exe_exists: impl Fn(&Path) -> bool,
) -> bool {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || !trimmed.contains("<plist")
        || !trimmed.ends_with("</plist>")
        || !trimmed.contains("<dict>")
        || !trimmed.contains("</dict>")
    {
        return false;
    }
    if plist_key_value_tag(trimmed, "Label").as_deref() != Some(expected_label) {
        return false;
    }
    if !plist_key_is_true(trimmed, "RunAtLoad") {
        return false;
    }
    if plist_key_is_true(trimmed, "Disabled") {
        return false;
    }
    let Some(exe) = plist_first_program_argument(trimmed) else {
        return false;
    };
    exe.starts_with('/') && exe_exists(Path::new(&exe))
}

#[cfg(any(target_os = "macos", test))]
fn xml_unescape(value: &str) -> String {
    value
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&apos;", "'")
}

#[cfg(any(target_os = "macos", test))]
fn after_plist_key<'a>(text: &'a str, key: &str) -> Option<&'a str> {
    let needle = format!("<key>{key}</key>");
    let idx = text.find(&needle)?;
    Some(text[idx + needle.len()..].trim_start())
}

#[cfg(any(target_os = "macos", test))]
fn plist_key_value_tag(text: &str, key: &str) -> Option<String> {
    let rest = after_plist_key(text, key)?;
    let inner = rest.strip_prefix("<string>")?;
    let end = inner.find("</string>")?;
    Some(xml_unescape(inner[..end].trim()))
}

#[cfg(any(target_os = "macos", test))]
fn plist_key_is_true(text: &str, key: &str) -> bool {
    after_plist_key(text, key).is_some_and(|rest| rest.starts_with("<true/>") || rest.starts_with("<true />"))
}

#[cfg(any(target_os = "macos", test))]
fn plist_first_program_argument(text: &str) -> Option<String> {
    let rest = after_plist_key(text, "ProgramArguments")?;
    let array_body = rest.strip_prefix("<array>")?;
    let array_end = array_body.find("</array>")?;
    let body = array_body[..array_end].trim_start();
    let inner = body.strip_prefix("<string>")?;
    let end = inner.find("</string>")?;
    let exe = xml_unescape(inner[..end].trim());
    (!exe.is_empty()).then_some(exe)
}

/// Extracts the executable path from a Windows `Run` command string.
#[cfg(any(windows, test))]
pub(crate) fn extract_windows_run_executable(value: &str) -> Option<&str> {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Some(rest) = trimmed.strip_prefix('"') {
        let end = rest.find('"')?;
        let exe = rest[..end].trim();
        return (!exe.is_empty()).then_some(exe);
    }
    let exe = trimmed.strip_suffix(LOGIN_ARG).map(str::trim_end).unwrap_or(trimmed);
    (!exe.is_empty()).then_some(exe)
}

#[cfg(target_os = "macos")]
fn read_bounded_utf8(path: &Path, max_bytes: u64) -> Option<String> {
    let meta = std::fs::metadata(path).ok()?;
    if !meta.is_file() || meta.len() == 0 || meta.len() > max_bytes {
        return None;
    }
    std::fs::read_to_string(path).ok()
}

/// Returns whether Start at Login is truthfully enabled: `plugin_enabled` is
/// true AND the persisted OS entry is valid and points to an existing file.
///
/// On Windows, `tauri-plugin-autostart` already checks `StartupApproved\Run`
/// inside `is_enabled()`, and we additionally verify the target executable
/// exists. On macOS, no unprivileged OS query exposes the System Settings >
/// Login Items toggle for a legacy `~/Library/LaunchAgents/Avibe.plist`
/// (verified on macOS Sequoia: `launchctl print-disabled` and `SMAppService`
/// do not reflect it, and `sfltool dumpbtm` requires root), so truthfulness
/// checks file presence, plist structure/keys, and executable existence.
pub(crate) fn effective_start_at_login(app_name: &str, plugin_enabled: bool) -> bool {
    if !plugin_enabled {
        return false;
    }
    #[cfg(target_os = "macos")]
    {
        let Some(home) = std::env::var_os("HOME").map(std::path::PathBuf::from) else {
            return false;
        };
        let plist_path = home
            .join("Library")
            .join("LaunchAgents")
            .join(format!("{app_name}.plist"));
        read_bounded_utf8(&plist_path, MAX_PLIST_BYTES)
            .is_some_and(|raw| is_valid_macos_launch_agent_plist(&raw, app_name, |p| p.is_file()))
    }
    #[cfg(windows)]
    {
        win_registry::registered_run_target_exists(app_name)
    }
    #[cfg(not(any(target_os = "macos", windows)))]
    {
        let _ = app_name;
        true
    }
}

/// Whether `args` carries an explicit interactive destination (deep link, Show
/// launcher, or updater URL) that should open the window even beside `--login`.
pub(crate) fn has_interactive_startup_arg(args: &[String]) -> bool {
    args.iter().any(|arg| {
        arg == "avibe://open"
            || arg == updater::OPEN_URL
            || avibe_runtime_host::deep_link::parse_deep_link(arg).is_some()
            || avibe_runtime_host::show_entry::parse_link(arg).is_some()
    })
}

/// Pure login-launch classifier shared by startup and unit tests.
pub(crate) fn is_login_launch(
    is_macos: bool,
    xpc_service_name: Option<&str>,
    expected_agent_label: &str,
    args: &[String],
) -> bool {
    if has_interactive_startup_arg(args) {
        return false;
    }
    if is_macos {
        !expected_agent_label.is_empty() && xpc_service_name == Some(expected_agent_label)
    } else {
        args.iter().any(|arg| arg == LOGIN_ARG)
    }
}

/// Pure helper for [`take_login_launch_at_startup`]: reads the macOS
/// LaunchAgent environment variable once and invokes `clear_xpc_env` so no
/// child process or fallback update relaunch can inherit it.
fn classify_and_consume_login_env(
    is_macos: bool,
    expected_agent_label: &str,
    args: &[String],
    read_xpc_env: impl FnOnce() -> Option<String>,
    clear_xpc_env: impl FnOnce(),
) -> bool {
    let xpc = if is_macos {
        let value = read_xpc_env();
        if value.is_some() {
            clear_xpc_env();
        }
        value
    } else {
        None
    };
    is_login_launch(is_macos, xpc.as_deref(), expected_agent_label, args)
}

/// An Agent may open the App for its user, and the App then starts with that
/// Agent's marks. Whoever sits at its window is the user: kept, they would pass
/// to every child and make it refuse what only the user may do, such as
/// binding. Called at the very start of `run()`, before any thread reads the
/// environment.
pub(crate) fn drop_caller_marks() {
    for name in CALLER_MARKS {
        std::env::remove_var(name);
    }
}

/// Decides at the very start of `run()` (single-threaded, before Tauri builds
/// any threads) whether this process started from OS Start at Login and should
/// stay in the menu bar / tray without opening the main window.
///
/// On macOS, removes `XPC_SERVICE_NAME` from this process's environment after
/// reading it so neither the spawned Runtime nor a fallback `app.restart()`
/// relaunch can inherit `"Avibe"`.
pub(crate) fn take_login_launch_at_startup(expected_agent_label: &str, args: &[String]) -> bool {
    #[cfg(target_os = "macos")]
    {
        classify_and_consume_login_env(
            true,
            expected_agent_label,
            args,
            || std::env::var(XPC_SERVICE_NAME_ENV).ok(),
            || std::env::remove_var(XPC_SERVICE_NAME_ENV),
        )
    }
    #[cfg(not(target_os = "macos"))]
    {
        classify_and_consume_login_env(false, expected_agent_label, args, || None, || {})
    }
}

/// Whether macOS should activate the app ignoring other apps at launch.
/// Hidden login launches keep focus with the user's active app and avoid
/// triggering an unprompted App Lock Touch ID sheet with no window behind it.
#[cfg(any(target_os = "macos", test))]
pub(crate) const fn should_activate_ignoring_other_apps(start_hidden: bool) -> bool {
    !start_hidden
}

/// Filters arguments forwarded by `tauri-plugin-single-instance` from a second
/// launch. Returns `None` for a duplicate login-only launch (stays hidden in
/// tray) and `Some(filtered)` for interactive opens (empty `Vec` reveals the
/// main window).
pub(crate) fn single_instance_forward_args(args: Vec<String>) -> Option<Vec<String>> {
    if !args.is_empty() && args.iter().all(|arg| arg == LOGIN_ARG) {
        return None;
    }
    Some(args.into_iter().filter(|arg| arg != LOGIN_ARG).collect())
}

/// If an existing Windows `Run` value is an exact match for `current_exe`
/// written by an earlier Desktop version without `--login` (including the
/// trailing space written by `auto-launch`), returns the upgraded command with
/// `--login`. Any other value (already marked, another path, custom flags)
/// returns `None` and is left untouched.
#[cfg(any(windows, test))]
pub(crate) fn windows_legacy_run_value_with_login_arg(existing: &str, current_exe: &str) -> Option<String> {
    let trimmed = existing.trim();
    if trimmed.is_empty() || current_exe.is_empty() {
        return None;
    }
    if trimmed.eq_ignore_ascii_case(current_exe) {
        return Some(format!("{current_exe} {LOGIN_ARG}"));
    }
    let quoted = format!("\"{current_exe}\"");
    if trimmed.eq_ignore_ascii_case(&quoted) {
        return Some(format!("{quoted} {LOGIN_ARG}"));
    }
    None
}

#[cfg(windows)]
pub(crate) fn upgrade_legacy_windows_run_entry(app_name: &str) {
    let Ok(exe) = std::env::current_exe() else {
        return;
    };
    let current_exe = exe.display().to_string();
    const RUN_SUBKEY: &str = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run";
    let _ = win_registry::upgrade_run_value_in_key(win_registry::HKEY_CURRENT_USER, RUN_SUBKEY, app_name, &current_exe);
    let _ =
        win_registry::upgrade_run_value_in_key(win_registry::HKEY_LOCAL_MACHINE, RUN_SUBKEY, app_name, &current_exe);
}

#[cfg(windows)]
mod win_registry {
    use super::windows_legacy_run_value_with_login_arg;
    use std::ffi::OsStr;
    use std::os::windows::ffi::OsStrExt;
    use std::ptr;

    pub(super) type Hkey = isize;
    pub(super) const HKEY_CURRENT_USER: Hkey = 0x8000_0001u32 as i32 as isize;
    pub(super) const HKEY_LOCAL_MACHINE: Hkey = 0x8000_0002u32 as i32 as isize;

    const ERROR_SUCCESS: u32 = 0;
    const KEY_READ: u32 = 0x0002_0019;
    const KEY_SET_VALUE: u32 = 0x0000_0002;
    const REG_SZ: u32 = 1;

    #[link(name = "advapi32")]
    extern "system" {
        fn RegOpenKeyExW(
            hkey: Hkey,
            lp_sub_key: *const u16,
            ul_options: u32,
            sam_desired: u32,
            phk_result: *mut Hkey,
        ) -> u32;
        fn RegQueryValueExW(
            hkey: Hkey,
            lp_value_name: *const u16,
            lp_reserved: *mut u32,
            lp_type: *mut u32,
            lp_data: *mut u8,
            lpcb_data: *mut u32,
        ) -> u32;
        fn RegSetValueExW(
            hkey: Hkey,
            lp_value_name: *const u16,
            reserved: u32,
            dw_type: u32,
            lp_data: *const u8,
            cb_data: u32,
        ) -> u32;
        fn RegCloseKey(hkey: Hkey) -> u32;
        #[cfg(test)]
        pub(super) fn RegCreateKeyExW(
            hkey: Hkey,
            lp_sub_key: *const u16,
            reserved: u32,
            lp_class: *const u16,
            dw_options: u32,
            sam_desired: u32,
            lp_security_attributes: *const core::ffi::c_void,
            phk_result: *mut Hkey,
            lpdw_disposition: *mut u32,
        ) -> u32;
        #[cfg(test)]
        pub(super) fn RegDeleteKeyW(hkey: Hkey, lp_sub_key: *const u16) -> u32;
    }

    pub(super) struct RegKeyGuard(pub(super) Hkey);
    impl Drop for RegKeyGuard {
        fn drop(&mut self) {
            unsafe {
                let _ = RegCloseKey(self.0);
            }
        }
    }

    pub(super) fn wide(value: &str) -> Vec<u16> {
        OsStr::new(value).encode_wide().chain(std::iter::once(0)).collect()
    }

    pub(super) fn read_reg_sz(root: Hkey, subkey: &str, name: &str) -> Option<String> {
        let subkey_w = wide(subkey);
        let name_w = wide(name);
        let mut handle: Hkey = 0;
        if unsafe { RegOpenKeyExW(root, subkey_w.as_ptr(), 0, KEY_READ, &mut handle) } != ERROR_SUCCESS {
            return None;
        }
        let _guard = RegKeyGuard(handle);
        let mut reg_type: u32 = 0;
        let mut byte_len: u32 = 0;
        if unsafe {
            RegQueryValueExW(
                handle,
                name_w.as_ptr(),
                ptr::null_mut(),
                &mut reg_type,
                ptr::null_mut(),
                &mut byte_len,
            )
        } != ERROR_SUCCESS
            || reg_type != REG_SZ
            || byte_len == 0
        {
            return None;
        }
        let mut bytes = vec![0u8; byte_len as usize];
        if unsafe {
            RegQueryValueExW(
                handle,
                name_w.as_ptr(),
                ptr::null_mut(),
                &mut reg_type,
                bytes.as_mut_ptr(),
                &mut byte_len,
            )
        } != ERROR_SUCCESS
            || reg_type != REG_SZ
        {
            return None;
        }
        let mut units: Vec<u16> = bytes[..byte_len as usize]
            .as_chunks::<2>()
            .0
            .iter()
            .copied()
            .map(u16::from_le_bytes)
            .collect();
        while units.last() == Some(&0) {
            units.pop();
        }
        String::from_utf16(&units).ok()
    }

    pub(super) fn write_reg_sz(root: Hkey, subkey: &str, name: &str, value: &str) -> bool {
        let subkey_w = wide(subkey);
        let name_w = wide(name);
        let value_w = wide(value);
        let mut handle: Hkey = 0;
        if unsafe { RegOpenKeyExW(root, subkey_w.as_ptr(), 0, KEY_SET_VALUE, &mut handle) } != ERROR_SUCCESS {
            return false;
        }
        let _guard = RegKeyGuard(handle);
        let byte_len = (value_w.len() * std::mem::size_of::<u16>()) as u32;
        unsafe {
            RegSetValueExW(
                handle,
                name_w.as_ptr(),
                0,
                REG_SZ,
                value_w.as_ptr().cast::<u8>(),
                byte_len,
            ) == ERROR_SUCCESS
        }
    }

    /// Reads `name` under `root\subkey`; only when present and an exact match
    /// for `current_exe` without `--login`, rewrites it in place to add `--login`.
    /// Never creates missing keys/values and never touches `StartupApproved\Run`.
    pub(super) fn upgrade_run_value_in_key(root: Hkey, subkey: &str, name: &str, current_exe: &str) -> bool {
        let Some(existing) = read_reg_sz(root, subkey, name) else {
            return false;
        };
        let Some(upgraded) = windows_legacy_run_value_with_login_arg(&existing, current_exe) else {
            return false;
        };
        write_reg_sz(root, subkey, name, &upgraded)
    }

    /// Returns whether any registered `Run\<app_name>` value points to an
    /// existing executable file on disk.
    pub(super) fn registered_run_target_exists(app_name: &str) -> bool {
        const RUN_SUBKEY: &str = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run";
        for root in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
            if let Some(value) = read_reg_sz(root, RUN_SUBKEY, app_name) {
                if super::extract_windows_run_executable(&value).is_some_and(|exe| std::path::Path::new(exe).is_file())
                {
                    return true;
                }
            }
        }
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn macos_relaunch_sync_pairs_disable_and_enable_calls_strictly_with_switch_changes() {
        use std::cell::{Cell, RefCell};

        let sync = MacosRelaunchSync::default();
        let count = Cell::new(0i32);
        let events = RefCell::new(Vec::<&'static str>::new());
        let apply = |enabled: bool| {
            sync.set_desired(enabled);
            sync.apply_on_main(
                || {
                    count.set(count.get() + 1);
                    events.borrow_mut().push("disable");
                },
                || {
                    count.set(count.get() - 1);
                    events.borrow_mut().push("enable");
                },
            );
        };

        // Start with Start at Login OFF: macOS default stays untouched (0 calls).
        apply(false);
        assert_eq!(count.get(), 0);
        assert!(events.borrow().is_empty());

        // Failed enable (displayed stays false): still 0 calls.
        apply(false);
        assert_eq!(count.get(), 0);
        assert!(events.borrow().is_empty());

        // Switched ON (e.g. tray toggle or take-over hand-over): exactly 1 disable call.
        apply(true);
        assert_eq!(count.get(), 1);
        assert_eq!(*events.borrow(), vec!["disable"]);

        // Repeated ON (e.g. redundant sync or restore already ON): no second disable call.
        apply(true);
        assert_eq!(count.get(), 1);
        assert_eq!(*events.borrow(), vec!["disable"]);

        // Switched OFF: exactly 1 enable call restores AppKit counter to 0.
        apply(false);
        assert_eq!(count.get(), 0);
        assert_eq!(*events.borrow(), vec!["disable", "enable"]);

        // Repeated OFF: never decrements below 0.
        apply(false);
        assert_eq!(count.get(), 0);
        assert_eq!(*events.borrow(), vec!["disable", "enable"]);

        // Out-of-order cross-thread race: off-main sets ON, main-thread toggle sets OFF
        // before the queued main-thread apply runs -> final state converges to 0 without overshoot.
        sync.set_desired(true);
        sync.set_desired(false);
        sync.apply_on_main(
            || {
                count.set(count.get() + 1);
                events.borrow_mut().push("disable");
            },
            || {
                count.set(count.get() - 1);
                events.borrow_mut().push("enable");
            },
        );
        assert_eq!(count.get(), 0);
        assert_eq!(*events.borrow(), vec!["disable", "enable"]);

        // Start with Start at Login already ON: exactly 1 disable call at startup.
        let started_on = MacosRelaunchSync::default();
        let startup_count = Cell::new(0i32);
        started_on.set_desired(true);
        started_on.apply_on_main(
            || startup_count.set(startup_count.get() + 1),
            || startup_count.set(startup_count.get() - 1),
        );
        assert_eq!(startup_count.get(), 1);
    }

    #[test]
    fn macos_launch_agent_plist_validator_rejects_half_written_disabled_and_missing_exe() {
        let valid = concat!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n",
            "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" ",
            "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n",
            "<plist version=\"1.0\">\n  <dict>\n  ",
            "<key>Label</key>\n  <string>Avibe</string>\n  ",
            "<key>AssociatedBundleIdentifiers</key>\n  <array></array>\n  ",
            "<key>ProgramArguments</key>\n  ",
            "<array><string>/Applications/Avibe.app/Contents/MacOS/avibe-desktop</string></array>\n  ",
            "<key>RunAtLoad</key>\n  <true/>\n  ",
            "</dict>\n</plist>"
        );
        assert!(is_valid_macos_launch_agent_plist(valid, "Avibe", |p| {
            p == Path::new("/Applications/Avibe.app/Contents/MacOS/avibe-desktop")
        }));
        // Missing executable (app moved/deleted) -> false.
        assert!(!is_valid_macos_launch_agent_plist(valid, "Avibe", |_| false));
        // Wrong label -> false.
        assert!(!is_valid_macos_launch_agent_plist(valid, "Other", |_| true));
        // Empty / half-written / truncated plist -> false.
        assert!(!is_valid_macos_launch_agent_plist("", "Avibe", |_| true));
        assert!(!is_valid_macos_launch_agent_plist(
            &valid[..valid.len() / 2],
            "Avibe",
            |_| true
        ));
        // Disabled key set to true -> false.
        let disabled = valid.replace("<key>RunAtLoad</key>", "<key>Disabled</key><true/><key>RunAtLoad</key>");
        assert!(!is_valid_macos_launch_agent_plist(&disabled, "Avibe", |_| true));
        // RunAtLoad false -> false.
        let no_run = valid.replace("<true/>", "<false/>");
        assert!(!is_valid_macos_launch_agent_plist(&no_run, "Avibe", |_| true));
    }

    #[test]
    fn windows_run_target_extraction_handles_quoted_unquoted_and_login_arg() {
        assert_eq!(
            extract_windows_run_executable(r"C:\Program Files\Avibe\avibe-desktop.exe --login"),
            Some(r"C:\Program Files\Avibe\avibe-desktop.exe")
        );
        assert_eq!(
            extract_windows_run_executable(r#""C:\Program Files\Avibe\avibe-desktop.exe" --login"#),
            Some(r"C:\Program Files\Avibe\avibe-desktop.exe")
        );
        assert_eq!(
            extract_windows_run_executable(r"C:\Avibe\avibe-desktop.exe "),
            Some(r"C:\Avibe\avibe-desktop.exe")
        );
        assert_eq!(extract_windows_run_executable("   "), None);
    }

    #[test]
    fn startup_env_consumption_clears_macos_xpc_so_fallback_relaunch_opens_window() {
        let env_value = std::cell::RefCell::new(Some("Avibe".to_owned()));
        let first_hidden = classify_and_consume_login_env(
            true,
            "Avibe",
            &[],
            || env_value.borrow().clone(),
            || {
                *env_value.borrow_mut() = None;
            },
        );
        assert!(first_hidden);
        assert_eq!(*env_value.borrow(), None);
        // Any child process or fallback update relaunch sees no XPC_SERVICE_NAME -> opens window.
        let relaunch_hidden = classify_and_consume_login_env(
            true,
            "Avibe",
            &[],
            || env_value.borrow().clone(),
            || {
                *env_value.borrow_mut() = None;
            },
        );
        assert!(!relaunch_hidden);
        // Hidden login launch must not steal activation from other apps; manual launch does.
        assert!(!should_activate_ignoring_other_apps(first_hidden));
        assert!(should_activate_ignoring_other_apps(relaunch_hidden));
    }

    #[test]
    fn login_launch_detection_distinguishes_login_from_manual_and_deep_link_starts() {
        // macOS: LaunchAgent sets XPC_SERVICE_NAME to the agent label ("Avibe").
        assert!(is_login_launch(true, Some("Avibe"), "Avibe", &[]));
        // macOS: Finder / Dock launch sets "application.<bundle-id>..." -> opens window.
        assert!(!is_login_launch(
            true,
            Some("application.bot.avibe.desktop.12345.67890"),
            "Avibe",
            &[]
        ));
        // macOS: terminal / direct spawn sets "0" or unset -> opens window.
        assert!(!is_login_launch(true, Some("0"), "Avibe", &[]));
        assert!(!is_login_launch(true, None, "Avibe", &[]));
        // macOS: explicit interactive deep link still opens window even with label.
        assert!(!is_login_launch(
            true,
            Some("Avibe"),
            "Avibe",
            &["avibe://settings".to_owned()]
        ));

        // Windows: `--login` marks login start; absent opens window.
        assert!(is_login_launch(false, None, "Avibe", &[LOGIN_ARG.to_owned()]));
        assert!(!is_login_launch(false, None, "Avibe", &[]));
        assert!(!is_login_launch(false, None, "Avibe", &["--other".to_owned()]));
        // Windows: explicit deep link or updater URL beside `--login` still opens window.
        assert!(!is_login_launch(
            false,
            None,
            "Avibe",
            &[LOGIN_ARG.to_owned(), "avibe://open".to_owned()]
        ));
        assert!(!is_login_launch(
            false,
            None,
            "Avibe",
            &[LOGIN_ARG.to_owned(), updater::OPEN_URL.to_owned()]
        ));
    }

    #[test]
    fn single_instance_reveals_window_on_manual_reopen_and_ignores_duplicate_login_launch() {
        // Clicking the app while running in the tray forwards empty args -> shows main window.
        assert_eq!(single_instance_forward_args(vec![]), Some(vec![]));
        // A duplicate `--login` launch stays quiet in the tray.
        assert_eq!(single_instance_forward_args(vec![LOGIN_ARG.to_owned()]), None);
        // An interactive link beside `--login` strips `--login` and forwards the link.
        assert_eq!(
            single_instance_forward_args(vec![LOGIN_ARG.to_owned(), "avibe://settings".to_owned()]),
            Some(vec!["avibe://settings".to_owned()])
        );
    }

    #[test]
    fn windows_legacy_run_upgrade_matches_only_exact_unmarked_exe_values() {
        let exe = r"C:\Users\Alice\AppData\Local\Avibe\avibe-desktop.exe";
        // Exact value written by auto-launch 0.6.0 (with trailing space) or without.
        assert_eq!(
            windows_legacy_run_value_with_login_arg(&format!("{exe} "), exe),
            Some(format!("{exe} --login"))
        );
        assert_eq!(
            windows_legacy_run_value_with_login_arg(exe, exe),
            Some(format!("{exe} --login"))
        );
        // Case-insensitive path match on Windows.
        assert_eq!(
            windows_legacy_run_value_with_login_arg(&exe.to_ascii_lowercase(), exe),
            Some(format!("{exe} --login"))
        );
        // Quoted exact exe match preserves quoting.
        assert_eq!(
            windows_legacy_run_value_with_login_arg(&format!("\"{exe}\""), exe),
            Some(format!("\"{exe}\" --login"))
        );
        // Already upgraded, different executable, or custom arguments -> untouched.
        assert_eq!(
            windows_legacy_run_value_with_login_arg(&format!("{exe} --login"), exe),
            None
        );
        assert_eq!(
            windows_legacy_run_value_with_login_arg(&format!("{exe} --custom"), exe),
            None
        );
        assert_eq!(
            windows_legacy_run_value_with_login_arg(r"C:\Other\avibe-desktop.exe", exe),
            None
        );
        assert_eq!(windows_legacy_run_value_with_login_arg("", exe), None);
    }

    #[cfg(windows)]
    #[test]
    fn windows_registry_upgrade_rewrites_only_exact_existing_value_in_test_key() {
        use super::win_registry::{
            read_reg_sz, upgrade_run_value_in_key, wide, write_reg_sz, RegCreateKeyExW, RegDeleteKeyW, RegKeyGuard,
            HKEY_CURRENT_USER,
        };
        use std::ptr;

        let subkey = format!(r"Software\AvibeLoginLaunchTest_{}", std::process::id());
        let subkey_w = wide(&subkey);

        struct Cleanup(Vec<u16>);
        impl Drop for Cleanup {
            fn drop(&mut self) {
                unsafe {
                    let _ = RegDeleteKeyW(HKEY_CURRENT_USER, self.0.as_ptr());
                }
            }
        }
        let _cleanup = Cleanup(subkey_w.clone());

        let exe = r"C:\Users\Alice\AppData\Local\Avibe\avibe-desktop.exe";
        // Missing key: strict no-op, never creates the key or value.
        assert!(!upgrade_run_value_in_key(HKEY_CURRENT_USER, &subkey, "Avibe", exe));
        assert_eq!(read_reg_sz(HKEY_CURRENT_USER, &subkey, "Avibe"), None);

        // Create scratch test key and write legacy auto-launch format (trailing space).
        let mut handle = 0isize;
        let rc = unsafe {
            RegCreateKeyExW(
                HKEY_CURRENT_USER,
                subkey_w.as_ptr(),
                0,
                ptr::null(),
                0,
                0x000F_003F,
                ptr::null(),
                &mut handle,
                ptr::null_mut(),
            )
        };
        assert_eq!(rc, 0);
        let _guard = RegKeyGuard(handle);

        assert!(write_reg_sz(HKEY_CURRENT_USER, &subkey, "Avibe", &format!("{exe} ")));
        assert!(upgrade_run_value_in_key(HKEY_CURRENT_USER, &subkey, "Avibe", exe));
        assert_eq!(
            read_reg_sz(HKEY_CURRENT_USER, &subkey, "Avibe").as_deref(),
            Some(format!("{exe} --login").as_str())
        );
        // Second pass is a strict no-op.
        assert!(!upgrade_run_value_in_key(HKEY_CURRENT_USER, &subkey, "Avibe", exe));

        // Different path is never modified.
        assert!(write_reg_sz(
            HKEY_CURRENT_USER,
            &subkey,
            "Avibe",
            r"D:\Custom\avibe-desktop.exe"
        ));
        assert!(!upgrade_run_value_in_key(HKEY_CURRENT_USER, &subkey, "Avibe", exe));
        assert_eq!(
            read_reg_sz(HKEY_CURRENT_USER, &subkey, "Avibe").as_deref(),
            Some(r"D:\Custom\avibe-desktop.exe")
        );
    }

    /// Hosted-runner proof of macOS `XPC_SERVICE_NAME` for the exact rc13
    /// LaunchAgent plist (`Label = "Avibe"`) versus a hand-opened `.app` control
    /// (`/usr/bin/open`) and direct spawn. Strictly gated to GitHub-hosted
    /// runners so it never touches a personal Mac's launchd or UI.
    #[cfg(target_os = "macos")]
    #[test]
    fn hosted_macos_launch_agent_sets_xpc_service_name_and_hand_open_does_not() {
        if std::env::var("GITHUB_ACTIONS").as_deref() != Ok("true")
            || std::env::var("RUNNER_ENVIRONMENT").as_deref() != Ok("github-hosted")
        {
            return;
        }
        use std::os::unix::fs::PermissionsExt;
        use std::process::Command;
        use std::time::{Duration, Instant};

        let uid = unsafe { libc::getuid() };
        let domain = format!("gui/{uid}");
        let gui_ok = Command::new("/bin/launchctl")
            .args(["print", &domain])
            .status()
            .is_ok_and(|s| s.success());
        assert!(gui_ok, "hosted macOS runner must have an active {domain} session");

        let dir = tempfile::tempdir().expect("tempdir");
        let agent_out = dir.path().join("agent-xpc.txt");
        let hand_out = dir.path().join("hand-xpc.txt");
        let relaunch_out = dir.path().join("relaunch-xpc.txt");
        let direct_out = dir.path().join("direct-xpc.txt");

        // Build one real Mach-O binary so LaunchServices (`/usr/bin/open`) and
        // launchd both execute a native executable just like `avibe-desktop`.
        let probe_src = dir.path().join("xpc_probe.c");
        let agent_probe = dir.path().join("xpc_probe_agent");
        let app_dir = dir.path().join("AvibeControl.app");
        let macos_dir = app_dir.join("Contents/MacOS");
        std::fs::create_dir_all(&macos_dir).expect("macos dir");
        let hand_probe = macos_dir.join("probe");

        let c_source = |out_path: &std::path::Path| {
            format!(
                concat!(
                    "#include <stdio.h>\n",
                    "#include <stdlib.h>\n",
                    "int main(void) {{\n",
                    "  const char *v = getenv(\"XPC_SERVICE_NAME\");\n",
                    "  FILE *f = fopen({:?}, \"w\");\n",
                    "  if (f) {{ fputs(v ? v : \"\", f); fclose(f); }}\n",
                    "  return 0;\n",
                    "}}\n"
                ),
                out_path.to_str().expect("utf8 out path")
            )
        };
        let compile_probe = |out_path: &std::path::Path, bin_path: &std::path::Path| {
            std::fs::write(&probe_src, c_source(out_path)).expect("write c probe");
            let cc = Command::new("/usr/bin/cc")
                .args([probe_src.to_str().expect("src"), "-o", bin_path.to_str().expect("bin")])
                .status()
                .expect("run cc");
            assert!(cc.success(), "compile xpc probe failed");
            std::fs::set_permissions(bin_path, std::fs::Permissions::from_mode(0o755)).expect("chmod probe");
        };

        // 1. LaunchAgent with the exact rc13 plist layout (`auto-launch` LaunchAgent mode).
        compile_probe(&agent_out, &agent_probe);
        let plist_path = dir.path().join("Avibe.plist");
        let plist = format!(
            concat!(
                "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n",
                "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" ",
                "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n",
                "<plist version=\"1.0\">\n  <dict>\n  ",
                "<key>Label</key>\n  <string>Avibe</string>\n  ",
                "<key>AssociatedBundleIdentifiers</key>\n  <array></array>\n  ",
                "<key>ProgramArguments</key>\n  <array><string>{}</string></array>\n  ",
                "<key>RunAtLoad</key>\n  <true/>\n  ",
                "</dict>\n</plist>"
            ),
            agent_probe.display()
        );
        std::fs::write(&plist_path, plist).expect("write plist");

        struct BootoutGuard(String);
        impl Drop for BootoutGuard {
            fn drop(&mut self) {
                let _ = Command::new("/bin/launchctl").args(["bootout", &self.0]).status();
            }
        }
        let target = format!("{domain}/Avibe");
        let existing = Command::new("/bin/launchctl")
            .args(["print", &target])
            .status()
            .expect("launchctl print");
        assert!(
            !existing.success(),
            "refusing to touch pre-existing launchd job {target}"
        );
        let _guard = BootoutGuard(target);
        let boot = Command::new("/bin/launchctl")
            .args(["bootstrap", &domain, plist_path.to_str().expect("plist path")])
            .status()
            .expect("launchctl bootstrap");
        assert!(boot.success(), "launchctl bootstrap of rc13-shaped Avibe.plist failed");

        let deadline = Instant::now() + Duration::from_secs(10);
        while !agent_out.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let agent_xpc = std::fs::read_to_string(&agent_out).expect("LaunchAgent probe output");
        assert_eq!(agent_xpc, "Avibe");
        assert!(is_login_launch(true, Some(agent_xpc.as_str()), "Avibe", &[]));

        // 2. Control: hand-opened .app bundle via LaunchServices (`/usr/bin/open`).
        let info_plist = concat!(
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n",
            "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" ",
            "\"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n",
            "<plist version=\"1.0\"><dict>\n",
            "<key>CFBundleExecutable</key><string>probe</string>\n",
            "<key>CFBundleIdentifier</key><string>bot.avibe.desktop.xpc-control</string>\n",
            "<key>CFBundlePackageType</key><string>APPL</string>\n",
            "</dict></plist>\n"
        );
        std::fs::write(app_dir.join("Contents/Info.plist"), info_plist).expect("info plist");
        compile_probe(&hand_out, &hand_probe);
        let open_status = Command::new("/usr/bin/open")
            .args(["-n", "-W", app_dir.to_str().expect("app path")])
            .status()
            .expect("open control app");
        assert!(open_status.success(), "/usr/bin/open control failed");
        let deadline = Instant::now() + Duration::from_secs(10);
        while !hand_out.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let hand_xpc = std::fs::read_to_string(&hand_out).expect("hand-opened app probe output");
        assert_ne!(hand_xpc, "Avibe");
        assert!(!is_login_launch(true, Some(hand_xpc.as_str()), "Avibe", &[]));

        // 3. Control: updater relaunch (`/usr/bin/open -n -g`, matching Tauri's
        //    `restart_macos_app`) invoked from an older process that STILL has
        //    `XPC_SERVICE_NAME=Avibe` in its environment (e.g. rc13 -> rc14 update).
        compile_probe(&relaunch_out, &hand_probe);
        let relaunch_status = Command::new("/usr/bin/open")
            .env("XPC_SERVICE_NAME", "Avibe")
            .args(["-n", "-g", "-W", app_dir.to_str().expect("app path")])
            .status()
            .expect("open relaunch control app");
        assert!(relaunch_status.success(), "/usr/bin/open -n -g control failed");
        let deadline = Instant::now() + Duration::from_secs(10);
        while !relaunch_out.exists() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        let relaunch_xpc = std::fs::read_to_string(&relaunch_out).expect("relaunch control probe output");
        assert_ne!(
            relaunch_xpc, "Avibe",
            "/usr/bin/open -n -g must not pass XPC_SERVICE_NAME=Avibe to the relaunched app"
        );
        assert!(
            relaunch_xpc.starts_with("application.bot.avibe.desktop.xpc-control"),
            "expected LaunchServices application XPC_SERVICE_NAME, got {relaunch_xpc:?}"
        );
        assert!(!is_login_launch(true, Some(relaunch_xpc.as_str()), "Avibe", &[]));

        // 4. Control: direct spawn.
        let direct_probe = dir.path().join("xpc_probe_direct");
        compile_probe(&direct_out, &direct_probe);
        let direct_status = Command::new(&direct_probe)
            .env_remove("XPC_SERVICE_NAME")
            .status()
            .expect("direct probe");
        assert!(direct_status.success());
        let direct_xpc = std::fs::read_to_string(&direct_out).expect("direct probe output");
        assert!(!is_login_launch(true, Some(direct_xpc.as_str()), "Avibe", &[]));
    }
}
