//! Terminal `vibe` trampoline, `current-runtime.json` pointer, and atomic
//! launcher backup/restore for CLI-to-Desktop Runtime take-over.
//!
//! After an opt-in take-over, the user's verified stable `vibe` path on `PATH`
//! becomes a lightweight trampoline that reads `<app_local_data_dir>/current-runtime.json`
//! at runtime, injects Desktop's managed-runtime provenance environment, and
//! executes Desktop's bundled Python (`-I -B -m vibe "$@"`) so terminal and
//! IDE commands survive Desktop self-updates and `prune_superseded`.

use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::SystemTime;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tempfile::NamedTempFile;

/// Pointer file under `<app_local_data_dir>` (sibling to `runtime/` and
/// `desktop-migration.json`) that names the active bundled Runtime slot.
pub const CURRENT_RUNTIME_POINTER_FILE_NAME: &str = "current-runtime.json";

/// Schema version for [`CurrentRuntimePointer`]. Files with a higher version
/// are never overwritten.
pub const CURRENT_RUNTIME_POINTER_SCHEMA_VERSION: u32 = 1;

/// Directory under `<app_local_data_dir>` storing original launcher backups
/// before trampoline replacement.
pub const LAUNCHER_BACKUPS_DIR_NAME: &str = "launcher-backups";

/// Marker line embedded in both POSIX and Windows trampolines so `install.sh`,
/// `install.ps1`, and take-over verification recognize them unambiguously.
pub const TRAMPOLINE_MARKER: &str = "AVIBE_DESKTOP_TRAMPOLINE_V1";

const UNIX_TRAMPOLINE_MARKER_LINE: &str = "# AVIBE_DESKTOP_TRAMPOLINE_V1";
const WINDOWS_TRAMPOLINE_MARKER_LINE: &str = "rem AVIBE_DESKTOP_TRAMPOLINE_V1";
const BACKUP_METADATA_FILE: &str = "backup.json";
const BACKUP_BINARY_FILE: &str = "backup.bin";
const BACKUP_SCHEMA_VERSION: u32 = 1;
const MAX_LAUNCHER_BACKUP_BYTES: u64 = 16 * 1024 * 1024;
const MAX_MARKER_READ_BYTES: u64 = 4 * 1024;
const MAX_POINTER_READ_BYTES: u64 = 64 * 1024;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrampolineError {
    InvalidPointer,
    NewerSchema,
    AlreadyTrampoline,
    BackupFailed,
    InstallFailed,
}

/// Active bundled Runtime pointer written to `<app_local_data_dir>/current-runtime.json`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CurrentRuntimePointer {
    pub schema_version: u32,
    pub runtime_version: String,
    pub runtime_id: String,
    pub runtime_root: PathBuf,
    pub python: PathBuf,
    pub node: PathBuf,
    pub npm_cli: PathBuf,
    pub backends_root: PathBuf,
    pub updated_at: String,
}

impl CurrentRuntimePointer {
    pub fn new(
        runtime_version: String,
        runtime_id: String,
        runtime_root: PathBuf,
        python: PathBuf,
        node: PathBuf,
        npm_cli: PathBuf,
        backends_root: PathBuf,
    ) -> Self {
        Self {
            schema_version: CURRENT_RUNTIME_POINTER_SCHEMA_VERSION,
            runtime_version,
            runtime_id,
            runtime_root,
            python,
            node,
            npm_cli,
            backends_root,
            updated_at: utc_now_rfc3339(),
        }
    }
}

/// Resolves `<app_local_data_dir>/current-runtime.json` from Desktop's private
/// Runtime `install_root` (`<app_local_data_dir>/runtime`).
pub fn pointer_path_for_install_root(install_root: &Path) -> Option<PathBuf> {
    let parent = install_root.parent()?;
    if parent.as_os_str().is_empty() {
        return None;
    }
    Some(parent.join(CURRENT_RUNTIME_POINTER_FILE_NAME))
}

/// Resolves `<app_local_data_dir>/launcher-backups` from `install_root`.
pub fn backup_root_for_install_root(install_root: &Path) -> Option<PathBuf> {
    let parent = install_root.parent()?;
    if parent.as_os_str().is_empty() {
        return None;
    }
    Some(parent.join(LAUNCHER_BACKUPS_DIR_NAME))
}

fn pointer_write_lock() -> &'static Mutex<()> {
    static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
    LOCK.get_or_init(|| Mutex::new(()))
}

/// Atomically writes `current-runtime.json`, preserving any file with a newer
/// `schema_version` and refusing to follow a symlink at `pointer_path`.
pub fn write_current_runtime_pointer(
    pointer_path: &Path,
    pointer: &CurrentRuntimePointer,
) -> Result<(), TrampolineError> {
    validate_pointer(pointer)?;
    let _guard = pointer_write_lock()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);

    if let Ok(meta) = fs::symlink_metadata(pointer_path) {
        if meta.file_type().is_symlink() || !meta.is_file() {
            return Err(TrampolineError::InvalidPointer);
        }
        if let Some(existing_version) = read_schema_version(pointer_path) {
            if existing_version > CURRENT_RUNTIME_POINTER_SCHEMA_VERSION {
                return Err(TrampolineError::NewerSchema);
            }
        }
    }

    let parent = pointer_path.parent().ok_or(TrampolineError::InvalidPointer)?;
    fs::create_dir_all(parent).map_err(|_| TrampolineError::InstallFailed)?;
    let encoded = serde_json::to_vec_pretty(pointer).map_err(|_| TrampolineError::InvalidPointer)?;
    atomic_write_bytes(pointer_path, &encoded, true, None).map_err(|_| TrampolineError::InstallFailed)
}

/// Reads `current-runtime.json` if it is a regular file of the current schema.
pub fn read_current_runtime_pointer(pointer_path: &Path) -> Option<CurrentRuntimePointer> {
    let meta = fs::symlink_metadata(pointer_path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return None;
    }
    let file = File::open(pointer_path).ok()?;
    let mut buf = Vec::new();
    file.take(MAX_POINTER_READ_BYTES + 1).read_to_end(&mut buf).ok()?;
    if buf.len() as u64 > MAX_POINTER_READ_BYTES {
        return None;
    }
    let parsed: CurrentRuntimePointer = serde_json::from_slice(&buf).ok()?;
    if parsed.schema_version != CURRENT_RUNTIME_POINTER_SCHEMA_VERSION {
        return None;
    }
    Some(parsed)
}

fn read_schema_version(path: &Path) -> Option<u32> {
    let file = File::open(path).ok()?;
    let mut buf = Vec::new();
    file.take(MAX_POINTER_READ_BYTES + 1).read_to_end(&mut buf).ok()?;
    if buf.len() as u64 > MAX_POINTER_READ_BYTES {
        return None;
    }
    let val: serde_json::Value = serde_json::from_slice(&buf).ok()?;
    let v = val.get("schema_version")?.as_u64()?;
    Some(u32::try_from(v).unwrap_or(u32::MAX))
}

fn validate_pointer(pointer: &CurrentRuntimePointer) -> Result<(), TrampolineError> {
    if pointer.schema_version != CURRENT_RUNTIME_POINTER_SCHEMA_VERSION {
        return Err(TrampolineError::InvalidPointer);
    }
    if pointer.runtime_id.len() != 64
        || !pointer
            .runtime_id
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    {
        return Err(TrampolineError::InvalidPointer);
    }
    if pointer.runtime_version.trim().is_empty()
        || pointer
            .runtime_version
            .bytes()
            .any(|b| matches!(b, b'\n' | b'\r' | b'"' | b'\\'))
    {
        return Err(TrampolineError::InvalidPointer);
    }
    for path in [
        &pointer.runtime_root,
        &pointer.python,
        &pointer.node,
        &pointer.npm_cli,
        &pointer.backends_root,
    ] {
        validate_pointer_path(path)?;
    }
    if !pointer.python.starts_with(&pointer.runtime_root) {
        return Err(TrampolineError::InvalidPointer);
    }
    Ok(())
}

fn validate_pointer_path(path: &Path) -> Result<(), TrampolineError> {
    if !path.is_absolute() {
        return Err(TrampolineError::InvalidPointer);
    }
    let s = path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    if s.is_empty() || s.bytes().any(|b| matches!(b, b'\0' | b'\n' | b'\r' | b'"')) {
        return Err(TrampolineError::InvalidPointer);
    }
    #[cfg(not(windows))]
    if s.contains('\\') {
        return Err(TrampolineError::InvalidPointer);
    }
    Ok(())
}

/// Whether `path` is a regular (non-symlink) Avibe Desktop trampoline wrapper.
pub fn is_desktop_trampoline(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    if meta.file_type().is_symlink() || !meta.is_file() {
        return false;
    }
    let Ok(file) = File::open(path) else {
        return false;
    };
    let mut buf = Vec::new();
    if file.take(MAX_MARKER_READ_BYTES).read_to_end(&mut buf).is_err() {
        return false;
    }
    let text = String::from_utf8_lossy(&buf);
    text.lines().take(5).any(|line| {
        let trimmed = line.trim_end_matches('\r');
        trimmed == UNIX_TRAMPOLINE_MARKER_LINE || trimmed == WINDOWS_TRAMPOLINE_MARKER_LINE
    })
}

/// Renders the POSIX `/bin/sh` trampoline script that reads `pointer_path`
/// (`current-runtime.json`) without `eval` or external tools and `exec`s
/// Desktop's bundled Python with managed-runtime provenance.
pub fn render_unix_trampoline(pointer_path: &Path) -> Result<String, TrampolineError> {
    if !pointer_path.is_absolute() {
        return Err(TrampolineError::InvalidPointer);
    }
    let raw = pointer_path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    if raw.is_empty() || raw.bytes().any(|b| matches!(b, b'\0' | b'\n' | b'\r')) {
        return Err(TrampolineError::InvalidPointer);
    }
    let escaped = raw.replace('\'', "'\\''");
    Ok(format!(
        r#"#!/bin/sh
{marker}
# Managed by Avibe Desktop. Do not edit by hand.
set -eu

POINTER_FILE='{escaped}'
if [ ! -f "$POINTER_FILE" ] || [ -L "$POINTER_FILE" ]; then
  printf '%s\n' 'Avibe Desktop runtime pointer is missing. Open Avibe Desktop to repair or reinstall the CLI.' >&2
  exit 1
fi

read_json_field() {{
  key="\"$1\":"
  while IFS= read -r line; do
    trimmed="${{line#"${{line%%[! ]*}}"}}"
    case "$trimmed" in
      "$key"*)
        val="${{trimmed#"$key"}}"
        val="${{val#"${{val%%[! ]*}}"}}"
        case "$val" in
          \"*) val="${{val#\"}}" ;;
          *) return 1 ;;
        esac
        val="${{val%,}}"
        case "$val" in
          *\") val="${{val%\"}}" ;;
          *) return 1 ;;
        esac
        printf '%s' "$val"
        return 0
        ;;
    esac
  done < "$POINTER_FILE"
  return 1
}}

RUNTIME_ROOT="$(read_json_field runtime_root)" || exit 1
RUNTIME_ID="$(read_json_field runtime_id)" || exit 1
PYTHON_BIN="$(read_json_field python)" || exit 1
NODE_BIN="$(read_json_field node)" || exit 1
NPM_CLI="$(read_json_field npm_cli)" || exit 1
BACKENDS_ROOT="$(read_json_field backends_root)" || exit 1

if [ -z "$RUNTIME_ROOT" ] || [ -z "$RUNTIME_ID" ] || [ -z "$PYTHON_BIN" ] || [ -z "$NODE_BIN" ] || [ -z "$NPM_CLI" ] || [ -z "$BACKENDS_ROOT" ]; then
  printf '%s\n' 'Avibe Desktop runtime pointer is incomplete. Open Avibe Desktop to repair.' >&2
  exit 1
fi
if [ ! -d "$RUNTIME_ROOT" ] || [ -L "$RUNTIME_ROOT" ]; then
  printf '%s\n' 'Avibe Desktop runtime root is invalid. Open Avibe Desktop to repair.' >&2
  exit 1
fi
if [ ! -f "$RUNTIME_ROOT/.avibe-runtime.json" ] || [ -L "$RUNTIME_ROOT/.avibe-runtime.json" ]; then
  printf '%s\n' 'Avibe Desktop runtime marker is missing. Open Avibe Desktop to repair.' >&2
  exit 1
fi
case "$PYTHON_BIN" in
  "$RUNTIME_ROOT"/*) ;;
  *)
    printf '%s\n' 'Avibe Desktop runtime pointer is invalid.' >&2
    exit 1
    ;;
esac
if [ ! -x "$PYTHON_BIN" ]; then
  printf '%s\n' 'Avibe Desktop runtime interpreter is missing. Open Avibe Desktop to repair.' >&2
  exit 1
fi

unset PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE PYTHONEXECUTABLE \
  PYTHONNOUSERSITE PYTHONOPTIMIZE PYTHONDEBUG PYTHONINSPECT PYTHONVERBOSE \
  PYTHONCASEOK PYTHONIOENCODING PYTHONHASHSEED PYTHONWARNINGS \
  AVIBE_DESKTOP_SHELL VIBE_CURRENT_EXECUTABLE
export AVIBE_DESKTOP_MANAGED_RUNTIME=1
export AVIBE_DESKTOP_RUNTIME_ROOT="$RUNTIME_ROOT"
export AVIBE_DESKTOP_RUNTIME_ID="$RUNTIME_ID"
export VIBE_SHOW_RUNTIME_NODE_BIN="$NODE_BIN"
export AVIBE_DESKTOP_NPM_CLI="$NPM_CLI"
export AVIBE_DESKTOP_BACKENDS_ROOT="$BACKENDS_ROOT"
export PYTHONDONTWRITEBYTECODE=1
if [ -n "${{PATH:-}}" ]; then
  export PATH="$RUNTIME_ROOT/bin:$PATH"
else
  export PATH="$RUNTIME_ROOT/bin"
fi

exec "$PYTHON_BIN" -I -B -m vibe "$@"
"#,
        marker = UNIX_TRAMPOLINE_MARKER_LINE,
        escaped = escaped,
    ))
}

/// Renders the Windows `vibe.cmd` batch trampoline that reads `pointer_path`
/// (`current-runtime.json`), sets Desktop managed-runtime provenance, and
/// invokes Desktop's bundled Python (`-I -B -m vibe %*`).
pub fn render_windows_trampoline(pointer_path: &Path) -> Result<String, TrampolineError> {
    let raw = pointer_path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    if raw.is_empty()
        || raw.bytes().any(|b| {
            matches!(
                b,
                b'\0' | b'\n' | b'\r' | b'"' | b'%' | b'&' | b'|' | b'<' | b'>' | b'^'
            )
        })
    {
        return Err(TrampolineError::InvalidPointer);
    }
    Ok(format!(
        "@echo off\r\n\
{marker}\r\n\
rem Managed by Avibe Desktop. Do not edit by hand.\r\n\
setlocal EnableExtensions DisableDelayedExpansion\r\n\
set \"AVIBE_POINTER={raw}\"\r\n\
if not exist \"%AVIBE_POINTER%\" goto :missing_pointer\r\n\
set \"RUNTIME_ROOT=\"\r\n\
set \"RUNTIME_ID=\"\r\n\
set \"PYTHON_BIN=\"\r\n\
set \"NODE_BIN=\"\r\n\
set \"NPM_CLI=\"\r\n\
set \"BACKENDS_ROOT=\"\r\n\
for /f tokens^=2^,4^ delims^=^\"^ usebackq %%A in (\"%AVIBE_POINTER%\") do call :assign_kv \"%%A\" \"%%B\"\r\n\
if not defined RUNTIME_ROOT goto :invalid_pointer\r\n\
if not defined RUNTIME_ID goto :invalid_pointer\r\n\
if not defined PYTHON_BIN goto :invalid_pointer\r\n\
if not defined NODE_BIN goto :invalid_pointer\r\n\
if not defined NPM_CLI goto :invalid_pointer\r\n\
if not defined BACKENDS_ROOT goto :invalid_pointer\r\n\
if not exist \"%RUNTIME_ROOT%\\.avibe-runtime.json\" goto :invalid_pointer\r\n\
if not exist \"%PYTHON_BIN%\" goto :invalid_pointer\r\n\
set \"PYTHONPATH=\"\r\n\
set \"PYTHONHOME=\"\r\n\
set \"PYTHONSTARTUP=\"\r\n\
set \"PYTHONUSERBASE=\"\r\n\
set \"AVIBE_DESKTOP_SHELL=\"\r\n\
set \"VIBE_CURRENT_EXECUTABLE=\"\r\n\
set \"AVIBE_DESKTOP_MANAGED_RUNTIME=1\"\r\n\
set \"AVIBE_DESKTOP_RUNTIME_ROOT=%RUNTIME_ROOT%\"\r\n\
set \"AVIBE_DESKTOP_RUNTIME_ID=%RUNTIME_ID%\"\r\n\
set \"VIBE_SHOW_RUNTIME_NODE_BIN=%NODE_BIN%\"\r\n\
set \"AVIBE_DESKTOP_NPM_CLI=%NPM_CLI%\"\r\n\
set \"AVIBE_DESKTOP_BACKENDS_ROOT=%BACKENDS_ROOT%\"\r\n\
set \"PYTHONDONTWRITEBYTECODE=1\"\r\n\
set \"PATH=%RUNTIME_ROOT%\\bin;%PATH%\"\r\n\
\"%PYTHON_BIN%\" -I -B -m vibe %*\r\n\
exit /b %ERRORLEVEL%\r\n\
:missing_pointer\r\n\
echo Avibe Desktop runtime pointer is missing. Open Avibe Desktop to repair or reinstall the CLI.>&2\r\n\
exit /b 1\r\n\
:invalid_pointer\r\n\
echo Avibe Desktop runtime pointer is invalid or incomplete. Open Avibe Desktop to repair.>&2\r\n\
exit /b 1\r\n\
:assign_kv\r\n\
set \"K=%~1\"\r\n\
set \"V=%~2\"\r\n\
if not defined K goto :eof\r\n\
if not defined V goto :eof\r\n\
set \"V=%V:\\\\=\\%\"\r\n\
if /i \"%K%\"==\"runtime_root\" set \"RUNTIME_ROOT=%V%\"\r\n\
if /i \"%K%\"==\"runtime_id\" set \"RUNTIME_ID=%V%\"\r\n\
if /i \"%K%\"==\"python\" set \"PYTHON_BIN=%V%\"\r\n\
if /i \"%K%\"==\"node\" set \"NODE_BIN=%V%\"\r\n\
if /i \"%K%\"==\"npm_cli\" set \"NPM_CLI=%V%\"\r\n\
if /i \"%K%\"==\"backends_root\" set \"BACKENDS_ROOT=%V%\"\r\n\
goto :eof\r\n",
        marker = WINDOWS_TRAMPOLINE_MARKER_LINE,
        raw = raw,
    ))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum BackupLauncherKind {
    Symlink { target: PathBuf },
    File { mode: Option<u32> },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct LauncherBackupMetadata {
    schema_version: u32,
    original_path: PathBuf,
    installed_trampoline_path: PathBuf,
    is_windows: bool,
    #[serde(flatten)]
    kind: BackupLauncherKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation_marker_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation_marker_content: Option<String>,
    backed_up_at: String,
}

/// Backs up the verified original script launcher under `backup_root` BEFORE
/// atomically installing the Desktop trampoline.
///
/// - On Unix (`!is_windows`): replaces `launcher` in place atomically with the
///   POSIX `/bin/sh` trampoline (`0o755`) and removes any stale sibling
///   `.<name>.avibe-generation` marker (backed up for rollback).
/// - On Windows (`is_windows`): installs `<dir>\vibe.cmd` atomically, then
///   removes the backed-up `vibe.exe` (and sibling generation marker). If
///   removing `vibe.exe` fails, deletes `vibe.cmd` and returns an error.
pub fn backup_and_install_trampoline(
    launcher: &Path,
    pointer_path: &Path,
    backup_root: &Path,
    is_windows: bool,
) -> Result<PathBuf, TrampolineError> {
    if is_desktop_trampoline(launcher) {
        return Err(TrampolineError::AlreadyTrampoline);
    }
    let parent = launcher.parent().ok_or(TrampolineError::InstallFailed)?;
    let file_name = launcher
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or(TrampolineError::InstallFailed)?;

    let sym_meta = fs::symlink_metadata(launcher).map_err(|_| TrampolineError::BackupFailed)?;
    let installed_trampoline_path = if is_windows {
        parent.join("vibe.cmd")
    } else {
        launcher.to_path_buf()
    };

    let trampoline_body = if is_windows {
        render_windows_trampoline(pointer_path)?
    } else {
        render_unix_trampoline(pointer_path)?
    };

    // 1. Create deterministic per-launcher backup directory under `backup_root`.
    let backup_dir = backup_dir_for_launcher(backup_root, launcher);
    fs::create_dir_all(&backup_dir).map_err(|_| TrampolineError::BackupFailed)?;

    let kind = if sym_meta.file_type().is_symlink() {
        let target = fs::read_link(launcher).map_err(|_| TrampolineError::BackupFailed)?;
        BackupLauncherKind::Symlink { target }
    } else if sym_meta.is_file() {
        if sym_meta.len() > MAX_LAUNCHER_BACKUP_BYTES {
            return Err(TrampolineError::BackupFailed);
        }
        let bytes = fs::read(launcher).map_err(|_| TrampolineError::BackupFailed)?;
        #[cfg(unix)]
        let mode = {
            use std::os::unix::fs::PermissionsExt;
            Some(sym_meta.permissions().mode())
        };
        #[cfg(not(unix))]
        let mode = None;
        atomic_write_bytes(&backup_dir.join(BACKUP_BINARY_FILE), &bytes, false, mode)
            .map_err(|_| TrampolineError::BackupFailed)?;
        BackupLauncherKind::File { mode }
    } else {
        return Err(TrampolineError::BackupFailed);
    };

    // Back up sibling generation marker if present.
    let marker_name = format!(".{file_name}.avibe-generation");
    let marker_path = parent.join(&marker_name);
    let (generation_marker_name, generation_marker_content) = match fs::symlink_metadata(&marker_path) {
        Ok(m) if m.is_file() && !m.file_type().is_symlink() => match fs::read_to_string(&marker_path) {
            Ok(content) => (Some(marker_name), Some(content)),
            Err(_) => (None, None),
        },
        _ => (None, None),
    };

    let metadata = LauncherBackupMetadata {
        schema_version: BACKUP_SCHEMA_VERSION,
        original_path: launcher.to_path_buf(),
        installed_trampoline_path: installed_trampoline_path.clone(),
        is_windows,
        kind,
        generation_marker_name,
        generation_marker_content,
        backed_up_at: utc_now_rfc3339(),
    };
    let encoded_meta = serde_json::to_vec_pretty(&metadata).map_err(|_| TrampolineError::BackupFailed)?;
    atomic_write_bytes(&backup_dir.join(BACKUP_METADATA_FILE), &encoded_meta, true, None)
        .map_err(|_| TrampolineError::BackupFailed)?;

    // 2. Atomically write the trampoline wrapper.
    let mode = if is_windows { None } else { Some(0o755) };
    atomic_write_bytes(&installed_trampoline_path, trampoline_body.as_bytes(), false, mode)
        .map_err(|_| TrampolineError::InstallFailed)?;

    // 3. On Windows, remove the backed-up `vibe.exe` AFTER `vibe.cmd` is in place;
    //    if removal fails (e.g. file locked), clean up `vibe.cmd` and fail closed.
    if is_windows && installed_trampoline_path != launcher && fs::remove_file(launcher).is_err() {
        let _ = fs::remove_file(&installed_trampoline_path);
        return Err(TrampolineError::InstallFailed);
    }

    // 4. Remove stale sibling generation marker so `install.sh` / verification
    //    doesn't confuse the trampoline with an old generation export.
    if metadata.generation_marker_name.is_some() {
        let _ = fs::remove_file(&marker_path);
    }

    Ok(backup_dir)
}

/// Restores the original script launcher (and optional generation marker) from
/// `backup_dir`. Returns `true` iff the original launcher was verified restored.
pub fn restore_trampoline_from_backup(backup_dir: &Path) -> bool {
    let meta_path = backup_dir.join(BACKUP_METADATA_FILE);
    let Ok(raw_meta) = fs::read(&meta_path) else {
        return false;
    };
    let Ok(meta) = serde_json::from_slice::<LauncherBackupMetadata>(&raw_meta) else {
        return false;
    };
    if meta.schema_version != BACKUP_SCHEMA_VERSION {
        return false;
    }
    let Some(parent) = meta.original_path.parent() else {
        return false;
    };
    if fs::create_dir_all(parent).is_err() {
        return false;
    }

    let restored = match &meta.kind {
        BackupLauncherKind::Symlink { target } => restore_symlink_atomic(&meta.original_path, target),
        BackupLauncherKind::File { mode } => {
            let bin_path = backup_dir.join(BACKUP_BINARY_FILE);
            match fs::read(&bin_path) {
                Ok(bytes) => atomic_write_bytes(&meta.original_path, &bytes, false, *mode).is_ok(),
                Err(_) => false,
            }
        }
    };
    if !restored {
        return false;
    }

    // Restore sibling generation marker if it existed before take-over.
    if let (Some(marker_name), Some(content)) = (&meta.generation_marker_name, &meta.generation_marker_content) {
        let _ = atomic_write_bytes(&parent.join(marker_name), content.as_bytes(), false, None);
    }

    // On Windows (where `vibe.cmd` is distinct from `vibe.exe`), remove `vibe.cmd`
    // ONLY AFTER `vibe.exe` is back and only if it still carries our marker.
    if meta.installed_trampoline_path != meta.original_path && is_desktop_trampoline(&meta.installed_trampoline_path) {
        let _ = fs::remove_file(&meta.installed_trampoline_path);
    }

    true
}

pub(crate) fn backup_dir_for_launcher(backup_root: &Path, launcher: &Path) -> PathBuf {
    let mut hasher = Sha256::new();
    hasher.update(launcher.to_string_lossy().as_bytes());
    let bytes = hasher.finalize();
    let mut prefix = String::with_capacity(16);
    for byte in &bytes[..8] {
        use std::fmt::Write as _;
        let _ = write!(&mut prefix, "{byte:02x}");
    }
    backup_root.join(prefix)
}

#[cfg(unix)]
fn restore_symlink_atomic(dest: &Path, target: &Path) -> bool {
    let Some(parent) = dest.parent() else {
        return false;
    };
    let unique = format!(
        ".avibe-restore-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0)
    );
    let tmp = parent.join(unique);
    let _ = fs::remove_file(&tmp);
    if std::os::unix::fs::symlink(target, &tmp).is_err() {
        return false;
    }
    if fs::rename(&tmp, dest).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    true
}

#[cfg(not(unix))]
fn restore_symlink_atomic(_dest: &Path, _target: &Path) -> bool {
    false
}

fn atomic_write_bytes(
    dest: &Path,
    bytes: &[u8],
    append_newline: bool,
    unix_mode: Option<u32>,
) -> Result<(), std::io::Error> {
    let parent = dest.parent().unwrap_or_else(|| Path::new("."));
    let mut temp = NamedTempFile::new_in(parent)?;
    temp.write_all(bytes)?;
    if append_newline {
        temp.write_all(b"\n")?;
    }
    #[cfg(unix)]
    if let Some(mode) = unix_mode {
        use std::os::unix::fs::PermissionsExt;
        temp.as_file().set_permissions(fs::Permissions::from_mode(mode))?;
    }
    #[cfg(not(unix))]
    let _ = unix_mode;
    temp.as_file().sync_all()?;
    temp.persist(dest).map_err(|err| err.error)?;
    Ok(())
}

fn utc_now_rfc3339() -> String {
    DateTime::<Utc>::from(SystemTime::now())
        .format("%Y-%m-%dT%H:%M:%SZ")
        .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_runtime_id() -> String {
        "a".repeat(64)
    }

    #[test]
    fn current_runtime_pointer_writes_reads_and_preserves_newer_schema() {
        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("Application Support").join("bot.avibe.desktop");
        let rt_root = app_dir
            .join("runtime")
            .join("trees.noindex")
            .join("3.2.15")
            .join("aaaaaaaaaaaaaaaa");
        let pointer_path = pointer_path_for_install_root(&app_dir.join("runtime")).unwrap();
        assert_eq!(pointer_path, app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME));

        let pointer = CurrentRuntimePointer::new(
            "3.2.15".into(),
            sample_runtime_id(),
            rt_root.clone(),
            rt_root.join("python").join("bin").join("python3"),
            rt_root.join("tools").join("bin").join("node"),
            rt_root.join("tools").join("npm").join("bin").join("npm-cli.js"),
            app_dir.join("backends"),
        );
        write_current_runtime_pointer(&pointer_path, &pointer).expect("write pointer");
        assert_eq!(read_current_runtime_pointer(&pointer_path), Some(pointer.clone()));

        // Newer schema must never be overwritten.
        let newer = r#"{"schema_version": 99, "future": true}"#;
        fs::write(&pointer_path, newer).unwrap();
        assert_eq!(
            write_current_runtime_pointer(&pointer_path, &pointer),
            Err(TrampolineError::NewerSchema)
        );
        assert_eq!(fs::read_to_string(&pointer_path).unwrap(), newer);
    }

    #[cfg(unix)]
    #[test]
    fn unix_trampoline_executes_with_spaces_in_app_support_sets_desktop_env_and_fails_closed() {
        use std::os::unix::fs::PermissionsExt;
        use std::process::Command;

        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("Application Support").join("bot.avibe.desktop");
        let rt_root = app_dir
            .join("runtime")
            .join("trees.noindex")
            .join("3.2.15")
            .join("aaaaaaaaaaaaaaaa");
        let py_bin = rt_root.join("python").join("bin").join("python3");
        let rt_bin = rt_root.join("bin");
        fs::create_dir_all(py_bin.parent().unwrap()).unwrap();
        fs::create_dir_all(&rt_bin).unwrap();
        fs::write(rt_root.join(".avibe-runtime.json"), "{}\n").unwrap();

        // Fake python3 script that dumps selected env vars + argv verbatim.
        let fake_py = r#"#!/bin/sh
printf 'MANAGED=%s\n' "${AVIBE_DESKTOP_MANAGED_RUNTIME:-}"
printf 'SHELL=%s\n' "${AVIBE_DESKTOP_SHELL:-}"
printf 'ID=%s\n' "${AVIBE_DESKTOP_RUNTIME_ID:-}"
printf 'ROOT=%s\n' "${AVIBE_DESKTOP_RUNTIME_ROOT:-}"
printf 'NODE=%s\n' "${VIBE_SHOW_RUNTIME_NODE_BIN:-}"
printf 'NPM=%s\n' "${AVIBE_DESKTOP_NPM_CLI:-}"
printf 'BACKENDS=%s\n' "${AVIBE_DESKTOP_BACKENDS_ROOT:-}"
printf 'PYPATH=%s\n' "${PYTHONPATH:-}"
printf 'PYHOME=%s\n' "${PYTHONHOME:-}"
printf 'NOWRITE=%s\n' "${PYTHONDONTWRITEBYTECODE:-}"
printf 'PATH_HEAD=%s\n' "${PATH%%:*}"
printf 'ARGS='
for a in "$@"; do printf '[%s]' "$a"; done
printf '\n'
"#;
        fs::write(&py_bin, fake_py).unwrap();
        fs::set_permissions(&py_bin, fs::Permissions::from_mode(0o755)).unwrap();

        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let pointer = CurrentRuntimePointer::new(
            "3.2.15".into(),
            sample_runtime_id(),
            rt_root.clone(),
            py_bin.clone(),
            rt_root.join("tools").join("bin").join("node"),
            rt_root.join("tools").join("npm").join("bin").join("npm-cli.js"),
            app_dir.join("backends"),
        );
        write_current_runtime_pointer(&pointer_path, &pointer).unwrap();

        // Prepare a verified-style symlink launcher + generation marker and install trampoline.
        let orig_target = root.path().join("gen-bin").join("vibe");
        fs::create_dir_all(orig_target.parent().unwrap()).unwrap();
        fs::write(&orig_target, "#!/bin/sh\necho old-cli\n").unwrap();
        fs::set_permissions(&orig_target, fs::Permissions::from_mode(0o755)).unwrap();

        let stable_dir = root.path().join("local-bin");
        fs::create_dir_all(&stable_dir).unwrap();
        let stable_vibe = stable_dir.join("vibe");
        std::os::unix::fs::symlink(&orig_target, &stable_vibe).unwrap();
        let gen_marker = stable_dir.join(".vibe.avibe-generation");
        fs::write(&gen_marker, "/old/gen\n").unwrap();

        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);
        let backup_dir = backup_and_install_trampoline(&stable_vibe, &pointer_path, &backup_root, false)
            .expect("install unix trampoline");
        assert!(is_desktop_trampoline(&stable_vibe));
        assert!(!gen_marker.exists(), "stale generation marker must be removed");

        // Execute trampoline with polluted PYTHONPATH/PYTHONHOME and tricky args.
        let out = Command::new(&stable_vibe)
            .args(["status", "--note", "hello world & 'quotes'"])
            .env("PYTHONPATH", "/bad/py")
            .env("PYTHONHOME", "/bad/home")
            .env_remove("AVIBE_DESKTOP_SHELL")
            .output()
            .expect("run trampoline");
        assert!(out.status.success(), "stderr={}", String::from_utf8_lossy(&out.stderr));
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(stdout.contains("MANAGED=1\n"), "{stdout}");
        assert!(
            stdout.contains("SHELL=\n"),
            "trampoline must NOT set AVIBE_DESKTOP_SHELL: {stdout}"
        );
        assert!(stdout.contains(&format!("ID={}\n", sample_runtime_id())), "{stdout}");
        assert!(stdout.contains(&format!("ROOT={}\n", rt_root.display())), "{stdout}");
        assert!(stdout.contains("PYPATH=\n"), "must unset PYTHONPATH: {stdout}");
        assert!(stdout.contains("PYHOME=\n"), "must unset PYTHONHOME: {stdout}");
        assert!(stdout.contains("NOWRITE=1\n"), "{stdout}");
        assert!(
            stdout.contains(&format!("PATH_HEAD={}\n", rt_bin.display())),
            "{stdout}"
        );
        assert!(
            stdout.contains("ARGS=[-I][-B][-m][vibe][status][--note][hello world & 'quotes']\n"),
            "{stdout}"
        );

        // Fail-closed: removing .avibe-runtime.json makes trampoline exit non-zero.
        fs::remove_file(rt_root.join(".avibe-runtime.json")).unwrap();
        let fail_out = Command::new(&stable_vibe).arg("status").output().unwrap();
        assert!(!fail_out.status.success());

        // Rollback restore: original symlink target + generation marker are restored verbatim!
        assert!(restore_trampoline_from_backup(&backup_dir));
        assert!(!is_desktop_trampoline(&stable_vibe));
        assert_eq!(fs::read_link(&stable_vibe).unwrap(), orig_target);
        assert_eq!(fs::read_to_string(&gen_marker).unwrap(), "/old/gen\n");
    }

    #[test]
    fn windows_trampoline_backup_install_and_rollback_restore_vibe_exe_and_vibe_cmd() {
        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);

        let stable_dir = root.path().join("win-bin");
        fs::create_dir_all(&stable_dir).unwrap();
        let vibe_exe = stable_dir.join("vibe.exe");
        let vibe_cmd = stable_dir.join("vibe.cmd");
        let gen_marker = stable_dir.join(".vibe.exe.avibe-generation");
        fs::write(&vibe_exe, b"MZ-original-vibe-exe").unwrap();
        fs::write(&gen_marker, "C:\\gen\n").unwrap();

        let backup_dir = backup_and_install_trampoline(&vibe_exe, &pointer_path, &backup_root, true)
            .expect("install windows trampoline");
        assert!(!vibe_exe.exists(), "vibe.exe must be moved aside on Windows install");
        assert!(is_desktop_trampoline(&vibe_cmd));
        assert!(!gen_marker.exists());
        let cmd_text = fs::read_to_string(&vibe_cmd).unwrap();
        assert!(cmd_text.contains(WINDOWS_TRAMPOLINE_MARKER_LINE));
        assert!(cmd_text.contains("AVIBE_DESKTOP_MANAGED_RUNTIME=1"));

        // Rollback restores vibe.exe bytes + marker and removes vibe.cmd!
        assert!(restore_trampoline_from_backup(&backup_dir));
        assert_eq!(fs::read(&vibe_exe).unwrap(), b"MZ-original-vibe-exe");
        assert_eq!(fs::read_to_string(&gen_marker).unwrap(), "C:\\gen\n");
        assert!(
            !vibe_cmd.exists(),
            "rollback must remove vibe.cmd after vibe.exe returns"
        );
    }

    #[cfg(windows)]
    #[test]
    fn windows_trampoline_executes_with_spaces_and_parens_on_real_cmd_exe() {
        use std::process::Command;

        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("App Data (Local)").join("bot.avibe.desktop");
        let rt_root = app_dir
            .join("runtime")
            .join("trees.noindex")
            .join("3.2.15")
            .join("aaaaaaaaaaaaaaaa");
        let py_dir = rt_root.join("python");
        let rt_bin = rt_root.join("bin");
        fs::create_dir_all(&py_dir).unwrap();
        fs::create_dir_all(&rt_bin).unwrap();
        fs::write(rt_root.join(".avibe-runtime.json"), "{}\r\n").unwrap();

        // Fake python.cmd executable that prints env vars and arguments.
        let fake_py = py_dir.join("python.cmd");
        fs::write(
            &fake_py,
            "@echo off\r\n\
echo MANAGED=%AVIBE_DESKTOP_MANAGED_RUNTIME%\r\n\
echo SHELL=%AVIBE_DESKTOP_SHELL%\r\n\
echo ID=%AVIBE_DESKTOP_RUNTIME_ID%\r\n\
echo ROOT=%AVIBE_DESKTOP_RUNTIME_ROOT%\r\n\
echo PYPATH=%PYTHONPATH%\r\n\
echo ARGS=%*\r\n",
        )
        .unwrap();

        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let pointer = CurrentRuntimePointer::new(
            "3.2.15".into(),
            sample_runtime_id(),
            rt_root.clone(),
            fake_py,
            rt_root.join("tools").join("bin").join("node.exe"),
            rt_root.join("tools").join("npm").join("bin").join("npm-cli.js"),
            app_dir.join("backends"),
        );
        write_current_runtime_pointer(&pointer_path, &pointer).unwrap();

        let stable_dir = root.path().join("win-bin");
        fs::create_dir_all(&stable_dir).unwrap();
        let vibe_exe = stable_dir.join("vibe.exe");
        let vibe_cmd = stable_dir.join("vibe.cmd");
        fs::write(&vibe_exe, b"MZ-orig").unwrap();

        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);
        let _backup = backup_and_install_trampoline(&vibe_exe, &pointer_path, &backup_root, true).unwrap();

        let out = Command::new("cmd")
            .args(["/C", vibe_cmd.to_str().unwrap(), "status", "--json"])
            .env("PYTHONPATH", "C:\\bad\\py")
            .env("AVIBE_DESKTOP_SHELL", "1")
            .output()
            .expect("run vibe.cmd");
        assert!(out.status.success(), "stderr={}", String::from_utf8_lossy(&out.stderr));
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(stdout.contains("MANAGED=1"), "{stdout}");
        assert!(stdout.contains(&format!("ID={}", sample_runtime_id())), "{stdout}");
        assert!(stdout.contains(&format!("ROOT={}", rt_root.display())), "{stdout}");
        assert!(stdout.contains("ARGS=-I -B -m vibe status --json"), "{stdout}");
    }
}
