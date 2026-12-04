use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};

pub const REQUEST_PREFIX: &str = "notification-inspection-request-";
pub const RESPONSE_PREFIX: &str = "notification-inspection-response-";
const JSON_SUFFIX: &str = ".json";
const MAX_REQUEST_BYTES: usize = 4 * 1024;
const MAX_REQUESTS_PER_POLL: usize = 32;
const POLL_INTERVAL: Duration = Duration::from_millis(250);
const MAX_REQUEST_LIFETIME_MS: u64 = 30_000;
#[cfg(target_os = "macos")]
const NATIVE_QUERY_TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    schema_version: u8,
    request_id: String,
    limit: usize,
    created_at_ms: u64,
    expires_at_ms: u64,
}

#[derive(Debug, Serialize)]
pub(super) struct DeliveredNotification {
    pub identifier: String,
    pub delivered_at: String,
    pub title: String,
    pub subtitle: String,
    pub category_identifier: String,
    pub thread_identifier: String,
}

#[derive(Serialize)]
struct Response {
    schema_version: u8,
    request_id: String,
    status: &'static str,
    generated_at: String,
    notifications: Vec<DeliveredNotification>,
}

pub fn start(directory: PathBuf) {
    tauri::async_runtime::spawn(async move {
        loop {
            for pending in read_requests(&directory) {
                let response = answer(pending.request).await;
                let _ = write_response(&directory, &response);
                let _ = std::fs::remove_file(pending.path);
            }
            tokio::time::sleep(POLL_INTERVAL).await;
        }
    });
}

struct PendingRequest {
    path: PathBuf,
    request: Request,
}

fn read_requests(directory: &Path) -> Vec<PendingRequest> {
    let Ok(entries) = std::fs::read_dir(directory) else {
        return Vec::new();
    };
    let mut paths = entries
        .filter_map(Result::ok)
        .filter_map(|entry| {
            entry
                .file_type()
                .ok()
                .filter(|kind| kind.is_file())
                .map(|_| entry.path())
        })
        .filter(|path| {
            path.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with(REQUEST_PREFIX) && name.ends_with(JSON_SUFFIX))
        })
        .collect::<Vec<_>>();
    paths.sort();
    paths
        .into_iter()
        .take(MAX_REQUESTS_PER_POLL)
        .filter_map(|path| {
            let request_id = request_id_from_path(&path);
            let request = request_id
                .as_deref()
                .and_then(|request_id| read_request(&path, request_id));
            match request {
                Some(request) => Some(PendingRequest { path, request }),
                None => {
                    let _ = std::fs::remove_file(path);
                    None
                }
            }
        })
        .collect()
}

fn request_id_from_path(path: &Path) -> Option<String> {
    let name = path.file_name()?.to_str()?;
    let request_id = name.strip_prefix(REQUEST_PREFIX)?.strip_suffix(JSON_SUFFIX)?;
    uuid::Uuid::parse_str(request_id)
        .ok()
        .filter(|id| id.hyphenated().to_string() == request_id)
        .map(|id| id.hyphenated().to_string())
}

fn read_request(path: &Path, expected_request_id: &str) -> Option<Request> {
    let bytes = std::fs::read(path).ok()?;
    if bytes.len() > MAX_REQUEST_BYTES {
        return None;
    }
    let request: Request = serde_json::from_slice(&bytes).ok()?;
    let now = now_ms();
    let valid = request.schema_version == 1
        && request.request_id == expected_request_id
        && uuid::Uuid::parse_str(&request.request_id)
            .ok()
            .is_some_and(|id| id.hyphenated().to_string() == request.request_id)
        && (1..=100).contains(&request.limit)
        && request.created_at_ms <= now.saturating_add(5_000)
        && request.expires_at_ms >= now
        && request.expires_at_ms >= request.created_at_ms
        && request.expires_at_ms.saturating_sub(request.created_at_ms) <= MAX_REQUEST_LIFETIME_MS;
    valid.then_some(request)
}

async fn answer(request: Request) -> Response {
    #[cfg(target_os = "macos")]
    let (status, notifications) = if super::macos::available() {
        match tokio::time::timeout(
            NATIVE_QUERY_TIMEOUT,
            super::macos::delivered_notifications(request.limit),
        )
        .await
        {
            Ok(notifications) => ("ok", notifications),
            Err(_) => ("unavailable", Vec::new()),
        }
    } else {
        ("unavailable", Vec::new())
    };
    #[cfg(not(target_os = "macos"))]
    let (status, notifications) = ("unsupported", Vec::new());
    Response {
        schema_version: 1,
        request_id: request.request_id,
        status,
        generated_at: timestamp(),
        notifications,
    }
}

fn write_response(directory: &Path, response: &Response) -> std::io::Result<()> {
    std::fs::create_dir_all(directory)?;
    let name = format!("{RESPONSE_PREFIX}{}{JSON_SUFFIX}", response.request_id);
    let path = directory.join(&name);
    let temporary = directory.join(format!("{name}.tmp"));
    let result = serde_json::to_vec(response)
        .map_err(std::io::Error::other)
        .and_then(|bytes| std::fs::write(&temporary, bytes))
        .and_then(|()| std::fs::rename(&temporary, path));
    if result.is_err() {
        let _ = std::fs::remove_file(temporary);
    }
    result
}

#[cfg(test)]
fn request_path(directory: &Path, request_id: &str) -> PathBuf {
    directory.join(format!("{REQUEST_PREFIX}{request_id}{JSON_SUFFIX}"))
}

#[cfg(test)]
fn response_path(directory: &Path, request_id: &str) -> PathBuf {
    directory.join(format!("{RESPONSE_PREFIX}{request_id}{JSON_SUFFIX}"))
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        .try_into()
        .unwrap_or(u64::MAX)
}

fn timestamp() -> String {
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default();
    chrono::DateTime::from_timestamp(now.as_secs() as i64, now.subsec_nanos())
        .map(|moment| moment.to_rfc3339_opts(chrono::SecondsFormat::Millis, true))
        .unwrap_or_else(|| "unknown".to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn directory() -> tempfile::TempDir {
        tempfile::tempdir().unwrap()
    }

    fn request(id: &str) -> serde_json::Value {
        let now = now_ms();
        serde_json::json!({
            "schema_version": 1,
            "request_id": id,
            "limit": 25,
            "created_at_ms": now,
            "expires_at_ms": now + 15_000,
        })
    }

    #[test]
    fn discovers_each_bounded_current_canonical_request() {
        let directory = directory();
        let first = uuid::Uuid::new_v4().hyphenated().to_string();
        let second = uuid::Uuid::new_v4().hyphenated().to_string();
        for id in [&first, &second] {
            std::fs::write(
                request_path(directory.path(), id),
                serde_json::to_vec(&request(id)).unwrap(),
            )
            .unwrap();
        }

        let mut parsed = read_requests(directory.path())
            .into_iter()
            .map(|pending| pending.request.request_id)
            .collect::<Vec<_>>();
        parsed.sort();
        let mut expected = vec![first, second];
        expected.sort();
        assert_eq!(parsed, expected);
    }

    #[test]
    fn removes_stale_or_filename_mismatched_requests() {
        let directory = directory();
        let stale_id = uuid::Uuid::new_v4().hyphenated().to_string();
        let mut stale = request(&stale_id);
        stale["expires_at_ms"] = serde_json::json!(now_ms().saturating_sub(1));
        let stale_path = request_path(directory.path(), &stale_id);
        std::fs::write(&stale_path, serde_json::to_vec(&stale).unwrap()).unwrap();

        let filename_id = uuid::Uuid::new_v4().hyphenated().to_string();
        let payload_id = uuid::Uuid::new_v4().hyphenated().to_string();
        let mismatched_path = request_path(directory.path(), &filename_id);
        std::fs::write(&mismatched_path, serde_json::to_vec(&request(&payload_id)).unwrap()).unwrap();

        assert!(read_requests(directory.path()).is_empty());
        assert!(!stale_path.exists());
        assert!(!mismatched_path.exists());
    }

    #[test]
    fn response_is_versioned_and_omits_notification_content_fields() {
        let directory = directory();
        let response = Response {
            schema_version: 1,
            request_id: uuid::Uuid::new_v4().hyphenated().to_string(),
            status: "ok",
            generated_at: timestamp(),
            notifications: vec![DeliveredNotification {
                identifier: "avibe:ses_a:key".into(),
                delivered_at: timestamp(),
                title: "Project".into(),
                subtitle: "New reply".into(),
                category_identifier: "avibe.answer.123".into(),
                thread_identifier: "ses_a".into(),
            }],
        };
        write_response(directory.path(), &response).unwrap();
        let text = std::fs::read_to_string(response_path(directory.path(), &response.request_id)).unwrap();
        let value: serde_json::Value = serde_json::from_str(&text).unwrap();
        assert_eq!(value["request_id"], response.request_id);
        assert_eq!(value["notifications"][0]["subtitle"], "New reply");
        assert!(!text.contains("\"body\""));
        assert!(!text.contains("userInfo"));
    }
}
