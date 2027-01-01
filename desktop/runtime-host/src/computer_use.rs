//! Desktop-owned state and lifecycle rules for macOS computer use.
//!
//! The Tauri shell supplies native permission checks, HTTP probing, and child
//! processes. This module owns the durable `computer-use.json` shape and the
//! transition rules so tests can exercise them without a window server or TCC.

use std::collections::VecDeque;
#[cfg(not(windows))]
use std::fs::OpenOptions;
use std::fs::{self, File};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use serde::{Deserialize, Serialize};

pub const COMPUTER_USE_SCHEMA_VERSION: u32 = 1;
pub const COMPUTER_USE_STATE_FILE: &str = "computer-use.json";
pub const COMPUTER_USE_LOCK_FILE: &str = "computer-use.lock";
pub const COMPUTER_USE_SOCKET_FILE: &str = "cua-driver.sock";
pub const COMPUTER_USE_DRIVER_VERSION: &str = "0.31.0";
pub const COMPUTER_USE_TOOL_SNAPSHOT_SHA256: &str = "e38623596a52f7caf03fc4ec173897af2a336e2baed762dbd0a8c265cc21b3e4";
pub const COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256: &str =
    "06d543552434ea8791790aca4cdacc4e9d6d63af976621006c4d8ea6a242c6d7";
pub const COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256: &[&str] = &[
    COMPUTER_USE_TOOL_SNAPSHOT_SHA256,
    COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
    COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256,
    COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256,
    "ea6792faad8df794862b89393f62608912cced1f39a3aa851432106cd8f352f6",
    "3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97",
    "45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456",
    "d46448a2f8a03c7be23d52c8089f5a86b3abb61add102b950170d89cc238a944",
    "f446154884a6ac3e3126c1d6ca4a886c8d1caea7f41449124a9ad5ca47e9c7fe",
    "1614e37e369df122b2bb74be4d1c790f304c9325d3b57b301deb62f8c11e8fd6",
    "37b99238c5f59a64ddece25467aa51148ac6267baa928cbb5d3404196d9d4c71",
    "0af1e40dbf8d48303c25d969fa54b54ccff5d0c36f2f7966b4f04964c13e5ba0",
    "edf496838092b2fa21807724b30308c4e9a90a404c9a9b7783a299b71e427144",
];
/// The capability marker a Runtime emits when it approves the current pair.
pub const COMPUTER_USE_TOOL_PROFILE_MARKER: &str = "session-display-v1";
pub const COMPUTER_USE_DESKTOP_PROFILE_MARKER: &str = "mac-desktop-control-v2";
pub const COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256: &str =
    "45fa1c254091cfd36177949461292457e20e10b67bd4606b810c979093c27fe8";
pub const COMPUTER_USE_FILE_PICKER_PROFILE_MARKER: &str = "mac-file-picker-v1";
pub const COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256: &str = "8defec3b083a88d626ca322989cee6d9e762967a376cc4a4bbf195eae144b3fd";
pub const COMPUTER_USE_WINDOWS_DESKTOP_PROFILE_MARKER: &str = "win-desktop-control-v1";
pub const COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256: &str =
    "692c31dc71f6763b88085f4f7ffbc94d10f729ce21874536732f455d8bbb53de";
pub const VERSION_MAPPED_REASON: &str = "version_mapped";
pub const VERSION_UNMAPPED_REASON: &str = "version_unmapped";
pub const VERSION_UNAVAILABLE_REASON: &str = "version_unavailable";

/// A named, Desktop-owned policy+snapshot pair. Paths and digests never come
/// from a capability response or a previous shell's persisted record.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum ToolProfile {
    #[default]
    Legacy,
    /// macOS only: the pair published 3.2.12rc1..=rc9 approve.
    MenuV1,
    SessionDisplayV1,
    MacDesktopControlV2,
    MacFilePickerV1,
    WindowsDesktopControlV1,
}

impl ToolProfile {
    /// Packaged location: current files as named, older pairs in a subdirectory.
    pub fn asset_path(self, current: &Path) -> PathBuf {
        let nested = |directory: &str| {
            current
                .with_file_name(directory)
                .join(current.file_name().unwrap_or_default())
        };
        match self {
            Self::Legacy => nested("legacy"),
            Self::MenuV1 => nested("menu"),
            Self::SessionDisplayV1 => current.to_owned(),
            Self::MacDesktopControlV2 | Self::WindowsDesktopControlV1 => nested("desktop-control"),
            Self::MacFilePickerV1 => nested("file-picker"),
        }
    }

    /// `None`: this platform never ships the profile.
    pub fn policy_sha256(self, windows: bool) -> Option<&'static str> {
        match (self, windows) {
            (Self::Legacy, _) => Some("8960af7f5151efdbf214ab154e47c5231b9683d2f9b9b5c9c6612df1f24e347b"),
            (Self::MenuV1, false) => Some("0e11b194cf279d08921d4c4802aa31b62a047538e4dc2d370015cc521b9508f6"),
            (Self::MenuV1, true) => None,
            (Self::SessionDisplayV1, false) => Some("3983ba757395b56960899df97e8703d668f7087301200139ad6bc278bd96874d"),
            (Self::SessionDisplayV1, true) => Some("da442e8f1800eec2bba69b8177a1ababe28ba4ff57a008651911ae08c2255418"),
            (Self::WindowsDesktopControlV1, true) => {
                Some("113a1996592166b82a0a99c7fde5a38d8373784a5a4e81fec8beea828ad51fb6")
            }
            (Self::MacDesktopControlV2, false) => {
                Some("025110cca558ce476e9a812c65e50e48d9d02f6b227988536cb39f3f5f0f92a9")
            }
            (Self::MacFilePickerV1, false) => {
                Some("a81c68908404339517e0158c296cd37b5c51585b4af5a93054f0987baa62aea2")
            }
            (Self::MacDesktopControlV2 | Self::MacFilePickerV1, true)
            | (Self::WindowsDesktopControlV1, false) => None,
        }
    }

    /// `None`: this platform never ships the profile.
    pub fn snapshot_sha256(self, windows: bool) -> Option<&'static str> {
        match (self, windows) {
            (Self::Legacy, false) => Some("45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456"),
            (Self::Legacy, true) => Some("20bfe2c6c205c22e35465706736704f5f8effbab88a1e79357646f556d9a5cad"),
            (Self::MenuV1, false) => Some("3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97"),
            (Self::MenuV1, true) => None,
            // Frozen with the `session-display-v1` marker, independent of the
            // moving current constants.
            (Self::SessionDisplayV1, false) => Some("e38623596a52f7caf03fc4ec173897af2a336e2baed762dbd0a8c265cc21b3e4"),
            (Self::SessionDisplayV1, true) => Some("06d543552434ea8791790aca4cdacc4e9d6d63af976621006c4d8ea6a242c6d7"),
            (Self::WindowsDesktopControlV1, true) => Some(COMPUTER_USE_WINDOWS_DESKTOP_SNAPSHOT_SHA256),
            (Self::MacDesktopControlV2, false) => Some(COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256),
            (Self::MacFilePickerV1, false) => Some(COMPUTER_USE_FILE_PICKER_SNAPSHOT_SHA256),
            (Self::MacDesktopControlV2 | Self::MacFilePickerV1, true)
            | (Self::WindowsDesktopControlV1, false) => None,
        }
    }

    pub fn assets_valid(self, policy: &Path, snapshot: &Path, windows: bool) -> bool {
        fn matches(path: &Path, expected: Option<&str>) -> bool {
            use sha2::{Digest, Sha256};
            let Some(expected) = expected else { return false };
            let Ok(file) = File::open(path) else { return false };
            let mut hash = Sha256::new();
            crate::hashing::update_from_reader(&mut hash, file).is_ok()
                && crate::hashing::lower_hex(&hash.finalize()) == expected
        }
        matches(policy, self.policy_sha256(windows)) && matches(snapshot, self.snapshot_sha256(windows))
    }

    /// The pair for an eligible macOS Runtime without the exact marker, from
    /// its `/api/version` `current` (`None`: unreadable). Only published
    /// versions map; everything else stays on Legacy. Returns the diagnostic
    /// reason with the profile.
    pub fn for_unmarked_macos_version(current: Option<&str>) -> (Self, &'static str) {
        let Some(current) = current else {
            return (Self::Legacy, VERSION_UNAVAILABLE_REASON);
        };
        if MENU_V1_RELEASES.contains(&current) {
            return (Self::MenuV1, VERSION_MAPPED_REASON);
        }
        match parse_release_version(current) {
            Some((release, _)) if release < (3, 2, 12) => (Self::Legacy, VERSION_MAPPED_REASON),
            _ => (Self::Legacy, VERSION_UNMAPPED_REASON),
        }
    }
}

/// Published releases that approve the menu pair (3fe24ebf and 45e30d82) and
/// advertise no tool profile, each read from that release's own
/// `sources.json` and `core/computer_use.py`. Exact strings only: add a
/// release after reading its manifest, never by range.
const MENU_V1_RELEASES: &[&str] = &[
    "3.2.12rc1",
    "3.2.12rc2",
    "3.2.12rc3",
    "3.2.12rc4",
    "3.2.12rc5",
    "3.2.12rc6",
    "3.2.12rc7",
    "3.2.12rc8",
    "3.2.12rc9",
    "3.2.12rc10",
    "3.2.12rc11",
    "3.2.12rc12",
    "3.2.12rc13",
    "3.2.12rc14",
    "3.2.12rc15",
    "3.2.12",
    "3.2.13rc1",
    "3.2.13rc2",
    "3.2.13rc3",
    "3.2.13rc4",
    "3.2.13rc5",
    "3.2.13rc6",
    "3.2.13rc7",
    "3.2.13rc8",
];

/// Exactly `^(\d+)\.(\d+)\.(\d+)(?:rc(\d+))?$`; anything else is `None`.
fn parse_release_version(value: &str) -> Option<((u64, u64, u64), Option<u64>)> {
    fn number(text: &str) -> Option<u64> {
        if text.is_empty() || !text.bytes().all(|byte| byte.is_ascii_digit()) {
            return None;
        }
        text.parse().ok()
    }
    let (release, candidate) = match value.split_once("rc") {
        Some((release, candidate)) => (release, Some(number(candidate)?)),
        None => (value, None),
    };
    let mut parts = release.split('.');
    let version = (number(parts.next()?)?, number(parts.next()?)?, number(parts.next()?)?);
    parts.next().is_none().then_some((version, candidate))
}

pub const RUNTIME_TOO_OLD_REASON: &str = "runtime_too_old";
pub const RUNTIME_UNAVAILABLE_REASON: &str = "runtime_unavailable";
pub const FAILURE_LIMIT: usize = 3;
pub const FAILURE_WINDOW: Duration = Duration::from_secs(5 * 60);
const ERROR_RECOVERY_LIMIT: u8 = 3;
const ERROR_RECOVERY_BACKOFF: [Duration; 2] = [Duration::from_secs(30), Duration::from_secs(120)];

static TEMP_FILE_SEQUENCE: AtomicU64 = AtomicU64::new(0);

fn is_windows_named_pipe(path: &Path) -> bool {
    let value = path.to_string_lossy();
    let prefix = r#"\\.\pipe\"#;
    let Some(name) = value
        .get(..prefix.len())
        .filter(|head| head.eq_ignore_ascii_case(prefix))
        .and_then(|_| value.get(prefix.len()..))
    else {
        return false;
    };
    !name.is_empty() && value.len() <= 256 && !name.chars().any(|character| matches!(character, '\\' | '/' | '\0'))
}

fn is_endpoint_path(path: &Path) -> bool {
    let value = path.to_string_lossy();
    if value
        .get(..9)
        .is_some_and(|prefix| prefix.eq_ignore_ascii_case(r#"\\.\pipe\"#))
    {
        is_windows_named_pipe(path)
    } else {
        path.is_absolute()
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ComputerUsePhase {
    Off,
    NeedsPermission,
    Starting,
    Ready,
    Error,
    Stopped,
    NeedsRuntime,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ToolSnapshot {
    pub path: PathBuf,
    pub sha256: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ComputerUseRecord {
    pub schema_version: u32,
    pub enabled: bool,
    pub state: ComputerUsePhase,
    pub reason: Option<String>,
    pub shell_pid: u32,
    pub instance_id: String,
    pub generation: u64,
    pub driver_version: String,
    pub tool_snapshot: ToolSnapshot,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub socket_path: Option<PathBuf>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub proxy_executable: Option<PathBuf>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub host_bundle_id: Option<String>,
}

impl ComputerUseRecord {
    pub fn validate(&self) -> Result<(), String> {
        if self.schema_version != COMPUTER_USE_SCHEMA_VERSION {
            return Err(format!("unsupported schema_version: {}", self.schema_version));
        }
        if self.shell_pid == 0 {
            return Err("shell_pid must be positive".to_owned());
        }
        if self.instance_id.trim().is_empty() {
            return Err("instance_id must be non-empty".to_owned());
        }
        if self.driver_version.trim().is_empty() {
            return Err("driver_version must be non-empty".to_owned());
        }
        if !self.tool_snapshot.path.is_absolute() {
            return Err("tool_snapshot.path must be absolute".to_owned());
        }
        if self.tool_snapshot.sha256.len() != 64
            || !self.tool_snapshot.sha256.bytes().all(|byte| byte.is_ascii_hexdigit())
        {
            return Err("tool_snapshot.sha256 must be a SHA-256 hex digest".to_owned());
        }
        if self.state == ComputerUsePhase::Ready {
            let required_endpoint = |value: &Option<PathBuf>, name: &str| -> Result<(), String> {
                if value.as_ref().is_some_and(|path| is_endpoint_path(path)) {
                    Ok(())
                } else {
                    Err(format!(
                        "{name} must be an absolute path or Windows named pipe in ready state"
                    ))
                }
            };
            let required_path = |value: &Option<PathBuf>, name: &str| -> Result<(), String> {
                if value.as_ref().is_some_and(|path| path.is_absolute()) {
                    Ok(())
                } else {
                    Err(format!("{name} must be an absolute path in ready state"))
                }
            };
            required_endpoint(&self.socket_path, "socket_path")?;
            required_path(&self.proxy_executable, "proxy_executable")?;
            if self.host_bundle_id.as_deref().is_none_or(str::is_empty) {
                return Err("host_bundle_id must be non-empty in ready state".to_owned());
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum StoredComputerUseState {
    Missing,
    Current(Box<ComputerUseRecord>),
    Invalid(String),
}

#[derive(Clone, Debug)]
pub struct ComputerUseStateStore {
    path: PathBuf,
}

impl ComputerUseStateStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn read(&self) -> StoredComputerUseState {
        #[cfg(not(windows))]
        let contents = fs::read(&self.path);
        #[cfg(windows)]
        let contents = crate::computer_use_windows::read_private_file(&self.path);
        let bytes = match contents {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return StoredComputerUseState::Missing;
            }
            Err(error) => {
                return StoredComputerUseState::Invalid(format!("state file is unreadable: {error}"));
            }
        };
        let record = match serde_json::from_slice::<ComputerUseRecord>(&bytes) {
            Ok(record) => record,
            Err(error) => {
                return StoredComputerUseState::Invalid(format!("state file is malformed: {error}"));
            }
        };
        match record.validate() {
            Ok(()) => StoredComputerUseState::Current(Box::new(record)),
            Err(error) => StoredComputerUseState::Invalid(error),
        }
    }

    pub fn write(&self, record: &ComputerUseRecord) -> io::Result<()> {
        record
            .validate()
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidInput, error))?;
        let parent = self
            .path
            .parent()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "state path has no parent"))?;
        fs::create_dir_all(parent)?;
        let suffix = TEMP_FILE_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let temporary = parent.join(format!(
            ".{COMPUTER_USE_STATE_FILE}.{}.{}.tmp",
            std::process::id(),
            suffix
        ));
        #[cfg(not(windows))]
        let mut file = OpenOptions::new().create_new(true).write(true).open(&temporary)?;
        #[cfg(windows)]
        let mut file = crate::computer_use_windows::open_private_file(&temporary, true)?;
        let mut payload = serde_json::to_vec(record).map_err(io::Error::other)?;
        payload.push(b'\n');
        if let Err(error) = (|| {
            file.write_all(&payload)?;
            file.sync_all()?;
            #[cfg(windows)]
            let result = crate::computer_use_windows::publish_private_file(&file, &self.path);
            drop(file);
            #[cfg(not(windows))]
            let result = fs::rename(&temporary, &self.path);
            result
        })() {
            let _ = fs::remove_file(&temporary);
            return Err(error);
        }
        Ok(())
    }
}

/// The shell holds this file lock for its whole lifetime.
///
/// `std::fs::File` maps this operation to `flock` on Unix and `LockFileEx` on
/// Windows. The Runtime host and Python reader use the matching OS lock
/// semantics; the lock is released by the OS when the shell process exits.
pub struct ComputerUseShellLock {
    _file: File,
}

impl ComputerUseShellLock {
    pub fn acquire(path: &Path) -> io::Result<Self> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        #[cfg(not(windows))]
        let file = OpenOptions::new()
            .create(true)
            .truncate(false)
            .read(true)
            .write(true)
            .open(path)?;
        #[cfg(windows)]
        let file = crate::computer_use_windows::open_private_file(path, false)?;
        file.try_lock()?;
        Ok(Self { _file: file })
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum RuntimeSupport {
    Unknown,
    Supported,
    Unsupported,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum CapabilityVerdict {
    /// Eligible with no exact marker (Legacy unless a macOS version maps).
    Supported,
    /// Eligible unmarked macOS Runtime whose version maps to MenuV1.
    SupportedMenuV1,
    SupportedSessionDisplayV1,
    SupportedMacDesktopControlV2,
    SupportedMacFilePickerV1,
    SupportedWindowsDesktopControlV1,
    Unsupported,
    Transient,
}

impl CapabilityVerdict {
    /// Only call this after verifying support for the platform's schema.
    pub fn supported_profile(marker: Option<&str>) -> Self {
        match marker {
            Some(COMPUTER_USE_TOOL_PROFILE_MARKER) => Self::SupportedSessionDisplayV1,
            _ => Self::Supported,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct CapabilityProbe {
    pub controller_id: Option<String>,
    pub verdict: CapabilityVerdict,
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct CapabilityCache {
    controller_id: Option<String>,
    verdict: Option<CapabilityVerdict>,
}

impl CapabilityCache {
    pub fn begin_adoption(&mut self) {
        self.controller_id = None;
        self.verdict = None;
    }

    pub fn observe(&mut self, probe: CapabilityProbe) -> RuntimeSupport {
        if probe.controller_id.is_none() && probe.verdict != CapabilityVerdict::Transient {
            return self.current();
        }
        if let Some(controller_id) = probe.controller_id {
            if self.controller_id.as_deref() != Some(&controller_id) {
                self.controller_id = Some(controller_id);
                self.verdict = None;
            }
        }
        if probe.verdict != CapabilityVerdict::Transient {
            self.verdict = Some(probe.verdict);
        }
        self.current()
    }

    pub fn profile(&self) -> Option<ToolProfile> {
        match self.verdict {
            Some(CapabilityVerdict::Supported) => Some(ToolProfile::Legacy),
            Some(CapabilityVerdict::SupportedMenuV1) => Some(ToolProfile::MenuV1),
            Some(CapabilityVerdict::SupportedSessionDisplayV1) => Some(ToolProfile::SessionDisplayV1),
            Some(CapabilityVerdict::SupportedMacDesktopControlV2) => Some(ToolProfile::MacDesktopControlV2),
            Some(CapabilityVerdict::SupportedMacFilePickerV1) => Some(ToolProfile::MacFilePickerV1),
            Some(CapabilityVerdict::SupportedWindowsDesktopControlV1) => Some(ToolProfile::WindowsDesktopControlV1),
            _ => None,
        }
    }

    pub fn current(&self) -> RuntimeSupport {
        match self.verdict {
            Some(CapabilityVerdict::Unsupported) => RuntimeSupport::Unsupported,
            _ if self.profile().is_some() => RuntimeSupport::Supported,
            _ => RuntimeSupport::Unknown,
        }
    }

    pub fn controller_id(&self) -> Option<&str> {
        self.controller_id.as_deref()
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Grants {
    pub accessibility: bool,
    pub screen_recording: bool,
}

impl Grants {
    pub const fn all() -> Self {
        Self {
            accessibility: true,
            screen_recording: true,
        }
    }

    pub fn missing_reason(self) -> Option<&'static str> {
        if !self.accessibility {
            Some("accessibility")
        } else if !self.screen_recording {
            Some("screen_recording")
        } else {
            None
        }
    }
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct LifecycleDirective {
    pub write_state: bool,
    pub prompt_permissions: bool,
    pub spawn_permission_probe: bool,
    pub stop_permission_probe: bool,
    pub spawn_daemon: bool,
    pub stop_daemon: bool,
    pub runtime_refused: bool,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum HealthResult {
    Pass,
    MissingGrant(String),
    Unhealthy(String),
}

#[derive(Clone, Debug)]
pub struct FailureBudget {
    failures: VecDeque<Duration>,
}

impl Default for FailureBudget {
    fn default() -> Self {
        Self {
            failures: VecDeque::with_capacity(FAILURE_LIMIT),
        }
    }
}

impl FailureBudget {
    pub fn record(&mut self, now: Duration) -> bool {
        while self
            .failures
            .front()
            .is_some_and(|failure| now.saturating_sub(*failure) > FAILURE_WINDOW)
        {
            self.failures.pop_front();
        }
        self.failures.push_back(now);
        self.failures.len() >= FAILURE_LIMIT
    }

    pub fn clear(&mut self) {
        self.failures.clear();
    }
}

#[derive(Clone, Debug)]
struct ErrorRecovery {
    reason: String,
    // None while the admitted start is in flight.
    not_before: Option<Duration>,
    allow_hidden: bool,
}

fn recoverable_error(reason: &str) -> bool {
    matches!(
        reason,
        "health_timeout" | "daemon_exited" | "socket_unreachable" | "spawn_failed" | "endpoint_busy"
    )
}

#[derive(Clone, Debug)]
pub struct ComputerUseLifecycle {
    enabled: bool,
    phase: ComputerUsePhase,
    reason: Option<String>,
    permission_edge_armed: bool,
    failure_budget: FailureBudget,
    consecutive_ready_failures: u8,
    recovery_starts: u8,
    recovery: Option<ErrorRecovery>,
}

impl ComputerUseLifecycle {
    pub fn off() -> Self {
        Self {
            enabled: false,
            phase: ComputerUsePhase::Off,
            reason: None,
            permission_edge_armed: false,
            failure_budget: FailureBudget::default(),
            consecutive_ready_failures: 0,
            recovery_starts: 0,
            recovery: None,
        }
    }

    pub fn from_record(record: &ComputerUseRecord) -> Self {
        let phase = if !record.enabled {
            ComputerUsePhase::Off
        } else if record.state == ComputerUsePhase::Error {
            ComputerUsePhase::Error
        } else {
            ComputerUsePhase::NeedsRuntime
        };
        Self {
            enabled: record.enabled,
            phase,
            reason: if phase == ComputerUsePhase::Error {
                record.reason.as_deref().map(stable_failure_reason).map(str::to_owned)
            } else if phase == ComputerUsePhase::NeedsRuntime {
                Some(RUNTIME_UNAVAILABLE_REASON.to_owned())
            } else {
                None
            },
            permission_edge_armed: false,
            failure_budget: FailureBudget::default(),
            consecutive_ready_failures: 0,
            recovery_starts: 0,
            recovery: None,
        }
    }

    pub fn enabled(&self) -> bool {
        self.enabled
    }

    pub fn phase(&self) -> ComputerUsePhase {
        self.phase
    }

    pub fn reason(&self) -> Option<&str> {
        self.reason.as_deref()
    }

    /// Called once by shell restoration, after validating the installed assets.
    /// Runtime and permission prerequisites still own whether a start is possible.
    pub fn recover_on_launch(&mut self) {
        if !self.enabled
            || self.phase != ComputerUsePhase::Error
            || self.recovery_starts != 0
            || !self.reason.as_deref().is_some_and(recoverable_error)
        {
            return;
        }
        self.recovery = Some(ErrorRecovery {
            reason: self.reason.clone().expect("eligible error reason"),
            not_before: Some(Duration::ZERO),
            allow_hidden: true,
        });
        self.phase = ComputerUsePhase::NeedsRuntime;
        self.reason = Some(RUNTIME_UNAVAILABLE_REASON.to_owned());
    }

    /// Windows-only launch recovery after an update replaces a previously stale
    /// or missing driver: once installed assets are valid again, resume the same
    /// bounded startup recovery path instead of staying latched in `assets_invalid`.
    pub fn recover_healed_assets_on_launch(&mut self) {
        if !self.enabled
            || self.phase != ComputerUsePhase::Error
            || self.recovery_starts != 0
            || self.reason.as_deref() != Some("assets_invalid")
        {
            return;
        }
        self.recovery = Some(ErrorRecovery {
            reason: "assets_invalid".to_owned(),
            not_before: Some(Duration::ZERO),
            allow_hidden: true,
        });
        self.phase = ComputerUsePhase::NeedsRuntime;
        self.reason = Some(RUNTIME_UNAVAILABLE_REASON.to_owned());
    }

    pub fn recovering(&self) -> bool {
        self.recovery.is_some()
    }

    /// The only admission for an automatic recovery start. Prerequisite
    /// transitions prepare Starting, but cannot spend or bypass this budget.
    pub fn retry_recovery(
        &mut self,
        support: RuntimeSupport,
        grants: Grants,
        now: Duration,
        visible: bool,
    ) -> LifecycleDirective {
        if !self.enabled || self.phase != ComputerUsePhase::Starting || support != RuntimeSupport::Supported {
            return LifecycleDirective::default();
        }
        let Some(recovery) = self.recovery.as_ref() else {
            return LifecycleDirective::default();
        };
        let Some(deadline) = recovery.not_before else {
            return LifecycleDirective::default();
        };
        if self.recovery_starts >= ERROR_RECOVERY_LIMIT {
            let reason = recovery.reason.clone();
            self.set_error(reason);
            return LifecycleDirective {
                write_state: true,
                stop_daemon: true,
                ..LifecycleDirective::default()
            };
        }
        if now < deadline || (!recovery.allow_hidden && !visible) {
            return LifecycleDirective::default();
        }
        if let Some(reason) = grants.missing_reason() {
            self.phase = ComputerUsePhase::NeedsPermission;
            self.reason = Some(reason.to_owned());
            self.permission_edge_armed = true;
            return LifecycleDirective {
                write_state: true,
                ..LifecycleDirective::default()
            };
        }
        self.recovery_starts += 1;
        self.recovery.as_mut().expect("pending recovery").not_before = None;
        LifecycleDirective {
            write_state: true,
            spawn_daemon: true,
            stop_permission_probe: true,
            ..LifecycleDirective::default()
        }
    }

    pub fn set_error(&mut self, reason: impl Into<String>) {
        self.enabled = true;
        self.phase = ComputerUsePhase::Error;
        self.reason = Some(reason.into());
        self.permission_edge_armed = false;
        self.recovery = None;
    }

    pub fn toggle_off(&mut self) -> LifecycleDirective {
        self.enabled = false;
        self.phase = ComputerUsePhase::Off;
        self.reason = None;
        self.permission_edge_armed = false;
        self.failure_budget.clear();
        self.consecutive_ready_failures = 0;
        self.recovery = None;
        LifecycleDirective {
            write_state: true,
            stop_permission_probe: true,
            stop_daemon: true,
            ..LifecycleDirective::default()
        }
    }

    pub fn toggle_on(&mut self, support: RuntimeSupport, grants: Grants) -> LifecycleDirective {
        if support != RuntimeSupport::Supported {
            return LifecycleDirective {
                runtime_refused: true,
                ..LifecycleDirective::default()
            };
        }
        self.enabled = true;
        if let Some(reason) = grants.missing_reason() {
            self.phase = ComputerUsePhase::NeedsPermission;
            self.reason = Some(reason.to_owned());
            self.permission_edge_armed = true;
            return LifecycleDirective {
                write_state: true,
                prompt_permissions: true,
                spawn_permission_probe: !grants.screen_recording,
                ..LifecycleDirective::default()
            };
        }
        self.phase = ComputerUsePhase::Starting;
        self.reason = None;
        self.permission_edge_armed = false;
        LifecycleDirective {
            write_state: true,
            prompt_permissions: true,
            spawn_daemon: true,
            ..LifecycleDirective::default()
        }
    }

    pub fn capabilities(&mut self, support: RuntimeSupport, grants: Grants) -> LifecycleDirective {
        if !self.enabled || self.phase == ComputerUsePhase::Error {
            return LifecycleDirective::default();
        }
        if support != RuntimeSupport::Supported {
            let reason = match support {
                RuntimeSupport::Unknown => RUNTIME_UNAVAILABLE_REASON,
                RuntimeSupport::Unsupported => RUNTIME_TOO_OLD_REASON,
                RuntimeSupport::Supported => unreachable!(),
            };
            let changed = self.phase != ComputerUsePhase::NeedsRuntime || self.reason.as_deref() != Some(reason);
            let stop_daemon = matches!(self.phase, ComputerUsePhase::Starting | ComputerUsePhase::Ready);
            self.phase = ComputerUsePhase::NeedsRuntime;
            self.reason = Some(reason.to_owned());
            self.permission_edge_armed = false;
            return LifecycleDirective {
                write_state: changed,
                stop_daemon,
                stop_permission_probe: true,
                ..LifecycleDirective::default()
            };
        }
        if self.phase != ComputerUsePhase::NeedsRuntime {
            return LifecycleDirective::default();
        }
        if let Some(reason) = grants.missing_reason() {
            self.phase = ComputerUsePhase::NeedsPermission;
            self.reason = Some(reason.to_owned());
            self.permission_edge_armed = true;
            return LifecycleDirective {
                write_state: true,
                ..LifecycleDirective::default()
            };
        }
        self.phase = ComputerUsePhase::Starting;
        self.reason = self.recovery.as_ref().map(|recovery| recovery.reason.clone());
        self.permission_edge_armed = false;
        LifecycleDirective {
            write_state: true,
            spawn_daemon: self.recovery.is_none(),
            ..LifecycleDirective::default()
        }
    }

    pub fn observe_permissions(&mut self, grants: Grants) -> LifecycleDirective {
        if !self.enabled || self.phase != ComputerUsePhase::NeedsPermission {
            return LifecycleDirective::default();
        }
        let Some(reason) = grants.missing_reason() else {
            if !self.permission_edge_armed {
                return LifecycleDirective::default();
            }
            self.permission_edge_armed = false;
            self.phase = ComputerUsePhase::Starting;
            self.reason = self.recovery.as_ref().map(|recovery| recovery.reason.clone());
            return LifecycleDirective {
                write_state: true,
                stop_permission_probe: true,
                spawn_daemon: self.recovery.is_none(),
                ..LifecycleDirective::default()
            };
        };
        self.permission_edge_armed = true;
        if self.reason.as_deref() != Some(reason) {
            self.reason = Some(reason.to_owned());
            return LifecycleDirective {
                write_state: true,
                ..LifecycleDirective::default()
            };
        }
        LifecycleDirective::default()
    }

    pub fn startup_health(&mut self, result: HealthResult, now: Duration) -> LifecycleDirective {
        if !self.enabled || self.phase != ComputerUsePhase::Starting {
            return LifecycleDirective::default();
        }
        match result {
            HealthResult::Pass => {
                self.phase = ComputerUsePhase::Ready;
                self.reason = None;
                self.permission_edge_armed = false;
                self.consecutive_ready_failures = 0;
                self.recovery = None;
                LifecycleDirective {
                    write_state: true,
                    ..LifecycleDirective::default()
                }
            }
            HealthResult::MissingGrant(reason) => {
                self.phase = ComputerUsePhase::NeedsPermission;
                self.reason = Some(reason);
                self.permission_edge_armed = false;
                // A missing grant ends the child, but only a newly observed
                // grant edge may resume it, still through recovery admission.
                let delay = self.recovery_backoff();
                if let Some(recovery) = self.recovery.as_mut() {
                    recovery.not_before = Some(now + delay);
                    recovery.allow_hidden = false;
                }
                LifecycleDirective {
                    write_state: true,
                    stop_daemon: true,
                    ..LifecycleDirective::default()
                }
            }
            HealthResult::Unhealthy(reason) => self.failed(reason, now),
        }
    }

    pub fn ready_heartbeat(&mut self, result: HealthResult, now: Duration) -> LifecycleDirective {
        if !self.enabled || self.phase != ComputerUsePhase::Ready {
            return LifecycleDirective::default();
        }
        match result {
            HealthResult::Pass => {
                self.consecutive_ready_failures = 0;
                LifecycleDirective::default()
            }
            HealthResult::MissingGrant(reason) => {
                self.consecutive_ready_failures = 0;
                self.phase = ComputerUsePhase::NeedsPermission;
                self.reason = Some(reason);
                self.permission_edge_armed = false;
                LifecycleDirective {
                    write_state: true,
                    stop_daemon: true,
                    ..LifecycleDirective::default()
                }
            }
            HealthResult::Unhealthy(reason) => {
                self.consecutive_ready_failures += 1;
                if self.consecutive_ready_failures < 2 {
                    LifecycleDirective::default()
                } else {
                    self.consecutive_ready_failures = 0;
                    self.failed(reason, now)
                }
            }
        }
    }

    pub fn daemon_failed(&mut self, reason: impl Into<String>, now: Duration) -> LifecycleDirective {
        if !self.enabled || !matches!(self.phase, ComputerUsePhase::Starting | ComputerUsePhase::Ready) {
            return LifecycleDirective::default();
        }
        self.failed(reason.into(), now)
    }

    pub fn quit(&mut self) -> LifecycleDirective {
        if !self.enabled || self.phase == ComputerUsePhase::Error {
            return LifecycleDirective::default();
        }
        self.phase = ComputerUsePhase::Stopped;
        self.reason = None;
        self.permission_edge_armed = false;
        LifecycleDirective {
            write_state: true,
            stop_permission_probe: true,
            stop_daemon: true,
            ..LifecycleDirective::default()
        }
    }

    fn failed(&mut self, reason: String, now: Duration) -> LifecycleDirective {
        let recovering = self.recovery.is_some();
        let exhausted = recovering || self.failure_budget.record(now);
        self.reason = Some(stable_failure_reason(&reason).to_owned());
        self.permission_edge_armed = false;
        if exhausted && recoverable_error(&reason) && self.recovery_starts < ERROR_RECOVERY_LIMIT {
            self.recovery = Some(ErrorRecovery {
                reason: self.reason.clone().expect("failure reason"),
                not_before: Some(now + self.recovery_backoff()),
                allow_hidden: false,
            });
            self.phase = ComputerUsePhase::Starting;
            return LifecycleDirective {
                write_state: true,
                stop_daemon: true,
                ..LifecycleDirective::default()
            };
        }
        self.recovery = None;
        self.phase = if exhausted {
            ComputerUsePhase::Error
        } else {
            ComputerUsePhase::Starting
        };
        LifecycleDirective {
            write_state: true,
            spawn_daemon: !exhausted,
            stop_daemon: true,
            ..LifecycleDirective::default()
        }
    }

    fn recovery_backoff(&self) -> Duration {
        ERROR_RECOVERY_BACKOFF[usize::from(self.recovery_starts.saturating_sub(1)).min(1)]
    }
}

fn stable_failure_reason(reason: &str) -> &'static str {
    match reason {
        "state_unwritable" => "state_unwritable",
        "assets_invalid" => "assets_invalid",
        "spawn_failed" => "spawn_failed",
        "socket_path_too_long" => "socket_path_too_long",
        "daemon_exited" => "daemon_exited",
        "health_timeout" => "health_timeout",
        "endpoint_busy" => "endpoint_busy",
        "endpoint_unremovable" => "endpoint_unremovable",
        "socket_unreachable" => "socket_unreachable",
        "bundle_identity" => "bundle_identity",
        "ax_capability" => "ax_capability",
        "elevated_runtime" => "elevated_runtime",
        "session_unavailable" => "session_unavailable",
        "session_locked" => "session_locked",
        "session_mismatch" => "session_mismatch",
        "pipe_unverified" => "pipe_unverified",
        "daemon_stop_failed" => "daemon_stop_failed",
        "capture_missing" | "capture_protocol" => "capture_failed",
        "health_initialize"
        | "health_transport"
        | "health_protocol"
        | "health_tool_error"
        | "health_proxy_spawn"
        | "health_proxy_stdin"
        | "health_proxy_stdout"
        | "shutdown_requested" => "driver_health_failed",
        _ => "driver_health_failed",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn record(state: ComputerUsePhase, enabled: bool) -> ComputerUseRecord {
        let temporary = std::env::temp_dir().join("avibe-computer-use-tests");
        ComputerUseRecord {
            schema_version: COMPUTER_USE_SCHEMA_VERSION,
            enabled,
            state,
            reason: None,
            shell_pid: 12,
            instance_id: "shell-test".to_owned(),
            generation: 1,
            driver_version: COMPUTER_USE_DRIVER_VERSION.to_owned(),
            tool_snapshot: ToolSnapshot {
                path: temporary.join("tools.json"),
                sha256: COMPUTER_USE_TOOL_SNAPSHOT_SHA256.to_owned(),
            },
            socket_path: (state == ComputerUsePhase::Ready).then(|| temporary.join("cua.sock")),
            proxy_executable: (state == ComputerUsePhase::Ready).then(|| temporary.join("cua-driver")),
            host_bundle_id: (state == ComputerUsePhase::Ready).then(|| "bot.avibe.desktop.test".to_owned()),
        }
    }

    #[cfg(windows)]
    #[test]
    fn state_publication_replaces_an_open_reader_without_mixing_generations() {
        use std::io::Read;

        let root = tempfile::tempdir().unwrap();
        let path = root.path().join(COMPUTER_USE_STATE_FILE);
        let store = ComputerUseStateStore::new(path.clone());
        let old = record(ComputerUsePhase::Ready, true);
        store.write(&old).unwrap();
        // Rust's file reader has READ/WRITE/DELETE sharing, matching the Python
        // reader's separately native-tested contract. Legacy rename still fails
        // with this handle open; exercise the real writer, not a mock publisher.
        let mut reader = File::open(&path).unwrap();
        let mut next = old.clone();
        next.generation += 1;
        next.state = ComputerUsePhase::Off;
        next.enabled = false;
        store.write(&next).unwrap();
        let mut old_bytes = Vec::new();
        reader.read_to_end(&mut old_bytes).unwrap();
        let observed: ComputerUseRecord = serde_json::from_slice(&old_bytes).unwrap();
        assert_eq!(observed.generation, old.generation);
        assert_eq!(observed.state, ComputerUsePhase::Ready);
        let StoredComputerUseState::Current(observed) = store.read() else {
            panic!("published state is not private/readable")
        };
        assert_eq!(observed.generation, next.generation);
        assert_eq!(observed.state, ComputerUsePhase::Off);
    }

    #[test]
    fn state_round_trip_and_validation_keep_the_python_contract() {
        let record = record(ComputerUsePhase::Ready, true);
        record.validate().expect("record");
        let payload = serde_json::to_value(&record).expect("serialize");
        assert_eq!(payload["state"], "ready");
        assert_eq!(payload["reason"], serde_json::Value::Null);
        assert_eq!(
            serde_json::from_value::<ComputerUseRecord>(payload).expect("parse"),
            record
        );
    }

    #[test]
    fn windows_named_pipe_endpoint_is_accepted_without_relaxing_proxy_paths() {
        let mut record = record(ComputerUsePhase::Ready, true);
        record.socket_path = Some(PathBuf::from(r#"\\.\pipe\avibe-cua-shell-1-2"#));
        record.validate().expect("named pipe endpoint");

        record.proxy_executable = Some(PathBuf::from(r#"cua-driver.exe"#));
        assert!(record.validate().is_err());
    }

    #[test]
    fn malformed_windows_named_pipe_endpoint_is_rejected() {
        let mut record = record(ComputerUsePhase::Ready, true);
        record.socket_path = Some(PathBuf::from(r#"\\.\pipe\"#));
        assert!(record.validate().is_err());
        record.socket_path = Some(PathBuf::from(r#"\\.\pipe\avibe\\foreign"#));
        assert!(record.validate().is_err());
    }
    #[test]
    fn tool_snapshot_digest_matches_the_runtime_pin() {
        use crate::hashing::lower_hex;
        use sha2::{Digest, Sha256};

        const SNAPSHOT: &[u8] =
            include_bytes!(concat!(env!("CARGO_MANIFEST_DIR"), "/../cua-driver/tools-v0.31.0.json"));
        let actual = lower_hex(&Sha256::digest(SNAPSHOT));
        assert_eq!(actual, COMPUTER_USE_TOOL_SNAPSHOT_SHA256);
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256.contains(&actual.as_str()));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"3fe24ebf57c56f778e91cdba2ec77d4c3882e68477acb4919c6d3a25374eba97"));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"45e30d82b6744d334029fae30b350a9e611fe5fe6f90b403126f6a4d819dc456"));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"d46448a2f8a03c7be23d52c8089f5a86b3abb61add102b950170d89cc238a944"));
        for unpublished in [
            "27d4b76dcc11094eff496d9bb02d64d2b3ae685e563b5f8ae1a843f9626ddd96",
            "7fb9414763af068eabd1cb4a371c4ee95160879dc693e5104031e41f118c7259",
        ] {
            assert!(!COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256.contains(&unpublished));
        }
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"f446154884a6ac3e3126c1d6ca4a886c8d1caea7f41449124a9ad5ca47e9c7fe"));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"1614e37e369df122b2bb74be4d1c790f304c9325d3b57b301deb62f8c11e8fd6"));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"37b99238c5f59a64ddece25467aa51148ac6267baa928cbb5d3404196d9d4c71"));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"0af1e40dbf8d48303c25d969fa54b54ccff5d0c36f2f7966b4f04964c13e5ba0"));
        assert!(COMPUTER_USE_APPROVED_TOOL_SNAPSHOT_SHA256
            .contains(&"edf496838092b2fa21807724b30308c4e9a90a404c9a9b7783a299b71e427144"));

        let mut mutated = SNAPSHOT.to_vec();
        mutated[0] ^= 1;
        assert_ne!(
            lower_hex(&Sha256::digest(mutated)),
            COMPUTER_USE_TOOL_SNAPSHOT_SHA256,
            "a changed snapshot must fail the runtime pin"
        );
    }

    /// Every pinned digest is the hash of the repo file packaged for that
    /// profile; a pair never validates with a sibling's file or the other OS.
    #[test]
    fn profile_chooses_one_pinned_pair_on_each_platform() {
        use crate::hashing::lower_hex;
        use sha2::{Digest, Sha256};
        let digest = |bytes: &[u8]| Some(lower_hex(&Sha256::digest(bytes)));
        let pairs: [(ToolProfile, bool, &[u8], &[u8]); 8] = [
            (
                ToolProfile::Legacy,
                false,
                include_bytes!("../../cua-driver/legacy/policy.yaml"),
                include_bytes!("../../cua-driver/legacy/tools-v0.31.0.json"),
            ),
            (
                ToolProfile::Legacy,
                true,
                include_bytes!("../../cua-driver/legacy/policy.yaml"),
                include_bytes!("../../cua-driver/legacy/tools-windows-v0.31.0.json"),
            ),
            (
                ToolProfile::MenuV1,
                false,
                include_bytes!("../../cua-driver/menu/policy.yaml"),
                include_bytes!("../../cua-driver/menu/tools-v0.31.0.json"),
            ),
            (
                ToolProfile::SessionDisplayV1,
                false,
                include_bytes!("../../cua-driver/policy-macos.yaml"),
                include_bytes!("../../cua-driver/tools-v0.31.0.json"),
            ),
            (
                ToolProfile::SessionDisplayV1,
                true,
                include_bytes!("../../cua-driver/policy.yaml"),
                include_bytes!("../../cua-driver/tools-windows-v0.31.0.json"),
            ),
            (
                ToolProfile::MacDesktopControlV2,
                false,
                include_bytes!("../../cua-driver/desktop-control/policy.yaml"),
                include_bytes!("../../cua-driver/desktop-control/tools-v0.31.0.json"),
            ),
            (
                ToolProfile::MacFilePickerV1,
                false,
                include_bytes!("../../cua-driver/file-picker/policy.yaml"),
                include_bytes!("../../cua-driver/file-picker/tools-v0.31.0.json"),
            ),
            (
                ToolProfile::WindowsDesktopControlV1,
                true,
                include_bytes!("../../cua-driver/desktop-control/policy-windows.yaml"),
                include_bytes!("../../cua-driver/desktop-control/tools-windows-v0.31.0.json"),
            ),
        ];
        assert_eq!(ToolProfile::MenuV1.policy_sha256(true), None);
        assert_eq!(ToolProfile::MenuV1.snapshot_sha256(true), None);
        let root = tempfile::tempdir().expect("packaged layout");
        let layout = |windows: bool| {
            let base = root.path().join(if windows { "windows" } else { "macos" });
            (
                base.join("policy.yaml"),
                base.join(if windows {
                    "tools-windows-v0.31.0.json"
                } else {
                    "tools-v0.31.0.json"
                }),
            )
        };
        for (profile, windows, policy, snapshot) in pairs {
            assert_eq!(
                digest(policy).as_deref(),
                profile.policy_sha256(windows),
                "{profile:?} policy"
            );
            assert_eq!(
                digest(snapshot).as_deref(),
                profile.snapshot_sha256(windows),
                "{profile:?} snapshot"
            );
            let (current_policy, current_snapshot) = layout(windows);
            let (policy_path, snapshot_path) = (
                profile.asset_path(&current_policy),
                profile.asset_path(&current_snapshot),
            );
            std::fs::create_dir_all(policy_path.parent().unwrap()).unwrap();
            std::fs::write(&policy_path, policy).unwrap();
            std::fs::write(&snapshot_path, snapshot).unwrap();
        }
        for (profile, windows, _, _) in pairs {
            let (policy, snapshot) = layout(windows);
            assert!(profile.assets_valid(&profile.asset_path(&policy), &profile.asset_path(&snapshot), windows));
            assert!(!profile.assets_valid(&profile.asset_path(&policy), &profile.asset_path(&snapshot), !windows));
            for (other, platform, _, _) in pairs {
                if platform != windows || other == profile {
                    continue;
                }
                assert!(!profile.assets_valid(&other.asset_path(&policy), &profile.asset_path(&snapshot), windows));
                assert!(!profile.assets_valid(&profile.asset_path(&policy), &other.asset_path(&snapshot), windows));
            }
        }
        let (policy, snapshot) = layout(true);
        assert!(!ToolProfile::MenuV1.assets_valid(
            &ToolProfile::MenuV1.asset_path(&policy),
            &ToolProfile::MenuV1.asset_path(&snapshot),
            true
        ));
    }

    /// `session-display-v1` names exactly one pair per OS. The shipped
    /// current files must keep matching it; a different snapshot is a new
    /// profile, never a silent redefinition of v1.
    #[test]
    fn shipped_current_files_are_the_frozen_session_display_v1_pair() {
        use crate::hashing::lower_hex;
        use sha2::{Digest, Sha256};
        const MESSAGE: &str = "the shipped current policy/snapshot changed: add a new tool-profile marker and \
            ToolProfile variant, and keep session-display-v1 as a frozen pair (move its files to a subdirectory)";
        for (windows, policy, snapshot, policy_v1, snapshot_v1) in [
            (
                false,
                include_bytes!("../../cua-driver/policy-macos.yaml").as_slice(),
                include_bytes!("../../cua-driver/tools-v0.31.0.json").as_slice(),
                "3983ba757395b56960899df97e8703d668f7087301200139ad6bc278bd96874d",
                "e38623596a52f7caf03fc4ec173897af2a336e2baed762dbd0a8c265cc21b3e4",
            ),
            (
                true,
                include_bytes!("../../cua-driver/policy.yaml").as_slice(),
                include_bytes!("../../cua-driver/tools-windows-v0.31.0.json").as_slice(),
                "da442e8f1800eec2bba69b8177a1ababe28ba4ff57a008651911ae08c2255418",
                "06d543552434ea8791790aca4cdacc4e9d6d63af976621006c4d8ea6a242c6d7",
            ),
        ] {
            assert_eq!(ToolProfile::SessionDisplayV1.policy_sha256(windows), Some(policy_v1));
            assert_eq!(
                ToolProfile::SessionDisplayV1.snapshot_sha256(windows),
                Some(snapshot_v1)
            );
            assert_eq!(lower_hex(&Sha256::digest(policy)), policy_v1, "{MESSAGE}");
            assert_eq!(lower_hex(&Sha256::digest(snapshot)), snapshot_v1, "{MESSAGE}");
        }
        assert_eq!(
            COMPUTER_USE_TOOL_SNAPSHOT_SHA256,
            ToolProfile::SessionDisplayV1.snapshot_sha256(false).unwrap(),
            "{MESSAGE}"
        );
        assert_eq!(
            COMPUTER_USE_WINDOWS_TOOL_SNAPSHOT_SHA256,
            ToolProfile::SessionDisplayV1.snapshot_sha256(true).unwrap(),
            "{MESSAGE}"
        );
    }

    #[test]
    fn unmarked_macos_version_maps_only_published_releases() {
        let mut menu: Vec<String> = (1..=15).map(|rc| format!("3.2.12rc{rc}")).collect();
        menu.push("3.2.12".to_owned());
        menu.extend((1..=8).map(|rc| format!("3.2.13rc{rc}")));
        for version in &menu {
            assert_eq!(
                ToolProfile::for_unmarked_macos_version(Some(version)),
                (ToolProfile::MenuV1, VERSION_MAPPED_REASON),
                "{version}"
            );
        }
        let mut legacy: Vec<String> = (7..=11).map(|patch| format!("3.2.{patch}")).collect();
        legacy.extend((1..=4).map(|rc| format!("3.2.10rc{rc}")));
        legacy.extend((1..=7).map(|rc| format!("3.2.11rc{rc}")));
        legacy.extend(["3.2.0", "2.9.99", "3.1.40rc2"].map(str::to_owned));
        for version in &legacy {
            assert_eq!(
                ToolProfile::for_unmarked_macos_version(Some(version)),
                (ToolProfile::Legacy, VERSION_MAPPED_REASON),
                "{version}"
            );
        }
        for version in [
            "3.2.12rc16",
            "3.2.12rc0",
            "3.2.12rc01",
            "3.2.13rc9",
            "3.2.13rc0",
            "3.2.13",
            "3.2.14rc1",
            "3.2.14",
            "3.3.0",
            "4.0.0",
            "3.2.12rc3.dev1",
            "3.2.12rc3+local",
            "3.2.11.dev0",
            "3.2.11+local",
            "v3.2.12rc3",
            " 3.2.12rc3",
            "3.2.12rc",
            "3.2",
            "3.2.12.1",
            "3..12",
            "",
            "99999999999999999999.2.12",
        ] {
            assert_eq!(
                ToolProfile::for_unmarked_macos_version(Some(version)),
                (ToolProfile::Legacy, VERSION_UNMAPPED_REASON),
                "{version:?}"
            );
        }
        assert_eq!(
            ToolProfile::for_unmarked_macos_version(None),
            (ToolProfile::Legacy, VERSION_UNAVAILABLE_REASON)
        );
    }

    #[test]
    fn profile_requires_an_exact_marker_on_the_current_controller() {
        let mut cache = CapabilityCache::default();
        for (id, marker, expected) in [
            ("a", None, ToolProfile::Legacy),
            ("b", Some("session-display-v1"), ToolProfile::SessionDisplayV1),
            ("b", Some("session-display-v2"), ToolProfile::Legacy),
            ("b", Some("session-display-v1"), ToolProfile::SessionDisplayV1),
            ("c", None, ToolProfile::Legacy),
        ] {
            assert_eq!(
                cache.observe(CapabilityProbe {
                    controller_id: Some(id.into()),
                    verdict: CapabilityVerdict::supported_profile(marker)
                }),
                RuntimeSupport::Supported
            );
            assert_eq!(cache.profile(), Some(expected));
            cache.observe(CapabilityProbe {
                controller_id: None,
                verdict: CapabilityVerdict::Transient,
            });
            assert_eq!(cache.profile(), Some(expected));
        }
        cache.observe(CapabilityProbe {
            controller_id: Some("d".into()),
            verdict: CapabilityVerdict::Transient,
        });
        assert_eq!(cache.profile(), None);
        cache.observe(CapabilityProbe {
            controller_id: Some("d".into()),
            verdict: CapabilityVerdict::SupportedSessionDisplayV1,
        });
        cache.begin_adoption();
        assert_eq!(cache.profile(), None);
    }

    #[test]
    fn shell_lock_reports_a_same_user_startup_race_without_replacing_the_holder() {
        let directory = std::env::temp_dir().join(format!(
            "avibe-computer-use-lock-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        std::fs::create_dir_all(&directory).expect("temporary directory");
        let path = directory.join(COMPUTER_USE_LOCK_FILE);
        let first = ComputerUseShellLock::acquire(&path).expect("first shell lock");
        assert!(ComputerUseShellLock::acquire(&path).is_err());
        drop(first);
        ComputerUseShellLock::acquire(&path).expect("lock after holder exits");
        std::fs::remove_dir_all(directory).expect("remove temporary directory");
    }

    #[test]
    fn capability_cache_keeps_transient_answers_only_within_one_adoption() {
        let mut cache = CapabilityCache::default();
        assert_eq!(
            cache.observe(CapabilityProbe {
                controller_id: None,
                verdict: CapabilityVerdict::Supported,
            }),
            RuntimeSupport::Unknown
        );
        assert_eq!(
            cache.observe(CapabilityProbe {
                controller_id: Some("a".to_owned()),
                verdict: CapabilityVerdict::Supported,
            }),
            RuntimeSupport::Supported
        );
        assert_eq!(
            cache.observe(CapabilityProbe {
                controller_id: None,
                verdict: CapabilityVerdict::Transient,
            }),
            RuntimeSupport::Supported
        );
        assert_eq!(
            cache.observe(CapabilityProbe {
                controller_id: Some("b".to_owned()),
                verdict: CapabilityVerdict::Transient,
            }),
            RuntimeSupport::Unknown
        );
        cache.begin_adoption();
        assert_eq!(cache.current(), RuntimeSupport::Unknown);
    }

    #[test]
    fn missing_to_granted_edge_spawns_once_and_synthetic_activation_cannot_spawn() {
        let mut lifecycle = ComputerUseLifecycle::off();
        let missing = Grants {
            accessibility: true,
            screen_recording: false,
        };
        let initial = lifecycle.toggle_on(RuntimeSupport::Supported, missing);
        assert!(initial.spawn_permission_probe);
        assert!(!initial.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);

        for _ in 0..32 {
            assert_eq!(
                lifecycle.observe_permissions(missing),
                LifecycleDirective::default(),
                "driver exit -> host activation feedback must not authorize another child"
            );
        }

        let granted = lifecycle.observe_permissions(Grants::all());
        assert!(granted.stop_permission_probe);
        assert!(granted.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Starting);

        let denied = lifecycle.startup_health(
            HealthResult::MissingGrant("screen_recording".to_owned()),
            Duration::ZERO,
        );
        assert!(denied.stop_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
        for _ in 0..32 {
            assert_eq!(
                lifecycle.observe_permissions(Grants::all()),
                LifecycleDirective::default(),
                "a stale all-granted shell preflight cannot reauthorize the daemon"
            );
        }
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
        assert_eq!(lifecycle.reason(), Some("screen_recording"));
        assert!(lifecycle.failure_budget.failures.is_empty());

        assert_eq!(lifecycle.observe_permissions(missing), LifecycleDirective::default());
        let rearmed = lifecycle.observe_permissions(Grants::all());
        assert!(rearmed.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Starting);
    }

    #[test]
    fn ready_permission_disagreement_also_requires_a_new_edge_or_explicit_retry() {
        let mut lifecycle = ComputerUseLifecycle::off();
        assert!(
            lifecycle
                .toggle_on(RuntimeSupport::Supported, Grants::all())
                .spawn_daemon
        );
        assert!(lifecycle.startup_health(HealthResult::Pass, Duration::ZERO).write_state);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Ready);

        let missing_from_driver = lifecycle.ready_heartbeat(
            HealthResult::MissingGrant("accessibility".to_owned()),
            Duration::from_secs(5),
        );
        assert!(missing_from_driver.stop_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
        for _ in 0..10 {
            assert_eq!(
                lifecycle.observe_permissions(Grants::all()),
                LifecycleDirective::default()
            );
        }
        assert!(lifecycle.failure_budget.failures.is_empty());

        let shell_missing = Grants {
            accessibility: false,
            screen_recording: true,
        };
        assert_eq!(
            lifecycle.observe_permissions(shell_missing),
            LifecycleDirective::default()
        );
        assert!(lifecycle.observe_permissions(Grants::all()).spawn_daemon);

        assert!(
            lifecycle
                .startup_health(
                    HealthResult::MissingGrant("accessibility".to_owned()),
                    Duration::from_secs(6),
                )
                .stop_daemon
        );
        assert!(!lifecycle.observe_permissions(Grants::all()).spawn_daemon);
        assert!(lifecycle.toggle_off().stop_daemon);
        assert!(
            lifecycle
                .toggle_on(RuntimeSupport::Supported, Grants::all())
                .spawn_daemon,
            "explicit off/on remains an authorized retry"
        );
    }

    #[test]
    fn restored_runtime_support_arms_only_after_observing_a_missing_grant() {
        let stored = record(ComputerUsePhase::NeedsPermission, true);
        let mut lifecycle = ComputerUseLifecycle::from_record(&stored);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsRuntime);

        let missing = Grants {
            accessibility: true,
            screen_recording: false,
        };
        let supported = lifecycle.capabilities(RuntimeSupport::Supported, missing);
        assert!(supported.write_state);
        assert!(!supported.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
        assert!(
            lifecycle.observe_permissions(Grants::all()).spawn_daemon,
            "the restored missing -> granted edge starts once"
        );

        let mut all_granted = ComputerUseLifecycle::from_record(&stored);
        assert!(
            all_granted
                .capabilities(RuntimeSupport::Supported, Grants::all())
                .spawn_daemon,
            "restore may make one initial attempt when the shell already sees every grant"
        );
        assert!(
            all_granted
                .startup_health(
                    HealthResult::MissingGrant("screen_recording".to_owned()),
                    Duration::ZERO,
                )
                .stop_daemon
        );
        assert_eq!(
            all_granted.observe_permissions(Grants::all()),
            LifecycleDirective::default(),
            "the driver's disagreement consumes restore eligibility"
        );
    }

    #[test]
    fn runtime_adoption_reason_distinguishes_unavailable_from_unsupported() {
        let stored = record(ComputerUsePhase::Ready, true);
        let mut lifecycle = ComputerUseLifecycle::from_record(&stored);
        assert_eq!(lifecycle.reason(), Some(RUNTIME_UNAVAILABLE_REASON));
        assert!(
            lifecycle
                .capabilities(RuntimeSupport::Unsupported, Grants::all())
                .write_state
        );
        assert_eq!(lifecycle.reason(), Some(RUNTIME_TOO_OLD_REASON));

        let mut restarting = ComputerUseLifecycle::off();
        restarting.enabled = true;
        restarting.phase = ComputerUsePhase::Ready;
        let directive = restarting.capabilities(RuntimeSupport::Unknown, Grants::all());
        assert!(directive.stop_daemon);
        assert_eq!(restarting.phase(), ComputerUsePhase::NeedsRuntime);
        assert_eq!(restarting.reason(), Some(RUNTIME_UNAVAILABLE_REASON));
    }

    #[test]
    fn only_toggle_on_marks_a_permission_request() {
        let missing = Grants {
            accessibility: true,
            screen_recording: false,
        };
        let mut lifecycle = ComputerUseLifecycle::off();
        assert!(
            lifecycle
                .toggle_on(RuntimeSupport::Supported, missing)
                .prompt_permissions
        );
        assert!(!lifecycle.observe_permissions(missing).prompt_permissions);
        assert!(!lifecycle.toggle_off().prompt_permissions);

        lifecycle.enabled = true;
        lifecycle.phase = ComputerUsePhase::NeedsRuntime;
        assert!(
            !lifecycle
                .capabilities(RuntimeSupport::Supported, missing)
                .prompt_permissions
        );
    }

    #[test]
    fn denied_permission_probe_stays_in_needs_permission_without_retrying() {
        let missing = Grants {
            accessibility: true,
            screen_recording: false,
        };
        let mut lifecycle = ComputerUseLifecycle::off();
        let toggle = lifecycle.toggle_on(RuntimeSupport::Supported, missing);
        assert!(toggle.write_state);
        assert!(toggle.prompt_permissions);
        assert!(toggle.spawn_permission_probe);
        assert!(!toggle.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
        assert_eq!(lifecycle.reason(), Some("screen_recording"));

        for _ in 0..3 {
            let tick = lifecycle.observe_permissions(missing);
            assert_eq!(tick, LifecycleDirective::default());
            assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
            assert_eq!(lifecycle.reason(), Some("screen_recording"));
        }
    }

    #[test]
    fn only_each_explicit_toggle_on_authorizes_one_permission_child() {
        let missing = Grants {
            accessibility: false,
            screen_recording: false,
        };
        let mut lifecycle = ComputerUseLifecycle::off();

        let first = lifecycle.toggle_on(RuntimeSupport::Supported, missing);
        assert!(first.spawn_permission_probe);
        assert!(!first.stop_permission_probe);
        for _ in 0..10 {
            assert!(!lifecycle.observe_permissions(missing).spawn_permission_probe);
        }

        let off = lifecycle.toggle_off();
        assert!(off.stop_permission_probe);
        let second = lifecycle.toggle_on(RuntimeSupport::Supported, missing);
        assert!(second.spawn_permission_probe);
        assert!(!second.spawn_daemon);

        lifecycle.toggle_off();
        let accessibility_only = lifecycle.toggle_on(
            RuntimeSupport::Supported,
            Grants {
                accessibility: false,
                screen_recording: true,
            },
        );
        assert!(accessibility_only.prompt_permissions);
        assert!(!accessibility_only.spawn_permission_probe);

        let unsupported = lifecycle.capabilities(RuntimeSupport::Unsupported, Grants::all());
        assert!(unsupported.stop_permission_probe);
    }

    #[test]
    fn third_nonrecoverable_failure_in_five_minutes_enters_sticky_error() {
        let mut lifecycle = ComputerUseLifecycle::off();
        lifecycle.enabled = true;
        lifecycle.phase = ComputerUsePhase::Starting;
        for second in [0, 10] {
            let directive = lifecycle.startup_health(
                HealthResult::Unhealthy("health_protocol".to_owned()),
                Duration::from_secs(second),
            );
            assert!(directive.spawn_daemon);
            assert_eq!(lifecycle.phase(), ComputerUsePhase::Starting);
        }
        let directive = lifecycle.startup_health(
            HealthResult::Unhealthy("health_protocol".to_owned()),
            Duration::from_secs(20),
        );
        assert!(!directive.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Error);
        assert_eq!(lifecycle.reason(), Some("driver_health_failed"));
        assert_eq!(
            lifecycle.capabilities(RuntimeSupport::Supported, Grants::all()),
            LifecycleDirective::default()
        );
        assert!(lifecycle.toggle_off().stop_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Off);
    }

    fn restored_error(reason: &str) -> ComputerUseLifecycle {
        let mut stored = record(ComputerUsePhase::Error, true);
        stored.reason = Some(reason.to_owned());
        let mut lifecycle = ComputerUseLifecycle::from_record(&stored);
        lifecycle.recover_on_launch();
        lifecycle
    }

    #[test]
    fn only_known_transient_restored_errors_admit_one_launch_recovery() {
        for (reason, eligible) in [
            ("health_timeout", true),
            ("daemon_exited", true),
            ("socket_unreachable", true),
            ("spawn_failed", true),
            ("endpoint_busy", true),
            ("assets_invalid", false),
            ("driver_health_failed", false),
            ("state_unwritable", false),
            ("socket_path_too_long", false),
            ("endpoint_unremovable", false),
            ("bundle_identity", false),
            ("ax_capability", false),
            ("capture_failed", false),
            ("accessibility", false),
            ("future_error", false),
        ] {
            let mut lifecycle = restored_error(reason);
            assert!(
                !lifecycle
                    .retry_recovery(RuntimeSupport::Unknown, Grants::all(), Duration::ZERO, true)
                    .spawn_daemon
            );
            assert!(
                !lifecycle
                    .capabilities(RuntimeSupport::Supported, Grants::all())
                    .spawn_daemon
            );
            let first = lifecycle.retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, false);
            assert_eq!(first.spawn_daemon, eligible, "{reason}");
            assert!(!first.prompt_permissions && !first.spawn_permission_probe);
            for _ in 0..10 {
                lifecycle.recover_on_launch();
                assert!(
                    !lifecycle
                        .capabilities(RuntimeSupport::Supported, Grants::all())
                        .spawn_daemon
                );
                assert!(
                    !lifecycle
                        .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, true)
                        .spawn_daemon
                );
            }
        }
    }

    #[test]
    fn recovery_counts_real_starts_and_stays_terminal_after_three_even_when_time_advances() {
        let mut lifecycle = restored_error("health_timeout");
        lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, false)
                .spawn_daemon
        );
        for (failed_at, due_at, reason) in [(5, 35, "health_timeout"), (1040, 1160, "daemon_exited")] {
            let failure = lifecycle.startup_health(
                HealthResult::Unhealthy(reason.to_owned()),
                Duration::from_secs(failed_at),
            );
            assert!(
                !failure.spawn_daemon,
                "recovery must not multiply into the fast retry loop"
            );
            assert!(failure.stop_daemon && failure.write_state);
            assert_eq!(lifecycle.phase(), ComputerUsePhase::Starting);
            assert_eq!(lifecycle.reason(), Some(reason));
            for (now, visible) in [(due_at - 1, true), (due_at, false), (due_at + 1000, false)] {
                assert!(
                    !lifecycle
                        .retry_recovery(
                            RuntimeSupport::Supported,
                            Grants::all(),
                            Duration::from_secs(now),
                            visible
                        )
                        .spawn_daemon
                );
            }
            assert!(
                lifecycle
                    .retry_recovery(
                        RuntimeSupport::Supported,
                        Grants::all(),
                        Duration::from_secs(due_at + 1000),
                        true
                    )
                    .spawn_daemon
            );
            assert_eq!(
                lifecycle.retry_recovery(
                    RuntimeSupport::Supported,
                    Grants::all(),
                    Duration::from_secs(due_at + 1000),
                    true
                ),
                LifecycleDirective::default(),
                "another observation cannot cancel or duplicate an in-flight final attempt"
            );
        }
        assert!(
            !lifecycle
                .startup_health(
                    HealthResult::Unhealthy("socket_unreachable".to_owned()),
                    Duration::from_secs(2165)
                )
                .spawn_daemon
        );
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Error);
        assert_eq!(lifecycle.reason(), Some("socket_unreachable"));
        for now in [2165, 3600, 86400] {
            lifecycle.recover_on_launch();
            lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
            assert!(
                !lifecycle
                    .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(now), true)
                    .spawn_daemon
            );
            assert_eq!(lifecycle.phase(), ComputerUsePhase::Error);
        }
    }

    #[test]
    fn runtime_and_permission_recovery_preserve_backoff_and_grant_edges() {
        let mut lifecycle = restored_error("health_timeout");
        lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, false)
                .spawn_daemon
        );
        lifecycle.startup_health(
            HealthResult::Unhealthy("health_timeout".to_owned()),
            Duration::from_secs(5),
        );
        assert!(
            lifecycle
                .capabilities(RuntimeSupport::Unknown, Grants::all())
                .stop_daemon
        );
        assert!(
            !lifecycle
                .capabilities(RuntimeSupport::Supported, Grants::all())
                .spawn_daemon
        );
        assert!(
            !lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(34), true)
                .spawn_daemon
        );

        let missing = Grants {
            accessibility: true,
            screen_recording: false,
        };
        let denied = lifecycle.retry_recovery(RuntimeSupport::Supported, missing, Duration::from_secs(35), true);
        assert!(denied.write_state);
        assert!(!denied.spawn_daemon && !denied.prompt_permissions && !denied.spawn_permission_probe);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
        assert!(!lifecycle.observe_permissions(Grants::all()).spawn_daemon);
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(36), true)
                .spawn_daemon
        );
        lifecycle.startup_health(
            HealthResult::MissingGrant("screen_recording".to_owned()),
            Duration::from_secs(37),
        );
        for _ in 0..10 {
            assert_eq!(
                lifecycle.observe_permissions(Grants::all()),
                LifecycleDirective::default()
            );
            assert!(
                !lifecycle
                    .retry_recovery(
                        RuntimeSupport::Supported,
                        Grants::all(),
                        Duration::from_secs(1000),
                        true
                    )
                    .spawn_daemon
            );
        }
        lifecycle.observe_permissions(missing);
        assert!(!lifecycle.observe_permissions(Grants::all()).spawn_daemon);
        assert!(
            !lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(156), true)
                .spawn_daemon
        );
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(157), true)
                .spawn_daemon
        );
    }

    #[test]
    fn explicit_off_cancels_recovery_and_a_manual_start_keeps_its_own_authority() {
        let mut lifecycle = restored_error("health_timeout");
        lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, true)
                .spawn_daemon
        );
        lifecycle.startup_health(
            HealthResult::Unhealthy("health_timeout".to_owned()),
            Duration::from_secs(1),
        );
        assert!(lifecycle.toggle_off().stop_daemon);
        lifecycle.recover_on_launch();
        lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
        lifecycle.observe_permissions(Grants::all());
        assert!(
            !lifecycle
                .retry_recovery(
                    RuntimeSupport::Supported,
                    Grants::all(),
                    Duration::from_secs(1000),
                    true
                )
                .spawn_daemon
        );
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Off);
        assert!(!lifecycle.enabled());
        assert!(
            lifecycle
                .toggle_on(RuntimeSupport::Supported, Grants::all())
                .spawn_daemon
        );
        assert!(
            !lifecycle
                .retry_recovery(
                    RuntimeSupport::Supported,
                    Grants::all(),
                    Duration::from_secs(1001),
                    true
                )
                .spawn_daemon
        );
        assert!(
            lifecycle
                .startup_health(HealthResult::Pass, Duration::from_secs(1002))
                .write_state
        );
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Ready);
        assert_eq!(lifecycle.reason(), None);
    }

    #[test]
    fn successful_recovery_clears_the_error_but_does_not_refill_the_process_budget() {
        let mut lifecycle = restored_error("health_timeout");
        lifecycle.capabilities(RuntimeSupport::Supported, Grants::all());
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::ZERO, false)
                .spawn_daemon
        );
        lifecycle.startup_health(HealthResult::Pass, Duration::from_secs(1));
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Ready);
        assert_eq!(lifecycle.reason(), None);
        assert!(!lifecycle.recovering());

        // A later incident first uses the existing fast-failure budget.
        for second in [2, 3, 4] {
            lifecycle.daemon_failed("daemon_exited", Duration::from_secs(second));
        }
        assert!(lifecycle.recovering());
        assert!(
            !lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(33), true)
                .spawn_daemon
        );
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(34), true)
                .spawn_daemon
        );
        lifecycle.startup_health(
            HealthResult::Unhealthy("health_timeout".to_owned()),
            Duration::from_secs(35),
        );
        assert!(
            lifecycle
                .retry_recovery(RuntimeSupport::Supported, Grants::all(), Duration::from_secs(155), true)
                .spawn_daemon
        );
        lifecycle.startup_health(
            HealthResult::Unhealthy("health_timeout".to_owned()),
            Duration::from_secs(156),
        );
        assert_eq!(lifecycle.phase(), ComputerUsePhase::Error);
    }

    #[test]
    fn health_failures_persist_only_the_stable_reason_set() {
        for (raw, expected) in [
            ("spawn_failed", "spawn_failed"),
            ("socket_path_too_long", "socket_path_too_long"),
            ("daemon_exited", "daemon_exited"),
            ("health_timeout", "health_timeout"),
            ("endpoint_busy", "endpoint_busy"),
            ("endpoint_unremovable", "endpoint_unremovable"),
            ("socket_unreachable", "socket_unreachable"),
            ("bundle_identity", "bundle_identity"),
            ("ax_capability", "ax_capability"),
            ("elevated_runtime", "elevated_runtime"),
            ("session_unavailable", "session_unavailable"),
            ("session_locked", "session_locked"),
            ("session_mismatch", "session_mismatch"),
            ("pipe_unverified", "pipe_unverified"),
            ("daemon_stop_failed", "daemon_stop_failed"),
            ("capture_missing", "capture_failed"),
            ("capture_protocol", "capture_failed"),
            ("health_initialize", "driver_health_failed"),
            ("health_transport", "driver_health_failed"),
            ("health_protocol", "driver_health_failed"),
            ("health_tool_error", "driver_health_failed"),
            ("health_proxy_spawn", "driver_health_failed"),
            ("health_proxy_stdin", "driver_health_failed"),
            ("health_proxy_stdout", "driver_health_failed"),
            ("shutdown_requested", "driver_health_failed"),
            ("future_driver_failure", "driver_health_failed"),
        ] {
            let mut lifecycle = ComputerUseLifecycle::off();
            lifecycle.enabled = true;
            lifecycle.phase = ComputerUsePhase::Starting;

            lifecycle.startup_health(HealthResult::Unhealthy(raw.to_owned()), Duration::ZERO);

            assert_eq!(lifecycle.reason(), Some(expected), "raw reason: {raw}");

            let mut stored = record(ComputerUsePhase::Error, true);
            stored.reason = Some(raw.to_owned());
            let restored = ComputerUseLifecycle::from_record(&stored);
            assert_eq!(restored.reason(), Some(expected), "restored raw reason: {raw}");
        }
    }

    #[test]
    fn ready_requires_two_consecutive_unhealthy_ticks_but_grants_fail_once() {
        let mut lifecycle = ComputerUseLifecycle::off();
        lifecycle.enabled = true;
        lifecycle.phase = ComputerUsePhase::Ready;
        assert_eq!(
            lifecycle.ready_heartbeat(HealthResult::Unhealthy("socket_unreachable".to_owned()), Duration::ZERO,),
            LifecycleDirective::default()
        );
        let directive = lifecycle.ready_heartbeat(
            HealthResult::Unhealthy("socket_unreachable".to_owned()),
            Duration::from_secs(5),
        );
        assert!(directive.stop_daemon);
        assert!(directive.spawn_daemon);

        lifecycle.phase = ComputerUsePhase::Ready;
        let directive = lifecycle.ready_heartbeat(
            HealthResult::MissingGrant("accessibility".to_owned()),
            Duration::from_secs(10),
        );
        assert!(directive.stop_daemon);
        assert!(!directive.spawn_daemon);
        assert_eq!(lifecycle.phase(), ComputerUsePhase::NeedsPermission);
    }
}
