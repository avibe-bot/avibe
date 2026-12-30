//! Loopback `/api/health` observation and Keychain recovery helpers for Avibe Desktop.
//!
//! Strictly separate from `health.rs` (`/ready`'s frozen 5-key allowlist is never touched).
//! Polls `GET <origin>/api/health` while Serving, parses `system_credentials.remote_access`
//! and `system_credentials.remote_access_since`, deduplicates the one pause notification
//! per incident across Desktop relaunches, and invokes `POST /api/vault/avault-authorization`
//! with CSRF protection when the user triggers recovery from the tray menu or notification.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Duration;

use reqwest::header::{COOKIE, ORIGIN};
use serde::{Deserialize, Serialize};

use crate::LoopbackOrigin;

/// Interval between `GET /api/health` observations while the Runtime is Serving.
pub const POLL_INTERVAL: Duration = Duration::from_secs(15);
/// Interval between `GET /api/vault/avault-authorization` polls while an unlock is running.
pub const AUTHORIZATION_POLL_INTERVAL: Duration = Duration::from_millis(1_500);
/// Monotonic wall-clock deadline for an in-flight unlock attempt (~10 minutes, matching Runtime timeout).
pub const AUTHORIZATION_DEADLINE: Duration = Duration::from_secs(600);
/// Stable OS notification identifier so recovery can withdraw it even across Desktop relaunches.
pub const REMOTE_ACCESS_PAUSED_NOTIFICATION_ID: &str = "avibe:remote-access-paused";
/// State file persisted in the Desktop state directory for cross-relaunch incident dedup.
pub const REMOTE_ACCESS_PAUSED_STATE_FILE: &str = "remote-access-paused-notice.json";

const HEALTH_PATH: &str = "/api/health";
const CSRF_PATH: &str = "/api/csrf-token";
const AUTHORIZE_PATH: &str = "/api/vault/avault-authorization";
const HTTP_TIMEOUT: Duration = Duration::from_secs(5);
/// Hard cap on any loopback JSON response read by this module (64 KiB).
const MAX_RESPONSE_BYTES: usize = 64 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RemoteAccessCredentialState {
    Ok,
    NeedsMacApproval,
    OutsideGuiSession,
    NeedsReentry,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RemoteAccessHealthObservation {
    pub state: RemoteAccessCredentialState,
    pub since: Option<String>,
}

#[derive(Deserialize)]
struct HealthEnvelope {
    #[serde(default)]
    ok: bool,
    system_credentials: Option<SystemCredentialsEnvelope>,
}

#[derive(Deserialize)]
struct SystemCredentialsEnvelope {
    remote_access: Option<String>,
    remote_access_since: Option<String>,
}

/// Parses `GET /api/health` into a remote-access credential observation.
///
/// Older Runtimes that do not emit `system_credentials.remote_access` are treated
/// gracefully as `Ok` so the Desktop app stays quiet on older builds. Unrecognized
/// state strings or non-`ok` responses return `None`.
pub fn parse_remote_access_health(bytes: &[u8]) -> Option<RemoteAccessHealthObservation> {
    let envelope: HealthEnvelope = serde_json::from_slice(bytes).ok()?;
    if !envelope.ok {
        return None;
    }
    let Some(creds) = envelope.system_credentials else {
        return Some(RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::Ok,
            since: None,
        });
    };
    let state = match creds.remote_access.as_deref() {
        None | Some("ok") => RemoteAccessCredentialState::Ok,
        Some("needs_mac_approval") => RemoteAccessCredentialState::NeedsMacApproval,
        Some("outside_gui_session") => RemoteAccessCredentialState::OutsideGuiSession,
        Some("needs_reentry") => RemoteAccessCredentialState::NeedsReentry,
        Some(_) => return None,
    };
    let since = creds
        .remote_access_since
        .map(|value| value.trim().to_owned())
        .filter(|value| !value.is_empty());
    Some(RemoteAccessHealthObservation { state, since })
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum NotificationAction {
    None,
    /// Post the single notification for this `needs_mac_approval` incident.
    Notify {
        identifier: String,
        incident_key: String,
    },
    /// Withdraw any active pause notification now that `remote_access` is no longer waiting on approval.
    Withdraw {
        identifier: String,
    },
}

#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
struct PersistedIncidentState {
    #[serde(default)]
    notified_since: Option<String>,
    #[serde(default)]
    posted: bool,
}

/// Deduplicates the macOS "Remote access is paused" notification by `remote_access_since`
/// across Desktop relaunches, suppresses posting while the main window is in front or
/// Desktop notifications are disabled, rolls back on OS refusal, and withdraws the
/// notification once `remote_access` returns to `ok`.
pub struct RemoteAccessNotificationTracker {
    path: PathBuf,
    state: PersistedIncidentState,
}

impl RemoteAccessNotificationTracker {
    pub fn load(state_directory: &Path) -> Self {
        let path = state_directory.join(REMOTE_ACCESS_PAUSED_STATE_FILE);
        let state = std::fs::read(&path)
            .ok()
            .and_then(|bytes| serde_json::from_slice::<PersistedIncidentState>(&bytes).ok())
            .unwrap_or_default();
        Self { path, state }
    }

    pub fn observe(
        &mut self,
        observation: &RemoteAccessHealthObservation,
        main_window_focused: bool,
        notifications_enabled: bool,
    ) -> NotificationAction {
        match observation.state {
            RemoteAccessCredentialState::NeedsMacApproval => {
                let incident_key = observation.since.as_deref().unwrap_or("paused").to_owned();
                if self.state.notified_since.as_deref() == Some(incident_key.as_str()) {
                    return NotificationAction::None;
                }
                if !notifications_enabled || main_window_focused {
                    return NotificationAction::None;
                }
                self.state.notified_since = Some(incident_key.clone());
                self.state.posted = true;
                self.persist();
                NotificationAction::Notify {
                    identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
                    incident_key,
                }
            }
            RemoteAccessCredentialState::Ok => {
                let should_withdraw = self.state.posted || self.state.notified_since.is_some();
                if should_withdraw {
                    self.state = PersistedIncidentState::default();
                    self.persist();
                    return NotificationAction::Withdraw {
                        identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
                    };
                }
                NotificationAction::None
            }
            RemoteAccessCredentialState::OutsideGuiSession | RemoteAccessCredentialState::NeedsReentry => {
                if self.state.posted {
                    self.state.posted = false;
                    self.persist();
                    return NotificationAction::Withdraw {
                        identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
                    };
                }
                NotificationAction::None
            }
        }
    }

    /// Reverts the persisted incident mark when the OS refuses notification submission
    /// (e.g. permission denied or delivery error), so a refused post never sticks as `posted: true`.
    pub fn revert_notified(&mut self, incident_key: &str) {
        if self.state.notified_since.as_deref() == Some(incident_key) {
            self.state = PersistedIncidentState::default();
            self.persist();
        }
    }

    fn persist(&self) {
        if let Some(parent) = self.path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let Ok(bytes) = serde_json::to_vec(&self.state) else {
            return;
        };
        let temporary = self.path.with_extension("tmp");
        let write_result = write_private_file(&temporary, &bytes);
        if write_result.is_ok() {
            if std::fs::rename(&temporary, &self.path).is_err() {
                let _ = std::fs::remove_file(&temporary);
            }
        } else {
            let _ = std::fs::remove_file(&temporary);
        }
    }
}

fn write_private_file(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(path)?;
    file.write_all(bytes)?;
    file.flush()
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AuthorizationOutcome {
    Started { attempt_id: Option<String> },
    Succeeded,
    Failed(Option<String>),
    RequestFailed,
    Cancelled,
}

#[derive(Deserialize)]
struct AuthorizationResponse {
    #[serde(default)]
    required: Option<bool>,
    attempt: Option<AuthorizationAttempt>,
    login_session_state: Option<String>,
}

#[derive(Deserialize)]
struct AuthorizationAttempt {
    id: Option<String>,
    state: Option<String>,
    reason: Option<String>,
}

#[derive(Deserialize)]
struct CsrfTokenResponse {
    csrf_token: String,
}

/// Classifies an `/api/vault/avault-authorization` response.
///
/// When `expected_attempt_id` is `Some(id)` (subsequent GET polls for a started attempt),
/// a missing or replaced attempt is treated as indeterminate (`Failed`) rather than
/// letting `required: false` falsely confirm success for another attempt.
pub fn parse_authorization_outcome(bytes: &[u8], expected_attempt_id: Option<&str>) -> AuthorizationOutcome {
    let Ok(parsed) = serde_json::from_slice::<AuthorizationResponse>(bytes) else {
        return AuthorizationOutcome::RequestFailed;
    };
    if let Some(expected_id) = expected_attempt_id {
        let Some(attempt) = parsed.attempt else {
            return AuthorizationOutcome::Failed(Some("attempt_missing".to_owned()));
        };
        if attempt.id.as_deref() != Some(expected_id) {
            return AuthorizationOutcome::Failed(Some("attempt_replaced".to_owned()));
        }
        return match attempt.state.as_deref() {
            Some("running") => AuthorizationOutcome::Started { attempt_id: attempt.id },
            Some("succeeded") => AuthorizationOutcome::Succeeded,
            Some("failed") => AuthorizationOutcome::Failed(attempt.reason),
            _ => AuthorizationOutcome::Failed(None),
        };
    }

    if let Some(attempt) = parsed.attempt {
        match attempt.state.as_deref() {
            Some("running") => {
                return AuthorizationOutcome::Started { attempt_id: attempt.id };
            }
            Some("succeeded") => return AuthorizationOutcome::Succeeded,
            Some("failed") => return AuthorizationOutcome::Failed(attempt.reason),
            _ => {}
        }
    }
    if matches!(
        parsed.login_session_state.as_deref(),
        Some("stale_login_session" | "no_gui_session" | "outside_gui_session")
    ) {
        return AuthorizationOutcome::Failed(parsed.login_session_state);
    }
    if parsed.required == Some(false) {
        return AuthorizationOutcome::Succeeded;
    }
    AuthorizationOutcome::Failed(None)
}

fn is_terminal_http_status(status: reqwest::StatusCode) -> bool {
    matches!(status.as_u16(), 401 | 403 | 404 | 409 | 422)
}

async fn read_bounded_body(mut response: reqwest::Response) -> Option<Vec<u8>> {
    if response.status().is_redirection() {
        return None;
    }
    if response
        .content_length()
        .is_some_and(|length| length > MAX_RESPONSE_BYTES as u64)
    {
        return None;
    }
    let mut body = Vec::new();
    while let Some(chunk) = response.chunk().await.ok()? {
        if body.len().saturating_add(chunk.len()) > MAX_RESPONSE_BYTES {
            return None;
        }
        body.extend_from_slice(&chunk);
    }
    Some(body)
}

pub fn build_loopback_client() -> Result<reqwest::Client, reqwest::Error> {
    reqwest::Client::builder()
        // Never follow redirects from a loopback endpoint; an unrelated local
        // listener must not redirect credentials or health checks elsewhere.
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .timeout(HTTP_TIMEOUT)
        .build()
}

pub async fn fetch_remote_access_health(
    client: &reqwest::Client,
    origin: &LoopbackOrigin,
) -> Option<RemoteAccessHealthObservation> {
    let url = format!("{}{}", origin.as_str(), HEALTH_PATH);
    let response = client.get(&url).send().await.ok()?;
    if !response.status().is_success() || response.status().is_redirection() {
        return None;
    }
    let bytes = read_bounded_body(response).await?;
    parse_remote_access_health(&bytes)
}

pub async fn trigger_avault_authorization(client: &reqwest::Client, origin: &LoopbackOrigin) -> AuthorizationOutcome {
    let csrf_url = format!("{}{}", origin.as_str(), CSRF_PATH);
    let csrf_response = match client.get(&csrf_url).send().await {
        Ok(res) if res.status().is_success() && !res.status().is_redirection() => res,
        _ => return AuthorizationOutcome::RequestFailed,
    };
    let Some(csrf_bytes) = read_bounded_body(csrf_response).await else {
        return AuthorizationOutcome::RequestFailed;
    };
    let Ok(csrf) = serde_json::from_slice::<CsrfTokenResponse>(&csrf_bytes) else {
        return AuthorizationOutcome::RequestFailed;
    };

    let authorize_url = format!("{}{}", origin.as_str(), AUTHORIZE_PATH);
    let response = match client
        .post(&authorize_url)
        .header(ORIGIN, origin.as_str())
        .header(COOKIE, format!("vibe_csrf_token={}", csrf.csrf_token))
        .header("x-vibe-csrf-token", &csrf.csrf_token)
        .json(&serde_json::json!({}))
        .send()
        .await
    {
        Ok(res) => res,
        Err(_) => return AuthorizationOutcome::RequestFailed,
    };
    if !response.status().is_success() || response.status().is_redirection() {
        return AuthorizationOutcome::RequestFailed;
    }
    let Some(bytes) = read_bounded_body(response).await else {
        return AuthorizationOutcome::RequestFailed;
    };
    parse_authorization_outcome(&bytes, None)
}

pub async fn poll_avault_authorization_until_settled(
    client: &reqwest::Client,
    origin: &LoopbackOrigin,
    poll_interval: Duration,
    deadline: Duration,
    is_cancelled: impl Fn() -> bool,
) -> AuthorizationOutcome {
    if is_cancelled() {
        return AuthorizationOutcome::Cancelled;
    }
    let started = tokio::time::Instant::now();
    let initial = trigger_avault_authorization(client, origin).await;
    let attempt_id = match initial {
        AuthorizationOutcome::Started { attempt_id } => attempt_id,
        other => return other,
    };
    let status_url = format!("{}{}", origin.as_str(), AUTHORIZE_PATH);
    while started.elapsed() < deadline {
        if is_cancelled() {
            return AuthorizationOutcome::Cancelled;
        }
        let remaining = deadline.saturating_sub(started.elapsed());
        if remaining.is_zero() {
            break;
        }
        tokio::time::sleep(poll_interval.min(remaining)).await;
        if is_cancelled() {
            return AuthorizationOutcome::Cancelled;
        }
        let Ok(response) = client.get(&status_url).send().await else {
            continue;
        };
        let status = response.status();
        if status.is_redirection() || is_terminal_http_status(status) {
            return AuthorizationOutcome::RequestFailed;
        }
        if !status.is_success() {
            continue;
        }
        let Some(bytes) = read_bounded_body(response).await else {
            continue;
        };
        let outcome = parse_authorization_outcome(&bytes, attempt_id.as_deref());
        if !matches!(outcome, AuthorizationOutcome::Started { .. }) {
            return outcome;
        }
    }
    AuthorizationOutcome::Failed(Some("timed_out".to_owned()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    #[test]
    fn parses_all_remote_access_health_states_and_gracefully_ignores_older_runtimes() {
        assert_eq!(
            parse_remote_access_health(
                br#"{"ok":true,"system_credentials":{"state":"ok","affected_platforms":[],"remote_access":"ok","remote_access_since":null}}"#
            ),
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::Ok,
                since: None,
            })
        );
        assert_eq!(
            parse_remote_access_health(
                br#"{"ok":true,"system_credentials":{"state":"needs_mac_approval","affected_platforms":[],"remote_access":"needs_mac_approval","remote_access_since":"2026-12-23T12:00:00+00:00"}}"#
            ),
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::NeedsMacApproval,
                since: Some("2026-12-23T12:00:00+00:00".to_owned()),
            })
        );
        assert_eq!(
            parse_remote_access_health(
                br#"{"ok":true,"system_credentials":{"state":"outside_gui_session","affected_platforms":[],"remote_access":"outside_gui_session","remote_access_since":"2026-12-23T12:05:00+00:00"}}"#
            ),
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::OutsideGuiSession,
                since: Some("2026-12-23T12:05:00+00:00".to_owned()),
            })
        );
        assert_eq!(
            parse_remote_access_health(
                br#"{"ok":true,"system_credentials":{"state":"needs_reentry","affected_platforms":[],"remote_access":"needs_reentry"}}"#
            ),
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::NeedsReentry,
                since: None,
            })
        );
        // Older Runtime without `remote_access` field is ignored gracefully as Ok.
        assert_eq!(
            parse_remote_access_health(br#"{"ok":true,"system_credentials":{"state":"ok","affected_platforms":[]}}"#),
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::Ok,
                since: None,
            })
        );
        // Older Runtime without `system_credentials` object at all.
        assert_eq!(
            parse_remote_access_health(br#"{"ok":true}"#),
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::Ok,
                since: None,
            })
        );
        // Unknown remote_access state or ok:false fails closed.
        assert_eq!(
            parse_remote_access_health(
                br#"{"ok":true,"system_credentials":{"state":"ok","remote_access":"future_unknown"}}"#
            ),
            None
        );
        assert_eq!(parse_remote_access_health(br#"{"ok":false}"#), None);
    }

    #[test]
    fn deduplicates_by_remote_access_since_across_relaunches_honors_disabled_and_reverts_on_refusal() {
        let dir = tempfile::tempdir().expect("tempdir");
        let paused_1 = RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::NeedsMacApproval,
            since: Some("2026-12-23T12:00:00+00:00".to_owned()),
        };
        let ok = RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::Ok,
            since: None,
        };

        let mut tracker = RemoteAccessNotificationTracker::load(dir.path());
        // Disabled notifications must NOT consume or persist the incident.
        assert_eq!(tracker.observe(&paused_1, false, false), NotificationAction::None);
        // Foreground window suppresses notification without consuming it.
        assert_eq!(tracker.observe(&paused_1, true, true), NotificationAction::None);

        // Background window with notifications enabled emits once.
        assert_eq!(
            tracker.observe(&paused_1, false, true),
            NotificationAction::Notify {
                identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
                incident_key: "2026-12-23T12:00:00+00:00".to_owned(),
            }
        );

        // Verify state file has 0o600 permissions on Unix.
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let meta = std::fs::metadata(dir.path().join(REMOTE_ACCESS_PAUSED_STATE_FILE)).expect("meta");
            assert_eq!(meta.permissions().mode() & 0o777, 0o600);
        }

        // If OS refuses submission, reverting allows a subsequent attempt once permission is granted.
        tracker.revert_notified("2026-12-23T12:00:00+00:00");
        assert_eq!(
            tracker.observe(&paused_1, false, true),
            NotificationAction::Notify {
                identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
                incident_key: "2026-12-23T12:00:00+00:00".to_owned(),
            }
        );
        assert_eq!(tracker.observe(&paused_1, false, true), NotificationAction::None);

        // Simulated Desktop relaunch: same remote_access_since stays deduped.
        let mut relaunched = RemoteAccessNotificationTracker::load(dir.path());
        assert_eq!(relaunched.observe(&paused_1, false, true), NotificationAction::None);

        // Returning to Ok withdraws the notification and emits nothing on success.
        assert_eq!(
            relaunched.observe(&ok, false, true),
            NotificationAction::Withdraw {
                identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
            }
        );
        assert_eq!(relaunched.observe(&ok, false, true), NotificationAction::None);

        // A later incident (even after another relaunch) notifies once again.
        let paused_2 = RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::NeedsMacApproval,
            since: Some("2026-12-23T15:00:00+00:00".to_owned()),
        };
        let mut relaunched_again = RemoteAccessNotificationTracker::load(dir.path());
        assert_eq!(
            relaunched_again.observe(&paused_2, false, true),
            NotificationAction::Notify {
                identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
                incident_key: "2026-12-23T15:00:00+00:00".to_owned(),
            }
        );
    }

    #[test]
    fn outside_gui_session_and_needs_reentry_never_post_unlock_notification_and_withdraw_stale_one() {
        let dir = tempfile::tempdir().expect("tempdir");
        let mut tracker = RemoteAccessNotificationTracker::load(dir.path());
        let outside = RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::OutsideGuiSession,
            since: Some("2026-12-23T12:00:00+00:00".to_owned()),
        };
        let damaged = RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::NeedsReentry,
            since: Some("2026-12-23T12:00:00+00:00".to_owned()),
        };
        assert_eq!(tracker.observe(&outside, false, true), NotificationAction::None);
        assert_eq!(tracker.observe(&damaged, false, true), NotificationAction::None);

        let paused = RemoteAccessHealthObservation {
            state: RemoteAccessCredentialState::NeedsMacApproval,
            since: Some("2026-12-23T12:01:00+00:00".to_owned()),
        };
        assert!(matches!(
            tracker.observe(&paused, false, true),
            NotificationAction::Notify { .. }
        ));
        // Transitioning to outside_gui_session withdraws the now-stale unlock notification.
        assert_eq!(
            tracker.observe(&outside, false, true),
            NotificationAction::Withdraw {
                identifier: REMOTE_ACCESS_PAUSED_NOTIFICATION_ID.to_owned(),
            }
        );
    }

    #[test]
    fn rejects_missing_or_replaced_attempt_id_even_when_required_is_false() {
        assert_eq!(
            parse_authorization_outcome(br#"{"ok":true,"required":false,"attempt":null}"#, Some("att_1")),
            AuthorizationOutcome::Failed(Some("attempt_missing".to_owned()))
        );
        assert_eq!(
            parse_authorization_outcome(
                br#"{"ok":true,"required":false,"attempt":{"id":"att_other","state":"succeeded"}}"#,
                Some("att_1")
            ),
            AuthorizationOutcome::Failed(Some("attempt_replaced".to_owned()))
        );
        assert_eq!(
            parse_authorization_outcome(
                br#"{"ok":true,"required":false,"attempt":{"id":"att_1","state":"succeeded"}}"#,
                Some("att_1")
            ),
            AuthorizationOutcome::Succeeded
        );
    }

    #[tokio::test]
    async fn polls_health_and_triggers_csrf_protected_authorization_with_attempt_id_correlation() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let port = listener.local_addr().expect("addr").port();
        let origin = LoopbackOrigin::parse(&format!("http://127.0.0.1:{port}")).expect("origin");

        let server = tokio::spawn(async move {
            let mut auth_gets = 0usize;
            for _ in 0..5 {
                let (mut stream, _) = listener.accept().await.expect("accept");
                let mut buf = vec![0u8; 4096];
                let n = stream.read(&mut buf).await.expect("read");
                let req = String::from_utf8_lossy(&buf[..n]);
                let first_line = req.lines().next().unwrap_or_default();
                let (status, body) = if first_line.starts_with("GET /api/health ") {
                    (
                        "200 OK",
                        r#"{"ok":true,"system_credentials":{"state":"needs_mac_approval","affected_platforms":[],"remote_access":"needs_mac_approval","remote_access_since":"2026-12-23T12:00:00Z"}}"#,
                    )
                } else if first_line.starts_with("GET /api/csrf-token ") {
                    ("200 OK", r#"{"csrf_token":"tok123"}"#)
                } else if first_line.starts_with("POST /api/vault/avault-authorization ") {
                    assert!(req.to_ascii_lowercase().contains("x-vibe-csrf-token: tok123"));
                    assert!(req.to_ascii_lowercase().contains("cookie: vibe_csrf_token=tok123"));
                    (
                        "200 OK",
                        r#"{"ok":true,"required":true,"attempt":{"id":"att_42","state":"running"}}"#,
                    )
                } else if first_line.starts_with("GET /api/vault/avault-authorization ") {
                    auth_gets += 1;
                    if auth_gets == 1 {
                        (
                            "200 OK",
                            r#"{"ok":true,"required":true,"attempt":{"id":"att_42","state":"running"}}"#,
                        )
                    } else {
                        (
                            "200 OK",
                            r#"{"ok":true,"required":false,"attempt":{"id":"att_42","state":"succeeded"}}"#,
                        )
                    }
                } else {
                    ("404 Not Found", r#"{"error":"not_found"}"#)
                };
                let reply = format!(
                    "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                stream.write_all(reply.as_bytes()).await.expect("write");
            }
        });

        let client = build_loopback_client().expect("client");
        let obs = fetch_remote_access_health(&client, &origin).await;
        assert_eq!(
            obs,
            Some(RemoteAccessHealthObservation {
                state: RemoteAccessCredentialState::NeedsMacApproval,
                since: Some("2026-12-23T12:00:00Z".to_owned()),
            })
        );

        let outcome = poll_avault_authorization_until_settled(
            &client,
            &origin,
            Duration::from_millis(5),
            Duration::from_secs(2),
            || false,
        )
        .await;
        assert_eq!(outcome, AuthorizationOutcome::Succeeded);
        server.await.expect("server");
    }

    #[tokio::test]
    async fn fails_closed_on_3xx_redirect_oversized_content_length_and_oversized_chunked_body() {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let port = listener.local_addr().expect("addr").port();
        let origin = LoopbackOrigin::parse(&format!("http://127.0.0.1:{port}")).expect("origin");

        let server = tokio::spawn(async move {
            // 1. 302 redirect on /api/health
            {
                let (mut stream, _) = listener.accept().await.expect("accept 1");
                let mut buf = vec![0u8; 2048];
                let _ = stream.read(&mut buf).await;
                let reply = "HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/evil\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
                stream.write_all(reply.as_bytes()).await.expect("write 1");
            }
            // 2. Oversized Content-Length (> 64 KiB)
            {
                let (mut stream, _) = listener.accept().await.expect("accept 2");
                let mut buf = vec![0u8; 2048];
                let _ = stream.read(&mut buf).await;
                let oversized_len = MAX_RESPONSE_BYTES + 16;
                let reply = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {oversized_len}\r\nConnection: close\r\n\r\n"
                );
                let _ = stream.write_all(reply.as_bytes()).await;
            }
            // 3. Oversized chunked streaming response (> 64 KiB without Content-Length)
            {
                let (mut stream, _) = listener.accept().await.expect("accept 3");
                let mut buf = vec![0u8; 2048];
                let _ = stream.read(&mut buf).await;
                let header = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n";
                let _ = stream.write_all(header.as_bytes()).await;
                let chunk_data = vec![b' '; 32 * 1024];
                let chunk_hdr = format!("{:x}\r\n", chunk_data.len());
                for _ in 0..3 {
                    if stream.write_all(chunk_hdr.as_bytes()).await.is_err() {
                        break;
                    }
                    if stream.write_all(&chunk_data).await.is_err() {
                        break;
                    }
                    if stream.write_all(b"\r\n").await.is_err() {
                        break;
                    }
                }
                let _ = stream.write_all(b"0\r\n\r\n").await;
            }
        });

        let client = build_loopback_client().expect("client");
        assert_eq!(fetch_remote_access_health(&client, &origin).await, None);
        assert_eq!(fetch_remote_access_health(&client, &origin).await, None);
        assert_eq!(fetch_remote_access_health(&client, &origin).await, None);
        server.await.expect("server");
    }

    #[tokio::test]
    async fn exits_immediately_on_terminal_403_and_respects_monotonic_deadline() {
        // Case 1: terminal 403 exits immediately on first GET without retrying.
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind 403");
        let port = listener.local_addr().expect("addr").port();
        let origin = LoopbackOrigin::parse(&format!("http://127.0.0.1:{port}")).expect("origin");

        let server = tokio::spawn(async move {
            for _ in 0..3 {
                let (mut stream, _) = listener.accept().await.expect("accept");
                let mut buf = vec![0u8; 4096];
                let n = stream.read(&mut buf).await.expect("read");
                let req = String::from_utf8_lossy(&buf[..n]);
                let first_line = req.lines().next().unwrap_or_default();
                let (status, body) = if first_line.starts_with("GET /api/csrf-token ") {
                    ("200 OK", r#"{"csrf_token":"tok"}"#)
                } else if first_line.starts_with("POST /api/vault/avault-authorization ") {
                    (
                        "200 OK",
                        r#"{"ok":true,"required":true,"attempt":{"id":"att_9","state":"running"}}"#,
                    )
                } else {
                    ("403 Forbidden", r#"{"ok":false,"error":"instance_access_forbidden"}"#)
                };
                let reply = format!(
                    "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                stream.write_all(reply.as_bytes()).await.expect("write");
            }
        });

        let client = build_loopback_client().expect("client");
        let outcome = poll_avault_authorization_until_settled(
            &client,
            &origin,
            Duration::from_millis(5),
            Duration::from_secs(5),
            || false,
        )
        .await;
        assert_eq!(outcome, AuthorizationOutcome::RequestFailed);
        server.await.expect("server");

        // Case 2: monotonic deadline expires promptly even when attempt keeps running.
        let listener2 = TcpListener::bind("127.0.0.1:0").await.expect("bind deadline");
        let port2 = listener2.local_addr().expect("addr").port();
        let origin2 = LoopbackOrigin::parse(&format!("http://127.0.0.1:{port2}")).expect("origin");

        let server2 = tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener2.accept().await else {
                    break;
                };
                let mut buf = vec![0u8; 4096];
                let Ok(n) = stream.read(&mut buf).await else {
                    continue;
                };
                let req = String::from_utf8_lossy(&buf[..n]);
                let first_line = req.lines().next().unwrap_or_default();
                let (status, body) = if first_line.starts_with("GET /api/csrf-token ") {
                    ("200 OK", r#"{"csrf_token":"tok"}"#)
                } else {
                    (
                        "200 OK",
                        r#"{"ok":true,"required":true,"attempt":{"id":"att_d","state":"running"}}"#,
                    )
                };
                let reply = format!(
                    "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = stream.write_all(reply.as_bytes()).await;
            }
        });

        let t0 = tokio::time::Instant::now();
        let outcome2 = poll_avault_authorization_until_settled(
            &client,
            &origin2,
            Duration::from_millis(10),
            Duration::from_millis(60),
            || false,
        )
        .await;
        assert_eq!(outcome2, AuthorizationOutcome::Failed(Some("timed_out".to_owned())));
        assert!(t0.elapsed() < Duration::from_secs(1));
        server2.abort();
    }
}
