//! The standalone command of a Mac or a Windows computer shares take-over's pointer and
//! interpreter, but has no original launcher to back up. Only a ready bundled Runtime may offer it.

use std::env;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

#[cfg(target_os = "macos")]
use crate::launcher::{vibe_executable_candidates, UV_TOOL_BIN_DIR_ENV, VIBE_PATH_ENV};
#[cfg(target_os = "macos")]
use crate::login_path::LoginPath;
use crate::migration::{MigrationStateFile, MIGRATION_STATE_FILE_NAME, MIGRATION_STATE_SCHEMA_VERSION};
use crate::trampoline::{
    has_standalone_marker, is_current_runtime_pointer_usable, pointer_path_for_install_root, pointer_write_lock,
    render_standalone_launcher, write_bytes_atomic_noclobber,
};

// Keep writes tied to the packaged app's own user, even for a launcher built
// with an alternate data directory or a relative HOME.
#[cfg(target_os = "macos")]
fn user_home(pointer: &Path) -> Option<PathBuf> {
    let home = PathBuf::from(env::var_os("HOME")?);
    (home.is_absolute() && pointer.parent()? == home.join("Library/Application Support/bot.avibe.desktop"))
        .then_some(home)
}

fn migration_owns_launcher(app: &Path) -> bool {
    let bytes = match fs::read(app.join(MIGRATION_STATE_FILE_NAME)) {
        Ok(bytes) => bytes,
        Err(error) => return error.kind() != io::ErrorKind::NotFound,
    };
    let Ok(state) = serde_json::from_slice::<MigrationStateFile>(&bytes) else {
        return true;
    };
    state.schema_version != MIGRATION_STATE_SCHEMA_VERSION
        || state
            .homes
            .values()
            .any(|record| record.in_progress.is_some() || record.original_launcher.is_some())
}

fn absent(path: &Path) -> bool {
    matches!(fs::symlink_metadata(path), Err(error) if error.kind() == io::ErrorKind::NotFound)
}

#[cfg(target_os = "macos")]
pub(crate) fn install<'a>(install_root: &Path, login_path: impl FnOnce() -> &'a LoginPath) {
    let Some(pointer) = pointer_path_for_install_root(install_root) else {
        return;
    };
    let Some(home) = user_home(&pointer) else { return };
    let bin = home.join(".local/bin");
    let entry = bin.join("vibe");
    let Some(app) = pointer.parent() else { return };
    if !absent(&entry) || migration_owns_launcher(app) {
        return;
    }
    // Never run a command discovered on PATH. A slow login shell must not hold
    // up navigation, pointer publication, or a concurrent uninstall.
    let login = login_path();
    let path = match login {
        LoginPath::Resolved(path) => path.clone(),
        LoginPath::Inherited(_) => env::var_os("PATH").unwrap_or_default(),
    };
    let candidates = vibe_executable_candidates(
        env::var_os(VIBE_PATH_ENV).as_deref(),
        Some(&path),
        env::var_os(UV_TOOL_BIN_DIR_ENV).as_deref(),
        Some(&home),
        None,
    );
    let _guard = pointer_write_lock()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if !is_current_runtime_pointer_usable(&pointer)
        || migration_owns_launcher(app)
        || candidates.iter().any(|candidate| !absent(candidate))
        || !absent(&bin.join(".vibe.avibe-generation"))
    {
        return;
    }
    for directory in [home.join(".local"), bin.clone()] {
        if absent(&directory) && fs::create_dir(&directory).is_err() {
            return;
        }
        if !fs::symlink_metadata(&directory).is_ok_and(|meta| meta.is_dir()) {
            return;
        }
    }
    let Ok(script) = render_standalone_launcher(&pointer) else {
        return;
    };
    let _ = write_bytes_atomic_noclobber(&entry, script.as_bytes(), Some(0o755));
}

#[cfg(target_os = "macos")]
pub(crate) fn remove(pointer: &Path) {
    let Some(home) = user_home(pointer) else { return };
    let entry = home.join(".local/bin/vibe");
    if [home.join(".local"), home.join(".local/bin")]
        .iter()
        .all(|path| fs::symlink_metadata(path).is_ok_and(|meta| meta.is_dir()))
        && has_standalone_marker(&entry)
    {
        let _ = fs::remove_file(entry);
    }
}

/// A folder that Windows itself keeps for every user and puts on his PATH, for the commands of his own
/// programs. A new window finds `vibe` there, and nobody's PATH is ever written.
#[cfg(windows)]
fn windows_entry(pointer: &Path) -> Option<PathBuf> {
    let local = PathBuf::from(env::var_os("LOCALAPPDATA")?);
    (local.is_absolute() && pointer.parent()? == local.join("bot.avibe.desktop"))
        .then(|| local.join("Microsoft").join("WindowsApps").join("vibe.cmd"))
}

/// Whether a terminal of this user already finds some `vibe` of his, whatever kind of file it is.
/// `commands` is where ours would stand. A folder on a PATH can lie on a network that does not
/// answer, so this is asked without any lock.
#[cfg(windows)]
fn another_answers(install_root: &Path, commands: &Path) -> bool {
    let mut folders: Vec<PathBuf> = env::var_os("PATH")
        .map(|path| env::split_paths(&path).collect())
        .unwrap_or_default();
    folders.push(commands.to_path_buf());
    // Where the install script puts it, which an app started before that does not see on its PATH.
    folders.extend(env::var_os(crate::launcher::UV_TOOL_BIN_DIR_ENV).map(PathBuf::from));
    folders.extend(env::var_os("USERPROFILE").map(|home| PathBuf::from(home).join(".local").join("bin")));
    folders
        .iter()
        .filter(|folder| folder.is_absolute() && !folder.starts_with(install_root))
        .any(|folder| {
            ["vibe.com", "vibe.exe", "vibe.bat", "vibe.cmd", "vibe.ps1", "vibe"]
                .iter()
                .any(|name| !absent(&folder.join(name)))
        })
}

#[cfg(windows)]
pub(crate) fn install(install_root: &Path) {
    let Some(pointer) = pointer_path_for_install_root(install_root) else {
        return;
    };
    let (Some(entry), Some(app)) = (windows_entry(&pointer), pointer.parent()) else {
        return;
    };
    let Some(commands) = entry.parent() else { return };
    if !absent(&entry) || !commands.is_dir() || migration_owns_launcher(app) || another_answers(install_root, commands)
    {
        return;
    }
    let _guard = pointer_write_lock()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if !is_current_runtime_pointer_usable(&pointer) || migration_owns_launcher(app) {
        return;
    }
    let Ok(script) = render_standalone_launcher(&pointer) else {
        return;
    };
    let _ = write_bytes_atomic_noclobber(&entry, script.as_bytes(), None);
}

#[cfg(windows)]
pub(crate) fn remove(pointer: &Path) {
    if let Some(entry) = windows_entry(pointer).filter(|entry| has_standalone_marker(entry)) {
        let _ = fs::remove_file(entry);
    }
}
