//! Terminal retirement of a disposable instance WebView.
//!
//! Call off the UI thread, after invalidating the store's selection generation.
//! The caller must never project cookies into, navigate, or reuse this window
//! after retirement starts. Native completion, cookie readback and destruction
//! are separate boundaries; Tauri's queued clear API is not completion.
use std::sync::mpsc;
use std::time::{Duration, Instant};

use avibe_runtime_host::instance_client::{protocol::ClientError, transport::Epoch};
use tauri::{AppHandle, Manager, Webview};

// Native store erasure (WKWebsiteDataStore.removeDataOfTypes / WebView2
// ClearBrowsingDataAll) coordinates across out-of-process browser storage
// daemons and gets its own 30 s budget; destruction, cookie readback,
// directory removal retry and UI barriers stay at 10 s.
const ERASE_TIMEOUT: Duration = Duration::from_secs(30);
const DESTROY_TIMEOUT: Duration = Duration::from_secs(10);
pub(crate) const DIRECTORY_REMOVE_TIMEOUT: Duration = Duration::from_secs(10);
const DIRECTORY_REMOVE_INTERVAL: Duration = Duration::from_millis(50);
pub(crate) const INSTANCE_STORES_DIR: &str = "instance-stores";

/// Project and verify the native cookie tuple before the destination can load.
/// Wry's macOS adapter writes the string "FALSE" for Some(false); Foundation
/// treats an explicit HttpOnly property as enabled. Omit disabled properties
/// when round-tripping a native cookie so a readable CSRF cookie stays readable.
pub fn project(window: &Webview, cookies: &[cookie::Cookie<'static>], epoch: &Epoch) -> Result<(), ClientError> {
    for cookie in cookies {
        epoch.check()?;
        #[cfg(target_os = "macos")]
        let projected = {
            let mut projected = cookie.clone();
            if projected.http_only() == Some(false) {
                projected.set_http_only(None);
            }
            if projected.secure() == Some(false) {
                projected.set_secure(None);
            }
            projected
        };
        #[cfg(not(target_os = "macos"))]
        let projected = cookie.clone();
        window
            .set_cookie(projected)
            .map_err(|_| ClientError::new("instance_cookie_projection_failed"))?;
    }
    let stored = window
        .cookies()
        .map_err(|_| ClientError::new("instance_cookie_projection_failed"))?;
    for cookie in cookies {
        if !stored.iter().any(|value| {
            value.name() == cookie.name()
                && value.value() == cookie.value()
                && value.domain() == cookie.domain()
                && value.path() == cookie.path()
                && value.secure().unwrap_or(false) == cookie.secure().unwrap_or(false)
                && value.http_only().unwrap_or(false) == cookie.http_only().unwrap_or(false)
                && value.same_site().unwrap_or(cookie::SameSite::None)
                    == cookie.same_site().unwrap_or(cookie::SameSite::None)
        }) {
            return Err(ClientError::new("instance_cookie_projection_failed"));
        }
    }
    epoch.check()
}

pub fn retire(window: &Webview) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    if objc2::MainThreadMarker::new().is_some() {
        return Err("instance store retirement requires a worker thread".into());
    }
    let _ = window.hide();
    let erased = erase_completed(window);
    // Even a failed clear retires this disposable store permanently. Never
    // return it to a signed-out page or another account.
    let destroyed = destroy_completed(window);
    erased.and(destroyed)
}

fn erase_completed(window: &Webview) -> Result<(), String> {
    let (sender, receiver) = mpsc::channel();
    window
        .with_webview(move |platform| clear_platform(platform, sender))
        .map_err(|_| "instance store unavailable")?;
    receiver
        .recv_timeout(ERASE_TIMEOUT)
        .map_err(|_| "instance store erasure timed out")??;
    if !cookies_empty_within(window, DESTROY_TIMEOUT)? {
        return Err("instance cookies remain after native erasure completion".into());
    }
    Ok(())
}

fn cookies_empty_within(window: &Webview, timeout: Duration) -> Result<bool, String> {
    let view = window.clone();
    let (sender, receiver) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = sender.send(view.cookies().map(|cookies| cookies.is_empty()));
    });
    receiver
        .recv_timeout(timeout)
        .map_err(|_| "instance cookie readback timed out".to_owned())?
        .map_err(|_| "instance cookie readback failed".to_owned())
}

pub fn destroy_completed(window: &Webview) -> Result<(), String> {
    let label = window.label().to_owned();
    let app = window.app_handle().clone();
    // Hide before close so the child is no longer the visible layer owner
    // while the retained Runtime is about to be revealed.
    let _ = window.hide();
    window.close().map_err(|_| "instance window destruction failed")?;
    // Tauri removes the manager entry synchronously from Webview::close(),
    // while Wry handles native close through the main event mechanism. A
    // single following main-thread turn establishes that the close handler
    // has run before the caller reveals or focuses another WebView.
    main_thread_barrier(&app, "instance window destruction completion timed out")?;
    let deadline = Instant::now() + DESTROY_TIMEOUT;
    while app.get_webview(&label).is_some() {
        if Instant::now() >= deadline {
            return Err("instance window destruction timed out".into());
        }
        // Keep the registry check as a diagnostic fence after the native turn.
        std::thread::sleep(Duration::from_millis(10));
    }
    Ok(())
}

/// The WebView store is retired first; then observe physical App-window removal
/// on the same native event mechanism before releasing its directory receipt.
pub(crate) fn destroy_window_completed(window: &tauri::Window) -> Result<(), String> {
    let app = window.app_handle();
    let label = window.label();
    if app.get_window(label).is_some() {
        window.destroy().map_err(|_| "app window destruction failed")?;
    }
    main_thread_barrier(app, "app window destruction completion timed out")?;
    // Destroy uses the runtime's window-event queue. A following main-thread
    // closure can run before Destroyed removes the manager entry, so observe
    // that terminal event too. This waits for one destruction, never retries it.
    let deadline = Instant::now() + DESTROY_TIMEOUT;
    while app.get_window(label).is_some() || app.get_webview(label).is_some() {
        if Instant::now() >= deadline {
            return Err("app window destruction timed out".into());
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    Ok(())
}

fn main_thread_barrier(app: &AppHandle, timeout_error: &'static str) -> Result<(), String> {
    let (sender, receiver) = mpsc::channel();
    app.run_on_main_thread(move || {
        let _ = sender.send(());
    })
    .map_err(|_| "instance window main-thread completion unavailable".to_owned())?;
    receiver
        .recv_timeout(DESTROY_TIMEOUT)
        .map_err(|_| timeout_error.to_owned())
}

/// Remove a disposable store's on-disk directory, retrying up to `timeout`
/// off the async worker while failing closed on any error other than `NotFound`.
pub(crate) fn remove_store_directory_within(
    directory: &mut Option<tempfile::TempDir>,
    timeout: Duration,
) -> Result<(), String> {
    let Some(dir) = directory.as_ref() else { return Ok(()) };
    remove_path_within(dir.path(), timeout)?;
    directory.take();
    Ok(())
}

pub(crate) fn remove_path_within(path: &std::path::Path, timeout: Duration) -> Result<(), String> {
    let deadline = Instant::now() + timeout;
    loop {
        match std::fs::remove_dir_all(path) {
            Ok(()) => return Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            Err(error) => match deadline.checked_duration_since(Instant::now()) {
                Some(remaining) if !remaining.is_zero() => {
                    std::thread::sleep(DIRECTORY_REMOVE_INTERVAL.min(remaining));
                }
                _ => return Err(error.to_string()),
            },
        }
    }
}

fn is_reparse_or_symlink(meta: &std::fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
        meta.file_type().is_symlink()
            || (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
    }
    #[cfg(not(windows))]
    {
        meta.file_type().is_symlink()
    }
}

/// Snapshot pre-existing real subdirectories under `instance-stores/` before
/// this launch creates any disposable store. Never follows symlinks or Windows
/// junctions/reparse points.
fn collect_stale_store_entries(root: &std::path::Path) -> Vec<std::path::PathBuf> {
    let Ok(root_meta) = std::fs::symlink_metadata(root) else {
        return Vec::new();
    };
    if !root_meta.is_dir() || is_reparse_or_symlink(&root_meta) {
        return Vec::new();
    }
    let Ok(entries) = std::fs::read_dir(root) else {
        return Vec::new();
    };
    entries
        .filter_map(|entry| {
            let path = entry.ok()?.path();
            let meta = std::fs::symlink_metadata(&path).ok()?;
            (meta.is_dir() && !is_reparse_or_symlink(&meta)).then_some(path)
        })
        .collect()
}

fn sweep_entries(entries: Vec<std::path::PathBuf>, timeout: Duration) {
    for path in entries {
        match std::fs::symlink_metadata(&path) {
            Ok(meta) if meta.is_dir() && !is_reparse_or_symlink(&meta) => {
                if let Err(error) = remove_path_within(&path, timeout) {
                    let name = path.file_name().map(|name| name.to_string_lossy()).unwrap_or_default();
                    eprintln!("desktop stale instance store cleanup skipped {name}: {error}");
                }
            }
            _ => {}
        }
    }
}

/// Best-effort startup sweep of leftover disposable store directories from an
/// earlier run (for example a Windows quit during erasure). Call once after the
/// single-instance gate and before `instance_client::init` creates any new
/// `TempDir`: the pre-startup snapshot runs synchronously so this launch's own
/// stores can never be swept, while actual deletion runs on a background thread.
pub(crate) fn sweep_stale_stores_on_startup(root: std::path::PathBuf) {
    let stale = collect_stale_store_entries(&root);
    if stale.is_empty() {
        return;
    }
    if let Err(error) = std::thread::Builder::new()
        .name("instance-store-sweep".into())
        .spawn(move || sweep_entries(stale, DIRECTORY_REMOVE_TIMEOUT))
    {
        eprintln!("desktop stale instance store cleanup thread unavailable: {error}");
    }
}

#[cfg(target_os = "macos")]
fn clear_platform(platform: tauri::webview::PlatformWebview, sender: mpsc::Sender<Result<(), String>>) {
    use objc2::{rc::Retained, MainThreadMarker};
    use objc2_foundation::NSDate;
    use objc2_web_kit::{WKWebView, WKWebsiteDataStore};
    let Some(main) = MainThreadMarker::new() else {
        let _ = sender.send(Err("instance store callback is not on main thread".into()));
        return;
    };
    // SAFETY: Tauri supplies a live WKWebView on the UI thread for this closure.
    let Some(view) = (unsafe { Retained::retain(platform.inner().cast::<WKWebView>()) }) else {
        let _ = sender.send(Err("instance store unavailable".into()));
        return;
    };
    unsafe {
        view.stopLoading();
        let store = view.configuration().websiteDataStore();
        let types = WKWebsiteDataStore::allWebsiteDataTypes(main);
        let since = NSDate::dateWithTimeIntervalSince1970(0.0);
        let completed = block2::RcBlock::new(move || {
            let _ = sender.send(Ok(()));
        });
        store.removeDataOfTypes_modifiedSince_completionHandler(&types, &since, &completed);
    }
}

#[cfg(windows)]
fn clear_platform(platform: tauri::webview::PlatformWebview, sender: mpsc::Sender<Result<(), String>>) {
    use webview2_com::{
        ClearBrowsingDataCompletedHandler,
        Microsoft::Web::WebView2::Win32::{ICoreWebView2Profile2, ICoreWebView2_13},
    };
    use windows::core::Interface;
    let failure = sender.clone();
    // SAFETY: Tauri runs this closure on the WebView2 COM apartment.
    let result = unsafe {
        (|| -> windows::core::Result<()> {
            let view = platform.controller().CoreWebView2()?;
            view.Stop()?;
            view.cast::<ICoreWebView2_13>()?
                .Profile()?
                .cast::<ICoreWebView2Profile2>()?
                .ClearBrowsingDataAll(&ClearBrowsingDataCompletedHandler::create(Box::new(move |result| {
                    let _ = sender.send(result.map_err(|_| "instance store erasure failed".to_owned()));
                    Ok(())
                })))
        })()
    };
    if result.is_err() {
        let _ = failure.send(Err("instance store erasure failed".into()));
    }
}

#[cfg(not(any(target_os = "macos", windows)))]
fn clear_platform(_: tauri::webview::PlatformWebview, sender: mpsc::Sender<Result<(), String>>) {
    let _ = sender.send(Err("instance stores are unsupported on this platform".into()));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn startup_sweep_removes_preexisting_dirs_and_leaves_newly_created_dirs_alone() {
        let base = tempfile::tempdir().unwrap();
        let root = base.path().join(INSTANCE_STORES_DIR);
        std::fs::create_dir_all(&root).unwrap();
        let old_a = root.join(".tmpOldA");
        let old_b = root.join(".tmpOldB");
        std::fs::create_dir_all(old_a.join("EBWebView")).unwrap();
        std::fs::write(old_a.join("EBWebView").join("Cookies"), b"former-account").unwrap();
        std::fs::create_dir_all(&old_b).unwrap();
        let stray_file = root.join("marker.txt");
        std::fs::write(&stray_file, b"keep").unwrap();

        let stale = collect_stale_store_entries(&root);
        assert_eq!(stale.len(), 2);

        // Simulate a disposable store created by the current launch after snapshot.
        let current = tempfile::tempdir_in(&root).unwrap();
        std::fs::write(current.path().join("active.dat"), b"current").unwrap();

        sweep_entries(stale, Duration::from_secs(1));
        assert!(!old_a.exists());
        assert!(!old_b.exists());
        assert!(current.path().join("active.dat").exists());
        assert!(stray_file.exists());
    }

    #[cfg(unix)]
    #[test]
    fn startup_sweep_ignores_symlinked_root_and_symlink_children() {
        use std::os::unix::fs::symlink;

        let base = tempfile::tempdir().unwrap();
        let external = base.path().join("outside");
        std::fs::create_dir_all(&external).unwrap();
        std::fs::write(external.join("keep.txt"), b"precious").unwrap();

        // 1. Symlinked root must never be traversed or deleted.
        let linked_root = base.path().join("linked-stores");
        symlink(&external, &linked_root).unwrap();
        assert!(collect_stale_store_entries(&linked_root).is_empty());
        assert!(external.join("keep.txt").exists());

        // 2. Symlink child inside real root must be skipped; sibling real dir removed.
        let real_root = base.path().join(INSTANCE_STORES_DIR);
        std::fs::create_dir_all(&real_root).unwrap();
        let linked_child = real_root.join(".tmpLink");
        symlink(&external, &linked_child).unwrap();
        let real_child = real_root.join(".tmpReal");
        std::fs::create_dir_all(&real_child).unwrap();

        let stale = collect_stale_store_entries(&real_root);
        assert_eq!(stale, vec![real_child.clone()]);
        sweep_entries(stale, Duration::from_secs(1));
        assert!(!real_child.exists());
        assert!(linked_child.symlink_metadata().is_ok());
        assert!(external.join("keep.txt").exists());
    }

    #[cfg(windows)]
    #[test]
    fn startup_sweep_ignores_junction_root_and_junction_children() {
        let base = tempfile::tempdir().unwrap();
        let external = base.path().join("outside");
        std::fs::create_dir_all(&external).unwrap();
        std::fs::write(external.join("keep.txt"), b"precious").unwrap();

        let make_junction = |link: &std::path::Path, target: &std::path::Path| {
            let status = std::process::Command::new("cmd")
                .args(["/C", "mklink", "/J"])
                .arg(link)
                .arg(target)
                .status()
                .expect("mklink /J");
            assert!(status.success(), "mklink /J failed: {status}");
        };

        // 1. Junction root must never be traversed or deleted.
        let linked_root = base.path().join("linked-stores");
        make_junction(&linked_root, &external);
        assert!(collect_stale_store_entries(&linked_root).is_empty());
        assert!(external.join("keep.txt").exists());

        // 2. Junction child inside real root must be skipped; sibling real dir removed.
        let real_root = base.path().join(INSTANCE_STORES_DIR);
        std::fs::create_dir_all(&real_root).unwrap();
        let linked_child = real_root.join(".tmpJunction");
        make_junction(&linked_child, &external);
        let real_child = real_root.join(".tmpReal");
        std::fs::create_dir_all(&real_child).unwrap();

        let stale = collect_stale_store_entries(&real_root);
        assert_eq!(stale, vec![real_child.clone()]);
        sweep_entries(stale, Duration::from_secs(1));
        assert!(!real_child.exists());
        assert!(linked_child.symlink_metadata().is_ok());
        assert!(external.join("keep.txt").exists());

        let _ = std::fs::remove_dir(&linked_child);
        let _ = std::fs::remove_dir(&linked_root);
    }

    #[test]
    fn startup_sweep_retries_transient_lock_and_continues_past_persistent_lock() {
        let base = tempfile::tempdir().unwrap();
        let root = base.path().join(INSTANCE_STORES_DIR);
        std::fs::create_dir_all(&root).unwrap();

        // 1. Transient lock released within retry window is removed.
        let transient = root.join(".tmpTransient");
        std::fs::create_dir_all(&transient).unwrap();
        std::fs::write(transient.join("profile.dat"), b"cookie").unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&transient, std::fs::Permissions::from_mode(0o500)).unwrap();
        }
        #[cfg(windows)]
        let transient_lock = {
            use std::os::windows::fs::OpenOptionsExt;
            std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .share_mode(0)
                .open(transient.join("profile.dat"))
                .unwrap()
        };
        let unlock_path = transient.clone();
        std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(80));
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let _ = std::fs::set_permissions(&unlock_path, std::fs::Permissions::from_mode(0o700));
            }
            #[cfg(windows)]
            {
                let _ = unlock_path;
                drop(transient_lock);
            }
        });
        let stale = collect_stale_store_entries(&root);
        sweep_entries(stale, Duration::from_secs(2));
        assert!(!transient.exists());

        // 2. Persistent lock does not panic or stop removing a sibling directory.
        let locked = root.join(".tmpLocked");
        let sibling = root.join(".tmpSibling");
        std::fs::create_dir_all(&locked).unwrap();
        std::fs::write(locked.join("profile.dat"), b"cookie").unwrap();
        std::fs::create_dir_all(&sibling).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o500)).unwrap();
        }
        #[cfg(windows)]
        let persistent_lock = {
            use std::os::windows::fs::OpenOptionsExt;
            std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .share_mode(0)
                .open(locked.join("profile.dat"))
                .unwrap()
        };
        let stale = collect_stale_store_entries(&root);
        sweep_entries(stale, Duration::from_millis(80));
        assert!(locked.exists());
        assert!(!sibling.exists());

        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o700));
        }
        #[cfg(windows)]
        drop(persistent_lock);
    }
}
