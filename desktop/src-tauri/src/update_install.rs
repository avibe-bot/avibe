//! Replacement is a filesystem transaction; user state is never an input.
use tauri::AppHandle;

#[cfg(any(target_os = "macos", target_os = "windows"))]
use std::path::{Path, PathBuf};

#[cfg(any(target_os = "macos", target_os = "windows"))]
pub(crate) fn install_fs_lock() -> &'static std::sync::Mutex<()> {
    static LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());
    &LOCK
}

#[cfg(target_os = "macos")]
const ROLLBACK_CODESIGN_REQ: &str = concat!(
    "=anchor apple generic and identifier \"bot.avibe.desktop\"",
    " and certificate 1[field.1.2.840.113635.100.6.2.6] /* exists */",
    " and certificate leaf[field.1.2.840.113635.100.6.1.13] /* exists */",
    " and certificate leaf[subject.OU] = \"68B2SQ6YK3\"",
);

#[cfg(target_os = "macos")]
fn current_macos_bundle() -> Result<PathBuf, String> {
    let exe = std::env::current_exe().map_err(|e| e.to_string())?;
    exe.parent()
        .and_then(Path::parent)
        .and_then(Path::parent)
        .filter(|p| p.extension().is_some_and(|e| e == "app"))
        .map(Path::to_path_buf)
        .ok_or_else(|| "not running from an application bundle".into())
}

#[cfg(target_os = "macos")]
fn verify_macos_bundle(bundle: &Path, version: &str, requirement: Option<&str>) -> Result<(), String> {
    use std::process::Command;
    let meta = std::fs::symlink_metadata(bundle).map_err(|e| e.to_string())?;
    if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
        return Err("application bundle is not a real directory".into());
    }
    let plist = bundle.join("Contents/Info.plist");
    for (field, expected) in [
        ("CFBundleIdentifier", "bot.avibe.desktop"),
        ("CFBundleShortVersionString", version),
    ] {
        let out = Command::new("/usr/bin/plutil")
            .args(["-extract", field, "raw", "-o", "-"])
            .arg(&plist)
            .output()
            .map_err(|e| e.to_string())?;
        if !out.status.success() || String::from_utf8_lossy(&out.stdout).trim() != expected {
            return Err("replacement application identity mismatch".into());
        }
    }
    if !runs_on_this_mac(&bundle.join("Contents/MacOS/avibe-desktop")).map_err(|e| e.to_string())? {
        return Err("replacement architecture mismatch".into());
    }
    let mut cmd = Command::new("/usr/bin/codesign");
    cmd.args(["--verify", "--deep", "--strict"]);
    if let Some(req) = requirement {
        cmd.args(["-R", req]);
    }
    if !cmd.arg(bundle).status().map_err(|e| e.to_string())?.success() {
        return Err("replacement app seal is invalid".into());
    }
    Ok(())
}

#[cfg(target_os = "macos")]
struct MacOsSwapFs;

#[cfg(target_os = "macos")]
impl avibe_runtime_host::update_rollback::SwapFs for MacOsSwapFs {
    fn remove_no_follow(&mut self, path: &Path) -> std::io::Result<()> {
        avibe_runtime_host::update_rollback::remove_path_no_follow(path)
    }
    fn rename(&mut self, from: &Path, to: &Path) -> std::io::Result<()> {
        std::fs::rename(from, to)
    }
    fn atomic_swap(&mut self, a: &Path, b: &Path) -> std::io::Result<()> {
        use std::{ffi::CString, os::unix::ffi::OsStrExt};
        let ca = CString::new(a.as_os_str().as_bytes()).map_err(|_| std::io::Error::other("nul"))?;
        let cb = CString::new(b.as_os_str().as_bytes()).map_err(|_| std::io::Error::other("nul"))?;
        // SAFETY: `ca` and `cb` are valid NUL-terminated C paths for Darwin `renamex_np` (`RENAME_SWAP = 2`).
        if unsafe { libc::renamex_np(ca.as_ptr(), cb.as_ptr(), 0x0000_0002) } == 0 {
            return Ok(());
        }
        let err = std::io::Error::last_os_error();
        match err.raw_os_error() {
            Some(libc::ENOTSUP | libc::EINVAL) => Err(std::io::Error::new(std::io::ErrorKind::Unsupported, err)),
            _ => Err(err),
        }
    }
}

#[cfg(target_os = "macos")]
pub(crate) fn current_rollback_app_parent() -> Option<PathBuf> {
    current_macos_bundle().ok()?.parent().map(Path::to_path_buf)
}

#[cfg(target_os = "macos")]
pub(crate) fn find_rollback_backup(_data_dir: &Path) -> Option<PathBuf> {
    current_rollback_app_parent().map(|p| p.join(avibe_runtime_host::update_rollback::MACOS_ROLLBACK_BACKUP_NAME))
}

#[cfg(target_os = "macos")]
pub(crate) fn rollback_runtime_dir(backup: &Path) -> PathBuf {
    backup.join("Contents/Resources/runtime")
}

#[cfg(target_os = "macos")]
pub(crate) fn verify_macos_rollback_bundle(backup: &Path, version: &str) -> bool {
    verify_macos_bundle(backup, version, Some(ROLLBACK_CODESIGN_REQ)).is_ok()
}

#[cfg(target_os = "macos")]
pub(crate) fn verify_rollback_backup(backup: &Path, version: &str) -> bool {
    verify_macos_rollback_bundle(backup, version)
}

/// Caller holds `install_fs_lock()`.
#[cfg(target_os = "macos")]
pub(crate) fn rollback_and_restart(
    app: &AppHandle,
    backup: &Path,
    version: &str,
    before_restart: impl FnOnce(),
) -> Result<avibe_runtime_host::update_rollback::SwapOutcome, String> {
    use avibe_runtime_host::update_rollback::{SwapFs, SwapOutcome};
    let current = current_macos_bundle()?;
    verify_macos_bundle(backup, version, Some(ROLLBACK_CODESIGN_REQ))?;
    MacOsSwapFs
        .atomic_swap(&current, backup)
        .map_err(|e| format!("rollback swap failed: {e}"))?;
    before_restart();
    super::restart_after_computer_use_shutdown(app.clone());
    Ok(SwapOutcome::Swapped)
}

#[cfg(target_os = "macos")]
pub fn install_with_before_exit(
    app: &AppHandle,
    bytes: &[u8],
    version: &str,
    before_install: impl FnOnce() -> Result<(), String>,
    before_exit: impl FnOnce(),
) -> Result<(), String> {
    use avibe_runtime_host::update_rollback::*;
    use tauri::Manager;
    let _fs_lock = install_fs_lock().lock().unwrap_or_else(|e| e.into_inner());
    let current = current_macos_bundle()?;
    let parent = current.parent().ok_or("missing application directory")?;
    let staging = tempfile::Builder::new()
        .prefix(".avibe-update-")
        .tempdir_in(parent)
        .map_err(|e| e.to_string())?;
    tar::Archive::new(flate2::read::GzDecoder::new(std::io::Cursor::new(bytes)))
        .unpack(staging.path())
        .map_err(|e| e.to_string())?;
    let replacement = staging.path().join("Avibe.app");
    verify_macos_bundle(&replacement, version, None)?;
    let (backup, staging_backup) = (
        parent.join(MACOS_ROLLBACK_BACKUP_NAME),
        staging.path().join("previous.app"),
    );
    let mut persisted = None;
    let swap = atomic_swap_forward(
        &mut MacOsSwapFs,
        &current,
        &replacement,
        &backup,
        &staging_backup,
        || {
            before_install()?;
            let dir = app.path().app_local_data_dir().map_err(|e| e.to_string())?;
            let store = UpdateRollbackStore::new(dir.join(UPDATE_ROLLBACK_FILE));
            let from_id = app.try_state::<super::Shell>().and_then(|s| s.host.owned_runtime_id());
            store
                .write(&UpdateRollbackRecord::pending(
                    app.package_info().version.to_string(),
                    version,
                    from_id,
                ))
                .map_err(|e| format!("rollback state write: {e}"))?;
            persisted = Some(store);
            Ok(())
        },
    );
    match swap {
        Ok(outcome) => {
            if outcome == ForwardSwapOutcome::FallbackWithoutBackup {
                let _ = persisted.map(|s| s.clear());
            }
            before_exit();
            Ok(())
        }
        Err(error) => {
            let _ = persisted.map(|s| s.clear());
            if staging_backup.exists() {
                let _ = staging.keep();
            }
            Err(error)
        }
    }
}

/// `<mach/machine.h>` CPU types: the base type with the 64-bit ABI flag.
#[cfg(any(target_os = "macos", test))]
const CPU_TYPE_ARM64: u32 = 0x0100_000c;
#[cfg(any(target_os = "macos", test))]
const CPU_TYPE_X86_64: u32 = 0x0100_0007;

/// Read in-process, not with `/usr/bin/lipo`: without the Command Line Tools
/// that is only the xcrun shim, which fails and prompts to install them (#2254).
#[cfg(target_os = "macos")]
fn runs_on_this_mac(binary: &std::path::Path) -> std::io::Result<bool> {
    use std::io::Read;
    let cputype = if cfg!(target_arch = "aarch64") {
        CPU_TYPE_ARM64
    } else {
        CPU_TYPE_X86_64
    };
    // The Mach-O header and any fat arch table fit in the first page.
    let mut header = Vec::new();
    std::fs::File::open(binary)?.take(4096).read_to_end(&mut header)?;
    Ok(macho_runs_as(&header, cputype))
}

/// Whether a Mach-O image, given by its leading bytes, runs as `cputype`: a
/// thin 64-bit image of that type, or a fat image whose complete arch table
/// lists it. Anything else, including a truncated table, is rejected.
#[cfg(any(target_os = "macos", test))]
fn macho_runs_as(header: &[u8], cputype: u32) -> bool {
    let word = |at: usize| header.get(at..at + 4).and_then(|b| <[u8; 4]>::try_from(b).ok());
    // Fat headers are big-endian on disk.
    let be = |at: usize| word(at).map(u32::from_be_bytes);
    let fat = |entry: usize| {
        let count = be(4).unwrap_or(0) as usize;
        count
            .checked_mul(entry)
            .and_then(|table| table.checked_add(8))
            .is_some_and(|end| end <= header.len())
            && (0..count).any(|i| be(8 + i * entry) == Some(cputype))
    };
    match be(0) {
        // MH_MAGIC_64 stored little-endian, the byte order of both shipped arches.
        Some(0xcffa_edfe) => word(4).map(u32::from_le_bytes) == Some(cputype),
        Some(0xcafe_babe) => fat(20), // FAT_MAGIC, 20-byte `fat_arch`
        Some(0xcafe_babf) => fat(32), // FAT_MAGIC_64, 32-byte `fat_arch_64`
        _ => false,
    }
}

#[cfg(target_os = "windows")]
pub fn install_with_before_exit(
    app: &AppHandle,
    bytes: &[u8],
    version: &str,
    before_install: impl FnOnce() -> Result<(), String>,
    before_exit: impl FnOnce(),
) -> Result<(), String> {
    use avibe_runtime_host::update_rollback::{
        remove_path_no_follow, UpdateRollbackRecord, UpdateRollbackStore, UPDATE_ROLLBACK_FILE,
    };
    use std::{
        fs,
        time::{Duration, Instant},
    };
    use tauri::Manager;
    let _fs_lock = install_fs_lock().lock().unwrap_or_else(|e| e.into_inner());
    let current = std::env::current_exe().map_err(|e| e.to_string())?;
    let directory = current.parent().ok_or("missing installation directory")?;
    let data_dir = app.path().app_local_data_dir().ok();
    let rollback_backup = data_dir
        .as_deref()
        .map(|d| windows_rollback_backup_target(directory, d));
    let staging = tempfile::Builder::new()
        .prefix("avibe-update-")
        .tempdir()
        .map_err(|e| e.to_string())?;
    let installer = staging.path().join("update.exe");
    fs::write(&installer, bytes).map_err(|e| e.to_string())?;
    let script = staging.path().join("install.ps1");
    let request = staging.path().join("request.json");
    let catalog = super::native_catalog_for_locales(sys_locale::get_locales()).updater;
    let mut payload = serde_json::json!({
        "action": "install",
        "pid": std::process::id(), "directory": directory, "executable": current,
        "installer": installer, "version": version, "staging": staging.path(),
        "errorTitle": catalog.title, "errorMessage": catalog.install_failed,
    });
    if let Some(backup) = &rollback_backup {
        payload["rollbackBackup"] = serde_json::json!(backup);
    }
    let mut child = spawn_windows_update_helper(&script, &request, &payload)?;
    let deadline = Instant::now() + Duration::from_secs(600);
    let requires_host = staging.path().join("requires-host");
    while !staging.path().join("ready").exists() && !requires_host.exists() {
        if child.try_wait().map_err(|e| e.to_string())?.is_some() {
            if requires_host.exists() {
                return Err("requires_host".into());
            }
            return Err("installer preparation failed; current application retained".into());
        }
        if Instant::now() > deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err("installer preparation timed out".into());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    if requires_host.exists() {
        let _ = child.wait();
        return Err("requires_host".into());
    }
    // The helper can spend minutes preparing its backup. A busy Runtime or a
    // superseded install request at this final boundary leaves the app running.
    if let Err(error) = before_install() {
        child
            .kill()
            .map_err(|failure| format!("installer cancellation failed: {failure}"))?;
        child
            .wait()
            .map_err(|failure| format!("installer cancellation wait failed: {failure}"))?;
        if let Some(backup) = &rollback_backup {
            let _ = remove_path_no_follow(backup);
        }
        return Err(error);
    }
    if let (Some(dir), Some(backup)) = (&data_dir, &rollback_backup) {
        let store = UpdateRollbackStore::new(dir.join(UPDATE_ROLLBACK_FILE));
        let from_id = app.try_state::<super::Shell>().and_then(|s| s.host.owned_runtime_id());
        if let Err(error) = store.write(&UpdateRollbackRecord::pending(
            app.package_info().version.to_string(),
            version,
            from_id,
        )) {
            let _ = child.kill();
            let _ = child.wait();
            let _ = remove_path_no_follow(backup);
            return Err(format!("rollback state write: {error}"));
        }
    }
    before_exit();
    // The helper has copied the previous install and now waits for this PID.
    // Ownership transfers to it; it reports failures and relaunches the old app.
    let _ = staging.keep();
    super::exit_shell(app);
    Ok(())
}

#[cfg(not(any(target_os = "macos", target_os = "windows")))]
pub fn install_with_before_exit(
    _app: &AppHandle,
    _bytes: &[u8],
    _version: &str,
    before_install: impl FnOnce() -> Result<(), String>,
    before_exit: impl FnOnce(),
) -> Result<(), String> {
    drop(before_install);
    drop(before_exit);
    Err("unsupported update platform".into())
}

#[cfg(any(target_os = "windows", test))]
fn strip_windows_verbatim(raw: &str) -> String {
    if raw.get(..8).is_some_and(|p| p.eq_ignore_ascii_case(r"\\?\UNC\")) {
        format!(r"\\{}", &raw[8..])
    } else if let Some(rest) = raw.strip_prefix(r"\\?\") {
        rest.to_owned()
    } else {
        raw.to_owned()
    }
}

#[cfg(target_os = "windows")]
fn windows_powershell_path() -> Result<PathBuf, String> {
    let system = std::env::var_os("SystemRoot").ok_or("missing Windows system directory")?;
    Ok(Path::new(&system).join("System32/WindowsPowerShell/v1.0/powershell.exe"))
}

#[cfg(target_os = "windows")]
fn spawn_windows_update_helper(
    script: &Path,
    request: &Path,
    payload: &serde_json::Value,
) -> Result<std::process::Child, String> {
    use std::{os::windows::process::CommandExt, process::Command};
    std::fs::write(script, include_str!("update_windows.ps1")).map_err(|e| e.to_string())?;
    std::fs::write(request, serde_json::to_vec(payload).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    Command::new(windows_powershell_path()?)
        .current_dir(std::env::temp_dir())
        .creation_flags(0x08000000) // CREATE_NO_WINDOW; errors use the native dialog.
        .args(["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"])
        .arg(script)
        .arg("-Request")
        .arg(request)
        .spawn()
        .map_err(|e| e.to_string())
}

#[cfg(target_os = "windows")]
fn is_real_windows_entry(path: &Path, want_dir: bool) -> bool {
    use std::os::windows::fs::MetadataExt;
    std::fs::symlink_metadata(path).is_ok_and(|m| {
        (if want_dir { m.is_dir() } else { m.is_file() })
            && !m.file_type().is_symlink()
            && (m.file_attributes() & 0x0400) == 0
    })
}

#[cfg(target_os = "windows")]
fn windows_rollback_backup_target(install_dir: &Path, data_dir: &Path) -> PathBuf {
    use avibe_runtime_host::update_rollback::{WINDOWS_FALLBACK_BACKUP_DIR_NAME, WINDOWS_ROLLBACK_BACKUP_NAME};
    if let Some(parent) = install_dir.parent().filter(|p| is_real_windows_entry(p, true)) {
        if tempfile::Builder::new()
            .prefix(".avibe-rb-probe-")
            .tempfile_in(parent)
            .is_ok()
        {
            return parent.join(WINDOWS_ROLLBACK_BACKUP_NAME);
        }
    }
    data_dir.join(WINDOWS_FALLBACK_BACKUP_DIR_NAME).join("previous")
}

#[cfg(target_os = "windows")]
pub(crate) fn current_rollback_app_parent() -> Option<PathBuf> {
    std::env::current_exe().ok()?.parent()?.parent().map(Path::to_path_buf)
}

#[cfg(target_os = "windows")]
pub(crate) fn find_rollback_backup(data_dir: &Path) -> Option<PathBuf> {
    use avibe_runtime_host::update_rollback::{WINDOWS_FALLBACK_BACKUP_DIR_NAME, WINDOWS_ROLLBACK_BACKUP_NAME};
    [
        current_rollback_app_parent().map(|p| p.join(WINDOWS_ROLLBACK_BACKUP_NAME)),
        Some(data_dir.join(WINDOWS_FALLBACK_BACKUP_DIR_NAME).join("previous")),
    ]
    .into_iter()
    .flatten()
    .find(|candidate| is_real_windows_entry(candidate, true))
}

#[cfg(target_os = "windows")]
pub(crate) fn rollback_runtime_dir(backup: &Path) -> PathBuf {
    backup.join("runtime")
}

#[cfg(target_os = "windows")]
pub(crate) fn verify_rollback_backup(backup: &Path, expected_version: &str) -> bool {
    use std::{
        os::windows::process::CommandExt,
        process::{Command, Stdio},
        time::{Duration, Instant},
    };
    let Ok(current_exe) = std::env::current_exe() else {
        return false;
    };
    let Some(backup_exe) = current_exe.file_name().map(|n| backup.join(n)) else {
        return false;
    };
    if !is_real_windows_entry(backup, true)
        || !is_real_windows_entry(&backup_exe, false)
        || !is_real_windows_entry(&backup.join("runtime"), true)
        || !is_real_windows_entry(&backup.join("runtime").join("runtime-manifest.json"), false)
    {
        return false;
    }
    let Ok(powershell) = windows_powershell_path() else {
        return false;
    };
    let script = concat!(
        "$ErrorActionPreference='Stop';",
        "$i=[System.Diagnostics.FileVersionInfo]::GetVersionInfo($env:AVIBE_RB_BACKUP_EXE);",
        "if($i.ProductName -cne 'Avibe' -or $i.ProductVersion -cne $env:AVIBE_RB_VERSION){exit 1};",
        "$c=Get-AuthenticodeSignature -LiteralPath $env:AVIBE_RB_CURRENT_EXE;",
        "if($c.Status -eq 'Valid' -and $c.SignerCertificate){",
        "$b=Get-AuthenticodeSignature -LiteralPath $env:AVIBE_RB_BACKUP_EXE;",
        "if($b.Status -ne 'Valid' -or -not $b.SignerCertificate -or ",
        "$b.SignerCertificate.Thumbprint -ine $c.SignerCertificate.Thumbprint){exit 1}}",
    );
    let Ok(mut child) = Command::new(powershell)
        .current_dir(std::env::temp_dir())
        .creation_flags(0x08000000)
        .args(["-NoProfile", "-NonInteractive", "-Command", script])
        .env(
            "AVIBE_RB_BACKUP_EXE",
            strip_windows_verbatim(&backup_exe.to_string_lossy()),
        )
        .env(
            "AVIBE_RB_CURRENT_EXE",
            strip_windows_verbatim(&current_exe.to_string_lossy()),
        )
        .env("AVIBE_RB_VERSION", expected_version)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    else {
        return false;
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success(),
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(50)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return false;
            }
        }
    }
}

/// Caller holds `install_fs_lock()`.
#[cfg(target_os = "windows")]
pub(crate) fn rollback_and_restart(
    app: &AppHandle,
    backup: &Path,
    version: &str,
    before_restart: impl FnOnce(),
) -> Result<avibe_runtime_host::update_rollback::SwapOutcome, String> {
    use avibe_runtime_host::update_rollback::SwapOutcome;
    use std::time::{Duration, Instant};
    let current = std::env::current_exe().map_err(|e| e.to_string())?;
    let directory = current.parent().ok_or("missing installation directory")?;
    let staging = tempfile::Builder::new()
        .prefix("avibe-rollback-")
        .tempdir()
        .map_err(|e| e.to_string())?;
    let catalog = super::native_catalog_for_locales(sys_locale::get_locales()).updater;
    let payload = serde_json::json!({
        "action": "rollback",
        "pid": std::process::id(), "directory": directory, "executable": current,
        "backup": backup, "version": version, "staging": staging.path(),
        "errorTitle": catalog.title, "errorMessage": catalog.install_failed,
    });
    let mut child = spawn_windows_update_helper(
        &staging.path().join("install.ps1"),
        &staging.path().join("request.json"),
        &payload,
    )?;
    let deadline = Instant::now() + Duration::from_secs(120);
    while !staging.path().join("ready").exists() {
        if child.try_wait().map_err(|e| e.to_string())?.is_some() {
            return Err("rollback preparation failed; current application retained".into());
        }
        if Instant::now() > deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err("rollback preparation timed out".into());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    before_restart();
    let _ = staging.keep();
    super::exit_shell(app);
    Ok(SwapOutcome::HandedOff)
}

#[cfg(test)]
mod tests {
    use super::*;
    use avibe_runtime_host::update_rollback::{atomic_swap_forward, remove_path_no_follow, SwapFs};

    struct FallbackSwapFs<F>(F);
    impl<F: FnMut(&std::path::Path, &std::path::Path) -> std::io::Result<()>> SwapFs for FallbackSwapFs<F> {
        fn remove_no_follow(&mut self, path: &std::path::Path) -> std::io::Result<()> {
            remove_path_no_follow(path)
        }
        fn rename(&mut self, from: &std::path::Path, to: &std::path::Path) -> std::io::Result<()> {
            (self.0)(from, to)
        }
        fn atomic_swap(&mut self, _a: &std::path::Path, _b: &std::path::Path) -> std::io::Result<()> {
            Err(std::io::Error::new(std::io::ErrorKind::Unsupported, "test fallback"))
        }
    }

    #[test]
    fn replacement_failure_restores_the_current_runnable_bytes() {
        let root = tempfile::tempdir().unwrap();
        let current = root.path().join("Avibe.app");
        let next = root.path().join("next.app");
        let backup = root.path().join("old.app");
        let staging_backup = root.path().join("staging-previous.app");
        std::fs::write(&current, b"current runnable application").unwrap();
        std::fs::write(&next, b"new application").unwrap();
        let mut calls = 0;
        let mut fs = FallbackSwapFs(|a: &std::path::Path, b: &std::path::Path| {
            calls += 1;
            if calls == 4 {
                return Err(std::io::Error::other("injected disk failure"));
            }
            std::fs::rename(a, b)
        });
        let result = atomic_swap_forward(&mut fs, &current, &next, &backup, &staging_backup, || Ok(()));
        assert!(result.is_err());
        assert_eq!(std::fs::read(&current).unwrap(), b"current runnable application");
    }

    #[test]
    fn activity_during_preparation_cancels_before_any_application_byte_moves() {
        let root = tempfile::tempdir().unwrap();
        let current = root.path().join("Avibe.app");
        let next = root.path().join("next.app");
        let backup = root.path().join("old.app");
        let staging_backup = root.path().join("staging-previous.app");
        std::fs::write(&current, b"current runnable application").unwrap();
        std::fs::write(&next, b"new application").unwrap();
        for code in [
            "runtime_not_idle",
            "auto_update_disabled",
            "stale_desktop_generation",
            "remote_request_gate:expired",
        ] {
            let mut fs = FallbackSwapFs(|_: &std::path::Path, _: &std::path::Path| {
                panic!("a denied handoff must not rename any application bytes")
            });
            let result = atomic_swap_forward(&mut fs, &current, &next, &backup, &staging_backup, || {
                Err(code.to_owned())
            });
            assert_eq!(result, Err(code.to_owned()));
            assert_eq!(std::fs::read(&current).unwrap(), b"current runnable application");
            assert!(!backup.exists());
        }
    }

    #[test]
    fn failed_restore_keeps_the_backup_for_recovery() {
        let root = tempfile::tempdir().unwrap();
        let current = root.path().join("app");
        let next = root.path().join("next");
        let backup = root.path().join("backup");
        let staging_backup = root.path().join("staging-previous");
        std::fs::write(&current, b"old").unwrap();
        std::fs::write(&next, b"new").unwrap();
        let mut fs = FallbackSwapFs(|a: &std::path::Path, b: &std::path::Path| {
            if a == current || (a == next && b == backup) || (a == backup && b == next) {
                std::fs::rename(a, b)
            } else {
                Err(std::io::Error::other("disk unavailable"))
            }
        });
        let result = atomic_swap_forward(&mut fs, &current, &next, &backup, &staging_backup, || Ok(()));
        assert!(result.is_err());
        assert_eq!(std::fs::read(&staging_backup).unwrap(), b"old");
    }

    const CPU_TYPE_I386: u32 = 7;
    const CPU_TYPE_ARM: u32 = 12;

    /// A 32-byte `mach_header_64` with `magic` written little-endian.
    fn thin(magic: u32, cputype: u32) -> Vec<u8> {
        [magic, cputype, 0, 2, 0, 0, 0, 0]
            .iter()
            .flat_map(|w| w.to_le_bytes())
            .collect()
    }

    /// A big-endian fat header and arch table; slice offsets are not read.
    fn fat(magic: u32, cputypes: &[u32]) -> Vec<u8> {
        let words = if magic == 0xcafe_babf { 8 } else { 5 };
        let mut table = vec![magic, cputypes.len() as u32];
        for &cputype in cputypes {
            table.extend([cputype, 0]);
            table.extend(std::iter::repeat_n(0, words - 2));
        }
        table.iter().flat_map(|w| w.to_be_bytes()).collect()
    }

    #[test]
    fn only_an_image_that_runs_as_the_arch_passes_the_architecture_check() {
        let (arm64, x86_64) = (CPU_TYPE_ARM64, CPU_TYPE_X86_64);
        let both = fat(0xcafe_babe, &[x86_64, arm64]);
        let mut truncated_table = both.clone();
        truncated_table.pop();
        let mut overlong_count = fat(0xcafe_babe, &[arm64]);
        overlong_count[4..8].copy_from_slice(&u32::MAX.to_be_bytes());
        let cases: [(&str, Vec<u8>, &[u32]); 13] = [
            ("thin arm64", thin(0xfeed_facf, arm64), &[arm64]),
            ("thin x86_64", thin(0xfeed_facf, x86_64), &[x86_64]),
            ("fat with both", both.clone(), &[arm64, x86_64]),
            ("fat with x86_64 only", fat(0xcafe_babe, &[x86_64]), &[x86_64]),
            ("fat_64 with both", fat(0xcafe_babf, &[arm64, x86_64]), &[arm64, x86_64]),
            ("fat_64 with arm64 only", fat(0xcafe_babf, &[arm64]), &[arm64]),
            ("fat with no arches", fat(0xcafe_babe, &[]), &[]),
            (
                "fat with 32-bit arches only",
                fat(0xcafe_babe, &[CPU_TYPE_I386, CPU_TYPE_ARM]),
                &[],
            ),
            ("thin 32-bit", thin(0xfeed_face, arm64), &[]),
            (
                "thin 64-bit in big-endian order",
                thin(0xcffa_edfe, arm64.swap_bytes()),
                &[],
            ),
            ("truncated thin header", thin(0xfeed_facf, arm64)[..6].to_vec(), &[]),
            ("truncated arch table", truncated_table, &[]),
            ("arch count beyond the table", overlong_count, &[]),
        ];
        for (name, bytes, runs_as) in cases {
            for cputype in [arm64, x86_64] {
                assert_eq!(
                    macho_runs_as(&bytes, cputype),
                    runs_as.contains(&cputype),
                    "{name} as {cputype:#x}"
                );
            }
        }
        for garbage in [&b""[..], b"\xca\xfe", b"#!/bin/sh\nexit 0\n", &[0xff; 64]] {
            assert!(!macho_runs_as(garbage, arm64) && !macho_runs_as(garbage, x86_64));
        }
    }

    /// The test binary is real toolchain output for the running arch.
    #[cfg(target_os = "macos")]
    #[test]
    fn this_toolchains_own_binary_passes_the_architecture_check() {
        assert!(runs_on_this_mac(&std::env::current_exe().unwrap()).unwrap());
    }

    /// Exercises Darwin's real `renamex_np(RENAME_SWAP)` syscall on APFS for
    /// both forward install and rollback swap.
    #[cfg(target_os = "macos")]
    #[test]
    fn macos_renamex_swap_exchanges_bundles_atomically_both_ways() {
        let root = tempfile::tempdir().unwrap();
        let current = root.path().join("Avibe.app");
        let staging = root.path().join(".avibe-update-real");
        let replacement = staging.join("Avibe.app");
        let staging_backup = staging.join("previous.app");
        let backup = root
            .path()
            .join(avibe_runtime_host::update_rollback::MACOS_ROLLBACK_BACKUP_NAME);
        std::fs::create_dir_all(&current).unwrap();
        std::fs::create_dir_all(&replacement).unwrap();
        std::fs::write(current.join("version"), b"3.2.15").unwrap();
        std::fs::write(replacement.join("version"), b"3.2.16").unwrap();

        assert_eq!(
            atomic_swap_forward(
                &mut MacOsSwapFs,
                &current,
                &replacement,
                &backup,
                &staging_backup,
                || Ok(())
            ),
            Ok(avibe_runtime_host::update_rollback::ForwardSwapOutcome::AtomicWithBackup)
        );
        assert_eq!(std::fs::read(current.join("version")).unwrap(), b"3.2.16");
        assert_eq!(std::fs::read(backup.join("version")).unwrap(), b"3.2.15");

        MacOsSwapFs.atomic_swap(&current, &backup).unwrap();
        assert_eq!(std::fs::read(current.join("version")).unwrap(), b"3.2.15");
        assert_eq!(std::fs::read(backup.join("version")).unwrap(), b"3.2.16");
    }

    /// Finding 4 (red test e): an ad-hoc-signed bundle matching our bundle id,
    /// version, and arch passes plain `codesign --verify` but is refused by the
    /// rollback Developer ID `-R` requirement.
    #[cfg(target_os = "macos")]
    #[test]
    fn ad_hoc_signed_bundle_in_rollback_slot_is_refused() {
        let root = tempfile::tempdir().unwrap();
        let bundle = root
            .path()
            .join(avibe_runtime_host::update_rollback::MACOS_ROLLBACK_BACKUP_NAME);
        let macos = bundle.join("Contents/MacOS");
        std::fs::create_dir_all(&macos).unwrap();
        std::fs::copy(std::env::current_exe().unwrap(), macos.join("avibe-desktop")).unwrap();
        std::fs::write(
            bundle.join("Contents/Info.plist"),
            concat!(
                "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n",
                "<!DOCTYPE plist PUBLIC \"-//Apple//DTD PLIST 1.0//EN\" \"http://www.apple.com/DTDs/PropertyList-1.0.dtd\">\n",
                "<plist version=\"1.0\"><dict>\n",
                "<key>CFBundleExecutable</key><string>avibe-desktop</string>\n",
                "<key>CFBundleIdentifier</key><string>bot.avibe.desktop</string>\n",
                "<key>CFBundleShortVersionString</key><string>3.2.15</string>\n",
                "<key>CFBundleVersion</key><string>1</string>\n",
                "<key>CFBundlePackageType</key><string>APPL</string>\n",
                "</dict></plist>\n",
            ),
        )
        .unwrap();
        assert!(std::process::Command::new("/usr/bin/codesign")
            .args(["--force", "--sign", "-"])
            .arg(&bundle)
            .status()
            .unwrap()
            .success());
        assert!(verify_macos_bundle(&bundle, "3.2.15", None).is_ok());
        assert!(
            !verify_macos_rollback_bundle(&bundle, "3.2.15"),
            "ad-hoc-signed bundle in rollback slot must be refused by Developer ID -R requirement"
        );
    }

    #[cfg(any(target_os = "macos", target_os = "windows"))]
    #[test]
    fn ready_cleanup_skips_while_install_fs_lock_is_held() {
        let guard = install_fs_lock().lock().unwrap_or_else(|e| e.into_inner());
        assert!(install_fs_lock().try_lock().is_err());
        drop(guard);
        assert!(install_fs_lock().try_lock().is_ok());
    }

    #[test]
    fn strip_windows_verbatim_normalizes_drive_and_unc_paths() {
        assert_eq!(
            strip_windows_verbatim(r"\\?\C:\Users\Me\AppData\Local\Avibe\avibe-desktop.exe"),
            r"C:\Users\Me\AppData\Local\Avibe\avibe-desktop.exe"
        );
        assert_eq!(
            strip_windows_verbatim(r"\\?\UNC\srv\share\avibe-desktop.exe"),
            r"\\srv\share\avibe-desktop.exe"
        );
        assert_eq!(
            strip_windows_verbatim(r"\\?\unc\srv\share\avibe-desktop.exe"),
            r"\\srv\share\avibe-desktop.exe"
        );
        assert_eq!(strip_windows_verbatim(r"C:\Avibe\app.exe"), r"C:\Avibe\app.exe");
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn windows_rollback_backup_target_prefers_writable_sibling_outside_temp() {
        let root = tempfile::tempdir().unwrap();
        let install_dir = root.path().join("Avibe");
        let data_dir = root.path().join("Data");
        std::fs::create_dir_all(&install_dir).unwrap();
        std::fs::create_dir_all(&data_dir).unwrap();
        let target = windows_rollback_backup_target(&install_dir, &data_dir);
        assert_eq!(
            target,
            root.path()
                .join(avibe_runtime_host::update_rollback::WINDOWS_ROLLBACK_BACKUP_NAME)
        );
    }
}
