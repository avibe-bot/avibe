//! The desktop updater's last conclusion, published for the Runtime.
//!
//! Only the shell decides whether this computer can install a release: it owns
//! the update channel, skipped versions, signature checks, and updater
//! artifacts. After each completed check it records the result in
//! `update-status.json`, beside `computer-use.json`, and a desktop-managed
//! Runtime relays `latest` and `has_update` from that file to browsers
//! (`vibe/desktop_update_status.py`) without deciding anything itself.
//!
//! The check conclusion and a host-started install are orthogonal. Only the
//! latter carries a live shell owner or a bounded relaunch handoff.
//! The Runtime ignores unknown fields, so a newer shell never breaks an older
//! Runtime. This module knows nothing about Tauri.

use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use semver::Version;
use serde::{Deserialize, Serialize};

use crate::update::Channel;
use crate::update_control::{deserialize_control_status, ControlStatus};

const UPDATE_STATUS_SCHEMA_VERSION: u32 = 1;
pub const UPDATE_STATUS_FILE: &str = "update-status.json";
pub const DESKTOP_UPDATE_REQUEST_FILE: &str = "desktop-update-request.json";
const SHELL_CONNECTION_SCHEMA_VERSION: u32 = 1;
pub const SHELL_CONNECTION_FILE: &str = "shell-connection.json";
pub const REMOTE_REQUEST_MAX_AGE: chrono::Duration = chrono::Duration::minutes(30);

static TEMP_FILE_SEQUENCE: AtomicU64 = AtomicU64::new(0);

/// A completed check. In-flight phases (checking, downloading, installing) are
/// never persisted, so a recheck cannot make the web forget a known update. The
/// install handoff is not a result either: the next launch's check publishes it.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum UpdateStatusPhase {
    Current,
    Available,
    Disabled,
    Error,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RemoteRequestPhase {
    Requested,
    Acknowledged,
    Checking,
    AwaitingHost,
    Downloading,
    Installing,
    Restarting,
    Completed,
    Failed,
    Declined,
    Expired,
}

impl RemoteRequestPhase {
    pub fn is_terminal(self) -> bool {
        matches!(self, Self::Completed | Self::Failed | Self::Declined | Self::Expired)
    }
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub struct RemoteRequestStatus {
    pub request_id: String,
    pub target: String,
    pub phase: RemoteRequestPhase,
    pub progress: Option<u8>,
    pub error_code: Option<String>,
    pub updated_at: String,
}

impl RemoteRequestStatus {
    pub fn new(
        request_id: impl Into<String>,
        target: impl Into<String>,
        phase: RemoteRequestPhase,
        progress: Option<u8>,
        error_code: Option<String>,
        updated_at: SystemTime,
    ) -> Self {
        let progress = (phase == RemoteRequestPhase::Downloading).then_some(progress.unwrap_or(0));
        Self {
            request_id: request_id.into(),
            target: target.into(),
            phase,
            progress,
            error_code: error_code.filter(|error| !error.trim().is_empty()),
            updated_at: rfc3339(updated_at),
        }
    }

    fn valid(&self) -> bool {
        !self.request_id.trim().is_empty()
            && !self.target.trim().is_empty()
            && self.updated_at.parse::<chrono::DateTime<chrono::FixedOffset>>().is_ok()
            && self.progress.is_none_or(|progress| progress <= 100)
            && (self.phase == RemoteRequestPhase::Downloading || self.progress.is_none())
            && self.error_code.as_deref().is_none_or(|error| !error.trim().is_empty())
    }
}

fn deserialize_remote_request<'de, D>(deserializer: D) -> Result<Option<RemoteRequestStatus>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let value = Option::<serde_json::Value>::deserialize(deserializer)?;
    Ok(value.and_then(|value| {
        serde_json::from_value::<RemoteRequestStatus>(value)
            .ok()
            .filter(RemoteRequestStatus::valid)
    }))
}

fn deserialize_host_actions<'de, D>(deserializer: D) -> Result<Vec<String>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    let value = serde_json::Value::deserialize(deserializer)?;
    Ok(["check", "prereleases", "auto_update", "install"]
        .into_iter()
        .filter(|action| {
            value
                .as_array()
                .is_some_and(|items| items.iter().any(|item| item.as_str() == Some(action)))
        })
        .map(str::to_owned)
        .collect())
}

/// An install started by this shell, not an acknowledgement of a remote request.
/// The Runtime projects only the public phase, target and start time.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct LocalInstall {
    pub target: String,
    pub started_at: String,
    pub shell_pid: u32,
    pub restarting_at: Option<String>,
}

impl LocalInstall {
    pub fn start(target: String, now: SystemTime) -> Self {
        Self {
            target,
            started_at: chrono::DateTime::<chrono::Utc>::from(now).to_rfc3339(),
            shell_pid: std::process::id(),
            restarting_at: None,
        }
    }

    pub fn handoff(&mut self, now: SystemTime) {
        self.restarting_at = Some(chrono::DateTime::<chrono::Utc>::from(now).to_rfc3339());
    }
}

fn deserialize_local_install<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<LocalInstall>, D::Error> {
    let value = serde_json::Value::deserialize(deserializer)?;
    Ok(serde_json::from_value(value).ok())
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct UpdateStatusRecord {
    pub schema_version: u32,
    pub phase: UpdateStatusPhase,
    /// The app's own SemVer, not the Runtime's PEP 440 version.
    pub current: String,
    pub latest: Option<String>,
    pub channel: Channel,
    /// The shell's conclusion; readers copy it and never infer it.
    pub has_update: bool,
    /// RFC 3339 UTC.
    pub checked_at: String,
    /// Whether this host will install discovered updates automatically; absent
    /// on older records and on hosts that do not expose the policy.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub auto_update: Option<bool>,
    /// Legacy delivery hint. New shells set this true when their direct
    /// explicit-request path exists; it is not a stored permission and never
    /// means automatic updates.
    #[serde(default)]
    pub remote_install_allowed: bool,
    #[serde(
        default,
        deserialize_with = "deserialize_local_install",
        skip_serializing_if = "Option::is_none"
    )]
    pub install: Option<LocalInstall>,
    /// The last remote request, including terminal outcomes.
    #[serde(default, deserialize_with = "deserialize_remote_request")]
    pub remote_request: Option<RemoteRequestStatus>,
    #[serde(
        default,
        deserialize_with = "deserialize_host_actions",
        skip_serializing_if = "Vec::is_empty"
    )]
    pub host_actions: Vec<String>,
    #[serde(
        default,
        deserialize_with = "deserialize_control_status",
        skip_serializing_if = "Option::is_none"
    )]
    pub control_request: Option<ControlStatus>,
}

impl UpdateStatusRecord {
    /// The record for one completed check.
    ///
    /// Only `Available` claims an update, and a skipped version is still
    /// available. `Disabled` and `Error` reached no conclusion, so they carry no
    /// version: a release the shell could not verify is not one it can install.
    pub fn new(
        phase: UpdateStatusPhase,
        current: impl Into<String>,
        latest: Option<String>,
        channel: Channel,
        checked_at: SystemTime,
    ) -> Self {
        let latest = match phase {
            UpdateStatusPhase::Disabled | UpdateStatusPhase::Error => None,
            _ => latest.filter(|version| !version.trim().is_empty()),
        };
        Self {
            schema_version: UPDATE_STATUS_SCHEMA_VERSION,
            phase,
            current: current.into(),
            latest,
            channel,
            has_update: phase == UpdateStatusPhase::Available,
            checked_at: rfc3339(checked_at),
            auto_update: None,
            remote_install_allowed: false,
            install: None,
            remote_request: None,
            host_actions: Vec::new(),
            control_request: None,
        }
    }

    pub fn with_auto_update(mut self, enabled: Option<bool>) -> Self {
        self.auto_update = enabled;
        if enabled.is_some() {
            self.host_actions = vec![
                "check".into(),
                "prereleases".into(),
                "auto_update".into(),
                "install".into(),
            ];
        }
        self
    }

    pub fn with_remote(mut self, remote_install_allowed: bool, remote_request: Option<RemoteRequestStatus>) -> Self {
        self.remote_install_allowed = remote_install_allowed;
        self.remote_request = remote_request;
        self
    }

    pub fn with_control(mut self, control_request: Option<ControlStatus>) -> Self {
        // Installation is an exact-target explicit request, not a persistent
        // remote-install permission. Older readers use the legacy bool hint.
        self.host_actions = if self.auto_update.is_some() {
            vec![
                "check".into(),
                "prereleases".into(),
                "auto_update".into(),
                "install".into(),
            ]
        } else {
            vec!["check".into(), "prereleases".into(), "install".into()]
        };
        self.remote_install_allowed = true;
        self.control_request = control_request;
        self
    }

    /// Reconciles a persisted check record with the version of the app that is
    /// actually running (after a remote, local, or manual update, or after a
    /// rollback). Keeps `checked_at` and any terminal `remote_request` intact so
    /// the page still shows when the last check ran and what finished.
    pub fn reconcile_running_version(mut self, running: &str) -> Self {
        let running = running.trim();
        if running.is_empty() {
            return self;
        }
        self.current = running.to_owned();
        let running_ver = Version::parse(running).ok();
        if self.phase == UpdateStatusPhase::Available || self.has_update {
            let offer_ver = self.latest.as_deref().and_then(|v| Version::parse(v.trim()).ok());
            let offer_is_newer =
                matches!((&offer_ver, &running_ver), (Some(offer), Some(cur)) if offer.cmp_precedence(cur).is_gt());
            if offer_is_newer {
                self.phase = UpdateStatusPhase::Available;
                self.has_update = true;
            } else {
                self.phase = UpdateStatusPhase::Current;
                self.has_update = false;
                if !matches!((&offer_ver, &running_ver), (Some(offer), Some(cur)) if offer.cmp_precedence(cur).is_eq())
                {
                    self.latest = None;
                }
            }
        } else if self.phase == UpdateStatusPhase::Current {
            let latest_matches = self
                .latest
                .as_deref()
                .and_then(|v| Version::parse(v.trim()).ok())
                .zip(running_ver.as_ref())
                .is_some_and(|(latest, cur)| latest.cmp_precedence(cur).is_eq());
            if !latest_matches {
                self.latest = None;
            }
        }
        self
    }

    /// What the Runtime rejects (`vibe/desktop_update_status.py`), refused before writing.
    fn validate(&self) -> Result<(), String> {
        if self.schema_version != UPDATE_STATUS_SCHEMA_VERSION {
            return Err(format!("unsupported schema_version: {}", self.schema_version));
        }
        if self.has_update && self.latest.as_deref().is_none_or(|version| version.trim().is_empty()) {
            return Err("latest must be non-empty when has_update is true".to_owned());
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "lowercase")]
enum DesktopUpdateRequestState {
    Pending,
    Expired,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq)]
#[serde(deny_unknown_fields)]
pub struct DesktopUpdateRequest {
    pub schema_version: u32,
    pub request_id: String,
    pub target: String,
    state: DesktopUpdateRequestState,
    pub created_at: String,
    pub expires_at: String,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum DesktopUpdateRequestError {
    Invalid(String),
    Expired(DesktopUpdateRequest),
}

impl std::fmt::Display for DesktopUpdateRequestError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Invalid(error) => formatter.write_str(error),
            Self::Expired(_) => formatter.write_str("desktop update request expired"),
        }
    }
}

impl std::error::Error for DesktopUpdateRequestError {}

fn uuid_shaped(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes.len() == 36
        && [8, 13, 18, 23].into_iter().all(|index| bytes[index] == b'-')
        && bytes.iter().enumerate().all(|(index, byte)| {
            index == 8
                || index == 13
                || index == 18
                || index == 23
                || (byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())
        })
}

fn parse_timestamp(value: &str) -> Option<chrono::DateTime<chrono::Utc>> {
    value
        .parse::<chrono::DateTime<chrono::FixedOffset>>()
        .ok()
        .map(|moment| moment.with_timezone(&chrono::Utc))
}

impl DesktopUpdateRequest {
    pub fn is_pending(&self) -> bool {
        self.state == DesktopUpdateRequestState::Pending
    }

    pub fn parse(bytes: &[u8], now: SystemTime) -> Result<Self, DesktopUpdateRequestError> {
        let request: Self = serde_json::from_slice(bytes)
            .map_err(|_| DesktopUpdateRequestError::Invalid("invalid desktop update request".to_owned()))?;
        let parsed_target = Version::parse(&request.target);
        if request.schema_version != UPDATE_STATUS_SCHEMA_VERSION
            || !uuid_shaped(&request.request_id)
            || request.target.len() > 96
            || request.target.trim() != request.target
            || parsed_target.is_err()
            || parsed_target.is_ok_and(|version| version.to_string() != request.target)
        {
            return Err(DesktopUpdateRequestError::Invalid(
                "invalid desktop update request".to_owned(),
            ));
        }
        let now = chrono::DateTime::<chrono::Utc>::from(now);
        let Some(created_at) = parse_timestamp(&request.created_at) else {
            return Err(DesktopUpdateRequestError::Invalid(
                "invalid desktop update request timestamps".to_owned(),
            ));
        };
        let Some(expires_at) = parse_timestamp(&request.expires_at) else {
            return Err(DesktopUpdateRequestError::Invalid(
                "invalid desktop update request timestamps".to_owned(),
            ));
        };
        if created_at > now || expires_at <= created_at || expires_at - created_at > REMOTE_REQUEST_MAX_AGE {
            return Err(DesktopUpdateRequestError::Invalid(
                "invalid desktop update request timestamps".to_owned(),
            ));
        }
        if !request.is_pending() || expires_at <= now {
            return Err(DesktopUpdateRequestError::Expired(request));
        }
        Ok(request)
    }

    pub fn expires_at(&self) -> chrono::DateTime<chrono::Utc> {
        parse_timestamp(&self.expires_at).expect("validated desktop update request timestamp")
    }

    pub fn expires_in(&self, now: SystemTime) -> std::time::Duration {
        (self.expires_at() - chrono::DateTime::<chrono::Utc>::from(now))
            .to_std()
            .unwrap_or_default()
    }
}

pub fn parse_desktop_update_request(
    bytes: &[u8],
    now: SystemTime,
) -> Result<DesktopUpdateRequest, DesktopUpdateRequestError> {
    DesktopUpdateRequest::parse(bytes, now)
}

pub fn read_desktop_update_request(
    path: &std::path::Path,
    now: SystemTime,
) -> Result<DesktopUpdateRequest, DesktopUpdateRequestError> {
    let bytes = fs::read(path)
        .map_err(|_| DesktopUpdateRequestError::Invalid("desktop update request unavailable".to_owned()))?;
    parse_desktop_update_request(&bytes, now)
}

fn rfc3339(moment: SystemTime) -> String {
    let since_epoch = moment.duration_since(UNIX_EPOCH).unwrap_or_default();
    chrono::DateTime::from_timestamp(since_epoch.as_secs() as i64, 0)
        .map(|moment| moment.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
        .unwrap_or_default()
}

#[derive(Clone, Debug)]
pub struct UpdateStatusStore {
    path: PathBuf,
}

impl UpdateStatusStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    pub fn read(&self) -> io::Result<Option<UpdateStatusRecord>> {
        match fs::read(&self.path) {
            Ok(bytes) => {
                let record: UpdateStatusRecord = serde_json::from_slice(&bytes).map_err(io::Error::other)?;
                record
                    .validate()
                    .map_err(|error| io::Error::new(io::ErrorKind::InvalidData, error))?;
                Ok(Some(record))
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(error),
        }
    }

    /// Replaces the file atomically: a reader sees the previous record or this
    /// one, never a partial write.
    pub fn write(&self, record: &UpdateStatusRecord) -> io::Result<()> {
        record
            .validate()
            .map_err(|error| io::Error::new(io::ErrorKind::InvalidInput, error))?;
        let parent = self
            .path
            .parent()
            .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "status path has no parent"))?;
        fs::create_dir_all(parent)?;
        let suffix = TEMP_FILE_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let temporary = parent.join(format!(".{UPDATE_STATUS_FILE}.{}.{}.tmp", std::process::id(), suffix));
        let mut file = OpenOptions::new().create_new(true).write(true).open(&temporary)?;
        let mut payload = serde_json::to_vec(record).map_err(io::Error::other)?;
        payload.push(b'\n');
        if let Err(error) = (|| {
            file.write_all(&payload)?;
            file.sync_all()?;
            drop(file);
            fs::rename(&temporary, &self.path)
        })() {
            let _ = fs::remove_file(&temporary);
            return Err(error);
        }
        Ok(())
    }
}

/// Persisted marker beside `update-status.json` while the desktop shell is
/// detached from Avibe and passively reconnecting. Absent whenever the shell
/// is attached, stopped by the user, or not running.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ShellConnectionRecord {
    pub schema_version: u32,
    pub state: String,
    pub shell_pid: u32,
    pub started_at: String,
}

impl ShellConnectionRecord {
    pub fn reconnecting_now() -> Self {
        Self {
            schema_version: SHELL_CONNECTION_SCHEMA_VERSION,
            state: "reconnecting".to_owned(),
            shell_pid: std::process::id(),
            started_at: chrono::DateTime::<chrono::Utc>::from(SystemTime::now()).to_rfc3339(),
        }
    }
}

#[derive(Clone, Debug)]
pub struct ShellConnectionStore {
    path: PathBuf,
}

impl ShellConnectionStore {
    pub fn new(path: PathBuf) -> Self {
        Self { path }
    }

    pub fn set_reconnecting(&self) -> io::Result<()> {
        let record = ShellConnectionRecord::reconnecting_now();
        let payload = serde_json::to_vec(&record).map_err(io::Error::other)?;
        crate::trampoline::atomic_write_bytes(&self.path, &payload, true, None)
    }

    pub fn clear(&self) -> io::Result<()> {
        match fs::remove_file(&self.path) {
            Ok(()) => Ok(()),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            Err(error) => Err(error),
        }
    }

    pub fn read(&self) -> io::Result<Option<ShellConnectionRecord>> {
        match fs::read(&self.path) {
            Ok(bytes) => serde_json::from_slice::<ShellConnectionRecord>(&bytes)
                .map(Some)
                .map_err(io::Error::other),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(error) => Err(error),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicBool;
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    fn scratch_dir(label: &str) -> PathBuf {
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        let unique = COUNTER.fetch_add(1, Ordering::SeqCst);
        let dir = std::env::temp_dir().join(format!("avibe-update-status-{label}-{}-{unique}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).expect("scratch directory");
        dir
    }

    const AVAILABLE_FIXTURE: &str = include_str!("../../../tests/fixtures/desktop_update_status_available.json");

    fn at(seconds: u64) -> SystemTime {
        UNIX_EPOCH + Duration::from_secs(seconds)
    }

    fn available(latest: &str) -> UpdateStatusRecord {
        UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.2-rc.13",
            Some(latest.to_owned()),
            Channel::Test,
            at(1_792_550_160),
        )
    }

    fn written(store_dir: &std::path::Path) -> serde_json::Value {
        serde_json::from_slice(&fs::read(store_dir.join(UPDATE_STATUS_FILE)).expect("read")).expect("json")
    }

    #[test]
    fn an_available_record_is_written_in_the_runtime_shape() {
        let dir = scratch_dir("shape");
        let store = UpdateStatusStore::new(dir.join(UPDATE_STATUS_FILE));
        store.write(&available("3.2.3")).expect("write");

        // The document the Runtime relays in `tests/test_version_identity.py`.
        let shared: serde_json::Value = serde_json::from_str(AVAILABLE_FIXTURE).expect("fixture");
        let actual = written(&dir);
        for key in [
            "schema_version",
            "phase",
            "current",
            "latest",
            "channel",
            "has_update",
            "checked_at",
        ] {
            assert_eq!(actual[key], shared[key], "{key}");
        }
        assert_eq!(actual["remote_install_allowed"], false);
        assert_eq!(actual["remote_request"], serde_json::Value::Null);
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn only_available_claims_an_update_and_unconcluded_checks_carry_no_version() {
        for (phase, has_update, keeps_latest) in [
            (UpdateStatusPhase::Available, true, true),
            (UpdateStatusPhase::Current, false, true),
            (UpdateStatusPhase::Disabled, false, false),
            (UpdateStatusPhase::Error, false, false),
        ] {
            let record = UpdateStatusRecord::new(phase, "3.2.2", Some("3.2.3".to_owned()), Channel::Stable, at(0));
            assert_eq!(record.has_update, has_update, "{phase:?}");
            assert_eq!(record.latest.is_some(), keeps_latest, "{phase:?}");
        }
    }

    #[test]
    fn a_record_the_runtime_would_reject_is_never_written() {
        let dir = scratch_dir("reject");
        let store = UpdateStatusStore::new(dir.join(UPDATE_STATUS_FILE));
        store.write(&available("3.2.3")).expect("write");
        let before = written(&dir);
        for record in [
            UpdateStatusRecord {
                schema_version: 2,
                ..available("3.2.3")
            },
            UpdateStatusRecord {
                latest: None,
                ..available("3.2.3")
            },
            UpdateStatusRecord {
                latest: Some(" ".to_owned()),
                ..available("3.2.3")
            },
        ] {
            assert!(store.write(&record).is_err(), "{record:?}");
            assert_eq!(written(&dir), before, "a refused record leaves the last one");
        }
        fs::remove_dir_all(dir).expect("cleanup");
    }

    fn request_json(request_id: &str, target: &str, state: &str, created_at: &str, expires_at: &str) -> Vec<u8> {
        serde_json::to_vec(&serde_json::json!({
            "schema_version": 1,
            "request_id": request_id,
            "target": target,
            "state": state,
            "created_at": created_at,
            "expires_at": expires_at,
        }))
        .expect("request JSON")
    }

    fn request_now(value: &str) -> SystemTime {
        chrono::DateTime::parse_from_rfc3339(value).expect("timestamp").into()
    }

    #[test]
    fn request_parser_rejects_malformed_forged_state_stale_and_expired_input() {
        let valid = request_json(
            "123e4567-e89b-12d3-a456-426614174000",
            "3.2.4-rc.1",
            "pending",
            "2026-10-29T02:00:00Z",
            "2026-10-29T02:30:00Z",
        );
        let request = parse_desktop_update_request(&valid, request_now("2026-10-29T02:05:00Z")).unwrap();
        assert_eq!(request.request_id, "123e4567-e89b-12d3-a456-426614174000");

        for malformed in [
            request_json(
                "not-a-uuid",
                "3.2.4",
                "pending",
                "2026-10-29T02:00:00Z",
                "2026-10-29T02:30:00Z",
            ),
            request_json(
                "123E4567-e89b-12d3-a456-426614174000",
                "3.2.4",
                "pending",
                "2026-10-29T02:00:00Z",
                "2026-10-29T02:30:00Z",
            ),
            request_json(
                "123e4567-e89b-12d3-a456-426614174000",
                "v3.2.4",
                "pending",
                "2026-10-29T02:00:00Z",
                "2026-10-29T02:30:00Z",
            ),
            request_json(
                "123e4567-e89b-12d3-a456-426614174000",
                "3.2.4",
                "acknowledged",
                "2026-10-29T02:00:00Z",
                "2026-10-29T02:30:00Z",
            ),
            request_json(
                "123e4567-e89b-12d3-a456-426614174000",
                "3.2.4",
                "pending",
                "2026-10-29T02:30:00Z",
                "2026-10-29T02:00:00Z",
            ),
        ] {
            assert!(parse_desktop_update_request(&malformed, request_now("2026-10-29T02:05:00Z")).is_err());
        }

        let expired = request_json(
            "123e4567-e89b-12d3-a456-426614174000",
            "3.2.4",
            "pending",
            "2026-10-29T01:00:00Z",
            "2026-10-29T01:30:00Z",
        );
        assert!(matches!(
            parse_desktop_update_request(&expired, request_now("2026-10-29T02:05:00Z")),
            Err(DesktopUpdateRequestError::Expired(_))
        ));

        let explicitly_expired = request_json(
            "123e4567-e89b-12d3-a456-426614174000",
            "3.2.4",
            "expired",
            "2026-10-29T02:00:00Z",
            "2026-10-29T02:30:00Z",
        );
        assert!(matches!(
            parse_desktop_update_request(&explicitly_expired, request_now("2026-10-29T02:05:00Z")),
            Err(DesktopUpdateRequestError::Expired(_))
        ));
    }

    #[test]
    fn every_remote_status_field_degrades_without_losing_the_ordinary_result() {
        let cases = [
            ("request_id", "list", serde_json::json!([]), false),
            ("request_id", "object", serde_json::json!({}), false),
            ("request_id", "number", serde_json::json!(7), false),
            ("request_id", "null", serde_json::Value::Null, false),
            ("request_id", "opaque-string", serde_json::json!("opaque-request"), true),
            ("target", "list", serde_json::json!([]), false),
            ("target", "object", serde_json::json!({}), false),
            ("target", "number", serde_json::json!(7), false),
            ("target", "null", serde_json::Value::Null, false),
            ("target", "opaque-string", serde_json::json!("opaque-target"), true),
            ("phase", "list", serde_json::json!([]), false),
            ("phase", "object", serde_json::json!({}), false),
            ("phase", "number", serde_json::json!(7), false),
            ("phase", "null", serde_json::Value::Null, false),
            ("phase", "unknown-string", serde_json::json!("unknown"), false),
            ("progress", "list", serde_json::json!([]), false),
            ("progress", "object", serde_json::json!({}), false),
            ("progress", "out-of-range-number", serde_json::json!(101), false),
            ("progress", "null", serde_json::Value::Null, true),
            ("progress", "unknown-string", serde_json::json!("unknown"), false),
            ("error_code", "list", serde_json::json!([]), false),
            ("error_code", "object", serde_json::json!({}), false),
            ("error_code", "number", serde_json::json!(7), false),
            ("error_code", "null", serde_json::Value::Null, true),
            ("error_code", "opaque-string", serde_json::json!("unknown"), true),
            ("updated_at", "list", serde_json::json!([]), false),
            ("updated_at", "object", serde_json::json!({}), false),
            ("updated_at", "number", serde_json::json!(7), false),
            ("updated_at", "null", serde_json::Value::Null, false),
            ("updated_at", "unknown-string", serde_json::json!("unknown"), false),
        ];

        for (field, shape, field_value, kept) in cases {
            let mut value = serde_json::json!({
                "schema_version": 1,
                "phase": "available",
                "current": "3.2.3",
                "latest": "3.2.4",
                "channel": "test",
                "has_update": true,
                "checked_at": "2026-10-29T02:00:00Z",
                "remote_install_allowed": true,
                "remote_request": {
                    "request_id": "request-1",
                    "target": "3.2.4",
                    "phase": "downloading",
                    "progress": 42,
                    "error_code": null,
                    "updated_at": "2026-10-29T02:00:00Z"
                }
            });
            value["remote_request"][field] = field_value;
            let record: UpdateStatusRecord = serde_json::from_value(value).expect("ordinary status remains readable");

            assert_eq!(record.phase, UpdateStatusPhase::Available, "{field}-{shape}");
            assert_eq!(record.remote_request.is_some(), kept, "{field}-{shape}");
            assert!(record.remote_install_allowed, "{field}-{shape}");
        }
    }

    #[test]
    fn readers_never_observe_a_partial_replacement() {
        let dir = scratch_dir("atomic");
        let store = UpdateStatusStore::new(dir.join(UPDATE_STATUS_FILE));
        // Long enough that a non-atomic write would expose a torn prefix.
        let versions = ["3.2.3".to_owned(), format!("3.2.4-rc.{}", "9".repeat(4096))];
        store.write(&available(&versions[0])).expect("initial write");

        let done = Arc::new(AtomicBool::new(false));
        let reader = {
            let path = dir.join(UPDATE_STATUS_FILE);
            let versions = versions.clone();
            let done = Arc::clone(&done);
            std::thread::spawn(move || {
                let mut reads = 0;
                let mut missing_since: Option<Instant> = None;
                while !done.load(Ordering::SeqCst) || reads == 0 {
                    let bytes = match fs::read(&path) {
                        Ok(bytes) => bytes,
                        // A Windows rename is not atomic for a concurrent opener:
                        // the name can be missing, or refuse access, for a moment.
                        // The Runtime retries; the file must come back, complete.
                        Err(error) if cfg!(windows) && transient_open_error(&error) => {
                            let since = *missing_since.get_or_insert_with(Instant::now);
                            assert!(
                                since.elapsed() < Duration::from_secs(2),
                                "the file never came back: {error}"
                            );
                            continue;
                        }
                        Err(error) => panic!("the file is always present: {error}"),
                    };
                    missing_since = None;
                    let value: serde_json::Value = serde_json::from_slice(&bytes).expect("a complete record");
                    assert!(versions.iter().any(|version| value["latest"] == version.as_str()));
                    reads += 1;
                }
            })
        };
        for round in 0..200 {
            store.write(&available(&versions[round % 2])).expect("replace");
        }
        done.store(true, Ordering::SeqCst);
        reader.join().expect("reader thread");

        // The reader may stop inside a missing moment; the last record is there.
        assert_eq!(written(&dir)["latest"], versions[1].as_str());
        assert_eq!(
            leftovers(&dir),
            Vec::<std::ffi::OsString>::new(),
            "temporary files left behind"
        );
        fs::remove_dir_all(dir).expect("cleanup");
    }

    /// `ERROR_FILE_NOT_FOUND`, `ERROR_ACCESS_DENIED`, `ERROR_SHARING_VIOLATION`.
    fn transient_open_error(error: &io::Error) -> bool {
        matches!(error.raw_os_error(), Some(2 | 5 | 32))
    }

    fn leftovers(dir: &std::path::Path) -> Vec<std::ffi::OsString> {
        fs::read_dir(dir)
            .expect("list")
            .map(|entry| entry.expect("entry").file_name())
            .filter(|name| name != UPDATE_STATUS_FILE)
            .collect()
    }

    /// Whether a replacement lands while a reader holds the file open, by the
    /// reader's sharing. The Runtime reads with delete sharing
    /// (`config.atomic_io.read_snapshot`), so it never blocks a replacement. A
    /// reader without it (Python's plain `open`, some third-party scanners)
    /// makes the rename fail, and the shell logs and drops that record, as it
    /// always has; that is a stated limit, not handled here.
    #[cfg(windows)]
    #[test]
    fn only_a_reader_that_does_not_share_delete_blocks_a_replacement() {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_SHARE_READ: u32 = 0x1;
        const FILE_SHARE_WRITE: u32 = 0x2;
        const FILE_SHARE_DELETE: u32 = 0x4;

        let dir = scratch_dir("held");
        let path = dir.join(UPDATE_STATUS_FILE);
        let store = UpdateStatusStore::new(path.clone());
        store.write(&available("3.2.3")).expect("initial write");
        let open = |share| {
            OpenOptions::new()
                .read(true)
                .share_mode(share)
                .open(&path)
                .expect("reader")
        };

        let runtime_reader = open(FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE);
        store
            .write(&available("3.2.4"))
            .expect("a delete-sharing reader never blocks the replacement");
        assert_eq!(written(&dir)["latest"], "3.2.4");
        drop(runtime_reader);

        let plain_reader = open(FILE_SHARE_READ | FILE_SHARE_WRITE);
        assert!(
            store.write(&available("3.2.5")).is_err(),
            "a reader without delete sharing makes the rename fail"
        );
        assert_eq!(written(&dir)["latest"], "3.2.4", "the previous record stays whole");
        drop(plain_reader);

        assert_eq!(
            leftovers(&dir),
            Vec::<std::ffi::OsString>::new(),
            "temporary files left behind"
        );
        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn reconcile_running_version_updates_current_clears_stale_offer_and_keeps_completed_request() {
        let dir = scratch_dir("reconcile-rc25");
        let store = UpdateStatusStore::new(dir.join(UPDATE_STATUS_FILE));
        let completed = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000025",
            "3.2.15-rc.25",
            RemoteRequestPhase::Completed,
            None,
            None,
            at(1_798_232_974),
        );
        let old_record = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.15-rc.24",
            Some("3.2.15-rc.25".to_owned()),
            Channel::Test,
            at(1_798_232_913),
        )
        .with_remote(true, Some(completed.clone()));
        store.write(&old_record).expect("write old status");

        let reconciled = store
            .read()
            .expect("read")
            .expect("record")
            .reconcile_running_version("3.2.15-rc.25");
        store.write(&reconciled).expect("write reconciled");
        let saved = store.read().expect("read back").expect("saved");

        assert_eq!(saved.current, "3.2.15-rc.25");
        assert_eq!(saved.phase, UpdateStatusPhase::Current);
        assert!(!saved.has_update);
        assert_eq!(saved.latest.as_deref(), Some("3.2.15-rc.25"));
        assert_eq!(saved.checked_at, old_record.checked_at);
        assert_eq!(saved.remote_request, Some(completed));

        // Running an even newer version than the persisted offer clears stale `latest`.
        let jumped = old_record.reconcile_running_version("3.2.15-rc.26");
        assert_eq!(jumped.current, "3.2.15-rc.26");
        assert_eq!(jumped.phase, UpdateStatusPhase::Current);
        assert!(!jumped.has_update);
        assert_eq!(jumped.latest, None);

        fs::remove_dir_all(dir).expect("cleanup");
    }

    #[test]
    fn reconcile_running_version_keeps_newer_offer_and_handles_way_back() {
        let newer_offer = UpdateStatusRecord::new(
            UpdateStatusPhase::Available,
            "3.2.15-rc.24",
            Some("3.2.15-rc.26".to_owned()),
            Channel::Test,
            at(1_798_232_913),
        );
        let kept = newer_offer.reconcile_running_version("3.2.15-rc.25");
        assert_eq!(kept.current, "3.2.15-rc.25");
        assert_eq!(kept.phase, UpdateStatusPhase::Available);
        assert!(kept.has_update);
        assert_eq!(kept.latest.as_deref(), Some("3.2.15-rc.26"));

        // Way back after the failed rc.25 had already reconciled update-status.json to Current:
        // restored rc.24 writes its own version as current, keeps the rolled_back receipt, and
        // clears the contradictory latest=rc.25 on a Current record.
        let rolled_back_receipt = RemoteRequestStatus::new(
            "00000000-0000-4000-8000-000000000025",
            "3.2.15-rc.25",
            RemoteRequestPhase::Failed,
            None,
            Some("rolled_back".to_owned()),
            at(1_798_232_990),
        );
        let failed_rc25 = UpdateStatusRecord::new(
            UpdateStatusPhase::Current,
            "3.2.15-rc.25",
            Some("3.2.15-rc.25".to_owned()),
            Channel::Test,
            at(1_798_232_913),
        )
        .with_remote(true, Some(rolled_back_receipt.clone()));
        let restored = failed_rc25.reconcile_running_version("3.2.15-rc.24");
        assert_eq!(restored.current, "3.2.15-rc.24");
        assert_eq!(restored.phase, UpdateStatusPhase::Current);
        assert!(!restored.has_update);
        assert_eq!(restored.latest, None);
        assert_eq!(restored.remote_request, Some(rolled_back_receipt));

        // Persisted Error / Disabled also update `current` without fabricating a check.
        for phase in [UpdateStatusPhase::Error, UpdateStatusPhase::Disabled] {
            let previous = UpdateStatusRecord::new(phase, "3.2.15-rc.24", None, Channel::Test, at(1_798_232_913));
            let reconciled = previous.reconcile_running_version("3.2.15-rc.25");
            assert_eq!(reconciled.current, "3.2.15-rc.25");
            assert_eq!(reconciled.phase, phase);
            assert!(!reconciled.has_update);
            assert_eq!(reconciled.latest, None);
        }
    }

    #[test]
    fn shell_connection_store_writes_reads_and_clears_atomically() {
        let dir = scratch_dir("shell-connection");
        let store = ShellConnectionStore::new(dir.join(SHELL_CONNECTION_FILE));
        assert_eq!(store.read().unwrap(), None);
        store.clear().unwrap(); // idempotent when absent

        store.set_reconnecting().unwrap();
        let record = store.read().unwrap().expect("reconnecting record present");
        assert_eq!(record.schema_version, SHELL_CONNECTION_SCHEMA_VERSION);
        assert_eq!(record.state, "reconnecting");
        assert_eq!(record.shell_pid, std::process::id());
        assert!(chrono::DateTime::parse_from_rfc3339(&record.started_at).is_ok());

        store.clear().unwrap();
        assert_eq!(store.read().unwrap(), None);
        fs::remove_dir_all(dir).expect("cleanup");
    }
}
