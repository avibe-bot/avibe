//! The standalone Mac command shares take-over's pointer and interpreter, but
//! has no original launcher to back up. Only a ready bundled Runtime may offer it.

use std::env;
use std::ffi::OsStr;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

use crate::launcher::{vibe_executable_candidates, UV_TOOL_BIN_DIR_ENV, VIBE_PATH_ENV};
use crate::login_path::LoginPath;
use crate::migration::{MigrationStateFile, MIGRATION_STATE_FILE_NAME, MIGRATION_STATE_SCHEMA_VERSION};
use crate::trampoline::{
    is_current_runtime_pointer_usable, pointer_path_for_install_root, pointer_write_lock, render_unix_trampoline,
    write_bytes_atomic_noclobber,
};

const PROFILE_MARKER: &str = "Avibe Desktop PATH";
const PROFILE_BLOCK: &str = r#"
# Avibe Desktop PATH
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) export PATH="${PATH:+$PATH:}$HOME/.local/bin" ;;
esac
# End Avibe Desktop PATH
"#;

// Keep writes tied to the packaged app's own user, even for a launcher built
// with an alternate data directory or a relative HOME.
fn user_home(pointer: &Path) -> Option<PathBuf> {
    let home = PathBuf::from(env::var_os("HOME")?);
    (home.is_absolute() && pointer.parent()? == home.join("Library/Application Support/bot.avibe.desktop"))
        .then_some(home)
}

fn standalone_script(pointer: &Path) -> Option<String> {
    let mut script = render_unix_trampoline(pointer).ok()?;
    // Keep the take-over marker on line two for install.sh and the supervisor.
    // A separate signature distinguishes a new command from a backed-up one.
    script.push_str("# Avibe Desktop standalone launcher\n");
    Some(script)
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
    let Some(script) = standalone_script(&pointer) else {
        return;
    };
    if write_bytes_atomic_noclobber(&entry, script.as_bytes(), Some(0o755)).is_err() {
        return;
    }
    if matches!(login, LoginPath::Resolved(_))
        && env::var_os("SHELL").as_deref() == Some(OsStr::new("/bin/zsh"))
        && env::var_os("ZDOTDIR").is_none()
        && !env::split_paths(&path).any(|directory| directory == bin)
    {
        let _ = edit_profile(&home.join(".zprofile"), true);
    }
}

pub(crate) fn remove(pointer: &Path) {
    let Some(home) = user_home(pointer) else { return };
    let entry = home.join(".local/bin/vibe");
    if [home.join(".local"), home.join(".local/bin")]
        .iter()
        .all(|path| fs::symlink_metadata(path).is_ok_and(|meta| meta.is_dir()))
    {
        remove_launcher(&entry, pointer);
    }
    let _ = edit_profile(&home.join(".zprofile"), false);
}

fn remove_launcher(entry: &Path, pointer: &Path) {
    if let Some(script) = standalone_script(pointer) {
        if let Ok(file) = crate::selection::ordinary_open(entry) {
            let mut bytes = Vec::new();
            if file.take(script.len() as u64 + 1).read_to_end(&mut bytes).is_ok() && bytes == script.as_bytes() {
                let _ = fs::remove_file(entry);
            }
        }
    }
}

// Preserve the original inode, permissions and bytes, including a missing final
// newline. The separator belongs to the block. Never follow a profile symlink.
fn edit_profile(path: &Path, install: bool) -> io::Result<()> {
    if absent(path) {
        return if install {
            write_bytes_atomic_noclobber(path, PROFILE_BLOCK.as_bytes(), Some(0o600))
        } else {
            Ok(())
        };
    }
    let before = fs::symlink_metadata(path)?;
    if !before.is_file() || before.nlink() != 1 || before.len() > 1024 * 1024 {
        return Ok(());
    }
    let mut file = OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    file.try_lock()?;
    let mut bytes = Vec::new();
    Read::by_ref(&mut file).take(1024 * 1024 + 1).read_to_end(&mut bytes)?;
    if !crate::selection::unchanged(&before, &file.metadata()?)
        || !crate::selection::unchanged(&before, &fs::symlink_metadata(path)?)
    {
        return Ok(());
    }
    let Ok(text) = std::str::from_utf8(&bytes) else {
        return Ok(());
    };
    if install {
        if !text.contains(PROFILE_MARKER) && !text.ends_with('\\') {
            file.write_all(PROFILE_BLOCK.as_bytes())?;
        }
    } else if let Some((prefix, suffix)) = text.split_once(PROFILE_BLOCK) {
        if !prefix.contains(PROFILE_MARKER) && !suffix.contains(PROFILE_MARKER) {
            // Keep the block's leading newline if a later edit now needs it
            // to separate two user lines. With no later edit, restore the
            // original bytes exactly, even if the last line was unterminated.
            let separator = !prefix.is_empty() && !prefix.ends_with('\n') && !suffix.is_empty();
            let offset = prefix.len() + usize::from(separator);
            file.seek(SeekFrom::Start(offset as u64))?;
            file.write_all(suffix.as_bytes())?;
            file.set_len((offset + suffix.len()) as u64)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_one_intact_owned_profile_block_can_be_removed() {
        let temp = tempfile::tempdir().unwrap();
        let profile = temp.path().join(".zprofile");
        for content in [
            "# Avibe Desktop PATH\nexport PATH=/custom\n".to_owned(),
            PROFILE_BLOCK.repeat(2),
            PROFILE_BLOCK.replace("$HOME/.local/bin", "$HOME/custom"),
        ] {
            fs::write(&profile, &content).unwrap();
            edit_profile(&profile, true).unwrap();
            edit_profile(&profile, false).unwrap();
            assert_eq!(fs::read_to_string(&profile).unwrap(), content);
        }
        let target = temp.path().join("user-profile");
        fs::write(&target, PROFILE_BLOCK).unwrap();
        fs::remove_file(&profile).unwrap();
        std::os::unix::fs::symlink(&target, &profile).unwrap();
        edit_profile(&profile, true).unwrap();
        edit_profile(&profile, false).unwrap();
        assert_eq!(fs::read_to_string(&target).unwrap(), PROFILE_BLOCK);
        assert_eq!(fs::read_link(&profile).unwrap(), target);
    }
}
