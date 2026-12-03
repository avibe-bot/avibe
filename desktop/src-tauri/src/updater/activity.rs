//! A fresh, fail-closed observation of the local Runtime that the shell owns.
use avibe_runtime_host::LoopbackOrigin;
use serde::{Deserialize, Serialize};
use std::{sync::atomic::Ordering, time::Duration};
use tauri::{AppHandle, Manager};

const NOT_IDLE: &str = "runtime_not_idle";

#[derive(Clone, Debug, Eq, PartialEq, Deserialize, Serialize)]
pub struct UpdateHold {
    pub reason: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pid: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
}

impl UpdateHold {
    fn sanitized(self) -> Option<Self> {
        let reason = self.reason.trim();
        if reason.is_empty() {
            return None;
        }
        let label = self
            .label
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .map(str::to_owned);
        let (pid, label) = match (self.pid.filter(|&pid| pid > 0), label) {
            (Some(pid), Some(label)) => (Some(pid), Some(label)),
            _ => (None, None),
        };
        Some(Self {
            reason: reason.to_owned(),
            pid,
            label,
        })
    }
}

#[derive(Deserialize)]
struct Idle {
    idle_seconds: u64,
    #[serde(default)]
    update_hold: Option<UpdateHold>,
}

fn local_origin(app: &AppHandle) -> Option<(LoopbackOrigin, u64)> {
    let shell = app.try_state::<crate::Shell>()?;
    if shell.activity.load(Ordering::SeqCst) != crate::ACTIVITY_MONITOR
        || crate::instance_client::presentation_busy(app)
    {
        return None;
    }
    let origin = shell.active_origin.lock().ok()?.clone()?;
    Some((origin, shell.monitor_generation.load(Ordering::SeqCst)))
}

fn active_local_origin(app: &AppHandle) -> Option<LoopbackOrigin> {
    let shell = app.try_state::<crate::Shell>()?;
    let origin = shell.active_origin.lock().ok()?.clone();
    origin
}

pub(super) async fn ready(app: &AppHandle) -> Result<(), String> {
    if !super::auto_update_enabled(app) {
        return Err("auto_update_disabled".into());
    }
    let origin = local_origin(app).ok_or(NOT_IDLE)?;
    probe(&origin.0, super::AUTO_UPDATE_IDLE_WINDOW).await?;
    // Readiness loss/recovery while the controller answers invalidates its
    // conclusion. Never use the selected remote instance's activity here.
    if local_origin(app).as_ref() != Some(&origin) {
        return Err(NOT_IDLE.into());
    }
    if !super::auto_update_enabled(app) {
        return Err("auto_update_disabled".into());
    }
    Ok(())
}

/// Fresh cutover-hold read over the existing local-Runtime idle endpoint.
/// Returns `None` when no local Runtime is running or when it reports no hold.
pub(super) async fn update_hold(app: &AppHandle) -> Option<UpdateHold> {
    let origin = active_local_origin(app)?;
    probe_hold(&origin).await
}

async fn probe_raw(origin: &LoopbackOrigin) -> Result<Idle, String> {
    let request = async {
        let client = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(5))
            .build()
            .map_err(|_| NOT_IDLE)?;
        let mut response = client
            .get(format!("{}/api/desktop/update/idle", origin.as_str()))
            .header(reqwest::header::CACHE_CONTROL, "no-store")
            .send()
            .await
            .map_err(|_| NOT_IDLE)?;
        if response.status() != reqwest::StatusCode::OK {
            return Err(NOT_IDLE);
        }
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|_| NOT_IDLE)? {
            if bytes.len() + chunk.len() > 4096 {
                return Err(NOT_IDLE);
            }
            bytes.extend_from_slice(&chunk);
        }
        serde_json::from_slice::<Idle>(&bytes).map_err(|_| NOT_IDLE)
    };
    tokio::time::timeout(Duration::from_secs(5), request)
        .await
        .map_err(|_| NOT_IDLE.to_owned())?
        .map_err(str::to_owned)
}

async fn probe(origin: &LoopbackOrigin, required: Duration) -> Result<(), String> {
    let idle = probe_raw(origin).await?;
    if idle.update_hold.and_then(UpdateHold::sanitized).is_some() || idle.idle_seconds < required.as_secs() {
        return Err(NOT_IDLE.to_owned());
    }
    Ok(())
}

async fn probe_hold(origin: &LoopbackOrigin) -> Option<UpdateHold> {
    probe_raw(origin)
        .await
        .ok()
        .and_then(|idle| idle.update_hold)
        .and_then(UpdateHold::sanitized)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};

    async fn reply(status: &str, body: &str) -> Result<(), String> {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let origin = LoopbackOrigin::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let response = format!(
            "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
            let mut buffer = [0; 4096];
            let count = stream.read(&mut buffer).unwrap();
            assert!(String::from_utf8_lossy(&buffer[..count]).starts_with("GET /api/desktop/update/idle "));
            let _ = stream.write_all(response.as_bytes());
        });
        let result = probe(&origin, Duration::from_secs(1800)).await;
        server.join().unwrap();
        result
    }

    #[tokio::test]
    async fn only_a_fresh_valid_idle_response_can_allow_automatic_installation() {
        assert!(reply("200 OK", r#"{"idle_seconds":1800}"#).await.is_ok());
        for body in [
            r#"{"idle_seconds":0}"#,
            r#"{"idle_seconds":1799}"#,
            r#"{"idle_seconds":-1}"#,
            r#"{"idle_seconds":true}"#,
            r#"{"idle_seconds":"1800"}"#,
            r#"{"idle_seconds":null}"#,
            r#"{"idle":true}"#,
            "not json",
        ] {
            assert_eq!(
                reply("200 OK", body).await.as_ref().map_err(String::as_str),
                Err(NOT_IDLE),
                "{body}"
            );
        }
        for status in ["404 Not Found", "503 Unavailable", "302 Found"] {
            assert_eq!(
                reply(status, r#"{"idle_seconds":1800}"#)
                    .await
                    .as_ref()
                    .map_err(String::as_str),
                Err(NOT_IDLE)
            );
        }
        assert!(reply("200 OK", &" ".repeat(4097)).await.is_err());
        assert_eq!(
            reply(
                "200 OK",
                r#"{"idle_seconds":1800,"update_hold":{"reason":"waiting_for_previous_service","pid":4242,"label":"python main.py"}}"#
            )
            .await
            .as_ref()
            .map_err(String::as_str),
            Err(NOT_IDLE)
        );
    }

    async fn reply_hold(status: &str, body: &str) -> Option<UpdateHold> {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let origin = LoopbackOrigin::parse(&format!("http://{}", listener.local_addr().unwrap())).unwrap();
        let response = format!(
            "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            stream.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
            let mut buffer = [0; 4096];
            let count = stream.read(&mut buffer).unwrap();
            assert!(String::from_utf8_lossy(&buffer[..count]).starts_with("GET /api/desktop/update/idle "));
            let _ = stream.write_all(response.as_bytes());
        });
        let result = probe_hold(&origin).await;
        server.join().unwrap();
        result
    }

    #[tokio::test]
    async fn update_hold_reads_named_and_unnamed_holds_from_the_idle_endpoint() {
        assert_eq!(reply_hold("200 OK", r#"{"idle_seconds":1800}"#).await, None);
        assert_eq!(
            reply_hold(
                "200 OK",
                r#"{"idle_seconds":0,"update_hold":{"reason":"waiting_for_previous_service","pid":4242,"label":"python main.py"}}"#
            )
            .await,
            Some(UpdateHold {
                reason: "waiting_for_previous_service".into(),
                pid: Some(4242),
                label: Some("python main.py".into()),
            })
        );
        assert_eq!(
            reply_hold(
                "200 OK",
                r#"{"idle_seconds":0,"update_hold":{"reason":"waiting_for_admission"}}"#
            )
            .await,
            Some(UpdateHold {
                reason: "waiting_for_admission".into(),
                pid: None,
                label: None,
            })
        );
        assert_eq!(reply_hold("503 Unavailable", r#"{"idle_seconds":0}"#).await, None);
    }
}
