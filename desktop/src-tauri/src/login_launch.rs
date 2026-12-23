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

use crate::updater;

pub(crate) const LOGIN_ARG: &str = "--login";

#[cfg(target_os = "macos")]
const XPC_SERVICE_NAME_ENV: &str = "XPC_SERVICE_NAME";

/// Whether `args` carries an explicit interactive destination (deep link, Show
/// launcher, or updater URL) that should open the window even beside `--login`.
pub(crate) fn has_interactive_startup_arg(args: &[String]) -> bool {
    args.iter().any(|arg| {
        arg == updater::OPEN_URL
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

/// Decides whether this process started from OS Start at Login and should stay
/// in the menu bar / tray without opening the main window.
pub(crate) fn should_start_hidden_now(expected_agent_label: &str, args: &[String]) -> bool {
    #[cfg(target_os = "macos")]
    let xpc = std::env::var(XPC_SERVICE_NAME_ENV).ok();
    #[cfg(not(target_os = "macos"))]
    let xpc: Option<String> = None;

    is_login_launch(cfg!(target_os = "macos"), xpc.as_deref(), expected_agent_label, args)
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

    pub(super) type HKEY = isize;
    pub(super) const HKEY_CURRENT_USER: HKEY = 0x8000_0001u32 as i32 as isize;
    pub(super) const HKEY_LOCAL_MACHINE: HKEY = 0x8000_0002u32 as i32 as isize;

    const ERROR_SUCCESS: u32 = 0;
    const KEY_READ: u32 = 0x0002_0019;
    const KEY_SET_VALUE: u32 = 0x0000_0002;
    const REG_SZ: u32 = 1;

    #[link(name = "advapi32")]
    extern "system" {
        fn RegOpenKeyExW(
            hkey: HKEY,
            lp_sub_key: *const u16,
            ul_options: u32,
            sam_desired: u32,
            phk_result: *mut HKEY,
        ) -> u32;
        fn RegQueryValueExW(
            hkey: HKEY,
            lp_value_name: *const u16,
            lp_reserved: *mut u32,
            lp_type: *mut u32,
            lp_data: *mut u8,
            lpcb_data: *mut u32,
        ) -> u32;
        fn RegSetValueExW(
            hkey: HKEY,
            lp_value_name: *const u16,
            reserved: u32,
            dw_type: u32,
            lp_data: *const u8,
            cb_data: u32,
        ) -> u32;
        fn RegCloseKey(hkey: HKEY) -> u32;
        #[cfg(test)]
        pub(super) fn RegCreateKeyExW(
            hkey: HKEY,
            lp_sub_key: *const u16,
            reserved: u32,
            lp_class: *const u16,
            dw_options: u32,
            sam_desired: u32,
            lp_security_attributes: *const core::ffi::c_void,
            phk_result: *mut HKEY,
            lpdw_disposition: *mut u32,
        ) -> u32;
        #[cfg(test)]
        pub(super) fn RegDeleteKeyW(hkey: HKEY, lp_sub_key: *const u16) -> u32;
    }

    pub(super) struct RegKeyGuard(pub(super) HKEY);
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

    pub(super) fn read_reg_sz(root: HKEY, subkey: &str, name: &str) -> Option<String> {
        let subkey_w = wide(subkey);
        let name_w = wide(name);
        let mut handle: HKEY = 0;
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
            .chunks_exact(2)
            .map(|chunk| u16::from_le_bytes([chunk[0], chunk[1]]))
            .collect();
        while units.last() == Some(&0) {
            units.pop();
        }
        String::from_utf16(&units).ok()
    }

    pub(super) fn write_reg_sz(root: HKEY, subkey: &str, name: &str, value: &str) -> bool {
        let subkey_w = wide(subkey);
        let name_w = wide(name);
        let value_w = wide(value);
        let mut handle: HKEY = 0;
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
    pub(super) fn upgrade_run_value_in_key(root: HKEY, subkey: &str, name: &str, current_exe: &str) -> bool {
        let Some(existing) = read_reg_sz(root, subkey, name) else {
            return false;
        };
        let Some(upgraded) = windows_legacy_run_value_with_login_arg(&existing, current_exe) else {
            return false;
        };
        write_reg_sz(root, subkey, name, &upgraded)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
        let _ = Command::new("/bin/launchctl").args(["bootout", &target]).status();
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

        // 3. Control: direct spawn.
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
