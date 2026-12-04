use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::Serialize;

use super::{NotificationDecision, NotificationObservation};

pub const NOTIFICATION_DECISION_LOG_NAME: &str = "notification-decisions.jsonl";
const MAX_LOG_BYTES: usize = 256 * 1024;

#[derive(Clone, Debug, Default)]
pub struct NotificationDecisionLog {
    sink: Option<Arc<Sink>>,
}

#[derive(Debug)]
struct Sink {
    path: PathBuf,
    gate: Mutex<()>,
}

#[derive(Serialize)]
struct Record<'a> {
    schema_version: u8,
    timestamp: String,
    source: &'a super::NotificationSource,
    decision: NotificationDecision,
    reason: &'static str,
    title_category: super::NotificationTitleCategory,
}

impl NotificationDecisionLog {
    pub fn at(path: PathBuf) -> Self {
        Self {
            sink: Some(Arc::new(Sink {
                path,
                gate: Mutex::new(()),
            })),
        }
    }

    pub fn disabled() -> Self {
        Self::default()
    }

    pub fn record(
        &self,
        observation: &Arc<NotificationObservation>,
        decision: NotificationDecision,
        reason: &'static str,
    ) {
        if !observation.claim_decision() {
            return;
        }
        let Some(sink) = self.sink.as_ref() else {
            return;
        };
        let record = Record {
            schema_version: 1,
            timestamp: timestamp(),
            source: &observation.source,
            decision,
            reason,
            title_category: observation.title_category,
        };
        let Ok(mut line) = serde_json::to_vec(&record) else {
            return;
        };
        line.push(b'\n');
        let _ = sink.append(&line);
    }
}

impl Sink {
    fn rotated_path(&self) -> PathBuf {
        self.path.with_file_name(format!("{NOTIFICATION_DECISION_LOG_NAME}.1"))
    }

    fn append(&self, record: &[u8]) -> std::io::Result<()> {
        let _guard = self.gate.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(parent) = self.path.parent() {
            fs::create_dir_all(parent)?;
        }
        let current = fs::metadata(&self.path).map(|metadata| metadata.len()).unwrap_or(0);
        if current > 0 && current.saturating_add(record.len() as u64) > MAX_LOG_BYTES as u64 {
            let rotated = self.rotated_path();
            match fs::remove_file(&rotated) {
                Ok(()) => {}
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                Err(error) => return Err(error),
            }
            fs::rename(&self.path, rotated)?;
        }
        let mut file = OpenOptions::new().create(true).append(true).open(&self.path)?;
        file.write_all(record)
    }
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
    use crate::notifications::{NotificationSource, NotificationTitleCategory};
    use std::path::Path;

    fn observation(id: &str) -> Arc<NotificationObservation> {
        NotificationObservation::new(
            NotificationSource::new("run", id),
            NotificationTitleCategory::RunSucceeded,
        )
    }

    fn records(path: &Path) -> Vec<serde_json::Value> {
        fs::read_to_string(path)
            .unwrap_or_default()
            .lines()
            .map(|line| serde_json::from_str(line).expect("record JSON"))
            .collect()
    }

    #[test]
    fn a_record_contains_only_the_bounded_decision_contract() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join(NOTIFICATION_DECISION_LOG_NAME);
        let log = NotificationDecisionLog::at(path.clone());
        let candidate = observation(&format!("run-\n\u{202e}{}", "x".repeat(200)));

        log.record(
            &candidate,
            NotificationDecision::Suppressed,
            "recurring_command_success",
        );

        let written = records(&path);
        assert_eq!(written.len(), 1);
        assert_eq!(
            written[0],
            serde_json::json!({
                "schema_version": 1,
                "timestamp": written[0]["timestamp"],
                "source": {"kind": "run", "id": format!("run-{}", "x".repeat(124))},
                "decision": "suppressed",
                "reason": "recurring_command_success",
                "title_category": "run_succeeded",
            })
        );
        let text = fs::read_to_string(path).unwrap();
        for forbidden in [
            "\"body\":",
            "\"preview\":",
            "\"command\":",
            "\"output\":",
            "\"quick_replies\":",
            "\"title\":",
        ] {
            assert!(!text.contains(forbidden), "{forbidden}: {text}");
        }
    }

    #[test]
    fn the_first_terminal_decision_wins() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join(NOTIFICATION_DECISION_LOG_NAME);
        let log = NotificationDecisionLog::at(path.clone());
        let candidate = observation("run-1");

        log.record(&candidate, NotificationDecision::Delivered, "system_accepted");
        log.record(&candidate, NotificationDecision::Suppressed, "system_submission_failed");

        let written = records(&path);
        assert_eq!(written.len(), 1);
        assert_eq!(written[0]["decision"], "delivered");
    }

    #[test]
    fn a_full_active_file_rotates_once_and_both_files_stay_bounded() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join(NOTIFICATION_DECISION_LOG_NAME);
        let rotated = directory.path().join(format!("{NOTIFICATION_DECISION_LOG_NAME}.1"));
        let log = NotificationDecisionLog::at(path.clone());

        for index in 0..8_000 {
            log.record(
                &observation(&format!("run-{index:05}-{}", "x".repeat(80))),
                NotificationDecision::Coalesced,
                "duplicate_event",
            );
        }

        assert!(path.exists());
        assert!(rotated.exists());
        assert!(fs::metadata(&path).unwrap().len() <= MAX_LOG_BYTES as u64);
        assert!(fs::metadata(&rotated).unwrap().len() <= MAX_LOG_BYTES as u64);
        let active = records(&path);
        let previous = records(&rotated);
        assert!(!active.is_empty() && !previous.is_empty());
        assert!(active.last().unwrap()["source"]["id"]
            .as_str()
            .unwrap()
            .starts_with("run-07999-"));
    }
}
