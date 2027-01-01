//! Replacement is a filesystem transaction; user state is never an input.
use tauri::AppHandle;

#[cfg(any(target_os = "macos", target_os = "windows"))]
use std::path::{Path, PathBuf};

#[cfg(any(target_os = "macos", target_os = "windows"))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum BackupVerification {
    Valid,
    Invalid,
    CouldNotCheck(&'static str),
}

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
fn verify_macos_bundle_checked(
    bundle: &Path,
    version: &str,
    requirement: Option<&str>,
) -> Result<(), (&'static str, bool)> {
    use std::process::Command;
    let Ok(meta) = std::fs::symlink_metadata(bundle) else {
        return Err(("application bundle metadata unreadable", false));
    };
    if meta.file_type().is_symlink() || !meta.file_type().is_dir() {
        return Err(("application bundle is not a real directory", false));
    }
    let plist = bundle.join("Contents/Info.plist");
    for (field, expected) in [
        ("CFBundleIdentifier", "bot.avibe.desktop"),
        ("CFBundleShortVersionString", version),
    ] {
        let Ok(out) = Command::new("/usr/bin/plutil")
            .args(["-extract", field, "raw", "-o", "-"])
            .arg(&plist)
            .output()
        else {
            return Err(("plutil_spawn_failed", true));
        };
        if !out.status.success() || String::from_utf8_lossy(&out.stdout).trim() != expected {
            return Err(("replacement application identity mismatch", false));
        }
    }
    if !runs_on_this_mac(&bundle.join("Contents/MacOS/avibe-desktop"))
        .map_err(|_| ("replacement architecture check failed", false))?
    {
        return Err(("replacement architecture mismatch", false));
    }
    let mut cmd = Command::new("/usr/bin/codesign");
    cmd.args(["--verify", "--deep", "--strict"]);
    if let Some(req) = requirement {
        cmd.args(["-R", req]);
    }
    let Ok(status) = cmd.arg(bundle).status() else {
        return Err(("codesign_spawn_failed", true));
    };
    if !status.success() {
        return Err(("replacement app seal is invalid", false));
    }
    Ok(())
}

#[cfg(target_os = "macos")]
fn verify_macos_bundle(bundle: &Path, version: &str, requirement: Option<&str>) -> Result<(), String> {
    verify_macos_bundle_checked(bundle, version, requirement).map_err(|(reason, _)| reason.to_owned())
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
#[derive(Debug, Clone, PartialEq, Eq)]
struct MacOsBundleMount {
    fs_type: String,
    mnt_from: PathBuf,
}

#[cfg(target_os = "macos")]
fn is_app_translocation_path(path: &Path) -> bool {
    path.components()
        .any(|component| component == std::path::Component::Normal(std::ffi::OsStr::new("AppTranslocation")))
}

#[cfg(target_os = "macos")]
fn c_char_buf_to_bytes(buf: &[libc::c_char]) -> Vec<u8> {
    buf.iter().take_while(|&&c| c != 0).map(|&c| c as u8).collect()
}

#[cfg(target_os = "macos")]
fn statfs_macos_bundle(bundle: &Path) -> Option<MacOsBundleMount> {
    use std::ffi::{CString, OsString};
    use std::os::unix::ffi::{OsStrExt, OsStringExt};

    let c_path = CString::new(bundle.as_os_str().as_bytes()).ok()?;
    let mut buf = std::mem::MaybeUninit::<libc::statfs>::zeroed();
    // SAFETY: `c_path` is a valid NUL-terminated path and `buf` points to writable `statfs` storage.
    if unsafe { libc::statfs(c_path.as_ptr(), buf.as_mut_ptr()) } != 0 {
        return None;
    }
    // SAFETY: `libc::statfs` succeeded and initialized `buf`.
    let buf = unsafe { buf.assume_init() };
    let fs_type = String::from_utf8(c_char_buf_to_bytes(&buf.f_fstypename)).ok()?;
    let mnt_from = PathBuf::from(OsString::from_vec(c_char_buf_to_bytes(&buf.f_mntfromname)));
    Some(MacOsBundleMount { fs_type, mnt_from })
}

#[cfg(target_os = "macos")]
fn is_real_dir(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .map(|m| !m.file_type().is_symlink() && m.file_type().is_dir())
        .unwrap_or(false)
}

#[cfg(target_os = "macos")]
fn is_real_file(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .map(|m| !m.file_type().is_symlink() && m.file_type().is_file())
        .unwrap_or(false)
}

#[cfg(target_os = "macos")]
fn cleanup_parent_for_macos_bundle(bundle: &Path, mount: Option<&MacOsBundleMount>) -> Option<PathBuf> {
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt;

    match mount {
        Some(mount) if mount.fs_type == "nullfs" => {
            if bundle.parent().and_then(Path::file_name) != Some(OsStr::new("d")) {
                return None;
            }
            let orig = &mount.mnt_from;
            if !orig.is_absolute()
                || orig.as_os_str().as_bytes().ends_with(b"/")
                || is_app_translocation_path(orig)
                || orig.components().any(|c| matches!(c, std::path::Component::ParentDir))
                || orig.extension() != Some(OsStr::new("app"))
                || orig.file_name() != bundle.file_name()
            {
                return None;
            }
            let parent = orig.parent()?;
            // Use metadata-only `lstat` and require `.avibe-rollback-previous.app` to exist
            // beside the real bundle before returning `parent`, so a first-time translocated
            // launch from a TCC-protected folder (e.g. ~/Downloads) never calls `read_dir` on it.
            if std::fs::symlink_metadata(parent.join(avibe_runtime_host::update_rollback::MACOS_ROLLBACK_BACKUP_NAME))
                .is_err()
                || !is_real_dir(parent)
                || !is_real_dir(orig)
                || !is_real_dir(&orig.join("Contents"))
                || !is_real_file(&orig.join("Contents/Info.plist"))
            {
                return None;
            }
            Some(parent.to_path_buf())
        }
        _ => {
            if is_app_translocation_path(bundle) {
                return None;
            }
            bundle.parent().map(Path::to_path_buf)
        }
    }
}

/// Parent directory for Ready-time rollback backup/staging cleanup. When macOS runs
/// a quarantined bundle under AppTranslocation (`nullfs`), reads the backing bundle
/// path from `statfs` without opening the original folder, and returns its real parent
/// only when `.avibe-rollback-previous.app` exists beside the real app.
#[cfg(target_os = "macos")]
pub(crate) fn current_rollback_app_parent() -> Option<PathBuf> {
    let bundle = current_macos_bundle().ok()?;
    cleanup_parent_for_macos_bundle(&bundle, statfs_macos_bundle(&bundle).as_ref())
}

#[cfg(target_os = "macos")]
pub(crate) fn find_rollback_backup() -> Option<PathBuf> {
    current_macos_bundle()
        .ok()?
        .parent()
        .map(|p| p.join(avibe_runtime_host::update_rollback::MACOS_ROLLBACK_BACKUP_NAME))
}

#[cfg(target_os = "macos")]
pub(crate) fn rollback_runtime_dir(backup: &Path) -> PathBuf {
    backup.join("Contents/Resources/runtime")
}

#[cfg(target_os = "macos")]
pub(crate) fn verify_rollback_backup(
    backup: &Path,
    version: &str,
    _expected_bundle_runtime_id: Option<&str>,
) -> BackupVerification {
    match verify_macos_bundle_checked(backup, version, Some(ROLLBACK_CODESIGN_REQ)) {
        Ok(()) => BackupVerification::Valid,
        Err((reason, true)) => BackupVerification::CouldNotCheck(reason),
        Err((_, false)) => BackupVerification::Invalid,
    }
}

#[cfg(target_os = "macos")]
fn spawn_detached_open(program: &Path, args: &[&std::ffi::OsStr]) -> std::io::Result<std::process::Child> {
    use std::os::unix::process::CommandExt;
    use std::process::{Command, Stdio};
    Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()
}

#[cfg(target_os = "macos")]
pub(crate) fn spawn_macos_bundle_for_rollback(bundle: &Path) -> std::io::Result<()> {
    use std::ffi::OsStr;
    spawn_detached_open(
        Path::new("/usr/bin/open"),
        &[OsStr::new("-n"), OsStr::new("-g"), bundle.as_os_str()],
    )
    .map(|_| ())
}

#[cfg(target_os = "macos")]
pub(crate) fn spawn_macos_update_successor(bundle: &Path, selector: Option<&str>) -> std::io::Result<()> {
    use std::ffi::OsStr;
    let mut args = vec![OsStr::new("-n"), OsStr::new("-g"), bundle.as_os_str()];
    if let Some(selector) = selector {
        args.extend([
            OsStr::new("--args"),
            OsStr::new(avibe_runtime_host::update_drain::HANDOFF_ARGUMENT),
            OsStr::new(selector),
        ]);
    }
    let child = spawn_detached_open(Path::new("/usr/bin/open"), &args)?;
    wait_for_forward_open(child, std::time::Duration::from_secs(3))
}

#[cfg(target_os = "macos")]
fn wait_for_forward_open(mut child: std::process::Child, budget: std::time::Duration) -> std::io::Result<()> {
    let deadline = std::time::Instant::now() + budget;
    let result = loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => return Err(std::io::Error::other(format!("open exited with {status}"))),
            Ok(None) if std::time::Instant::now() < deadline => {
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
            Ok(None) => break std::io::Error::new(std::io::ErrorKind::TimedOut, "open did not confirm launch"),
            Err(error) => break error,
        }
    };
    // Keep the old shell's life bounded. If LaunchServices accepted the first
    // request before the timeout, single-instance election still keeps only
    // one successor; a losing launch cannot take its ticket.
    let _ = child.kill();
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    Err(result)
}

/// Caller holds `install_fs_lock()`. Returns the swapped application bundle path
/// so the caller can finish rollback bookkeeping before spawning `/usr/bin/open`.
#[cfg(target_os = "macos")]
pub(crate) fn swap_macos_rollback_bundle(
    backup: &Path,
    version: &str,
    before_restart: impl FnOnce(),
) -> Result<PathBuf, String> {
    use avibe_runtime_host::update_rollback::SwapFs;
    let current = current_macos_bundle()?;
    verify_macos_bundle(backup, version, Some(ROLLBACK_CODESIGN_REQ))?;
    MacOsSwapFs
        .atomic_swap(&current, backup)
        .map_err(|e| format!("rollback swap failed: {e}"))?;
    before_restart();
    Ok(current)
}

#[cfg(any(target_os = "macos", target_os = "windows"))]
pub(crate) fn optional_update_ticket<T>(app: &AppHandle, result: Result<T, String>) -> Option<T> {
    use tauri::Manager;
    match result {
        Ok(value) => Some(value),
        Err(error) => {
            if let Some(shell) = app.try_state::<super::Shell>() {
                shell
                    .diagnostics
                    .record("update.drain", &[("outcome", "not confirmed".into()), ("error", error)]);
            }
            None
        }
    }
}

#[cfg(target_os = "macos")]
pub fn install_with_before_exit(
    app: &AppHandle,
    bytes: &[u8],
    version: &str,
    drain: &mut Option<avibe_runtime_host::update_drain::UpdateDrain>,
    before_install: impl FnOnce() -> Result<(), String>,
    after_drain: impl FnOnce() -> Result<(), String>,
    before_exit: impl FnOnce(),
) -> Result<Option<std::path::PathBuf>, String> {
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
    let executable = std::env::current_exe().map_err(|e| e.to_string())?;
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
            if let Some(attempt) = drain.as_mut() {
                if optional_update_ticket(app, attempt.stage(&dir)).is_some() {
                    attempt.prepare();
                } else {
                    drop(drain.take());
                }
            }
            after_drain()?;
            if let Some(attempt) = drain.as_mut() {
                if optional_update_ticket(app, attempt.publish(version, &executable)).is_none() {
                    drop(drain.take());
                }
            }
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
            Ok(Some(current))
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
    drain: &mut Option<avibe_runtime_host::update_drain::UpdateDrain>,
    before_install: impl FnOnce() -> Result<(), String>,
    after_drain: impl FnOnce() -> Result<(), String>,
    before_exit: impl FnOnce(),
) -> Result<Option<std::path::PathBuf>, String> {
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
    // Read the installation's own manifest identity BEFORE copying the backup (B5).
    let from_bundle_runtime_id =
        avibe_runtime_host::private_runtime::read_bundle_runtime_id(&directory.join("runtime"));
    let rollback_backup = match windows_rollback_backup_target(directory) {
        Ok(backup) if from_bundle_runtime_id.is_some() => Some(backup),
        Ok(_) => {
            if let Some(shell) = app.try_state::<super::Shell>() {
                shell.diagnostics.record(
                    "update.rollback.backup_skipped",
                    &[("reason", "runtime_manifest_missing".into())],
                );
            }
            None
        }
        Err(reason) => {
            if let Some(shell) = app.try_state::<super::Shell>() {
                shell
                    .diagnostics
                    .record("update.rollback.backup_skipped", &[("reason", reason.into())]);
            }
            None
        }
    };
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
    if let Some(attempt) = drain.as_mut() {
        let staged = data_dir
            .as_ref()
            .ok_or_else(|| "update handoff data directory unavailable".into())
            .and_then(|dir| attempt.stage(dir));
        if let Some(staged) = optional_update_ticket(app, staged) {
            payload["handoff"] = serde_json::json!(staged);
        } else {
            drop(drain.take());
        }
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
    let pin_before_exit = || {
        before_install()?;
        if let Some(attempt) = drain.as_mut() {
            attempt.pin_for_cut();
        }
        after_drain()?;
        if let Some(attempt) = drain.as_mut() {
            if optional_update_ticket(app, attempt.publish(version, &current)).is_none() {
                drop(drain.take());
            }
        }
        Ok::<(), String>(())
    };
    if let Err(error) = pin_before_exit() {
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
    if let Some(dir) = &data_dir {
        let store = UpdateRollbackStore::new(dir.join(UPDATE_ROLLBACK_FILE));
        if let Some(backup) = &rollback_backup {
            let from_id = app.try_state::<super::Shell>().and_then(|s| s.host.owned_runtime_id());
            let record = UpdateRollbackRecord::pending(app.package_info().version.to_string(), version, from_id)
                .with_bundle_runtime_id(from_bundle_runtime_id);
            if let Err(error) = store.write(&record) {
                let _ = child.kill();
                let _ = child.wait();
                let _ = remove_path_no_follow(backup);
                return Err(format!("rollback state write: {error}"));
            }
        } else {
            let _ = store.clear();
        }
    }
    before_exit();
    // The helper has copied the previous install and now waits for this PID.
    // Ownership transfers to it; it reports failures and relaunches the old app.
    let _ = staging.keep();
    if let Some(drain) = drain.as_mut() {
        if drain.selector().is_some() {
            drain.commit();
        }
    }
    drop(drain.take());
    super::exit_shell(app);
    Ok(None)
}

#[cfg(not(any(target_os = "macos", target_os = "windows")))]
pub fn install_with_before_exit(
    _app: &AppHandle,
    _bytes: &[u8],
    _version: &str,
    _drain: &mut Option<avibe_runtime_host::update_drain::UpdateDrain>,
    before_install: impl FnOnce() -> Result<(), String>,
    after_drain: impl FnOnce() -> Result<(), String>,
    before_exit: impl FnOnce(),
) -> Result<Option<std::path::PathBuf>, String> {
    drop(before_install);
    drop(after_drain);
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
fn windows_powershell_command() -> Result<std::process::Command, String> {
    let mut cmd = std::process::Command::new(windows_powershell_path()?);
    // PowerShell 7 exports PSModulePath in the process environment; Windows
    // PowerShell 5.1 inherits it and fails to load Get-AuthenticodeSignature.
    cmd.env_remove("PSModulePath");
    Ok(cmd)
}

#[cfg(target_os = "windows")]
fn spawn_windows_update_helper(
    script: &Path,
    request: &Path,
    payload: &serde_json::Value,
) -> Result<std::process::Child, String> {
    use std::os::windows::process::CommandExt;
    std::fs::write(script, include_str!("update_windows.ps1")).map_err(|e| e.to_string())?;
    std::fs::write(request, serde_json::to_vec(payload).map_err(|e| e.to_string())?).map_err(|e| e.to_string())?;
    windows_powershell_command()?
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
fn windows_rollback_backup_target(install_dir: &Path) -> Result<PathBuf, &'static str> {
    use avibe_runtime_host::update_rollback::WINDOWS_ROLLBACK_BACKUP_NAME;
    if !is_real_windows_entry(install_dir, true) {
        return Err("install_dir_not_real");
    }
    let Some(parent) = install_dir.parent().filter(|p| is_real_windows_entry(p, true)) else {
        return Err("parent_not_real");
    };
    if tempfile::Builder::new()
        .prefix(".avibe-rb-probe-")
        .tempfile_in(parent)
        .is_err()
    {
        return Err("parent_unwritable");
    }
    Ok(parent.join(WINDOWS_ROLLBACK_BACKUP_NAME))
}

#[cfg(target_os = "windows")]
pub(crate) fn current_rollback_app_parent() -> Option<PathBuf> {
    std::env::current_exe().ok()?.parent()?.parent().map(Path::to_path_buf)
}

#[cfg(target_os = "windows")]
pub(crate) fn find_rollback_backup() -> Option<PathBuf> {
    use avibe_runtime_host::update_rollback::WINDOWS_ROLLBACK_BACKUP_NAME;
    let exe = std::env::current_exe().ok()?;
    let install_dir = exe.parent()?;
    if !is_real_windows_entry(install_dir, true) {
        return None;
    }
    let parent = install_dir.parent()?;
    if !is_real_windows_entry(parent, true) {
        return None;
    }
    let candidate = parent.join(WINDOWS_ROLLBACK_BACKUP_NAME);
    is_real_windows_entry(&candidate, true).then_some(candidate)
}

#[cfg(target_os = "windows")]
pub(crate) fn rollback_runtime_dir(backup: &Path) -> PathBuf {
    backup.join("runtime")
}

#[cfg(target_os = "windows")]
fn verify_windows_rollback_backup_with_command(
    current_exe: &Path,
    backup: &Path,
    expected_version: &str,
    expected_bundle_runtime_id: Option<&str>,
    mut cmd: std::process::Command,
) -> BackupVerification {
    use std::{
        os::windows::process::CommandExt,
        process::Stdio,
        time::{Duration, Instant},
    };
    let Some(expected_rt_id) = expected_bundle_runtime_id.filter(|id| !id.is_empty()) else {
        return BackupVerification::Invalid;
    };
    let Some(current_dir) = current_exe.parent() else {
        return BackupVerification::Invalid;
    };
    let Some(backup_exe) = current_exe.file_name().map(|n| backup.join(n)) else {
        return BackupVerification::Invalid;
    };
    if !is_real_windows_entry(current_dir, true)
        || !is_real_windows_entry(current_exe, false)
        || !is_real_windows_entry(backup, true)
        || !is_real_windows_entry(&backup_exe, false)
    {
        return BackupVerification::Invalid;
    }
    if !avibe_runtime_host::private_runtime::verify_bundle_runtime_id(&backup.join("runtime"), expected_rt_id) {
        return BackupVerification::Invalid;
    }
    let backup_cu_dir = backup.join("computer-use");
    if std::fs::symlink_metadata(&backup_cu_dir).is_ok() && !is_real_windows_entry(&backup_cu_dir, true) {
        return BackupVerification::Invalid;
    }
    let backup_driver = backup_cu_dir.join("cua-driver.exe");
    // Computer Use is optional (e.g. antivirus may have removed the old driver
    // before the update): absence in the backup never blocks rollback, while any
    // entry present at backup_driver must be a real, signed executable.
    let verify_backup_driver = match std::fs::symlink_metadata(&backup_driver) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
        Ok(_) => {
            if !is_real_windows_entry(&backup_driver, false) {
                return BackupVerification::Invalid;
            }
            true
        }
        Err(_) => return BackupVerification::Invalid,
    };
    // Fail-closed Authenticode verification pinned to our publisher SimpleName +
    // code-signing EKU (no issuer/expiry/thumbprint pin so certificate rotation works).
    // Preload Windows' own Security module by $PSHOME path to avoid PowerShell 5.1's
    // slow module-analysis scan on machines with many modules; catch load failures so
    // the signature check itself remains the sole verdict.
    // Exit 2 distinguishes a completed negative verification from a runtime/module
    // failure (exit 1 or other non-2 code), which means the signature could not be checked.
    let script = concat!(
        "$ErrorActionPreference='Stop';",
        r#"try{Import-Module "$PSHOME\Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1"}catch{};"#,
        "function Verify-Pe([string]$p){",
        "$s=Get-AuthenticodeSignature -LiteralPath $p;",
        "if($s.Status -ne 'Valid' -or $s.SignatureType -ne 'Authenticode' -or $null -eq $s.SignerCertificate){exit 2};",
        "$c=$s.SignerCertificate;",
        "if($c.GetNameInfo('SimpleName',$false) -cne 'YUHAO CHEN'){exit 2};",
        "$e=@($c.Extensions|Where-Object{$_.Oid.Value -eq '2.5.29.37'}|ForEach-Object{$_.EnhancedKeyUsages}|Where-Object{$_.Value -eq '1.3.6.1.5.5.7.3.3'});",
        "if($e.Count -eq 0){exit 2}};",
        "$i=[System.Diagnostics.FileVersionInfo]::GetVersionInfo($env:AVIBE_RB_BACKUP_EXE);",
        "if($i.ProductName -cne 'Avibe' -or $i.ProductVersion -cne $env:AVIBE_RB_VERSION){exit 2};",
        "Verify-Pe $env:AVIBE_RB_CURRENT_EXE;",
        "Verify-Pe $env:AVIBE_RB_BACKUP_EXE;",
        "if(-not [string]::IsNullOrEmpty($env:AVIBE_RB_BACKUP_DRIVER)){Verify-Pe $env:AVIBE_RB_BACKUP_DRIVER}",
    );
    cmd.current_dir(std::env::temp_dir())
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
        .env(
            "AVIBE_RB_BACKUP_DRIVER",
            if verify_backup_driver {
                strip_windows_verbatim(&backup_driver.to_string_lossy())
            } else {
                String::new()
            },
        )
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let Ok(mut child) = cmd.spawn() else {
        return BackupVerification::CouldNotCheck("powershell_spawn_failed");
    };
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                return match status.code() {
                    Some(0) => BackupVerification::Valid,
                    Some(2) => BackupVerification::Invalid,
                    _ => BackupVerification::CouldNotCheck("signature_check_failed"),
                };
            }
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(50)),
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                return BackupVerification::CouldNotCheck("powershell_timeout");
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return BackupVerification::CouldNotCheck("powershell_wait_failed");
            }
        }
    }
}

#[cfg(target_os = "windows")]
fn verify_windows_rollback_backup_at(
    current_exe: &Path,
    backup: &Path,
    expected_version: &str,
    expected_bundle_runtime_id: Option<&str>,
) -> BackupVerification {
    let Ok(cmd) = windows_powershell_command() else {
        return BackupVerification::CouldNotCheck("powershell_missing");
    };
    verify_windows_rollback_backup_with_command(current_exe, backup, expected_version, expected_bundle_runtime_id, cmd)
}

#[cfg(target_os = "windows")]
pub(crate) fn verify_rollback_backup(
    backup: &Path,
    expected_version: &str,
    expected_bundle_runtime_id: Option<&str>,
) -> BackupVerification {
    let Ok(cur) = std::env::current_exe() else {
        return BackupVerification::CouldNotCheck("current_exe_missing");
    };
    verify_windows_rollback_backup_at(&cur, backup, expected_version, expected_bundle_runtime_id)
}

/// Caller holds `install_fs_lock()`.
#[cfg(target_os = "windows")]
pub(crate) fn rollback_and_restart(
    app: &AppHandle,
    backup: &Path,
    version: &str,
    expected_bundle_runtime_id: Option<&str>,
    before_restart: impl FnOnce(),
) -> Result<avibe_runtime_host::update_rollback::SwapOutcome, String> {
    use avibe_runtime_host::update_rollback::SwapOutcome;
    use std::time::{Duration, Instant};
    let expected_rt_id = expected_bundle_runtime_id
        .filter(|id| !id.is_empty())
        .ok_or("missing expected rollback runtime identity")?;
    match verify_rollback_backup(backup, version, Some(expected_rt_id)) {
        BackupVerification::Valid => {}
        BackupVerification::Invalid => return Err("rollback backup verification failed".into()),
        BackupVerification::CouldNotCheck(reason) => {
            return Err(format!("could not check rollback backup signature ({reason})"));
        }
    }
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
        "backup": backup, "version": version, "expectedRuntimeId": expected_rt_id,
        "staging": staging.path(),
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
    #[cfg(target_os = "macos")]
    #[test]
    fn forward_open_reports_an_exited_launcher_failure_after_spawn() {
        use std::{ffi::OsStr, path::Path, time::Duration};
        let child =
            super::spawn_detached_open(Path::new("/bin/sh"), &[OsStr::new("-c"), OsStr::new("exit 17")]).unwrap();
        let error = super::wait_for_forward_open(child, Duration::from_secs(1)).unwrap_err();
        assert!(error.to_string().contains("17"));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn forward_open_falls_back_when_launchservices_never_confirms() {
        use std::{ffi::OsStr, path::Path, time::Duration};
        let child = super::spawn_detached_open(Path::new("/bin/sleep"), &[OsStr::new("5")]).unwrap();
        let error = super::wait_for_forward_open(child, Duration::from_millis(30)).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    }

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
        assert_eq!(
            verify_rollback_backup(&bundle, "3.2.15", None),
            BackupVerification::Invalid,
            "ad-hoc-signed bundle in rollback slot must be refused by Developer ID -R requirement"
        );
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
    fn windows_rollback_backup_target_requires_real_install_dir_and_writable_real_parent() {
        use std::process::Command;

        let root = tempfile::tempdir().unwrap();
        let install_dir = root.path().join("Avibe");
        std::fs::create_dir_all(&install_dir).unwrap();
        assert_eq!(
            windows_rollback_backup_target(&install_dir),
            Ok(root
                .path()
                .join(avibe_runtime_host::update_rollback::WINDOWS_ROLLBACK_BACKUP_NAME))
        );

        // B4: installation directory that is itself a junction keeps no rollback backup.
        let junction_install = root.path().join("AvibeJunction");
        let status = Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(&junction_install)
            .arg(&install_dir)
            .status()
            .unwrap();
        assert!(status.success());
        assert_eq!(
            windows_rollback_backup_target(&junction_install),
            Err("install_dir_not_real")
        );
        let _ = std::fs::remove_dir(&junction_install);
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn windows_verify_rollback_backup_fails_closed_on_unsigned_or_missing_runtime_id() {
        let root = tempfile::tempdir().unwrap();
        let current_dir = root.path().join("Avibe");
        let backup_dir = root
            .path()
            .join(avibe_runtime_host::update_rollback::WINDOWS_ROLLBACK_BACKUP_NAME);
        let rt_dir = backup_dir.join("runtime");
        std::fs::create_dir_all(&current_dir).unwrap();
        std::fs::create_dir_all(&rt_dir).unwrap();
        let exe = std::env::current_exe().unwrap();
        let cur_exe = current_dir.join("avibe-desktop.exe");
        let bak_exe = backup_dir.join("avibe-desktop.exe");
        std::fs::copy(&exe, &cur_exe).unwrap();
        std::fs::copy(&exe, &bak_exe).unwrap();

        let payload = b"test-runtime-zip-payload";
        let payload_sha = "006f838a382e673593f24231a2ddf966321027271866f82a6f20b7f76430499f";
        std::fs::write(rt_dir.join("runtime.zip"), payload).unwrap();
        let manifest = serde_json::json!({
            "schema_version": 2,
            "runtime_version": "3.2.15",
            "os": std::env::consts::OS,
            "arch": std::env::consts::ARCH,
            "archive": "runtime.zip",
            "archive_sha256": payload_sha,
            "archive_size": payload.len(),
            "unpacked_size": 100,
            "entry_count": 1,
            "tree_sha256": "b".repeat(64),
            "python_entrypoint": "python/python.exe",
            "node_entrypoint": "tools/node.exe",
            "npm_entrypoint": "tools/npm-cli.js",
            "python_distribution": { "url": "https://example.invalid/py.zip", "sha256": "c".repeat(64) },
            "node_distribution": { "url": "https://example.invalid/node.zip", "sha256": "d".repeat(64) },
            "npm_version": "10.0.0",
            "avibe_wheel": { "name": "avibe-3.2.15-py3-none-any.whl", "sha256": "e".repeat(64) },
        });
        std::fs::write(
            rt_dir.join("runtime-manifest.json"),
            serde_json::to_vec(&manifest).unwrap(),
        )
        .unwrap();
        // Confirm the runtime manifest & archive themselves verify cleanly so the check below
        // genuinely reaches the fail-closed Authenticode verification on unsigned PEs.
        assert!(avibe_runtime_host::private_runtime::verify_bundle_runtime_id(
            &rt_dir,
            payload_sha
        ));

        // Missing or mismatched runtime id fails closed as Invalid.
        assert_eq!(
            verify_windows_rollback_backup_at(&cur_exe, &backup_dir, "3.2.15", None),
            BackupVerification::Invalid
        );
        assert_eq!(
            verify_windows_rollback_backup_at(&cur_exe, &backup_dir, "3.2.15", Some(&"0".repeat(64))),
            BackupVerification::Invalid
        );
        // Valid runtime id + unsigned binaries fail closed at Authenticode verification as Invalid.
        assert_eq!(
            verify_windows_rollback_backup_at(&cur_exe, &backup_dir, "3.2.15", Some(payload_sha)),
            BackupVerification::Invalid
        );
        // Unspawnable PowerShell reports CouldNotCheck, not Invalid.
        assert_eq!(
            verify_windows_rollback_backup_with_command(
                &cur_exe,
                &backup_dir,
                "3.2.15",
                Some(payload_sha),
                std::process::Command::new(root.path().join("missing-powershell.exe")),
            ),
            BackupVerification::CouldNotCheck("powershell_spawn_failed")
        );
        // A failing PowerShell runtime (exit 1, e.g. module load failure) reports CouldNotCheck, not Invalid.
        let fail_script = root.path().join("fail-check.cmd");
        std::fs::write(&fail_script, "@exit /b 1\r\n").unwrap();
        assert_eq!(
            verify_windows_rollback_backup_with_command(
                &cur_exe,
                &backup_dir,
                "3.2.15",
                Some(payload_sha),
                std::process::Command::new(&fail_script),
            ),
            BackupVerification::CouldNotCheck("signature_check_failed")
        );
        // An explicit verification mismatch (exit 2) reports Invalid.
        let invalid_script = root.path().join("invalid-check.cmd");
        std::fs::write(&invalid_script, "@exit /b 2\r\n").unwrap();
        assert_eq!(
            verify_windows_rollback_backup_with_command(
                &cur_exe,
                &backup_dir,
                "3.2.15",
                Some(payload_sha),
                std::process::Command::new(&invalid_script),
            ),
            BackupVerification::Invalid
        );
        // Absence of optional cua-driver.exe in the backup does not block rollback even when the
        // new app has one; AVIBE_RB_BACKUP_DRIVER stays empty until a backup driver actually exists.
        std::fs::create_dir_all(current_dir.join("computer-use")).unwrap();
        std::fs::write(current_dir.join("computer-use/cua-driver.exe"), b"new-driver").unwrap();
        let ok_if_no_driver = root.path().join("ok-if-no-driver.cmd");
        std::fs::write(
            &ok_if_no_driver,
            "@if defined AVIBE_RB_BACKUP_DRIVER (if not \"%AVIBE_RB_BACKUP_DRIVER%\"==\"\" exit /b 2)\r\n@exit /b 0\r\n",
        )
        .unwrap();
        assert_eq!(
            verify_windows_rollback_backup_with_command(
                &cur_exe,
                &backup_dir,
                "3.2.15",
                Some(payload_sha),
                std::process::Command::new(&ok_if_no_driver),
            ),
            BackupVerification::Valid
        );
        // Once a driver file exists in the backup, it must be passed to Authenticode verification.
        std::fs::create_dir_all(backup_dir.join("computer-use")).unwrap();
        std::fs::write(backup_dir.join("computer-use/cua-driver.exe"), b"backup-driver").unwrap();
        assert_eq!(
            verify_windows_rollback_backup_with_command(
                &cur_exe,
                &backup_dir,
                "3.2.15",
                Some(payload_sha),
                std::process::Command::new(&ok_if_no_driver),
            ),
            BackupVerification::Invalid
        );
    }

    #[cfg(target_os = "windows")]
    #[test]
    fn windows_powershell_command_removes_inherited_psmodulepath() {
        let cmd = windows_powershell_command().expect("windows powershell command");
        let ps_module_path = cmd
            .get_envs()
            .find(|(key, _)| key.to_string_lossy().eq_ignore_ascii_case("PSModulePath"));
        assert_eq!(ps_module_path, Some((std::ffi::OsStr::new("PSModulePath"), None)));
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn detached_open_child_runs_in_its_own_process_group() {
        use std::ffi::OsStr;

        let mut child = spawn_detached_open(Path::new("/bin/sh"), &[OsStr::new("-c"), OsStr::new("exec sleep 5")])
            .expect("spawn detached child");
        let child_pid = child.id() as libc::pid_t;
        // SAFETY: `getpgid` with valid PIDs (`0` for self, live child PID) has no memory side effects.
        let parent_pgid = unsafe { libc::getpgid(0) };
        let child_pgid = unsafe { libc::getpgid(child_pid) };
        let _ = child.kill();
        let _ = child.wait();

        assert_eq!(
            child_pgid, child_pid,
            "detached open must lead its own process group so launchd Start at Login does not kill it"
        );
        assert_ne!(child_pgid, parent_pgid);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn statfs_reports_non_translocated_mount_for_real_bundle() {
        let root = tempfile::tempdir().unwrap();
        let bundle = root.path().join("Avibe.app");
        std::fs::create_dir_all(bundle.join("Contents")).unwrap();
        std::fs::write(bundle.join("Contents/Info.plist"), b"<plist/>").unwrap();

        let mount = statfs_macos_bundle(&bundle).expect("statfs should succeed for a real bundle");
        assert_ne!(mount.fs_type, "nullfs");
        assert_eq!(
            cleanup_parent_for_macos_bundle(&bundle, Some(&mount)),
            Some(root.path().to_path_buf())
        );
        // Safe C buffer decoding stops at NUL and tolerates full non-NUL-terminated buffers.
        let with_nul = b"nullfs\0x".map(|b| b as libc::c_char);
        assert_eq!(c_char_buf_to_bytes(&with_nul), b"nullfs");
        let full = b"apfs".map(|b| b as libc::c_char);
        assert_eq!(c_char_buf_to_bytes(&full), b"apfs");
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn cleanup_parent_resolves_nullfs_translocation_only_when_backup_exists_and_sweeps_it() {
        use avibe_runtime_host::update_rollback::{
            cleanup_on_ready, UpdateRollbackRecord, UpdateRollbackState, UpdateRollbackStore,
            MACOS_ROLLBACK_BACKUP_NAME, UPDATE_ROLLBACK_FILE,
        };

        let root = tempfile::tempdir().unwrap();
        let real_parent = root.path().join("Applications");
        let real_bundle = real_parent.join("Avibe.app");
        std::fs::create_dir_all(real_bundle.join("Contents")).unwrap();
        std::fs::write(real_bundle.join("Contents/Info.plist"), b"<plist/>").unwrap();

        let translocated =
            Path::new("/private/var/folders/td/x/T/AppTranslocation/81731DF8-E494-4285-A452-9F787DB63DC6/d/Avibe.app");
        let nullfs_mount = MacOsBundleMount {
            fs_type: "nullfs".into(),
            mnt_from: real_bundle.clone(),
        };

        // Without `.avibe-rollback-previous.app`, translocated Ready must return None so folders
        // like ~/Downloads are never opened or listed by `cleanup_on_ready`.
        assert_eq!(cleanup_parent_for_macos_bundle(translocated, Some(&nullfs_mount)), None);

        let backup = real_parent.join(MACOS_ROLLBACK_BACKUP_NAME);
        std::fs::create_dir_all(&backup).unwrap();
        std::fs::write(backup.join("marker"), b"old").unwrap();
        let stale_stage = real_parent.join(".avibe-update-stale");
        std::fs::create_dir_all(&stale_stage).unwrap();

        let resolved_parent = cleanup_parent_for_macos_bundle(translocated, Some(&nullfs_mount));
        assert_eq!(resolved_parent.as_deref(), Some(real_parent.as_path()));

        let store = UpdateRollbackStore::new(root.path().join(UPDATE_ROLLBACK_FILE));
        let rec = UpdateRollbackRecord::pending("3.2.15-rc.22", "3.2.15-rc.24", None)
            .transition(UpdateRollbackState::RolledBack);
        store.write(&rec).unwrap();

        cleanup_on_ready(&store, "3.2.15-rc.22", resolved_parent.as_deref());
        assert!(!backup.exists(), "rollback backup beside real bundle must be deleted");
        assert!(
            !stale_stage.exists(),
            "stale update staging dir beside real bundle must be deleted"
        );
        assert!(real_bundle.exists(), "real bundle itself must stay intact");
        assert_eq!(store.read().unwrap().unwrap().state, UpdateRollbackState::RolledBack);

        // Once the backup is swept, a later translocated Ready returns None again.
        assert_eq!(cleanup_parent_for_macos_bundle(translocated, Some(&nullfs_mount)), None);
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn cleanup_parent_table_rejects_ephemeral_symlink_and_malformed_mounts() {
        use avibe_runtime_host::update_rollback::MACOS_ROLLBACK_BACKUP_NAME;
        use std::os::unix::fs::symlink;

        let root = tempfile::tempdir().unwrap();
        let real_parent = root.path().join("Applications");
        let real_bundle = real_parent.join("Avibe.app");
        std::fs::create_dir_all(real_bundle.join("Contents")).unwrap();
        std::fs::write(real_bundle.join("Contents/Info.plist"), b"<plist/>").unwrap();
        std::fs::create_dir_all(real_parent.join(MACOS_ROLLBACK_BACKUP_NAME)).unwrap();

        let translocated = Path::new("/private/var/folders/td/x/T/AppTranslocation/UUID/d/Avibe.app");
        let nested_translocated =
            Path::new("/private/var/folders/td/x/T/AppTranslocation/UUID/d/Outer.app/Contents/Helpers/Avibe.app");

        let other_name = real_parent.join("Other.app");
        std::fs::create_dir_all(other_name.join("Contents")).unwrap();
        std::fs::write(other_name.join("Contents/Info.plist"), b"<plist/>").unwrap();

        let link_bundle_parent = root.path().join("LinkBundleApps");
        std::fs::create_dir_all(link_bundle_parent.join(MACOS_ROLLBACK_BACKUP_NAME)).unwrap();
        let link_bundle = link_bundle_parent.join("Avibe.app");
        symlink(&real_bundle, &link_bundle).unwrap();

        let link_parent = root.path().join("ApplicationsLink");
        symlink(&real_parent, &link_parent).unwrap();

        let bad_plist_parent = root.path().join("BadPlistApps");
        let bad_plist_bundle = bad_plist_parent.join("Avibe.app");
        std::fs::create_dir_all(bad_plist_bundle.join("Contents")).unwrap();
        std::fs::create_dir_all(bad_plist_parent.join(MACOS_ROLLBACK_BACKUP_NAME)).unwrap();
        symlink(
            real_bundle.join("Contents/Info.plist"),
            bad_plist_bundle.join("Contents/Info.plist"),
        )
        .unwrap();

        let nullfs = |mnt_from: PathBuf| {
            Some(MacOsBundleMount {
                fs_type: "nullfs".into(),
                mnt_from,
            })
        };
        let apfs = Some(MacOsBundleMount {
            fs_type: "apfs".into(),
            mnt_from: PathBuf::from("/dev/disk3s1"),
        });

        let cases: &[(&str, &Path, Option<MacOsBundleMount>, Option<PathBuf>)] = &[
            (
                "real bundle on apfs",
                &real_bundle,
                apfs.clone(),
                Some(real_parent.clone()),
            ),
            (
                "real bundle when statfs fails",
                &real_bundle,
                None,
                Some(real_parent.clone()),
            ),
            ("translocated when statfs fails", translocated, None, None),
            ("translocated falsely reported as apfs", translocated, apfs, None),
            (
                "nested bundle under nullfs",
                nested_translocated,
                nullfs(real_bundle.clone()),
                None,
            ),
            (
                "nullfs pointing back to AppTranslocation",
                translocated,
                nullfs(translocated.to_path_buf()),
                None,
            ),
            (
                "nullfs relative mnt_from",
                translocated,
                nullfs(PathBuf::from("Avibe.app")),
                None,
            ),
            (
                "nullfs trailing slash mnt_from",
                translocated,
                nullfs(PathBuf::from(format!("{}/", real_bundle.display()))),
                None,
            ),
            (
                "nullfs parent traversal mnt_from",
                translocated,
                nullfs(real_parent.join("sub/../Avibe.app")),
                None,
            ),
            ("nullfs mismatched bundle name", translocated, nullfs(other_name), None),
            ("nullfs symlinked bundle", translocated, nullfs(link_bundle), None),
            (
                "nullfs symlinked parent",
                translocated,
                nullfs(link_parent.join("Avibe.app")),
                None,
            ),
            (
                "nullfs symlinked Info.plist",
                translocated,
                nullfs(bad_plist_bundle),
                None,
            ),
        ];

        for (label, bundle, mount, expected) in cases {
            assert_eq!(
                cleanup_parent_for_macos_bundle(bundle, mount.as_ref()),
                *expected,
                "case: {label}"
            );
        }
    }
}
