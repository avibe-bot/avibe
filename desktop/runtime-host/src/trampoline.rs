//! Terminal `vibe` trampoline, `current-runtime.json` pointer, and atomic
//! launcher backup/restore for CLI-to-Desktop Runtime take-over (macOS/POSIX
//! and Windows).
//!
//! After an opt-in take-over, the user's verified stable `vibe` path on `PATH`
//! becomes a lightweight trampoline (POSIX `/bin/sh` or Windows `vibe.cmd`)
//! that reads `<app_local_data_dir>/current-runtime.json`, injects Desktop's
//! managed-runtime provenance environment, and executes Desktop's bundled
//! Python (`-I -B -m vibe ...`) so terminal and IDE commands survive Desktop
//! self-updates and `prune_superseded`.

use std::fs::{self, File};
use std::io::{ErrorKind, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::SystemTime;
#[cfg(windows)]
use std::time::{Duration, Instant};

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

/// Marker embedded in Desktop-owned POSIX and Windows trampolines so
/// `install.sh`, `install.ps1`, and take-over verification recognize them
/// unambiguously.
pub const TRAMPOLINE_MARKER: &str = "AVIBE_DESKTOP_TRAMPOLINE_V1";

const UNIX_TRAMPOLINE_MARKER_LINE: &str = "# AVIBE_DESKTOP_TRAMPOLINE_V1";
const STANDALONE_MARKER_LINE: &str = "# Avibe Desktop standalone launcher";
/// The uninstaller looks for this line too (`windows/hooks.nsh`).
const WINDOWS_STANDALONE_MARKER_LINE: &str = "rem Avibe Desktop standalone launcher";
const WINDOWS_TRAMPOLINE_MARKER_LINE: &str = "rem AVIBE_DESKTOP_TRAMPOLINE_V1";
const BACKUP_METADATA_FILE: &str = "backup.json";
const BACKUP_BINARY_FILE: &str = "backup.bin";
const BACKUP_SCHEMA_VERSION: u32 = 1;
const MAX_LAUNCHER_BACKUP_BYTES: u64 = 16 * 1024 * 1024;
const MAX_MARKER_READ_BYTES: u64 = 4 * 1024;
const MAX_POINTER_READ_BYTES: u64 = 64 * 1024;
#[cfg(windows)]
const WINDOWS_TRAMPOLINE_SMOKE_TIMEOUT: Duration = Duration::from_secs(15);

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrampolineError {
    InvalidPointer,
    NewerSchema,
    AlreadyTrampoline,
    Collision,
    NotReversible,
    BackupFailed,
    SmokeTestFailed,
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
    /// Optional pure-ASCII relative paths under `<app_local_data_dir>` /
    /// `runtime_root` so Windows `vibe.cmd` composes UTF-16 paths from
    /// `%LOCALAPPDATA%` without decoding non-ASCII profile names through an
    /// OEM code page.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub runtime_root_rel: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub python_rel: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub node_rel: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub npm_cli_rel: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub backends_root_rel: Option<String>,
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
        let app_data_dir = backends_root
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty() && runtime_root.starts_with(parent));
        let runtime_root_rel = app_data_dir.and_then(|base| safe_ascii_relative_path(base, &runtime_root));
        let python_rel = safe_ascii_relative_path(&runtime_root, &python);
        let node_rel = safe_ascii_relative_path(&runtime_root, &node);
        let npm_cli_rel = safe_ascii_relative_path(&runtime_root, &npm_cli);
        let backends_root_rel = app_data_dir.and_then(|base| safe_ascii_relative_path(base, &backends_root));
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
            runtime_root_rel,
            python_rel,
            node_rel,
            npm_cli_rel,
            backends_root_rel,
            updated_at: utc_now_rfc3339(),
        }
    }

    pub fn with_app_bundle_dir(mut self, app_bundle_dir: PathBuf) -> Self {
        self.app_bundle_dir = Some(app_bundle_dir);
        self
    }
}

fn safe_ascii_relative_path(base: &Path, child: &Path) -> Option<String> {
    let rel = child.strip_prefix(base).ok()?;
    let mut parts = Vec::new();
    for component in rel.components() {
        match component {
            Component::Normal(part) => {
                let s = part.to_str()?;
                if s.is_empty() || !s.is_ascii() || has_windows_batch_metachar(s) || s.contains(':') {
                    return None;
                }
                parts.push(s);
            }
            _ => return None,
        }
    }
    if parts.is_empty() {
        return None;
    }
    let sep = if cfg!(windows) { "\\" } else { "/" };
    Some(parts.join(sep))
}

/// Returns the Windows sibling `<dir>\vibe.cmd` path for a verified `vibe.exe`.
pub fn windows_trampoline_sibling_path(launcher: &Path) -> Option<PathBuf> {
    let parent = launcher.parent()?;
    if parent.as_os_str().is_empty() {
        return None;
    }
    Some(parent.join("vibe.cmd"))
}

/// Returns the installed trampoline file path corresponding to `launcher`
/// (`<dir>\vibe.cmd` on Windows when `launcher` is `vibe.exe`, else `launcher`).
pub fn installed_trampoline_path_for(launcher: &Path, is_windows: bool) -> Option<PathBuf> {
    if is_windows {
        windows_trampoline_sibling_path(launcher)
    } else {
        Some(launcher.to_path_buf())
    }
}

/// Returns `true` unless a sibling `vibe.cmd` is affirmatively proved absent
/// (`ErrorKind::NotFound`). Access/sharing errors fail closed as a collision.
/// Must be checked BEFORE stopping any service.
pub fn has_windows_trampoline_collision(launcher: &Path) -> bool {
    let Some(sibling) = windows_trampoline_sibling_path(launcher) else {
        return true;
    };
    if sibling == launcher {
        return true;
    }
    !matches!(fs::symlink_metadata(&sibling), Err(err) if err.kind() == ErrorKind::NotFound)
}

/// Checks BEFORE any service stop whether `launcher` can be reversibly backed
/// up and restored on Windows (file symlink requires live symlink creation
/// privilege and a non-dangling target; regular copy requires readable size
/// within budget; sibling `vibe.cmd` must not collide).
pub fn check_windows_launcher_preconditions(launcher: &Path, is_windows: bool) -> Result<(), TrampolineError> {
    if !is_windows {
        return Ok(());
    }
    if is_desktop_trampoline(launcher) {
        return Err(TrampolineError::AlreadyTrampoline);
    }
    if has_windows_trampoline_collision(launcher) {
        return Err(TrampolineError::Collision);
    }
    let sym_meta = fs::symlink_metadata(launcher).map_err(|_| TrampolineError::NotReversible)?;
    if sym_meta.file_type().is_symlink() {
        let target = fs::read_link(launcher).map_err(|_| TrampolineError::NotReversible)?;
        let target_meta = fs::metadata(launcher).map_err(|_| TrampolineError::NotReversible)?;
        if !target_meta.is_file() {
            return Err(TrampolineError::NotReversible);
        }
        #[cfg(windows)]
        {
            let parent = launcher.parent().ok_or(TrampolineError::NotReversible)?;
            if !probe_windows_symlink_privilege(parent, &target) {
                return Err(TrampolineError::NotReversible);
            }
        }
        #[cfg(not(windows))]
        let _ = target;
        Ok(())
    } else if sym_meta.is_file() {
        if sym_meta.len() > MAX_LAUNCHER_BACKUP_BYTES {
            return Err(TrampolineError::NotReversible);
        }
        File::open(launcher).map_err(|_| TrampolineError::NotReversible)?;
        Ok(())
    } else {
        Err(TrampolineError::NotReversible)
    }
}

#[cfg(windows)]
fn probe_windows_symlink_privilege(dir: &Path, target: &Path) -> bool {
    let unique = format!(
        ".avibe-symlink-probe-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0)
    );
    let probe = dir.join(unique);
    let _ = fs::remove_file(&probe);
    if std::os::windows::fs::symlink_file(target, &probe).is_err() {
        return false;
    }
    let _ = fs::remove_file(&probe);
    true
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

pub(crate) fn pointer_write_lock() -> &'static Mutex<()> {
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
    is_executable_file(&python_meta)
}

#[cfg(unix)]
fn is_executable_file(meta: &fs::Metadata) -> bool {
    use std::os::unix::fs::PermissionsExt as _;
    meta.is_file() && meta.permissions().mode() & 0o111 != 0
}

#[cfg(not(unix))]
fn is_executable_file(meta: &fs::Metadata) -> bool {
    meta.is_file()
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

fn has_windows_batch_metachar(s: &str) -> bool {
    s.bytes().any(|b| {
        matches!(
            b,
            b'\0' | b'\n' | b'\r' | b'"' | b'%' | b'&' | b'|' | b'<' | b'>' | b'^' | b'!'
        )
    })
}

fn validate_pointer_path(path: &Path) -> Result<(), TrampolineError> {
    if !path.is_absolute() {
        return Err(TrampolineError::InvalidPointer);
    }
    let s = path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    if s.is_empty() || s.bytes().any(|b| matches!(b, b'\0' | b'\n' | b'\r' | b'"')) {
        return Err(TrampolineError::InvalidPointer);
    }
    #[cfg(windows)]
    if has_windows_batch_metachar(s) {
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
    text.lines().take(5).any(|line| {
        let trimmed = line.trim_end_matches('\r');
        trimmed == UNIX_TRAMPOLINE_MARKER_LINE || trimmed == WINDOWS_TRAMPOLINE_MARKER_LINE
    })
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
    render_unix_launcher(pointer_path, false)
}

#[cfg(target_os = "macos")]
pub(crate) fn render_standalone_launcher(pointer_path: &Path) -> Result<String, TrampolineError> {
    render_unix_launcher(pointer_path, true)
}

#[cfg(any(target_os = "macos", windows))]
pub(crate) fn has_standalone_marker(path: &Path) -> bool {
    #[cfg(windows)]
    let expected = [
        "@echo off",
        WINDOWS_TRAMPOLINE_MARKER_LINE,
        WINDOWS_STANDALONE_MARKER_LINE,
    ];
    #[cfg(not(windows))]
    let expected = ["#!/bin/sh", UNIX_TRAMPOLINE_MARKER_LINE, STANDALONE_MARKER_LINE];
    let Ok(file) = crate::selection::ordinary_open(path) else {
        return false;
    };
    let mut bytes = Vec::new();
    if file.take(MAX_MARKER_READ_BYTES).read_to_end(&mut bytes).is_err() {
        return false;
    }
    let mut lines = bytes
        .split(|byte| *byte == b'\n')
        .map(|line| line.strip_suffix(b"\r").unwrap_or(line));
    expected.iter().all(|line| lines.next() == Some(line.as_bytes()))
}

fn render_unix_launcher(pointer_path: &Path, standalone: bool) -> Result<String, TrampolineError> {
    if !pointer_path.is_absolute() {
        return Err(TrampolineError::InvalidPointer);
    }
    let raw = pointer_path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    if raw.is_empty() || raw.bytes().any(|b| matches!(b, b'\0' | b'\n' | b'\r')) {
        return Err(TrampolineError::InvalidPointer);
    }
    let escaped = raw.replace('\'', "'\\''");
    let ownership = if standalone {
        STANDALONE_MARKER_LINE
    } else {
        "# Managed by Avibe Desktop. Do not edit by hand."
    };
    let recovery = if standalone {
        ", so run rm ~/.local/bin/vibe or reinstall Avibe Desktop."
    } else {
        ". Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script)."
    };
    Ok(format!(
        r#"#!/bin/sh
{marker}
{ownership}
set -eu

POINTER_FILE='{escaped}'
if [ ! -f "$POINTER_FILE" ] || [ -L "$POINTER_FILE" ]; then
  printf '%s\n' 'Avibe Desktop runtime pointer is missing{recovery}' >&2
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
  printf '%s\n' 'Avibe Desktop runtime pointer is invalid{recovery}' >&2
  exit 1
fi
if [ ! -d "$RUNTIME_ROOT" ] || [ -L "$RUNTIME_ROOT" ]; then
  printf '%s\n' 'Avibe Desktop runtime root is invalid{recovery}' >&2
  exit 1
fi
if [ ! -f "$RUNTIME_ROOT/.avibe-runtime.json" ] || [ -L "$RUNTIME_ROOT/.avibe-runtime.json" ]; then
  printf '%s\n' 'Avibe Desktop runtime marker is missing{recovery}' >&2
  exit 1
fi
case "$PYTHON_BIN" in
  "$RUNTIME_ROOT"/*) ;;
  *)
    printf '%s\n' 'Avibe Desktop runtime pointer is invalid{recovery}' >&2
    exit 1
    ;;
esac
if [ ! -x "$PYTHON_BIN" ]; then
  printf '%s\n' 'Avibe Desktop runtime interpreter is missing{recovery}' >&2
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
unset _avibe_pyvar AVIBE_DESKTOP_SHELL AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI VIBE_CURRENT_EXECUTABLE AVIBE_DESKTOP_APP_BUNDLE_DIR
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

fn windows_app_data_expr(
    pointer_path: &Path,
    local_app_data: Option<&Path>,
) -> Result<(String, String), TrampolineError> {
    let raw_full = pointer_path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    let normalized = raw_full.replace('/', "\\");
    let (raw_app_data, pointer_name) = normalized.rsplit_once('\\').ok_or(TrampolineError::InvalidPointer)?;
    if raw_app_data.is_empty()
        || pointer_name.is_empty()
        || !pointer_name.is_ascii()
        || has_windows_batch_metachar(pointer_name)
    {
        return Err(TrampolineError::InvalidPointer);
    }

    if let Some(base) = local_app_data {
        if let Some(rel) = strip_windows_prefix_case_insensitive(Path::new(raw_app_data), base) {
            if !rel.is_empty() && rel.is_ascii() && !has_windows_batch_metachar(&rel) {
                return Ok((format!("%LOCALAPPDATA%\\{rel}"), pointer_name.to_owned()));
            }
        }
    }

    if has_windows_batch_metachar(raw_app_data) {
        return Err(TrampolineError::InvalidPointer);
    }
    Ok((raw_app_data.to_owned(), pointer_name.to_owned()))
}

fn strip_windows_prefix_case_insensitive(path: &Path, prefix: &Path) -> Option<String> {
    let path_str = path.to_str()?.replace('/', "\\");
    let prefix_str = prefix.to_str()?.replace('/', "\\");
    let trimmed_prefix = prefix_str.trim_end_matches('\\');
    if trimmed_prefix.is_empty() {
        return None;
    }
    let path_lower = path_str.to_lowercase();
    let prefix_lower = trimmed_prefix.to_lowercase();
    if path_lower.len() <= prefix_lower.len() || !path_lower.starts_with(&prefix_lower) {
        return None;
    }
    let rest = &path_str[trimmed_prefix.len()..];
    let rest = rest.strip_prefix('\\')?;
    if rest.is_empty() {
        return None;
    }
    Some(rest.to_owned())
}

/// Renders the Windows `vibe.cmd` batch trampoline that reads `pointer_path`
/// (`current-runtime.json`), sets Desktop managed-runtime provenance, clears
/// inherited `PYTHON*` / shell variables, and invokes Desktop's bundled Python
/// (`-I -B -m vibe %*`).
///
/// Uses `%LOCALAPPDATA%` indirection plus pure-ASCII relative pointer fields
/// (with UTF-8 `chcp 65001` save/restore fallback for non-`LOCALAPPDATA` paths)
/// so non-ASCII Windows profiles (e.g. `C:\Users\张三`) execute reliably on any
/// console code page and in headless `CREATE_NO_WINDOW` invocations.
pub fn render_windows_trampoline(pointer_path: &Path) -> Result<String, TrampolineError> {
    let local_app_data = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    render_windows_trampoline_with_local_app_data(pointer_path, local_app_data.as_deref())
}

pub(crate) fn render_windows_trampoline_with_local_app_data(
    pointer_path: &Path,
    local_app_data: Option<&Path>,
) -> Result<String, TrampolineError> {
    render_windows_launcher(pointer_path, local_app_data, false)
}

/// The command the Desktop app puts within reach of a terminal by itself (`terminal.rs`).
/// Nobody had another one here, so its errors name the only ways on: remove it, or reinstall.
#[cfg(windows)]
pub(crate) fn render_standalone_launcher(pointer_path: &Path) -> Result<String, TrampolineError> {
    let local_app_data = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    render_windows_launcher(pointer_path, local_app_data.as_deref(), true)
}

fn render_windows_launcher(
    pointer_path: &Path,
    local_app_data: Option<&Path>,
    standalone: bool,
) -> Result<String, TrampolineError> {
    let raw_full = pointer_path.to_str().ok_or(TrampolineError::InvalidPointer)?;
    if raw_full.is_empty() || has_windows_batch_metachar(raw_full) {
        return Err(TrampolineError::InvalidPointer);
    }
    let (app_data_expr, pointer_name) = windows_app_data_expr(pointer_path, local_app_data)?;
    let needs_utf8_cp = !app_data_expr.is_ascii();
    let cp_prelude = if needs_utf8_cp {
        "set \"_AVIBE_ORIG_CP=\"\r\n\
for /f \"tokens=2 delims=:\" %%C in ('chcp 2^>nul') do for /f \"tokens=1\" %%N in (\"%%C\") do set \"_AVIBE_ORIG_CP=%%N\"\r\n\
if defined _AVIBE_ORIG_CP set \"_AVIBE_ORIG_CP=%_AVIBE_ORIG_CP:.=%\"\r\n\
if defined _AVIBE_ORIG_CP chcp 65001 >nul 2>nul\r\n"
    } else {
        "set \"_AVIBE_ORIG_CP=\"\r\n"
    };
    let (ownership, recovery) = if standalone {
        (
            WINDOWS_STANDALONE_MARKER_LINE,
            ", so reinstall Avibe Desktop, or delete \"%LOCALAPPDATA%\\Microsoft\\WindowsApps\\vibe.cmd\".",
        )
    } else {
        (
            "rem Managed by Avibe Desktop. Do not edit by hand.",
            ". Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).",
        )
    };
    Ok(format!(
        "@echo off\r\n\
{marker}\r\n\
{ownership}\r\n\
setlocal EnableExtensions DisableDelayedExpansion\r\n\
{cp_prelude}\
set \"AVIBE_APP_DATA={app_data_expr}\"\r\n\
set \"AVIBE_POINTER=%AVIBE_APP_DATA%\\{pointer_name}\"\r\n\
if not exist \"%AVIBE_POINTER%\" goto :missing_pointer\r\n\
set \"RUNTIME_ROOT=\"\r\n\
set \"RUNTIME_ID=\"\r\n\
set \"PYTHON_BIN=\"\r\n\
set \"NODE_BIN=\"\r\n\
set \"NPM_CLI=\"\r\n\
set \"BACKENDS_ROOT=\"\r\n\
set \"RUNTIME_ROOT_REL=\"\r\n\
set \"PYTHON_REL=\"\r\n\
set \"NODE_REL=\"\r\n\
set \"NPM_CLI_REL=\"\r\n\
set \"BACKENDS_ROOT_REL=\"\r\n\
for /f tokens^=2^,4^ delims^=^\"^ usebackq %%A in (\"%AVIBE_POINTER%\") do call :assign_kv \"%%A\" \"%%B\"\r\n\
if defined RUNTIME_ROOT_REL (\r\n\
  call :check_rel \"%RUNTIME_ROOT_REL%\" || goto :invalid_pointer\r\n\
  set \"RUNTIME_ROOT=%AVIBE_APP_DATA%\\%RUNTIME_ROOT_REL%\"\r\n\
)\r\n\
if defined BACKENDS_ROOT_REL (\r\n\
  call :check_rel \"%BACKENDS_ROOT_REL%\" || goto :invalid_pointer\r\n\
  set \"BACKENDS_ROOT=%AVIBE_APP_DATA%\\%BACKENDS_ROOT_REL%\"\r\n\
)\r\n\
if not defined RUNTIME_ROOT goto :invalid_pointer\r\n\
if defined PYTHON_REL (\r\n\
  call :check_rel \"%PYTHON_REL%\" || goto :invalid_pointer\r\n\
  set \"PYTHON_BIN=%RUNTIME_ROOT%\\%PYTHON_REL%\"\r\n\
)\r\n\
if defined NODE_REL (\r\n\
  call :check_rel \"%NODE_REL%\" || goto :invalid_pointer\r\n\
  set \"NODE_BIN=%RUNTIME_ROOT%\\%NODE_REL%\"\r\n\
)\r\n\
if defined NPM_CLI_REL (\r\n\
  call :check_rel \"%NPM_CLI_REL%\" || goto :invalid_pointer\r\n\
  set \"NPM_CLI=%RUNTIME_ROOT%\\%NPM_CLI_REL%\"\r\n\
)\r\n\
if not defined RUNTIME_ID goto :invalid_pointer\r\n\
if not defined PYTHON_BIN goto :invalid_pointer\r\n\
if not defined NODE_BIN goto :invalid_pointer\r\n\
if not defined NPM_CLI goto :invalid_pointer\r\n\
if not defined BACKENDS_ROOT goto :invalid_pointer\r\n\
if not exist \"%RUNTIME_ROOT%\\.avibe-runtime.json\" goto :invalid_pointer\r\n\
if not exist \"%PYTHON_BIN%\" goto :invalid_pointer\r\n\
call :check_python_under_root || goto :invalid_pointer\r\n\
set \"PYTHONPATH=\"\r\n\
set \"PYTHONHOME=\"\r\n\
set \"PYTHONSTARTUP=\"\r\n\
set \"PYTHONUSERBASE=\"\r\n\
set \"PYTHONEXECUTABLE=\"\r\n\
set \"PYTHONNOUSERSITE=\"\r\n\
set \"PYTHONOPTIMIZE=\"\r\n\
set \"PYTHONDEBUG=\"\r\n\
set \"PYTHONINSPECT=\"\r\n\
set \"PYTHONVERBOSE=\"\r\n\
set \"PYTHONCASEOK=\"\r\n\
set \"PYTHONIOENCODING=\"\r\n\
set \"PYTHONHASHSEED=\"\r\n\
set \"PYTHONWARNINGS=\"\r\n\
set \"AVIBE_DESKTOP_SHELL=\"\r\n\
set \"AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI=\"\r\n\
set \"VIBE_CURRENT_EXECUTABLE=\"\r\n\
set \"AVIBE_DESKTOP_MANAGED_RUNTIME=1\"\r\n\
set \"AVIBE_DESKTOP_RUNTIME_ROOT=%RUNTIME_ROOT%\"\r\n\
set \"AVIBE_DESKTOP_RUNTIME_ID=%RUNTIME_ID%\"\r\n\
set \"VIBE_SHOW_RUNTIME_NODE_BIN=%NODE_BIN%\"\r\n\
set \"AVIBE_DESKTOP_NPM_CLI=%NPM_CLI%\"\r\n\
set \"AVIBE_DESKTOP_BACKENDS_ROOT=%BACKENDS_ROOT%\"\r\n\
set \"PYTHONDONTWRITEBYTECODE=1\"\r\n\
if defined PATH (\r\n\
  set \"PATH=%RUNTIME_ROOT%\\bin;%PATH:\"=%\"\r\n\
) else (\r\n\
  set \"PATH=%RUNTIME_ROOT%\\bin\"\r\n\
)\r\n\
\"%PYTHON_BIN%\" -I -B -m vibe %*\r\n\
set \"_AVIBE_EC=%ERRORLEVEL%\"\r\n\
if defined _AVIBE_ORIG_CP chcp %_AVIBE_ORIG_CP% >nul 2>nul\r\n\
exit /b %_AVIBE_EC%\r\n\
:missing_pointer\r\n\
echo Avibe Desktop runtime pointer is missing{recovery}>&2\r\n\
if defined _AVIBE_ORIG_CP chcp %_AVIBE_ORIG_CP% >nul 2>nul\r\n\
exit /b 1\r\n\
:invalid_pointer\r\n\
echo Avibe Desktop runtime pointer is invalid{recovery}>&2\r\n\
if defined _AVIBE_ORIG_CP chcp %_AVIBE_ORIG_CP% >nul 2>nul\r\n\
exit /b 1\r\n\
:check_rel\r\n\
set \"_R=%~1\"\r\n\
if not defined _R exit /b 1\r\n\
if \"%_R:~0,1%\"==\"\\\" exit /b 1\r\n\
if \"%_R:~0,1%\"==\"/\" exit /b 1\r\n\
if not \"%_R:..=%\"==\"%_R%\" exit /b 1\r\n\
if not \"%_R::=%\"==\"%_R%\" exit /b 1\r\n\
exit /b 0\r\n\
:check_python_under_root\r\n\
set \"_PREFIX=%RUNTIME_ROOT%\\\"\r\n\
call set \"_REST=%%PYTHON_BIN:%_PREFIX%=%%\"\r\n\
if /i \"%_REST%\"==\"%PYTHON_BIN%\" exit /b 1\r\n\
if /i not \"%_PREFIX%%_REST%\"==\"%PYTHON_BIN%\" exit /b 1\r\n\
exit /b 0\r\n\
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
if /i \"%K%\"==\"runtime_root_rel\" set \"RUNTIME_ROOT_REL=%V%\"\r\n\
if /i \"%K%\"==\"python_rel\" set \"PYTHON_REL=%V%\"\r\n\
if /i \"%K%\"==\"node_rel\" set \"NODE_REL=%V%\"\r\n\
if /i \"%K%\"==\"npm_cli_rel\" set \"NPM_CLI_REL=%V%\"\r\n\
if /i \"%K%\"==\"backends_root_rel\" set \"BACKENDS_ROOT_REL=%V%\"\r\n\
goto :eof\r\n",
        marker = WINDOWS_TRAMPOLINE_MARKER_LINE,
        ownership = ownership,
        recovery = recovery,
        cp_prelude = cp_prelude,
        app_data_expr = app_data_expr,
        pointer_name = pointer_name,
    ))
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum BackupLauncherKind {
    Symlink {
        target: PathBuf,
    },
    File {
        mode: Option<u32>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        sha256: Option<String>,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct LauncherBackupMetadata {
    schema_version: u32,
    original_path: PathBuf,
    installed_trampoline_path: PathBuf,
    #[serde(default)]
    is_windows: bool,
    #[serde(flatten)]
    kind: BackupLauncherKind,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    trampoline_sha256: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation_marker_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generation_marker_content: Option<String>,
    backed_up_at: String,
}

/// Result of reconciling a pending take-over journal's trampoline state during
/// startup recovery when the bundled Runtime is already running (`Presence::Mine`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TrampolineRecoveryState {
    /// Trampoline is cleanly installed and verified (and on Windows `vibe.exe`
    /// is removed and `vibe.cmd` matches backup).
    Installed,
    /// Original launcher is untouched and no trampoline exists yet; caller may
    /// re-verify and run normal trampoline installation.
    NeedsInstall,
    /// Trampoline or launcher state is unexpected or finishing removal failed;
    /// caller must keep the journal without tearing down the healthy bundle.
    Incomplete,
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

fn file_sha256_hex(path: &Path) -> Option<String> {
    let meta = fs::symlink_metadata(path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() || meta.len() > MAX_LAUNCHER_BACKUP_BYTES {
        return None;
    }
    let bytes = fs::read(path).ok()?;
    Some(sha256_hex(&bytes))
}

fn read_backup_metadata(backup_dir: &Path) -> Option<LauncherBackupMetadata> {
    let meta_path = backup_dir.join(BACKUP_METADATA_FILE);
    let sym = fs::symlink_metadata(&meta_path).ok()?;
    if sym.file_type().is_symlink() || !sym.is_file() {
        return None;
    }
    let raw = fs::read(&meta_path).ok()?;
    let meta = serde_json::from_slice::<LauncherBackupMetadata>(&raw).ok()?;
    if meta.schema_version != BACKUP_SCHEMA_VERSION {
        return None;
    }
    Some(meta)
}

fn original_matches_backup(path: &Path, kind: &BackupLauncherKind) -> bool {
    let Ok(sym_meta) = fs::symlink_metadata(path) else {
        return false;
    };
    match kind {
        BackupLauncherKind::Symlink { target } => {
            sym_meta.file_type().is_symlink() && fs::read_link(path).ok().as_deref() == Some(target.as_path())
        }
        BackupLauncherKind::File { sha256, .. } => {
            if sym_meta.file_type().is_symlink() || !sym_meta.is_file() {
                return false;
            }
            match sha256 {
                Some(expected) => file_sha256_hex(path).as_deref() == Some(expected.as_str()),
                None => !is_desktop_trampoline(path),
            }
        }
    }
}

fn trampoline_matches_backup(path: &Path, expected_sha256: Option<&str>) -> bool {
    if !is_desktop_trampoline_file(path) {
        return false;
    }
    match expected_sha256 {
        Some(expected) => file_sha256_hex(path).as_deref() == Some(expected),
        None => true,
    }
}

fn windows_metadata_is_complete(meta: &LauncherBackupMetadata, expected_launcher: Option<&Path>) -> bool {
    if !meta.is_windows {
        return false;
    }
    if let Some(expected) = expected_launcher {
        if meta.original_path != expected {
            return false;
        }
    }
    let Some(expected_cmd) = windows_trampoline_sibling_path(&meta.original_path) else {
        return false;
    };
    if meta.installed_trampoline_path != expected_cmd {
        return false;
    }
    if meta.trampoline_sha256.as_deref().is_none_or(|h| h.len() != 64) {
        return false;
    }
    if let BackupLauncherKind::File { sha256, .. } = &meta.kind {
        if sha256.as_deref().is_none_or(|h| h.len() != 64) {
            return false;
        }
    }
    if let Some(ref marker_name) = meta.generation_marker_name {
        let expected_marker = meta
            .original_path
            .file_name()
            .and_then(|n| n.to_str())
            .map(|n| format!(".{n}.avibe-generation"));
        if expected_marker.as_deref() != Some(marker_name.as_str()) {
            return false;
        }
    }
    true
}

#[cfg(windows)]
fn smoke_test_windows_trampoline(cmd_path: &Path) -> bool {
    use std::os::windows::process::CommandExt;
    use std::process::{Command, Stdio};

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    // Invoke `.cmd` directly via std::process::Command (Rust 1.77.2+ safely
    // wraps `.cmd`/`.bat` arguments even when the path contains spaces and
    // special characters like `(` `)` `&`).
    let mut cmd = Command::new(cmd_path);
    cmd.args(["version", "--json"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW);
    for (key, _) in std::env::vars_os() {
        let upper = key.to_string_lossy().to_ascii_uppercase();
        if upper.starts_with("PYTHON")
            || upper == "AVIBE_DESKTOP_SHELL"
            || upper == "AVIBE_DESKTOP_KEEP_UNRESPONSIVE_UI"
            || upper == "VIBE_CURRENT_EXECUTABLE"
        {
            cmd.env_remove(&key);
        }
    }
    let Ok(mut child) = cmd.spawn() else {
        return false;
    };
    let deadline = Instant::now() + WINDOWS_TRAMPOLINE_SMOKE_TIMEOUT;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success(),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return false;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return false;
            }
        }
    }
}

#[cfg(not(windows))]
fn smoke_test_windows_trampoline(_cmd_path: &Path) -> bool {
    true
}

/// Whether `backup_dir` contains a valid schema-v1 backup metadata record.
pub fn trampoline_backup_exists(backup_dir: &Path) -> bool {
    read_backup_metadata(backup_dir).is_some()
}

/// Resolves the original script launcher recorded in `backup_dir/backup.json`
/// (POSIX symlink target, absolute Windows/Unix generation path, or bare name).
pub fn read_backup_generation_launcher(
    backup_dir: &Path,
    generations_root: &Path,
    is_windows: bool,
) -> Option<PathBuf> {
    let meta = read_backup_metadata(backup_dir)?;
    match meta.kind {
        BackupLauncherKind::Symlink { target } if target.is_absolute() => Some(target),
        BackupLauncherKind::Symlink { target } => meta.original_path.parent().map(|p| p.join(target)),
        BackupLauncherKind::File { .. } => {
            let raw = meta
                .generation_marker_content
                .as_deref()?
                .trim_start_matches('\u{feff}')
                .trim();
            if raw.is_empty() {
                return None;
            }
            let exe = if is_windows { "vibe.exe" } else { "vibe" };
            let p = Path::new(raw);
            let win_abs =
                is_windows && raw.len() >= 3 && raw.as_bytes()[1] == b':' && matches!(raw.as_bytes()[2], b'\\' | b'/');
            if p.is_absolute() || win_abs {
                return Some(p.join("bin").join(exe));
            }
            (!raw.contains(['/', '\\']) && raw != "." && raw != "..")
                .then(|| generations_root.join(raw).join("bin").join(exe))
        }
    }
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
        let sha256 = Some(sha256_hex(&bytes));
        let mode = Some(sym_meta.permissions().mode());
        atomic_write_bytes(&backup_dir.join(BACKUP_BINARY_FILE), &bytes, false, mode)
            .map_err(|_| TrampolineError::BackupFailed)?;
        (BackupLauncherKind::File { mode, sha256 }, None)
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
        is_windows: false,
        kind,
        trampoline_sha256: Some(sha256_hex(trampoline_body.as_bytes())),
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

#[cfg(windows)]
pub fn backup_and_install_trampoline(
    launcher: &Path,
    pointer_path: &Path,
    backup_root: &Path,
) -> Result<PathBuf, TrampolineError> {
    backup_and_install_windows_trampoline_core(launcher, pointer_path, backup_root, smoke_test_windows_trampoline)
}

#[cfg(not(any(unix, windows)))]
pub fn backup_and_install_trampoline(
    _launcher: &Path,
    _pointer_path: &Path,
    _backup_root: &Path,
) -> Result<PathBuf, TrampolineError> {
    Err(TrampolineError::InstallFailed)
}

/// Windows implementation: reserves `<dir>\vibe.cmd` exclusively via
/// `create_new(true)` (never clobbering an existing sibling `.cmd`), smoke-
/// tests `vibe.cmd version --json` BEFORE removing `vibe.exe`, revalidates
/// BOTH `vibe.exe` and `vibe.cmd` immediately before the destructive delete so
/// a concurrent `install.ps1` activation cannot be deleted, then removes
/// `vibe.exe` and its stale generation marker.
#[cfg(any(windows, test))]
fn backup_and_install_windows_trampoline_core(
    launcher: &Path,
    pointer_path: &Path,
    backup_root: &Path,
    smoke_fn: impl FnOnce(&Path) -> bool,
) -> Result<PathBuf, TrampolineError> {
    check_windows_launcher_preconditions(launcher, true)?;
    let parent = launcher.parent().ok_or(TrampolineError::InstallFailed)?;
    let file_name = launcher
        .file_name()
        .and_then(|n| n.to_str())
        .ok_or(TrampolineError::InstallFailed)?;
    let installed_trampoline_path = windows_trampoline_sibling_path(launcher).ok_or(TrampolineError::InstallFailed)?;
    let sym_meta = fs::symlink_metadata(launcher).map_err(|_| TrampolineError::BackupFailed)?;
    let trampoline_body = render_windows_trampoline(pointer_path)?;
    let trampoline_sha256 = sha256_hex(trampoline_body.as_bytes());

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
        let original_sha256 = sha256_hex(&bytes);
        atomic_write_bytes(&backup_dir.join(BACKUP_BINARY_FILE), &bytes, false, None)
            .map_err(|_| TrampolineError::BackupFailed)?;
        BackupLauncherKind::File {
            mode: None,
            sha256: Some(original_sha256),
        }
    } else {
        return Err(TrampolineError::BackupFailed);
    };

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
        is_windows: true,
        kind,
        trampoline_sha256: Some(trampoline_sha256.clone()),
        generation_marker_name,
        generation_marker_content,
        backed_up_at: utc_now_rfc3339(),
    };
    let encoded_meta = serde_json::to_vec_pretty(&metadata).map_err(|_| TrampolineError::BackupFailed)?;
    atomic_write_bytes(&backup_dir.join(BACKUP_METADATA_FILE), &encoded_meta, true, None)
        .map_err(|_| TrampolineError::BackupFailed)?;

    // Exclusively publish complete `<dir>\vibe.cmd` atomically without
    // clobbering any sibling file or leaving a partial file on crash/power loss.
    write_bytes_atomic_noclobber(&installed_trampoline_path, trampoline_body.as_bytes(), None).map_err(|err| {
        if err.kind() == ErrorKind::AlreadyExists {
            TrampolineError::Collision
        } else {
            TrampolineError::InstallFailed
        }
    })?;

    if !smoke_fn(&installed_trampoline_path) {
        if trampoline_matches_backup(&installed_trampoline_path, Some(&trampoline_sha256)) {
            let _ = fs::remove_file(&installed_trampoline_path);
        }
        return Err(TrampolineError::SmokeTestFailed);
    }

    // Revalidate BOTH `vibe.exe` and `vibe.cmd` immediately before the
    // destructive delete so a concurrent `install.ps1` activation during the
    // smoke test can never have its replacement `vibe.exe` deleted.
    if !original_matches_backup(launcher, &metadata.kind)
        || !trampoline_matches_backup(&installed_trampoline_path, Some(&trampoline_sha256))
    {
        if trampoline_matches_backup(&installed_trampoline_path, Some(&trampoline_sha256)) {
            let _ = fs::remove_file(&installed_trampoline_path);
        }
        return Err(TrampolineError::InstallFailed);
    }

    if installed_trampoline_path != launcher && fs::remove_file(launcher).is_err() {
        if trampoline_matches_backup(&installed_trampoline_path, Some(&trampoline_sha256)) {
            let _ = fs::remove_file(&installed_trampoline_path);
        }
        return Err(TrampolineError::InstallFailed);
    }

    if let (Some(_), Some(expected_marker)) = (&metadata.generation_marker_name, &metadata.generation_marker_content) {
        if fs::read_to_string(&marker_path).ok().as_deref() == Some(expected_marker.as_str()) {
            let _ = fs::remove_file(&marker_path);
        }
    }

    Ok(backup_dir)
}

/// Reconciles the trampoline state during startup recovery when the bundled
/// Runtime is already running (`Presence::Mine`), closing the Windows crash
/// window between writing `vibe.cmd` and removing `vibe.exe`.
pub fn reconcile_installed_trampoline_on_mine_recovery(
    launcher: &Path,
    backup_dir: Option<&Path>,
    is_windows: bool,
) -> TrampolineRecoveryState {
    reconcile_installed_trampoline_on_mine_recovery_core(
        launcher,
        backup_dir,
        is_windows,
        smoke_test_windows_trampoline,
    )
}

fn reconcile_installed_trampoline_on_mine_recovery_core(
    launcher: &Path,
    backup_dir: Option<&Path>,
    is_windows: bool,
    smoke_fn: impl FnOnce(&Path) -> bool,
) -> TrampolineRecoveryState {
    let Some(installed_path) = installed_trampoline_path_for(launcher, is_windows) else {
        return TrampolineRecoveryState::Incomplete;
    };
    let meta = backup_dir.and_then(read_backup_metadata);

    if is_windows {
        let exe_exists = !matches!(fs::symlink_metadata(launcher), Err(e) if e.kind() == ErrorKind::NotFound);
        let cmd_exists = !matches!(fs::symlink_metadata(&installed_path), Err(e) if e.kind() == ErrorKind::NotFound);
        match (exe_exists, cmd_exists, meta) {
            (false, true, Some(meta))
                if windows_metadata_is_complete(&meta, Some(launcher))
                    && trampoline_matches_backup(&installed_path, meta.trampoline_sha256.as_deref()) =>
            {
                TrampolineRecoveryState::Installed
            }
            // Crashed between writing `vibe.cmd` and removing `vibe.exe`:
            // verify both match our backup, smoke-test `vibe.cmd`, revalidate
            // both IMMEDIATELY before deleting `vibe.exe`, then remove `vibe.exe`.
            (true, true, Some(meta))
                if windows_metadata_is_complete(&meta, Some(launcher))
                    && original_matches_backup(launcher, &meta.kind)
                    && trampoline_matches_backup(&installed_path, meta.trampoline_sha256.as_deref()) =>
            {
                if !smoke_fn(&installed_path) {
                    return TrampolineRecoveryState::Incomplete;
                }
                if !original_matches_backup(launcher, &meta.kind)
                    || !trampoline_matches_backup(&installed_path, meta.trampoline_sha256.as_deref())
                {
                    return TrampolineRecoveryState::Incomplete;
                }
                if fs::remove_file(launcher).is_err() {
                    return TrampolineRecoveryState::Incomplete;
                }
                if let (Some(parent), Some(marker_name), Some(expected_marker)) = (
                    launcher.parent(),
                    &meta.generation_marker_name,
                    &meta.generation_marker_content,
                ) {
                    let mp = parent.join(marker_name);
                    if fs::read_to_string(&mp).ok().as_deref() == Some(expected_marker.as_str()) {
                        let _ = fs::remove_file(&mp);
                    }
                }
                if !matches!(fs::symlink_metadata(launcher), Err(e) if e.kind() == ErrorKind::NotFound)
                    || !trampoline_matches_backup(&installed_path, meta.trampoline_sha256.as_deref())
                {
                    TrampolineRecoveryState::Incomplete
                } else {
                    TrampolineRecoveryState::Installed
                }
            }
            (true, false, _) if !is_desktop_trampoline(launcher) => TrampolineRecoveryState::NeedsInstall,
            _ => TrampolineRecoveryState::Incomplete,
        }
    } else if is_desktop_trampoline_file(&installed_path) {
        TrampolineRecoveryState::Installed
    } else if fs::symlink_metadata(launcher).is_ok() && !is_desktop_trampoline(launcher) {
        TrampolineRecoveryState::NeedsInstall
    } else {
        TrampolineRecoveryState::Incomplete
    }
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
            is_executable_file(&target_meta)
        }
        BackupLauncherKind::File { .. } => {
            let bin_path = backup_dir.join(BACKUP_BINARY_FILE);
            fs::symlink_metadata(&bin_path).is_ok_and(|m| m.is_file() && !m.file_type().is_symlink())
        }
    }
}

/// Restores the original script launcher (and optional generation marker) from
/// `backup_dir`, binding to `expected_launcher` when provided.
///
/// - On Windows (`installed_trampoline_path != original_path`): requires
///   complete backup metadata (hashes + exact sibling `vibe.cmd`), checks both
///   `vibe.exe` and `vibe.cmd` against `backup.json` before writing or deleting,
///   and creates restored `vibe.exe` without overwriting any concurrently
///   arrived file.
/// - On POSIX (`installed_trampoline_path == original_path`): NEVER overwrites
///   a repaired/reinstalled non-trampoline launcher; only replaces an intact
///   Desktop trampoline (matching `trampoline_sha256` when recorded) or an
///   absent destination.
pub fn restore_trampoline_from_backup(backup_dir: &Path) -> bool {
    restore_trampoline_from_backup_for_launcher(backup_dir, None)
}

pub fn restore_trampoline_from_backup_for_launcher(backup_dir: &Path, expected_launcher: Option<&Path>) -> bool {
    let Some(meta) = read_backup_metadata(backup_dir) else {
        return false;
    };
    if let Some(expected) = expected_launcher {
        if meta.original_path != expected {
            return false;
        }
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

    if meta.is_windows || meta.installed_trampoline_path != meta.original_path {
        if !windows_metadata_is_complete(&meta, expected_launcher) {
            return false;
        }
        let orig_exists =
            !matches!(fs::symlink_metadata(&meta.original_path), Err(e) if e.kind() == ErrorKind::NotFound);
        let cmd_exists =
            !matches!(fs::symlink_metadata(&meta.installed_trampoline_path), Err(e) if e.kind() == ErrorKind::NotFound);
        if orig_exists {
            if !original_matches_backup(&meta.original_path, &meta.kind) {
                return false;
            }
            if cmd_exists {
                if !trampoline_matches_backup(&meta.installed_trampoline_path, meta.trampoline_sha256.as_deref()) {
                    return false;
                }
                if fs::remove_file(&meta.installed_trampoline_path).is_err() {
                    return false;
                }
            }
            if let (Some(marker_name), Some(content)) = (&meta.generation_marker_name, &meta.generation_marker_content)
            {
                let _ = atomic_write_bytes(&parent.join(marker_name), content.as_bytes(), false, None);
            }
            return original_matches_backup(&meta.original_path, &meta.kind)
                && matches!(fs::symlink_metadata(&meta.installed_trampoline_path), Err(e) if e.kind() == ErrorKind::NotFound);
        }

        if !cmd_exists || !trampoline_matches_backup(&meta.installed_trampoline_path, meta.trampoline_sha256.as_deref())
        {
            return false;
        }
        // Publish restored `vibe.exe` to an ABSENT destination without
        // overwriting any concurrently arrived file (e.g. racing `install.ps1`).
        let restored = match &meta.kind {
            BackupLauncherKind::Symlink { target } => restore_windows_symlink_no_clobber(&meta.original_path, target),
            BackupLauncherKind::File { sha256, .. } => {
                let bin_path = backup_dir.join(BACKUP_BINARY_FILE);
                match fs::read(&bin_path) {
                    Ok(bytes) => {
                        let Some(expected) = sha256.as_deref() else {
                            return false;
                        };
                        if sha256_hex(&bytes) != expected {
                            return false;
                        }
                        write_bytes_atomic_noclobber(&meta.original_path, &bytes, None).is_ok()
                    }
                    Err(_) => false,
                }
            }
        };
        if !restored || !original_matches_backup(&meta.original_path, &meta.kind) {
            return false;
        }
        if let (Some(marker_name), Some(content)) = (&meta.generation_marker_name, &meta.generation_marker_content) {
            let _ = atomic_write_bytes(&parent.join(marker_name), content.as_bytes(), false, None);
        }
        if fs::remove_file(&meta.installed_trampoline_path).is_err() {
            return false;
        }
        return matches!(fs::symlink_metadata(&meta.installed_trampoline_path), Err(e) if e.kind() == ErrorKind::NotFound);
    }

    // POSIX in-place restore: NEVER overwrite a non-trampoline launcher (e.g. a
    // newer `install.sh` repair or upgrade). Only replace our own Desktop
    // trampoline (verifying hash when recorded) or an absent destination.
    let dest_exists = !matches!(fs::symlink_metadata(&meta.original_path), Err(e) if e.kind() == ErrorKind::NotFound);
    if dest_exists {
        if !is_desktop_trampoline_file(&meta.original_path) {
            return false;
        }
        if !trampoline_matches_backup(&meta.original_path, meta.trampoline_sha256.as_deref()) {
            return false;
        }
    }

    let restored = match &meta.kind {
        BackupLauncherKind::Symlink { target } => restore_symlink_atomic(&meta.original_path, target),
        BackupLauncherKind::File { mode, sha256 } => {
            let bin_path = backup_dir.join(BACKUP_BINARY_FILE);
            match fs::read(&bin_path) {
                Ok(bytes) => {
                    if let Some(expected) = sha256 {
                        if sha256_hex(&bytes) != *expected {
                            return false;
                        }
                    }
                    atomic_write_bytes(&meta.original_path, &bytes, false, *mode).is_ok()
                }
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

/// Stages complete `bytes` into a same-directory temporary file, syncs it to
/// disk, and publishes it to `dest` atomically ONLY IF `dest` does not exist
/// (`persist_noclobber`). Never leaves a zero-byte or partial file at `dest`
/// and never unlinks or clobbers a concurrently arrived file at `dest`.
pub(crate) fn write_bytes_atomic_noclobber(dest: &Path, bytes: &[u8], mode: Option<u32>) -> std::io::Result<()> {
    stage_bytes(dest, bytes, false, mode)?
        .persist_noclobber(dest)
        .map_err(|err| err.error)?;
    Ok(())
}

fn stage_bytes(
    dest: &Path,
    bytes: &[u8],
    append_newline: bool,
    unix_mode: Option<u32>,
) -> std::io::Result<NamedTempFile> {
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
    Ok(temp)
}

#[cfg(windows)]
fn restore_windows_symlink_no_clobber(dest: &Path, target: &Path) -> bool {
    if std::os::windows::fs::symlink_file(target, dest).is_err() {
        return false;
    }
    fs::symlink_metadata(dest)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
        && fs::read_link(dest).ok().as_deref() == Some(target)
}

#[cfg(not(windows))]
fn restore_windows_symlink_no_clobber(_dest: &Path, _target: &Path) -> bool {
    false
}

/// Reconciles Desktop-owned terminal trampolines and `current-runtime.json`
/// BEFORE Desktop's private Runtime trees are deleted on uninstall.
///
/// - For each home recorded in `<app_local_data_dir>/desktop-migration.json`
///   whose installed trampoline is still a regular Desktop trampoline file:
///   - Restores the original script launcher from backup if its backup target
///     still exists and is executable.
///   - If the backup cannot be restored, keeps the trampoline in place so `vibe`
///     prints explicit repair-or-reinstall guidance instead of disappearing.
/// - Retires `current-runtime.json` (only if it is a regular, non-symlink file).
/// - Never touches a non-trampoline launcher (e.g., if the user reinstalled via `install.sh` / `install.ps1`).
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
                    let Some(installed_trampoline) = installed_trampoline_path_for(orig_launcher, cfg!(windows)) else {
                        continue;
                    };
                    if !is_desktop_trampoline_file(&installed_trampoline) {
                        continue;
                    }
                    if let Some(backup_dir) = record.launcher_backup_path.as_deref() {
                        let _ = restore_trampoline_from_backup_for_launcher(backup_dir, Some(orig_launcher));
                    }
                }
            }
        }
    }

    let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
    #[cfg(any(target_os = "macos", windows))]
    let _guard = pointer_write_lock()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    #[cfg(any(target_os = "macos", windows))]
    crate::terminal::remove(&pointer_path);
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

#[cfg(windows)]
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
    if std::os::windows::fs::symlink_file(target, &tmp).is_err() {
        return false;
    }
    if fs::rename(&tmp, dest).is_err() {
        let _ = fs::remove_file(&tmp);
        return false;
    }
    fs::symlink_metadata(dest)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
        && fs::read_link(dest).ok().as_deref() == Some(target)
}

#[cfg(not(any(unix, windows)))]
fn restore_symlink_atomic(_dest: &Path, _target: &Path) -> bool {
    false
}

pub fn atomic_write_bytes(
    dest: &Path,
    bytes: &[u8],
    append_newline: bool,
    unix_mode: Option<u32>,
) -> Result<(), std::io::Error> {
    stage_bytes(dest, bytes, append_newline, unix_mode)?
        .persist(dest)
        .map_err(|err| err.error)?;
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

    #[test]
    fn windows_trampoline_refuses_existing_sibling_cmd_without_clobbering() {
        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);

        let stable_dir = root.path().join("win-bin");
        fs::create_dir_all(&stable_dir).unwrap();
        let vibe_exe = stable_dir.join("vibe.exe");
        let vibe_cmd = stable_dir.join("vibe.cmd");
        fs::write(&vibe_exe, b"MZ-original-vibe-exe").unwrap();
        fs::write(&vibe_cmd, b"@echo off\r\necho user-custom-cmd\r\n").unwrap();

        assert!(has_windows_trampoline_collision(&vibe_exe));
        assert_eq!(
            check_windows_launcher_preconditions(&vibe_exe, true),
            Err(TrampolineError::Collision)
        );
        assert_eq!(
            backup_and_install_windows_trampoline_core(&vibe_exe, &pointer_path, &backup_root, |_| true),
            Err(TrampolineError::Collision)
        );
        assert_eq!(fs::read(&vibe_cmd).unwrap(), b"@echo off\r\necho user-custom-cmd\r\n");
        assert_eq!(fs::read(&vibe_exe).unwrap(), b"MZ-original-vibe-exe");
    }

    #[test]
    fn windows_trampoline_backup_install_rollback_crash_window_and_repair_install_safety() {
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

        let backup_dir = backup_and_install_windows_trampoline_core(&vibe_exe, &pointer_path, &backup_root, |_| true)
            .expect("install windows trampoline");
        assert!(!vibe_exe.exists(), "vibe.exe must be removed on Windows install");
        assert!(is_desktop_trampoline_file(&vibe_cmd));
        assert!(!gen_marker.exists());

        // Post-crash repair install placing a NEWER vibe.exe while stale vibe.cmd remains:
        // restore MUST refuse rather than overwriting the newer vibe.exe with the old backup!
        fs::write(&vibe_exe, b"MZ-newer-repaired-vibe-exe").unwrap();
        assert!(
            !restore_trampoline_from_backup_for_launcher(&backup_dir, Some(&vibe_exe)),
            "must refuse to clobber a newer repaired vibe.exe"
        );
        assert_eq!(fs::read(&vibe_exe).unwrap(), b"MZ-newer-repaired-vibe-exe");

        // Crash window between writing vibe.cmd and removing ORIGINAL vibe.exe:
        // Mine recovery closes the window by removing vibe.exe!
        fs::write(&vibe_exe, b"MZ-original-vibe-exe").unwrap();
        assert_eq!(
            reconcile_installed_trampoline_on_mine_recovery_core(&vibe_exe, Some(&backup_dir), true, |_| true),
            TrampolineRecoveryState::Installed
        );
        assert!(
            !vibe_exe.exists(),
            "Mine recovery must close the vibe.cmd+vibe.exe crash window"
        );
        assert!(is_desktop_trampoline_file(&vibe_cmd));

        // Normal rollback restores vibe.exe bytes + marker and removes vibe.cmd!
        assert!(restore_trampoline_from_backup_for_launcher(
            &backup_dir,
            Some(&vibe_exe)
        ));
        assert_eq!(fs::read(&vibe_exe).unwrap(), b"MZ-original-vibe-exe");
        assert_eq!(fs::read_to_string(&gen_marker).unwrap(), "C:\\gen\n");
        assert!(
            !vibe_cmd.exists(),
            "rollback must remove vibe.cmd after vibe.exe returns"
        );

        // Concurrent replacement during smoke test: must NOT unlink the newly activated vibe.exe!
        let vibe_exe_for_race = vibe_exe.clone();
        let race_res =
            backup_and_install_windows_trampoline_core(&vibe_exe, &pointer_path, &backup_root, move |_cmd_path| {
                fs::write(&vibe_exe_for_race, b"MZ-concurrent-install-ps1").unwrap();
                true
            });
        assert_eq!(race_res, Err(TrampolineError::InstallFailed));
        assert_eq!(
            fs::read(&vibe_exe).unwrap(),
            b"MZ-concurrent-install-ps1",
            "concurrently activated vibe.exe must NEVER be unlinked"
        );
        assert!(
            !vibe_cmd.exists(),
            "transient vibe.cmd must be cleaned up when post-smoke revalidation fails"
        );

        // Hashless Windows backup metadata must be refused (SL2).
        let meta_path = backup_dir.join(BACKUP_METADATA_FILE);
        let mut raw_meta: serde_json::Value = serde_json::from_slice(&fs::read(&meta_path).unwrap()).unwrap();
        raw_meta.as_object_mut().unwrap().remove("trampoline_sha256");
        fs::write(&meta_path, serde_json::to_vec_pretty(&raw_meta).unwrap()).unwrap();
        assert!(!restore_trampoline_from_backup_for_launcher(
            &backup_dir,
            Some(&vibe_exe)
        ));
    }

    #[test]
    fn write_bytes_atomic_noclobber_publishes_complete_bytes_and_refuses_occupied_dest() {
        let root = tempfile::tempdir().unwrap();
        let dest = root.path().join("vibe.exe");

        // Fresh destination receives complete bytes atomically.
        write_bytes_atomic_noclobber(&dest, b"MZ-complete-payload", None).expect("publish to absent dest");
        assert_eq!(fs::read(&dest).unwrap(), b"MZ-complete-payload");

        // Occupied destination fails with AlreadyExists and leaves existing bytes untouched.
        let err = write_bytes_atomic_noclobber(&dest, b"MZ-must-not-clobber", None).unwrap_err();
        assert_eq!(err.kind(), ErrorKind::AlreadyExists);
        assert_eq!(fs::read(&dest).unwrap(), b"MZ-complete-payload");
    }

    #[cfg(unix)]
    #[test]
    fn posix_restore_refuses_to_overwrite_repaired_non_trampoline_launcher() {
        use std::os::unix::fs::PermissionsExt;

        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);

        let old_target = root.path().join("gen-old").join("vibe");
        let new_target = root.path().join("gen-new").join("vibe");
        fs::create_dir_all(old_target.parent().unwrap()).unwrap();
        fs::create_dir_all(new_target.parent().unwrap()).unwrap();
        fs::write(&old_target, "#!/bin/sh\necho old\n").unwrap();
        fs::write(&new_target, "#!/bin/sh\necho new\n").unwrap();
        fs::set_permissions(&old_target, fs::Permissions::from_mode(0o755)).unwrap();
        fs::set_permissions(&new_target, fs::Permissions::from_mode(0o755)).unwrap();

        let stable = root.path().join("bin").join("vibe");
        fs::create_dir_all(stable.parent().unwrap()).unwrap();
        std::os::unix::fs::symlink(&old_target, &stable).unwrap();

        let backup_dir = backup_and_install_trampoline(&stable, &pointer_path, &backup_root).unwrap();
        assert!(is_desktop_trampoline_file(&stable));

        // User repairs/upgrades CLI via install.sh -> replaces trampoline with symlink to new_target!
        fs::remove_file(&stable).unwrap();
        std::os::unix::fs::symlink(&new_target, &stable).unwrap();

        assert!(
            !restore_trampoline_from_backup_for_launcher(&backup_dir, Some(&stable)),
            "POSIX restore must NEVER overwrite a repaired non-trampoline launcher"
        );
        assert_eq!(fs::read_link(&stable).unwrap(), new_target);
    }

    #[test]
    fn windows_trampoline_uses_localappdata_pure_ascii_for_non_ascii_profile() {
        let local_app_data = PathBuf::from(r"C:\Users\张三\AppData\Local");
        let pointer_path = PathBuf::from(r"C:\Users\张三\AppData\Local\bot.avibe.desktop\current-runtime.json");
        let rendered = render_windows_trampoline_with_local_app_data(&pointer_path, Some(&local_app_data))
            .expect("render pure-ASCII trampoline");
        assert!(
            rendered.is_ascii(),
            "trampoline under non-ASCII LOCALAPPDATA must remain pure ASCII: {rendered}"
        );
        assert!(rendered.contains(r#"set "AVIBE_APP_DATA=%LOCALAPPDATA%\bot.avibe.desktop""#));
        assert!(rendered.contains("PYTHONWARNINGS="));
    }

    #[cfg(windows)]
    #[test]
    fn windows_trampoline_executes_with_spaces_parens_and_non_ascii_profile_on_real_cmd_exe() {
        use std::process::Command;

        let root = tempfile::tempdir().unwrap();
        let fake_local_app_data = root.path().join("Users").join("张三 (Local)");
        let app_dir = fake_local_app_data.join("bot.avibe.desktop");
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

        let fake_py = py_dir.join("python.cmd");
        fs::write(
            &fake_py,
            "@echo off\r\n\
echo MANAGED=%AVIBE_DESKTOP_MANAGED_RUNTIME%\r\n\
echo SHELL=%AVIBE_DESKTOP_SHELL%\r\n\
echo ID=%AVIBE_DESKTOP_RUNTIME_ID%\r\n\
echo ROOT=%AVIBE_DESKTOP_RUNTIME_ROOT%\r\n\
echo PYPATH=%PYTHONPATH%\r\n\
echo PYWARN=%PYTHONWARNINGS%\r\n\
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
        let vibe_cmd = stable_dir.join("vibe.cmd");
        let rendered =
            render_windows_trampoline_with_local_app_data(&pointer_path, Some(&fake_local_app_data)).expect("render");
        assert!(rendered.is_ascii());
        fs::write(&vibe_cmd, rendered).unwrap();

        let out = Command::new("cmd")
            .args(["/D", "/C", vibe_cmd.to_str().unwrap(), "status", "--json"])
            .env("LOCALAPPDATA", &fake_local_app_data)
            .env("PYTHONPATH", "C:\\bad\\py")
            .env("PYTHONWARNINGS", "default")
            .env("AVIBE_DESKTOP_SHELL", "1")
            .output()
            .expect("run vibe.cmd");
        assert!(out.status.success(), "stderr={}", String::from_utf8_lossy(&out.stderr));
        let stdout = String::from_utf8_lossy(&out.stdout);
        assert!(stdout.contains("MANAGED=1"), "{stdout}");
        assert!(stdout.contains(&format!("ID={}", sample_runtime_id())), "{stdout}");
        assert!(
            stdout.contains("PYPATH=\r\n") || stdout.contains("PYPATH=\n"),
            "{stdout}"
        );
        assert!(
            stdout.contains("PYWARN=\r\n") || stdout.contains("PYWARN=\n"),
            "{stdout}"
        );
        assert!(stdout.contains("ARGS=-I -B -m vibe status --json"), "{stdout}");

        // Behavioral negative check 1: relative-path traversal (`..`) in pointer is rejected.
        let mut traversal_ptr = pointer.clone();
        traversal_ptr.python_rel = Some(r"..\escape\python.cmd".to_owned());
        write_current_runtime_pointer(&pointer_path, &traversal_ptr).unwrap();
        let bad_rel = Command::new(&vibe_cmd)
            .args(["version", "--json"])
            .env("LOCALAPPDATA", &fake_local_app_data)
            .output()
            .expect("run traversal vibe.cmd");
        assert!(
            !bad_rel.status.success(),
            "trampoline must reject '..' in relative pointer field"
        );

        // Behavioral negative check 2: python outside runtime_root (without *_rel) is rejected.
        let outside_py = root.path().join("outside.cmd");
        fs::write(&outside_py, "@echo off\r\necho ESCAPED\r\n").unwrap();
        let escaped_json = serde_json::json!({
            "schema_version": CURRENT_RUNTIME_POINTER_SCHEMA_VERSION,
            "runtime_version": "3.2.15",
            "runtime_id": sample_runtime_id(),
            "runtime_root": rt_root,
            "python": outside_py,
            "node": rt_root.join("tools").join("bin").join("node.exe"),
            "npm_cli": rt_root.join("tools").join("npm").join("bin").join("npm-cli.js"),
            "backends_root": app_dir.join("backends"),
            "updated_at": "2026-12-21T00:00:00Z",
        });
        fs::write(&pointer_path, serde_json::to_vec_pretty(&escaped_json).unwrap()).unwrap();
        let bad_root = Command::new(&vibe_cmd)
            .args(["version", "--json"])
            .env("LOCALAPPDATA", &fake_local_app_data)
            .output()
            .expect("run outside-root vibe.cmd");
        assert!(
            !bad_root.status.success(),
            "trampoline must reject python outside runtime_root"
        );
    }

    #[cfg(windows)]
    #[test]
    fn windows_symlink_launcher_reversibility_and_atomic_restore() {
        let root = tempfile::tempdir().unwrap();
        let app_dir = root.path().join("bot.avibe.desktop");
        let pointer_path = app_dir.join(CURRENT_RUNTIME_POINTER_FILE_NAME);
        let backup_root = app_dir.join(LAUNCHER_BACKUPS_DIR_NAME);

        let gen_target = root.path().join("gen-bin").join("vibe.exe");
        fs::create_dir_all(gen_target.parent().unwrap()).unwrap();
        fs::write(&gen_target, b"MZ-gen-vibe-exe").unwrap();

        let stable_dir = root.path().join("win-bin");
        fs::create_dir_all(&stable_dir).unwrap();
        let vibe_exe = stable_dir.join("vibe.exe");
        let vibe_cmd = stable_dir.join("vibe.cmd");

        if std::os::windows::fs::symlink_file(&gen_target, &vibe_exe).is_err() {
            return;
        }
        assert!(check_windows_launcher_preconditions(&vibe_exe, true).is_ok());
        let backup_dir = backup_and_install_windows_trampoline_core(&vibe_exe, &pointer_path, &backup_root, |_| true)
            .expect("backup and install over Windows symlink");
        assert!(!vibe_exe.exists());
        assert!(is_desktop_trampoline_file(&vibe_cmd));

        assert!(restore_trampoline_from_backup_for_launcher(
            &backup_dir,
            Some(&vibe_exe)
        ));
        assert!(fs::symlink_metadata(&vibe_exe).unwrap().file_type().is_symlink());
        assert_eq!(fs::read_link(&vibe_exe).unwrap(), gen_target);
        assert!(!vibe_cmd.exists());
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
            runtime_root_rel: None,
            python_rel: None,
            node_rel: None,
            npm_cli_rel: None,
            backends_root_rel: None,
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
