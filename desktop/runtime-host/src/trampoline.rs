//! Terminal `vibe` trampoline, `current-runtime.json` pointer, and atomic
//! launcher backup/restore for CLI-to-Desktop Runtime take-over (macOS/POSIX).
//!
//! After an opt-in take-over, the user's verified stable `vibe` path on `PATH`
//! becomes a lightweight POSIX `/bin/sh` trampoline that reads
//! `<app_local_data_dir>/current-runtime.json` in a single open, injects
//! Desktop's managed-runtime provenance environment, and `exec`s Desktop's
//! bundled Python (`-I -B -m vibe "$@"`) so terminal and IDE commands survive
//! Desktop self-updates and `prune_superseded`.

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

/// Marker embedded in Desktop-owned POSIX trampolines so `install.sh` and
/// take-over verification recognize them unambiguously.
pub const TRAMPOLINE_MARKER: &str = "AVIBE_DESKTOP_TRAMPOLINE_V1";

const UNIX_TRAMPOLINE_MARKER_LINE: &str = "# AVIBE_DESKTOP_TRAMPOLINE_V1";
const BACKUP_METADATA_FILE: &str = "backup.json";
const BACKUP_BINARY_FILE: &str = "backup.bin";
const BACKUP_SCHEMA_VERSION: u32 = 1;
#[cfg(unix)]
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
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub app_bundle_dir: Option<PathBuf>,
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
            app_bundle_dir: None,
            updated_at: utc_now_rfc3339(),
        }
    }

    pub fn with_app_bundle_dir(mut self, app_bundle_dir: PathBuf) -> Self {
        self.app_bundle_dir = Some(app_bundle_dir);
        self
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

/// Checks whether `pointer_path` contains a usable runtime pointer matching the
/// exact runtime checks performed by the POSIX trampoline (`render_unix_trampoline`):
/// valid v1 pointer fields (`validate_pointer`), non-symlink `runtime_root`
/// directory, non-symlink `.avibe-runtime.json` marker file, `python` inside
/// `runtime_root`, and an executable `python` file.
pub fn is_current_runtime_pointer_usable(pointer_path: &Path) -> bool {
    let Some(pointer) = read_current_runtime_pointer(pointer_path) else {
        return false;
    };
    if validate_pointer(&pointer).is_err() {
        return false;
    }
    let runtime_root = PathBuf::from(&pointer.runtime_root);
    let Ok(root_meta) = fs::symlink_metadata(&runtime_root) else {
        return false;
    };
    if !root_meta.is_dir() {
        return false;
    }
    let marker = runtime_root.join(".avibe-runtime.json");
    let Ok(marker_meta) = fs::symlink_metadata(&marker) else {
        return false;
    };
    if !marker_meta.is_file() {
        return false;
    }
    let python = PathBuf::from(&pointer.python);
    if !python.starts_with(&runtime_root) {
        return false;
    }
    let Ok(python_meta) = fs::metadata(&python) else {
        return false;
    };
    if !python_meta.is_file() {
        return false;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt as _;
        if python_meta.permissions().mode() & 0o111 == 0 {
            return false;
        }
    }
    true
}

/// Reads `"runtime_root"` from `pointer_path` regardless of `schema_version`
/// (bounded regular non-symlink file), so `prune_superseded` can preserve the
/// tree referenced by a future-schema pointer while still cleaning up older
/// stale slots (N5).
pub fn read_pointer_runtime_root_any_schema(pointer_path: &Path) -> Option<PathBuf> {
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
    let val: serde_json::Value = serde_json::from_slice(&buf).ok()?;
    let raw = val.get("runtime_root")?.as_str()?;
    let path = PathBuf::from(raw);
    if !path.is_absolute() {
        return None;
    }
    Some(path)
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
    if let Some(ref app_bundle_dir) = pointer.app_bundle_dir {
        validate_pointer_path(app_bundle_dir)?;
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

fn regular_file_has_trampoline_marker(path: &Path) -> bool {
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
    text.lines()
        .take(5)
        .any(|line| line.trim_end_matches('\r') == UNIX_TRAMPOLINE_MARKER_LINE)
}

/// Whether `path` itself is a regular (non-symlink) Desktop trampoline wrapper.
pub fn is_desktop_trampoline_file(path: &Path) -> bool {
    regular_file_has_trampoline_marker(path)
}

/// Whether `path` (or its canonical target if `path` is a symlink) is an Avibe
/// Desktop trampoline wrapper. Checking the canonical path prevents a symlink
/// pointing at a Desktop trampoline from bypassing launcher rejection.
pub fn is_desktop_trampoline(path: &Path) -> bool {
    if regular_file_has_trampoline_marker(path) {
        return true;
    }
    let Ok(canonical) = fs::canonicalize(path) else {
        return false;
    };
    canonical != path && regular_file_has_trampoline_marker(&canonical)
}

/// Renders the POSIX `/bin/sh` trampoline script that reads `pointer_path`
/// (`current-runtime.json`) in a single file open without `eval` or external
/// tools and `exec`s Desktop's bundled Python with managed-runtime provenance.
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
  printf '%s\n' 'Avibe Desktop runtime pointer is missing. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi

RUNTIME_ROOT=""
RUNTIME_ID=""
PYTHON_BIN=""
NODE_BIN=""
NPM_CLI=""
BACKENDS_ROOT=""
APP_BUNDLE_DIR=""

# Single-pass read on one open file descriptor so concurrent atomic updates to
# current-runtime.json never mix fields from two different Runtime slots.
while IFS= read -r line || [ -n "$line" ]; do
  trimmed="${{line#"${{line%%[! ]*}}"}}"
  trimmed="${{trimmed%"$(printf '\r')"}}"
  case "$trimmed" in
    \"runtime_root\":*) key=RUNTIME_ROOT ; val="${{trimmed#\"runtime_root\":}}" ;;
    \"runtime_id\":*) key=RUNTIME_ID ; val="${{trimmed#\"runtime_id\":}}" ;;
    \"python\":*) key=PYTHON_BIN ; val="${{trimmed#\"python\":}}" ;;
    \"node\":*) key=NODE_BIN ; val="${{trimmed#\"node\":}}" ;;
    \"npm_cli\":*) key=NPM_CLI ; val="${{trimmed#\"npm_cli\":}}" ;;
    \"backends_root\":*) key=BACKENDS_ROOT ; val="${{trimmed#\"backends_root\":}}" ;;
    \"app_bundle_dir\":*) key=APP_BUNDLE_DIR ; val="${{trimmed#\"app_bundle_dir\":}}" ;;
    *) continue ;;
  esac
  val="${{val#"${{val%%[! ]*}}"}}"
  val="${{val%,}}"
  case "$val" in
    \"*\") val="${{val#\"}}" ; val="${{val%\"}}" ;;
    *) continue ;;
  esac
  case "$key" in
    RUNTIME_ROOT) RUNTIME_ROOT="$val" ;;
    RUNTIME_ID) RUNTIME_ID="$val" ;;
    PYTHON_BIN) PYTHON_BIN="$val" ;;
    NODE_BIN) NODE_BIN="$val" ;;
    NPM_CLI) NPM_CLI="$val" ;;
    BACKENDS_ROOT) BACKENDS_ROOT="$val" ;;
    APP_BUNDLE_DIR) APP_BUNDLE_DIR="$val" ;;
  esac
done < "$POINTER_FILE"

if [ -z "$RUNTIME_ROOT" ] || [ -z "$RUNTIME_ID" ] || [ -z "$PYTHON_BIN" ] || [ -z "$NODE_BIN" ] || [ -z "$NPM_CLI" ] || [ -z "$BACKENDS_ROOT" ]; then
  printf '%s\n' 'Avibe Desktop runtime pointer is invalid. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi
if [ ! -d "$RUNTIME_ROOT" ] || [ -L "$RUNTIME_ROOT" ]; then
  printf '%s\n' 'Avibe Desktop runtime root is invalid. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi
if [ ! -f "$RUNTIME_ROOT/.avibe-runtime.json" ] || [ -L "$RUNTIME_ROOT/.avibe-runtime.json" ]; then
  printf '%s\n' 'Avibe Desktop runtime marker is missing. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi
case "$PYTHON_BIN" in
  "$RUNTIME_ROOT"/*) ;;
  *)
    printf '%s\n' 'Avibe Desktop runtime pointer is invalid. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
    exit 1
    ;;
esac
if [ ! -x "$PYTHON_BIN" ]; then
  printf '%s\n' 'Avibe Desktop runtime interpreter is missing. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi

_avibe_python_vars() {{
  export -p | while IFS= read -r _avibe_line; do
    case "$_avibe_line" in
      'export PYTHON'*|'declare -x PYTHON'*)
        _avibe_name="PYTHON${{_avibe_line#*PYTHON}}"
        _avibe_name="${{_avibe_name%%=*}}"
        case "$_avibe_name" in
          *[!A-Za-z0-9_]*) ;;
          *) printf '%s\n' "$_avibe_name" ;;
        esac
        ;;
    esac
  done
}}
for _avibe_pyvar in $(_avibe_python_vars); do
  unset "$_avibe_pyvar"
done
unset _avibe_pyvar AVIBE_DESKTOP_SHELL VIBE_CURRENT_EXECUTABLE AVIBE_DESKTOP_APP_BUNDLE_DIR
export AVIBE_DESKTOP_MANAGED_RUNTIME=1
export AVIBE_DESKTOP_RUNTIME_ROOT="$RUNTIME_ROOT"
export AVIBE_DESKTOP_RUNTIME_ID="$RUNTIME_ID"
export VIBE_SHOW_RUNTIME_NODE_BIN="$NODE_BIN"
export AVIBE_DESKTOP_NPM_CLI="$NPM_CLI"
export AVIBE_DESKTOP_BACKENDS_ROOT="$BACKENDS_ROOT"
if [ -n "$APP_BUNDLE_DIR" ]; then
  export AVIBE_DESKTOP_APP_BUNDLE_DIR="$APP_BUNDLE_DIR"
fi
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
    #[serde(flatten)]
    kind: BackupLauncherKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation_marker_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation_marker_content: Option<String>,
    backed_up_at: String,
}

/// Whether `backup_dir` contains a valid schema-v1 backup metadata record.
pub fn trampoline_backup_exists(backup_dir: &Path) -> bool {
    let meta_path = backup_dir.join(BACKUP_METADATA_FILE);
    let Ok(sym) = fs::symlink_metadata(&meta_path) else {
        return false;
    };
    if sym.file_type().is_symlink() || !sym.is_file() {
        return false;
    }
    let Ok(raw) = fs::read(&meta_path) else {
        return false;
    };
    serde_json::from_slice::<LauncherBackupMetadata>(&raw)
        .is_ok_and(|meta| meta.schema_version == BACKUP_SCHEMA_VERSION)
}

/// Backs up the verified original script launcher under `backup_root` BEFORE
/// atomically replacing `launcher` with the POSIX `/bin/sh` trampoline (`0o755`).
///
/// Re-checks the launcher's inode and symlink target right before the final
/// atomic replacement so a concurrent swap during backup fails closed instead
/// of silently clobbering the new entrypoint.
#[cfg(unix)]
pub fn backup_and_install_trampoline(
    launcher: &Path,
    pointer_path: &Path,
    backup_root: &Path,
) -> Result<PathBuf, TrampolineError> {
    use std::os::unix::fs::{MetadataExt, PermissionsExt};

    if is_desktop_trampoline(launcher) {
        return Err(TrampolineError::AlreadyTrampoline);
    }
    let parent = launcher.parent().ok_or(TrampolineError::InstallFailed)?;
    let file_name = launcher
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or(TrampolineError::InstallFailed)?;

    let sym_meta = fs::symlink_metadata(launcher).map_err(|_| TrampolineError::BackupFailed)?;
    let expected_identity = (sym_meta.dev(), sym_meta.ino());
    let trampoline_body = render_unix_trampoline(pointer_path)?;

    // 1. Create deterministic per-launcher backup directory under `backup_root`.
    let backup_dir = backup_dir_for_launcher(backup_root, launcher);
    fs::create_dir_all(&backup_dir).map_err(|_| TrampolineError::BackupFailed)?;

    let (kind, expected_symlink_target) = if sym_meta.file_type().is_symlink() {
        let target = fs::read_link(launcher).map_err(|_| TrampolineError::BackupFailed)?;
        (BackupLauncherKind::Symlink { target: target.clone() }, Some(target))
    } else if sym_meta.is_file() {
        if sym_meta.len() > MAX_LAUNCHER_BACKUP_BYTES {
            return Err(TrampolineError::BackupFailed);
        }
        let bytes = fs::read(launcher).map_err(|_| TrampolineError::BackupFailed)?;
        let mode = Some(sym_meta.permissions().mode());
        atomic_write_bytes(&backup_dir.join(BACKUP_BINARY_FILE), &bytes, false, mode)
            .map_err(|_| TrampolineError::BackupFailed)?;
        (BackupLauncherKind::File { mode }, None)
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
        installed_trampoline_path: launcher.to_path_buf(),
        kind,
        generation_marker_name,
        generation_marker_content,
        backed_up_at: utc_now_rfc3339(),
    };
    let encoded_meta = serde_json::to_vec_pretty(&metadata).map_err(|_| TrampolineError::BackupFailed)?;
    atomic_write_bytes(&backup_dir.join(BACKUP_METADATA_FILE), &encoded_meta, true, None)
        .map_err(|_| TrampolineError::BackupFailed)?;

    // 2. Stage the trampoline temp file in the destination directory, recheck
    //    that `launcher` has not been swapped since we backed it up, then
    //    atomically replace it.
    let mut temp = NamedTempFile::new_in(parent).map_err(|_| TrampolineError::InstallFailed)?;
    temp.write_all(trampoline_body.as_bytes())
        .map_err(|_| TrampolineError::InstallFailed)?;
    temp.as_file()
        .set_permissions(fs::Permissions::from_mode(0o755))
        .map_err(|_| TrampolineError::InstallFailed)?;
    temp.as_file().sync_all().map_err(|_| TrampolineError::InstallFailed)?;

    let current_meta = fs::symlink_metadata(launcher).map_err(|_| TrampolineError::InstallFailed)?;
    if (current_meta.dev(), current_meta.ino()) != expected_identity {
        return Err(TrampolineError::InstallFailed);
    }
    if let Some(ref expected_target) = expected_symlink_target {
        if !current_meta.file_type().is_symlink() || fs::read_link(launcher).ok().as_ref() != Some(expected_target) {
            return Err(TrampolineError::InstallFailed);
        }
    } else if current_meta.file_type().is_symlink() || !current_meta.is_file() {
        return Err(TrampolineError::InstallFailed);
    }

    temp.persist(launcher).map_err(|_| TrampolineError::InstallFailed)?;

    // 3. Remove stale sibling generation marker so `install.sh` / verification
    //    does not confuse the trampoline with an old generation export.
    if metadata.generation_marker_name.is_some() {
        let _ = fs::remove_file(&marker_path);
    }

    Ok(backup_dir)
}

#[cfg(not(unix))]
pub fn backup_and_install_trampoline(
    _launcher: &Path,
    _pointer_path: &Path,
    _backup_root: &Path,
) -> Result<PathBuf, TrampolineError> {
    Err(TrampolineError::InstallFailed)
}

/// Verifies that the backup target described by `meta` is still usable BEFORE
/// replacing the trampoline on disk:
/// - For symlinks: the resolved target must exist, be a regular file, and be
///   executable (Unix mode `& 0o111 != 0`).
/// - For copied files: `backup.bin` must exist and be a regular file.
fn backup_target_is_restorable(backup_dir: &Path, meta: &LauncherBackupMetadata) -> bool {
    match &meta.kind {
        BackupLauncherKind::Symlink { target } => {
            let resolved = if target.is_absolute() {
                target.clone()
            } else {
                meta.original_path
                    .parent()
                    .map(|p| p.join(target))
                    .unwrap_or_else(|| target.clone())
            };
            let Ok(target_meta) = fs::metadata(&resolved) else {
                return false;
            };
            if !target_meta.is_file() {
                return false;
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                if target_meta.permissions().mode() & 0o111 == 0 {
                    return false;
                }
            }
            true
        }
        BackupLauncherKind::File { .. } => {
            let bin_path = backup_dir.join(BACKUP_BINARY_FILE);
            fs::symlink_metadata(&bin_path).is_ok_and(|m| m.is_file() && !m.file_type().is_symlink())
        }
    }
}

/// Restores the original script launcher (and optional generation marker) from
/// `backup_dir`. Verifies the backup target exists and is executable BEFORE
/// touching the installed trampoline, and returns `true` iff restored.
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
    if !backup_target_is_restorable(backup_dir, &meta) {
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

    true
}

/// Reconciles Desktop-owned terminal trampolines and `current-runtime.json`
/// BEFORE Desktop's private Runtime trees are deleted on uninstall.
///
/// - For each home recorded in `<app_local_data_dir>/desktop-migration.json`
///   whose launcher is still a regular Desktop trampoline file:
///   - Restores the original script launcher from backup if its backup target
///     still exists and is executable.
///   - If the backup cannot be restored, keeps the trampoline in place so `vibe`
///     prints explicit repair-or-reinstall guidance instead of disappearing.
/// - Retires `current-runtime.json` (only if it is a regular, non-symlink file).
/// - Never touches a non-trampoline launcher (e.g., if the user reinstalled via `install.sh`).
pub(crate) fn reconcile_trampolines_on_uninstall(install_root: &Path) {
    let Some(app_dir) = install_root.parent() else {
        return;
    };

    let state_path = app_dir.join(crate::migration::MIGRATION_STATE_FILE_NAME);
    if let Ok(raw) = fs::read(&state_path) {
        if let Ok(state) = serde_json::from_slice::<crate::migration::MigrationStateFile>(&raw) {
            if state.schema_version == crate::migration::MIGRATION_STATE_SCHEMA_VERSION {
                for record in state.homes.values() {
                    let Some(orig_launcher) = record.original_launcher.as_deref() else {
                        continue;
                    };
                    if !is_desktop_trampoline_file(orig_launcher) {
                        continue;
                    }
                    if let Some(backup_dir) = record.launcher_backup_path.as_deref() {
                        let _ = restore_trampoline_from_backup(backup_dir);
                    }
                }
            }
        }
    }

    let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
    if let Ok(meta) = fs::symlink_metadata(&pointer_path) {
        if meta.is_file() && !meta.file_type().is_symlink() {
            let _ = fs::remove_file(&pointer_path);
        }
    }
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

        let fake_py = r#"#!/bin/sh
printf 'MANAGED=%s\n' "${AVIBE_DESKTOP_MANAGED_RUNTIME:-}"
printf 'SHELL=%s\n' "${AVIBE_DESKTOP_SHELL:-}"
printf 'ID=%s\n' "${AVIBE_DESKTOP_RUNTIME_ID:-}"
printf 'ROOT=%s\n' "${AVIBE_DESKTOP_RUNTIME_ROOT:-}"
printf 'NODE=%s\n' "${VIBE_SHOW_RUNTIME_NODE_BIN:-}"
printf 'NPM=%s\n' "${AVIBE_DESKTOP_NPM_CLI:-}"
printf 'BACKENDS=%s\n' "${AVIBE_DESKTOP_BACKENDS_ROOT:-}"
printf 'BUNDLE=%s\n' "${AVIBE_DESKTOP_APP_BUNDLE_DIR:-}"
printf 'PYPATH=%s\n' "${PYTHONPATH:-}"
printf 'PYHOME=%s\n' "${PYTHONHOME:-}"
printf 'PYPLAT=%s\n' "${PYTHONPLATLIBDIR:-}"
printf 'PYCUSTOM=%s\n' "${PYTHON_CUSTOM_TEST:-}"
printf 'NOWRITE=%s\n' "${PYTHONDONTWRITEBYTECODE:-}"
printf 'PATH_HEAD=%s\n' "${PATH%%:*}"
printf 'ARGS='
for a in "$@"; do printf '[%s]' "$a"; done
printf '\n'
"#;
        fs::write(&py_bin, fake_py).unwrap();
        fs::set_permissions(&py_bin, fs::Permissions::from_mode(0o755)).unwrap();

        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let bundle_dir = root
            .path()
            .join("Avibe.app")
            .join("Contents")
            .join("Resources")
            .join("runtime");
        fs::create_dir_all(&bundle_dir).unwrap();
        let pointer = CurrentRuntimePointer::new(
            "3.2.15".into(),
            sample_runtime_id(),
            rt_root.clone(),
            py_bin.clone(),
            rt_root.join("tools").join("bin").join("node"),
            rt_root.join("tools").join("npm").join("bin").join("npm-cli.js"),
            app_dir.join("backends"),
        )
        .with_app_bundle_dir(bundle_dir.clone());
        write_current_runtime_pointer(&pointer_path, &pointer).unwrap();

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
        let backup_dir =
            backup_and_install_trampoline(&stable_vibe, &pointer_path, &backup_root).expect("install unix trampoline");
        assert!(is_desktop_trampoline(&stable_vibe));
        assert!(is_desktop_trampoline_file(&stable_vibe));
        assert!(trampoline_backup_exists(&backup_dir));
        assert!(!gen_marker.exists(), "stale generation marker must be removed");

        // A symlink pointing at our trampoline is also recognized by canonical check (S8).
        let alias = stable_dir.join("vibe-alias");
        std::os::unix::fs::symlink(&stable_vibe, &alias).unwrap();
        assert!(is_desktop_trampoline(&alias));
        assert!(!is_desktop_trampoline_file(&alias));

        // Execute trampoline with polluted PYTHONPATH/PYTHONHOME and tricky args.
        let out = Command::new(&stable_vibe)
            .args(["status", "--note", "hello world & 'quotes'"])
            .env("PYTHONPATH", "/bad/py")
            .env("PYTHONHOME", "/bad/home")
            .env("PYTHONPLATLIBDIR", "/bad/platlib")
            .env("PYTHON_CUSTOM_TEST", "bad")
            .env_remove("AVIBE_DESKTOP_SHELL")
            .output()
            .expect("run trampoline");
        assert!(out.status.success(), "stderr={}", String::from_utf8_lossy(&out.stderr));
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(stdout.contains("MANAGED=1\n"), "{stdout}");
        assert!(
            stdout.contains("SHELL=\n"),
            "must NOT set AVIBE_DESKTOP_SHELL: {stdout}"
        );
        assert!(stdout.contains(&format!("ID={}\n", sample_runtime_id())), "{stdout}");
        assert!(stdout.contains(&format!("ROOT={}\n", rt_root.display())), "{stdout}");
        assert!(
            stdout.contains(&format!("BUNDLE={}\n", bundle_dir.display())),
            "{stdout}"
        );
        assert!(stdout.contains("PYPATH=\n"), "must unset PYTHONPATH: {stdout}");
        assert!(stdout.contains("PYHOME=\n"), "must unset PYTHONHOME: {stdout}");
        assert!(stdout.contains("PYPLAT=\n"), "must unset PYTHONPLATLIBDIR: {stdout}");
        assert!(stdout.contains("PYCUSTOM=\n"), "must unset all PYTHON* vars: {stdout}");
        assert!(stdout.contains("NOWRITE=1\n"), "{stdout}");
        assert!(
            stdout.contains(&format!("PATH_HEAD={}\n", rt_bin.display())),
            "{stdout}"
        );
        assert!(
            stdout.contains("ARGS=[-I][-B][-m][vibe][status][--note][hello world & 'quotes']\n"),
            "{stdout}"
        );

        // Fail-closed: removing .avibe-runtime.json prints repair + reinstall guidance.
        fs::remove_file(rt_root.join(".avibe-runtime.json")).unwrap();
        let fail_out = Command::new(&stable_vibe).arg("status").output().unwrap();
        assert!(!fail_out.status.success());
        let fail_err = String::from_utf8_lossy(&fail_out.stderr);
        assert!(
            fail_err.contains("or reinstall the CLI (re-run the install script)"),
            "stderr={fail_err}"
        );

        // Missing pointer field also prints an actionable error instead of silent exit 1 (S3).
        fs::write(&pointer_path, "{\"schema_version\": 1}\n").unwrap();
        let partial_out = Command::new(&stable_vibe).arg("status").output().unwrap();
        assert!(!partial_out.status.success());
        let partial_err = String::from_utf8_lossy(&partial_out.stderr);
        assert!(
            partial_err.contains("Avibe Desktop runtime pointer is invalid."),
            "stderr={partial_err}"
        );

        // Rollback restore: original symlink target + generation marker are restored verbatim!
        assert!(restore_trampoline_from_backup(&backup_dir));
        assert!(!is_desktop_trampoline(&stable_vibe));
        assert_eq!(fs::read_link(&stable_vibe).unwrap(), orig_target);
        assert_eq!(fs::read_to_string(&gen_marker).unwrap(), "/old/gen\n");
    }

    #[cfg(unix)]
    #[test]
    fn unix_trampoline_reads_pointer_file_in_one_single_snapshot_open() {
        let script = render_unix_trampoline(Path::new(
            "/Users/test/Library/Application Support/bot.avibe.desktop/current-runtime.json",
        ))
        .expect("render");
        assert_eq!(
            script.matches("< \"$POINTER_FILE\"").count(),
            1,
            "trampoline must open $POINTER_FILE exactly once to avoid torn reads across updates"
        );
        assert!(
            script.contains("Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script)."),
            "errors must guide repair or CLI reinstall"
        );
    }

    #[cfg(unix)]
    #[test]
    fn restore_verifies_backup_symlink_target_exists_and_is_executable_before_overwriting() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);

        let target = root.path().join("gen").join("vibe");
        fs::create_dir_all(target.parent().unwrap()).unwrap();
        fs::write(&target, "#!/bin/sh\necho ok\n").unwrap();
        fs::set_permissions(&target, fs::Permissions::from_mode(0o755)).unwrap();

        let stable = root.path().join("bin").join("vibe");
        fs::create_dir_all(stable.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&target, &stable).unwrap();

        let backup_dir = backup_and_install_trampoline(&stable, &pointer_path, &backup_root).unwrap();
        assert!(is_desktop_trampoline_file(&stable));

        // Non-executable target must fail restore BEFORE touching the trampoline (S4).
        fs::set_permissions(&target, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(!restore_trampoline_from_backup(&backup_dir));
        assert!(
            is_desktop_trampoline_file(&stable),
            "trampoline must stay untouched when backup target is not executable"
        );

        // Deleted target must fail restore BEFORE touching the trampoline (S4).
        fs::remove_file(&target).unwrap();
        assert!(!restore_trampoline_from_backup(&backup_dir));
        assert!(is_desktop_trampoline_file(&stable));
    }

    #[cfg(unix)]
    #[test]
    fn uninstall_reconciliation_retires_pointer_restores_valid_backup_and_keeps_unrestorable_trampoline() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let install_root = app_dir.join("runtime");
        fs::create_dir_all(&install_root).unwrap();
        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        fs::write(&pointer_path, "{}\n").unwrap();

        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);
        let store = crate::migration::MigrationStore::new(app_dir.join(crate::migration::MIGRATION_STATE_FILE_NAME));

        // Home A: valid executable backup target exists -> restored verbatim!
        let home_a = root.path().join("home-a");
        fs::create_dir_all(&home_a).unwrap();
        let target_a = root.path().join("gen-a").join("vibe");
        fs::create_dir_all(target_a.parent().unwrap()).unwrap();
        fs::write(&target_a, "#!/bin/sh\necho a\n").unwrap();
        fs::set_permissions(&target_a, fs::Permissions::from_mode(0o755)).unwrap();
        let stable_a = root.path().join("bin-a").join("vibe");
        fs::create_dir_all(stable_a.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&target_a, &stable_a).unwrap();
        let backup_a = backup_and_install_trampoline(&stable_a, &pointer_path, &backup_root).unwrap();
        assert!(store.record_completed(&home_a, stable_a.clone(), Some(backup_a), false));

        // Home B: backup symlink target was deleted -> keep trampoline (so it prints
        // explicit repair-or-reinstall guidance when pointer is retired, per B2).
        let home_b = root.path().join("home-b");
        fs::create_dir_all(&home_b).unwrap();
        let target_b = root.path().join("gen-b").join("vibe");
        fs::create_dir_all(target_b.parent().unwrap()).unwrap();
        fs::write(&target_b, "#!/bin/sh\necho b\n").unwrap();
        fs::set_permissions(&target_b, fs::Permissions::from_mode(0o755)).unwrap();
        let stable_b = root.path().join("bin-b").join("vibe");
        fs::create_dir_all(stable_b.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&target_b, &stable_b).unwrap();
        let backup_b = backup_and_install_trampoline(&stable_b, &pointer_path, &backup_root).unwrap();
        fs::remove_file(&target_b).unwrap();
        assert!(store.record_completed(&home_b, stable_b.clone(), Some(backup_b), false));

        // Home C: user already replaced the trampoline with a custom CLI -> left untouched!
        let home_c = root.path().join("home-c");
        fs::create_dir_all(&home_c).unwrap();
        let stable_c = root.path().join("bin-c").join("vibe");
        fs::create_dir_all(stable_c.parent().unwrap()).unwrap();
        fs::write(&stable_c, "#!/bin/sh\necho user-reinstalled\n").unwrap();
        fs::set_permissions(&stable_c, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(store.record_completed(&home_c, stable_c.clone(), None, false));

        reconcile_trampolines_on_uninstall(&install_root);

        assert!(
            !pointer_path.exists(),
            "current-runtime.json must be removed on uninstall"
        );
        assert!(!is_desktop_trampoline(&stable_a));
        assert_eq!(fs::read_link(&stable_a).unwrap(), target_a);
        assert!(
            is_desktop_trampoline_file(&stable_b),
            "unrestorable trampoline stays in place with repair/reinstall guidance"
        );
        assert_eq!(
            fs::read_to_string(&stable_c).unwrap(),
            "#!/bin/sh\necho user-reinstalled\n",
            "user-reinstalled launcher must never be touched"
        );
    }

    #[cfg(unix)]
    #[test]
    fn pointer_usability_matches_trampoline_runtime_checks() {
        use std::os::unix::fs::PermissionsExt as _;

        let root = tempfile::tempdir().unwrap();
        let runtime_root = root.path().join("runtime");
        let bin_dir = runtime_root.join("bin");
        fs::create_dir_all(&bin_dir).unwrap();
        let marker = runtime_root.join(".avibe-runtime.json");
        fs::write(&marker, "{}").unwrap();
        let python = bin_dir.join("python3");
        fs::write(&python, "#!/bin/sh\nexit 0\n").unwrap();
        fs::set_permissions(&python, fs::Permissions::from_mode(0o755)).unwrap();

        let pointer_path = root.path().join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let pointer = CurrentRuntimePointer {
            schema_version: CURRENT_RUNTIME_POINTER_SCHEMA_VERSION,
            runtime_root: runtime_root.clone(),
            runtime_id: "a".repeat(64),
            runtime_version: "3.2.15".to_owned(),
            python: python.clone(),
            node: PathBuf::from("/usr/bin/node"),
            npm_cli: PathBuf::from("/usr/bin/npm"),
            backends_root: PathBuf::from("/tmp/backends"),
            app_bundle_dir: None,
            updated_at: "2026-12-21T00:00:00Z".to_owned(),
        };
        write_current_runtime_pointer(&pointer_path, &pointer).unwrap();
        assert!(is_current_runtime_pointer_usable(&pointer_path));

        // Non-executable python -> unusable (4b-iii).
        fs::set_permissions(&python, fs::Permissions::from_mode(0o644)).unwrap();
        assert!(!is_current_runtime_pointer_usable(&pointer_path));
        fs::set_permissions(&python, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(is_current_runtime_pointer_usable(&pointer_path));

        // Missing marker -> unusable.
        fs::remove_file(&marker).unwrap();
        assert!(!is_current_runtime_pointer_usable(&pointer_path));
        fs::write(&marker, "{}").unwrap();
        assert!(is_current_runtime_pointer_usable(&pointer_path));

        // Symlinked runtime_root -> unusable.
        let link_root = root.path().join("runtime-link");
        std::os::unix::fs::symlink(&runtime_root, &link_root).unwrap();
        let linked_pointer = CurrentRuntimePointer {
            runtime_root: link_root.clone(),
            python: link_root.join("bin/python3"),
            ..pointer
        };
        write_current_runtime_pointer(&pointer_path, &linked_pointer).unwrap();
        assert!(!is_current_runtime_pointer_usable(&pointer_path));
    }
}
