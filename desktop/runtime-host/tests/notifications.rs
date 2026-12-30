use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use async_trait::async_trait;
use avibe_runtime_host::notifications::{
    run_notifications, AnswerRequest, EventStream, NotificationDecision, NotificationFilter, NotificationGate,
    NotificationIntent, NotificationObservation, NotificationPreferences, NotificationReceipt, NotificationRegistry,
    NotificationSink, NotificationSnapshot, NotificationTitleCategory, NotificationTransport, ReconnectBackoff,
    RunDetail, RunTimestamps, SessionDetail, SseDecoder, StreamError, UnreadState, RETAINED_KEYS, RETENTION,
    UNREAD_FALLBACK_REFRESH_INTERVAL, UNREAD_REFRESH_INTERVAL,
};
use serde_json::{json, Value};
use tokio::time::Instant;

struct FakeStream {
    chunks: VecDeque<Vec<u8>>,
    drop_after: bool,
    gap: Duration,
}

#[async_trait]
impl EventStream for FakeStream {
    async fn next_chunk(&mut self) -> Result<Option<Vec<u8>>, StreamError> {
        if let Some(chunk) = self.chunks.pop_front() {
            tokio::time::sleep(self.gap).await;
            return Ok(Some(chunk));
        }
        if self.drop_after {
            Ok(None)
        } else {
            std::future::pending().await
        }
    }
}

#[derive(Default)]
struct FakeTransport {
    streams: Mutex<VecDeque<FakeStream>>,
    connected_at: Mutex<Vec<Instant>>,
    details: Mutex<HashMap<String, RunDetail>>,
    refetched: Mutex<Vec<String>>,
    detail_delay: Duration,
    sessions: Mutex<HashMap<String, SessionDetail>>,
    session_delay: Duration,
    unread: Mutex<Option<u64>>,
    unread_by_session: Mutex<Option<HashMap<String, u64>>>,
    unread_delay: Duration,
    unread_reads: Mutex<Vec<Instant>>,
    preferences: Mutex<VecDeque<Option<NotificationPreferences>>>,
    preference_reads: AtomicUsize,
    preference_delay: Duration,
}

#[async_trait]
impl NotificationTransport for FakeTransport {
    async fn session_detail(&self, session_id: &str) -> Option<SessionDetail> {
        tokio::time::sleep(self.session_delay).await;
        self.sessions.lock().unwrap().get(session_id).cloned()
    }

    async fn connect(&self) -> Result<Box<dyn EventStream>, StreamError> {
        self.connected_at.lock().unwrap().push(Instant::now());
        self.streams
            .lock()
            .unwrap()
            .pop_front()
            .map(|stream| Box::new(stream) as Box<dyn EventStream>)
            .ok_or(StreamError)
    }

    async fn run_detail(&self, run_id: &str) -> Option<RunDetail> {
        self.refetched.lock().unwrap().push(run_id.to_owned());
        tokio::time::sleep(self.detail_delay).await;
        self.details.lock().unwrap().get(run_id).cloned()
    }

    async fn preferences(&self) -> Option<NotificationPreferences> {
        self.preference_reads.fetch_add(1, Ordering::SeqCst);
        tokio::time::sleep(self.preference_delay).await;
        self.preferences.lock().unwrap().pop_front().flatten()
    }

    async fn unread(&self) -> Option<UnreadState> {
        self.unread_reads.lock().unwrap().push(Instant::now());
        let total = *self.unread.lock().unwrap();
        let by_session = self.unread_by_session.lock().unwrap().clone();
        tokio::time::sleep(self.unread_delay).await;
        Some(UnreadState {
            total: total?,
            by_session,
        })
    }
}

impl FakeTransport {
    fn stream(&self, frames: impl IntoIterator<Item = Vec<u8>>, drop_after: bool) {
        self.paced_stream(frames, drop_after, Duration::ZERO);
    }

    fn paced_stream(&self, frames: impl IntoIterator<Item = Vec<u8>>, drop_after: bool, gap: Duration) {
        self.streams.lock().unwrap().push_back(FakeStream {
            chunks: frames.into_iter().collect(),
            drop_after,
            gap,
        });
    }
}

type PendingPost = (Option<String>, u64, Arc<NotificationReceipt>);
type DecisionRecord = (
    String,
    String,
    NotificationDecision,
    &'static str,
    NotificationTitleCategory,
);

struct FakeSink {
    enabled: AtomicBool,
    focused: AtomicBool,
    visible: AtomicBool,
    delivered: Mutex<Vec<NotificationIntent>>,
    sources: Mutex<Vec<Option<String>>>,
    unread: Mutex<Vec<u64>>,
    desktop_update_nudges: AtomicUsize,
    registry: Mutex<NotificationRegistry>,
    receipts: Mutex<NotificationSnapshot>,
    withdrawn: Mutex<Vec<i32>>,
    generation: AtomicU64,
    answer_actions: AtomicBool,
    defer_answers: AtomicBool,
    pending_answers: Mutex<Vec<PendingPost>>,
    answer_requests: Mutex<Vec<AnswerRequest>>,
    defer_completions: AtomicBool,
    pending_completions: Mutex<Vec<PendingPost>>,
    decisions: Mutex<Vec<DecisionRecord>>,
}

impl Default for FakeSink {
    fn default() -> Self {
        Self {
            enabled: AtomicBool::new(true),
            focused: AtomicBool::new(false),
            visible: AtomicBool::new(true),
            delivered: Mutex::new(Vec::new()),
            sources: Mutex::new(Vec::new()),
            unread: Mutex::new(Vec::new()),
            desktop_update_nudges: AtomicUsize::new(0),
            registry: Mutex::new(NotificationRegistry::default()),
            receipts: Mutex::new(Vec::new()),
            withdrawn: Mutex::new(Vec::new()),
            generation: AtomicU64::new(0),
            answer_actions: AtomicBool::new(true),
            defer_answers: AtomicBool::new(false),
            pending_answers: Mutex::new(Vec::new()),
            answer_requests: Mutex::new(Vec::new()),
            defer_completions: AtomicBool::new(false),
            pending_completions: Mutex::new(Vec::new()),
            decisions: Mutex::new(Vec::new()),
        }
    }
}

impl NotificationSink for FakeSink {
    fn supports_answer_actions(&self) -> bool {
        self.answer_actions.load(Ordering::SeqCst)
    }

    fn deliver_answer_request(
        &self,
        request: AnswerRequest,
        source: Option<String>,
        generation: u64,
        receipt: Arc<NotificationReceipt>,
    ) {
        self.answer_requests.lock().unwrap().push(request);
        if self.defer_answers.load(Ordering::SeqCst) {
            self.pending_answers.lock().unwrap().push((source, generation, receipt));
            return;
        }
        self.deliver(NotificationIntent::AnswerRequested, source, generation, receipt);
    }

    fn registry(&self) -> &Mutex<NotificationRegistry> {
        &self.registry
    }

    fn record_decision(
        &self,
        observation: &Arc<NotificationObservation>,
        decision: NotificationDecision,
        reason: &'static str,
    ) {
        if observation.claim_decision() {
            self.decisions.lock().unwrap().push((
                observation.source.kind.clone(),
                observation.source.id.clone(),
                decision,
                reason,
                observation.title_category,
            ));
        }
    }

    fn presentation_generation(&self) -> u64 {
        self.generation.load(Ordering::SeqCst)
    }

    fn gate(&self) -> NotificationGate {
        NotificationGate {
            enabled: self.enabled.load(Ordering::SeqCst),
            focused: self.focused.load(Ordering::SeqCst),
            visible: self.visible.load(Ordering::SeqCst),
        }
    }

    fn deliver(
        &self,
        intent: NotificationIntent,
        source: Option<String>,
        generation: u64,
        receipt: Arc<NotificationReceipt>,
    ) {
        if intent == NotificationIntent::RunSucceeded && self.defer_completions.load(Ordering::SeqCst) {
            self.pending_completions
                .lock()
                .unwrap()
                .push((source, generation, receipt));
            return;
        }
        if receipt.retired() || receipt.superseded() || generation != self.presentation_generation() {
            if let Some(observation) = receipt.observation() {
                self.record_decision(
                    observation,
                    if receipt.superseded() {
                        NotificationDecision::Coalesced
                    } else {
                        NotificationDecision::Suppressed
                    },
                    "delivery_stopped",
                );
            }
            self.registry.lock().unwrap().forget(receipt.id());
            return;
        }
        receipt.posted();
        if let Some(observation) = receipt.observation() {
            self.record_decision(observation, NotificationDecision::Delivered, "system_accepted");
        }
        self.receipts.lock().unwrap().push(receipt);
        self.delivered.lock().unwrap().push(intent);
        self.sources.lock().unwrap().push(source);
    }

    fn withdraw(&self, snapshot: NotificationSnapshot, unread: HashMap<String, u64>, generation: u64) {
        if generation != self.presentation_generation() {
            return;
        }
        let mut registry = self.registry.lock().unwrap();
        for receipt in registry.reconcile(snapshot, &unread) {
            self.withdrawn.lock().unwrap().push(receipt.id());
            registry.forget(receipt.id());
        }
    }

    fn show_unread(&self, total: u64, _: u64) {
        self.unread.lock().unwrap().push(total);
    }

    fn desktop_update_requested(&self) {
        self.desktop_update_nudges.fetch_add(1, Ordering::SeqCst);
    }
}

impl FakeSink {
    /// The only replaced boundary: macOS accepting or refusing the request.
    fn finish_answer(&self, submitted: bool) {
        let (source, generation, receipt) = self.pending_answers.lock().unwrap().remove(0);
        if submitted {
            self.deliver(NotificationIntent::AnswerRequested, source, generation, receipt);
        } else {
            if let Some(observation) = receipt.observation() {
                self.record_decision(
                    observation,
                    NotificationDecision::Suppressed,
                    "system_submission_failed",
                );
            }
            self.registry.lock().unwrap().forget(receipt.id());
        }
    }

    fn finish_completion(&self) {
        let (source, generation, receipt) = self.pending_completions.lock().unwrap().remove(0);
        self.defer_completions.store(false, Ordering::SeqCst);
        self.deliver(NotificationIntent::RunSucceeded, source, generation, receipt);
    }
}

fn stamps_only(stamps: RunTimestamps) -> RunDetail {
    RunDetail {
        stamps,
        ..RunDetail::default()
    }
}

fn frame(event: &str, data: Value) -> Vec<u8> {
    format!(
        "event: {event}\r\ndata: {}\r\n\r\n",
        json!({"type": event, "data": data})
    )
    .into_bytes()
}

fn approval(request_id: impl ToString, status: &str) -> Vec<u8> {
    frame(
        "vaults.updated",
        json!({"request_id": request_id.to_string(), "request_status": status}),
    )
}

fn run(run_id: impl ToString, run_type: &str, seconds: u64) -> Vec<u8> {
    frame(
        "runs.updated",
        json!({
            "run_id": run_id.to_string(), "run_type": run_type, "status": "succeeded",
            "started_at": "2026-09-10T12:00:00+00:00",
            "completed_at": format!("2026-09-10T12:{:02}:{:02}+00:00", seconds / 60, seconds % 60),
        }),
    )
}

fn spawn(transport: Arc<FakeTransport>, sink: Arc<FakeSink>) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        run_notifications(transport, Arc::new(Mutex::new(NotificationFilter::default())), sink).await;
    })
}

async fn settle() {
    for _ in 0..20 {
        tokio::task::yield_now().await;
    }
}

fn question(message_id: &str, session_id: &str, turn_id: &str) -> Vec<u8> {
    frame(
        "message.new",
        json!({
            "id": message_id, "session_id": session_id, "platform": "avibe",
            "author": "agent", "type": "result", "text": "Choose the next step",
            "metadata": { "turn_id": turn_id },
            "content": { "quick_replies": ["Continue", "Wait"], "quick_reply_revision": "a".repeat(64) },
        }),
    )
}

fn turn_run(run_id: &str, session_id: &str, status: &str) -> Vec<u8> {
    frame(
        "runs.updated",
        json!({
            "run_id": run_id, "session_id": session_id, "status": status, "run_type": "agent_run",
            "started_at": "2026-11-23T00:00:00Z", "completed_at": "2026-11-23T00:01:35Z",
        }),
    )
}

fn turn_detail(session_id: &str, turn_id: &str) -> RunDetail {
    serde_json::from_value(json!({
        "session_id": session_id, "metadata": { "turn_id": turn_id },
        "session_is_workbench": true, "notification_category": "bot",
    }))
    .unwrap()
}

fn add_session(transport: &FakeTransport, session_id: &str) {
    transport.sessions.lock().unwrap().insert(
        session_id.into(),
        SessionDetail {
            session_id: session_id.into(),
            category: Some("bot".into()),
            ..SessionDetail::default()
        },
    );
}

#[tokio::test(start_paused = true)]
async fn a_posted_answer_replaces_only_its_turns_success_notification() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    add_session(&transport, "main");
    transport
        .details
        .lock()
        .unwrap()
        .insert("brief".into(), turn_detail("main", "morning"));
    transport.stream(
        [
            question("message", "main", "morning"),
            turn_run("brief", "main", "succeeded"),
        ],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::AnswerRequested]);
    let requests = sink.answer_requests.lock().unwrap();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0].options, ["Continue", "Wait"]);
    assert_eq!(requests[0].revision.as_deref(), Some("a".repeat(64).as_str()));
    assert_eq!(requests[0].preview.as_deref(), Some("Choose the next step"));
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn interleaved_turns_and_independent_outcomes_keep_their_notifications() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    for session in ["main", "other"] {
        add_session(&transport, session);
    }
    for (run, session, turn) in [
        ("first", "main", "one"),
        ("second", "main", "two"),
        ("unasked", "main", "three"),
        ("other-session", "other", "one"),
        ("failed", "main", "one"),
        ("canceled", "main", "two"),
    ] {
        transport
            .details
            .lock()
            .unwrap()
            .insert(run.into(), turn_detail(session, turn));
    }
    transport.stream(
        [
            question("m1", "main", "one"),
            question("m2", "main", "two"),
            turn_run("second", "main", "succeeded"),
            turn_run("other-session", "other", "succeeded"),
            turn_run("first", "main", "succeeded"),
            turn_run("unasked", "main", "succeeded"),
            run("health-check", "scheduled", 1),
            turn_run("failed", "main", "failed"),
            turn_run("canceled", "main", "canceled"),
            approval("vault", "pending"),
        ],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    let delivered = sink.delivered.lock().unwrap().clone();
    assert_eq!(
        delivered
            .iter()
            .filter(|&&i| i == NotificationIntent::AnswerRequested)
            .count(),
        2
    );
    assert_eq!(
        delivered
            .iter()
            .filter(|&&i| i == NotificationIntent::RunSucceeded)
            .count(),
        3
    );
    for expected in [
        NotificationIntent::RunFailed,
        NotificationIntent::RunCanceled,
        NotificationIntent::ApprovalRequested,
    ] {
        assert_eq!(delivered.iter().filter(|&&i| i == expected).count(), 1);
    }
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn completion_waits_for_os_acceptance_and_a_refusal_preserves_success() {
    for submitted in [true, false] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        sink.defer_answers.store(true, Ordering::SeqCst);
        add_session(&transport, "main");
        transport
            .details
            .lock()
            .unwrap()
            .insert("run".into(), turn_detail("main", "turn"));
        transport.stream(
            [question("m", "main", "turn"), turn_run("run", "main", "succeeded")],
            false,
        );
        let task = spawn(transport, sink.clone());
        settle().await;
        assert_eq!(sink.pending_answers.lock().unwrap().len(), 1);
        assert!(
            sink.delivered.lock().unwrap().is_empty(),
            "a candidate is not a submitted notification"
        );
        sink.finish_answer(submitted);
        settle().await;
        assert_eq!(
            *sink.delivered.lock().unwrap(),
            [if submitted {
                NotificationIntent::AnswerRequested
            } else {
                NotificationIntent::RunSucceeded
            }]
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn late_native_submission_checks_the_exact_turn_again() {
    for question_succeeds in [true, false] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        sink.defer_answers.store(true, Ordering::SeqCst);
        sink.defer_completions.store(true, Ordering::SeqCst);
        add_session(&transport, "main");
        transport
            .details
            .lock()
            .unwrap()
            .insert("run".into(), turn_detail("main", "turn"));
        // Reverse event arrival, with ordinary delivery deferred at the native
        // boundary: the question may have succeeded by the time it can post.
        transport.paced_stream(
            [turn_run("run", "main", "succeeded"), question("m", "main", "turn")],
            false,
            Duration::from_secs(1),
        );
        let task = spawn(transport, sink.clone());
        settle().await;
        for _ in 0..2 {
            tokio::time::advance(Duration::from_secs(1)).await;
            settle().await;
        }
        assert_eq!(sink.pending_completions.lock().unwrap().len(), 1);
        sink.finish_answer(question_succeeds);
        sink.finish_completion();
        assert_eq!(
            *sink.delivered.lock().unwrap(),
            [if question_succeeds {
                NotificationIntent::AnswerRequested
            } else {
                NotificationIntent::RunSucceeded
            }]
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn an_unknown_os_result_has_a_bounded_wait_and_does_not_delay_failure() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    sink.defer_answers.store(true, Ordering::SeqCst);
    add_session(&transport, "main");
    for id in ["success", "failure"] {
        transport
            .details
            .lock()
            .unwrap()
            .insert(id.into(), turn_detail("main", "turn"));
    }
    transport.stream(
        [
            question("m", "main", "turn"),
            turn_run("success", "main", "succeeded"),
            turn_run("failure", "main", "failed"),
        ],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::RunFailed]);
    tokio::time::advance(Duration::from_secs(30)).await;
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        [NotificationIntent::RunFailed, NotificationIntent::RunSucceeded]
    );
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn slow_question_lookup_cannot_be_overtaken_by_the_completion_lookup() {
    for session_exists in [true, false] {
        let transport = Arc::new(FakeTransport {
            session_delay: Duration::from_secs(2),
            ..FakeTransport::default()
        });
        let sink = Arc::new(FakeSink::default());
        if session_exists {
            add_session(&transport, "main");
        }
        transport
            .details
            .lock()
            .unwrap()
            .insert("run".into(), turn_detail("main", "turn"));
        transport.stream(
            [question("m", "main", "turn"), turn_run("run", "main", "succeeded")],
            false,
        );
        let task = spawn(transport, sink.clone());
        settle().await;
        assert!(sink.delivered.lock().unwrap().is_empty());
        tokio::time::advance(Duration::from_secs(2)).await;
        settle().await;
        assert_eq!(
            *sink.delivered.lock().unwrap(),
            [if session_exists {
                NotificationIntent::AnswerRequested
            } else {
                NotificationIntent::RunSucceeded
            }]
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn waiting_for_an_os_response_does_not_hold_other_sessions_or_preference_refresh() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    sink.defer_answers.store(true, Ordering::SeqCst);
    add_session(&transport, "main");
    let mut frames = vec![question("m", "main", "turn")];
    // More than the HTTP semaphore's 16 slots: pending native callbacks must
    // not prevent the unrelated completion's detail read.
    for index in 0..20 {
        let id = format!("run-{index}");
        transport
            .details
            .lock()
            .unwrap()
            .insert(id.clone(), turn_detail("main", "turn"));
        frames.push(turn_run(&id, "main", "succeeded"));
    }
    frames.push(run("independent", "scheduled", 1));
    frames.push(frame("notifications.preferences.updated", json!({})));
    transport.preferences.lock().unwrap().extend([
        Some(NotificationPreferences::default()),
        Some(NotificationPreferences {
            enabled: false,
            ..NotificationPreferences::default()
        }),
    ]);
    transport.paced_stream(frames, false, Duration::from_millis(1));
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    for _ in 0..23 {
        tokio::time::advance(Duration::from_millis(1)).await;
        settle().await;
    }
    assert_eq!(transport.refetched.lock().unwrap().len(), 21);
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::RunSucceeded]);
    assert_eq!(transport.preference_reads.load(Ordering::SeqCst), 2);
    sink.finish_answer(false);
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        [NotificationIntent::RunSucceeded],
        "refresh disables the waiting completions"
    );
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn insufficient_identity_or_action_capability_never_suppresses_success() {
    for case in [
        "no-message-turn",
        "no-run-turn",
        "blank-message-turn",
        "non-string-run-turn",
        "wrong-session",
        "no-run-session",
        "no-revision",
        "no-actions",
    ] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        add_session(&transport, "main");
        let mut q = json!({
            "id": "m", "session_id": "main", "platform": "avibe", "author": "agent", "type": "result",
            "metadata": { "turn_id": "turn" },
            "content": { "quick_replies": ["Yes"], "quick_reply_revision": "a".repeat(64) },
        });
        let mut detail = turn_detail("main", "turn");
        match case {
            "no-message-turn" => q["metadata"] = json!({}),
            "no-run-turn" => detail.metadata = Some(json!({})),
            "blank-message-turn" => q["metadata"]["turn_id"] = json!(" "),
            "non-string-run-turn" => detail.metadata = Some(json!({"turn_id": 123})),
            "wrong-session" => detail.session_id = Some("other".into()),
            "no-run-session" => detail.session_id = None,
            "no-revision" => q["content"]["quick_reply_revision"] = Value::Null,
            "no-actions" => sink.answer_actions.store(false, Ordering::SeqCst),
            _ => unreachable!(),
        }
        transport.details.lock().unwrap().insert("run".into(), detail);
        transport.stream([frame("message.new", q), turn_run("run", "main", "succeeded")], false);
        let task = spawn(transport, sink.clone());
        settle().await;
        assert_eq!(
            *sink.delivered.lock().unwrap(),
            [NotificationIntent::AnswerRequested, NotificationIntent::RunSucceeded],
            "{case}"
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn a_question_filtered_at_receipt_does_not_consume_a_later_completion() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    add_session(&transport, "main");
    sink.focused.store(true, Ordering::SeqCst);
    transport
        .details
        .lock()
        .unwrap()
        .insert("run".into(), turn_detail("main", "turn"));
    transport.paced_stream(
        [question("m", "main", "turn"), turn_run("run", "main", "succeeded")],
        false,
        Duration::from_secs(1),
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;
    sink.focused.store(false, Ordering::SeqCst);
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::RunSucceeded]);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn submission_evidence_survives_read_cleanup_but_not_a_different_presentation() {
    for new_presentation in [false, true] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        add_session(&transport, "main");
        transport
            .details
            .lock()
            .unwrap()
            .insert("run".into(), turn_detail("main", "turn"));
        transport.paced_stream(
            [question("m", "main", "turn"), turn_run("run", "main", "succeeded")],
            false,
            Duration::from_secs(1),
        );
        let task = spawn(transport, sink.clone());
        settle().await;
        tokio::time::advance(Duration::from_secs(1)).await;
        settle().await;
        let posted = sink.receipts.lock().unwrap()[0].clone();
        sink.registry.lock().unwrap().forget(posted.id());
        if new_presentation {
            sink.generation.store(1, Ordering::SeqCst);
        }
        tokio::time::advance(Duration::from_secs(1)).await;
        settle().await;
        assert_eq!(
            sink.delivered.lock().unwrap().len(),
            if new_presentation { 2 } else { 1 }
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn a_reconnect_retains_evidence_but_a_new_runtime_connection_does_not() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    add_session(&transport, "main");
    transport
        .details
        .lock()
        .unwrap()
        .insert("run".into(), turn_detail("main", "turn"));
    transport.stream([question("m", "main", "turn")], true);
    transport.stream([turn_run("run", "main", "succeeded")], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;
    assert_eq!(transport.connected_at.lock().unwrap().len(), 2);
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::AnswerRequested]);
    task.abort();
    let _ = task.await;
    let other_runtime = Arc::new(FakeTransport::default());
    other_runtime
        .details
        .lock()
        .unwrap()
        .insert("run".into(), turn_detail("main", "turn"));
    other_runtime.stream([turn_run("run", "main", "succeeded")], false);
    let other = spawn(other_runtime, sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        [NotificationIntent::AnswerRequested, NotificationIntent::RunSucceeded]
    );
    other.abort();
}

#[tokio::test(start_paused = true)]
async fn global_sse_is_an_allow_list_not_a_second_event_bus() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let mut chunks = vec![b": stream connected\n\nevent: connected\ndata: {}\n\n: ping\n\n".to_vec()];
    for event in [
        "message.new",
        "session.activity",
        "queue.updated",
        "inbox.unread.changed",
        "show.event",
        "invented.event",
    ] {
        chunks.push(frame(event, json!({
            "request_id": "approval", "request_status": "pending", "run_id": "run", "status": "succeeded", "run_type": "scheduled",
        })));
    }
    chunks.extend([approval("approval", "pending"), run("run", "watch", 2)]);
    transport.stream(chunks, false);
    let task = spawn(transport, sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        [NotificationIntent::ApprovalRequested, NotificationIntent::RunSucceeded]
    );
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn desktop_update_sse_is_a_payload_free_nudge() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    transport.stream(
        [frame(
            "desktop.update.requested",
            json!({
                "request_id": "forged",
                "target": "99.99.99",
                "remote_install_allowed": true,
            }),
        )],
        false,
    );
    let task = spawn(transport.clone(), sink.clone());
    settle().await;

    assert_eq!(sink.desktop_update_nudges.load(Ordering::SeqCst), 1);
    assert!(sink.delivered.lock().unwrap().is_empty());
    assert!(transport.refetched.lock().unwrap().is_empty());
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn approvals_reset_only_on_observed_non_pending_transitions() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    transport.stream(
        [
            approval("request", "pending"),
            approval("request", "pending"),
            approval("request", "approved"),
            approval("request", "pending"),
            approval("request", "pending"),
        ],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        vec![NotificationIntent::ApprovalRequested; 2]
    );
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn malformed_or_mismatched_envelopes_cannot_become_attention_and_runtime_copy_is_never_forwarded() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let pending = json!({"request_id": "request", "request_status": "pending"});
    transport.stream(
        [
            b"event: vaults.updated\ndata: not-json\n\n".to_vec(),
            b"event: vaults.updated\ndata: {\"type\":\"runs.updated\",\"data\":{}}\n\n".to_vec(),
            frame("vaults.updated", json!({"request_status": "pending"})),
            frame("vaults.updated", json!({"request_id": "", "request_status": "pending"})),
            frame(
                "runs.updated",
                json!({"run_id": "run", "status": "running", "run_type": "scheduled"}),
            ),
            frame(
                "runs.updated",
                json!({"run_id": "", "status": "failed", "run_type": "scheduled"}),
            ),
            frame("vaults.updated", pending),
            frame(
                "runs.updated",
                json!({
                    "run_id": "run", "status": "failed", "run_type": "scheduled", "session_id": "untrusted\ntext",
                    "title": "untrusted title", "body": "untrusted body", "error": "untrusted error",
                }),
            ),
        ],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        [NotificationIntent::ApprovalRequested, NotificationIntent::RunFailed]
    );
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn refetch_timeout_is_bounded_and_cannot_block_later_attention_forever() {
    let transport = Arc::new(FakeTransport {
        detail_delay: Duration::from_secs(60),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    transport.stream(
        [
            frame("runs.updated", json!({"run_id": "run", "status": "failed"})),
            approval("request", "pending"),
        ],
        false,
    );
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    tokio::time::advance(Duration::from_secs(5)).await;
    settle().await;
    assert_eq!(*transport.refetched.lock().unwrap(), ["run"]);
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::ApprovalRequested]);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn idle_streams_reconnect_and_rejected_connections_back_off_without_bootstrap_recovery() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    transport.stream([b": stream connected\n\n".to_vec()], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    tokio::time::advance(Duration::from_secs(45)).await;
    settle().await;
    for seconds in [1, 2, 4, 8, 16, 30, 30] {
        let before = transport.connected_at.lock().unwrap().len();
        tokio::time::advance(Duration::from_secs(seconds)).await;
        settle().await;
        assert_eq!(transport.connected_at.lock().unwrap().len(), before + 1);
    }
    transport.stream([approval("recovered", "pending")], false);
    tokio::time::advance(Duration::from_secs(30)).await;
    settle().await;
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::ApprovalRequested]);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn durable_duration_not_arrival_or_attach_time_controls_all_other_run_kinds() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    tokio::time::advance(Duration::from_secs(60)).await;
    let mut chunks = Vec::new();
    let mut expected = 0;
    for kind in ["agent_run", "scheduled", "watch", "task", "foreground", "new_kind"] {
        for seconds in [0, 2, 29, 30, 31, 90] {
            chunks.push(run(format!("{kind}-{seconds}"), kind, seconds));
            expected += usize::from(seconds >= 30 || matches!(kind, "scheduled" | "watch"));
        }
    }
    transport.stream(chunks, false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        vec![NotificationIntent::RunSucceeded; expected]
    );
    // Only runs that notify are read back, once each, for their source label;
    // an unavailable detail never withholds one the event already qualified.
    assert_eq!(transport.refetched.lock().unwrap().len(), expected);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn terminal_stamps_cover_offsets_updated_at_precision_and_fail_closed_values() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let cases = [
        ("2026-09-10T20:00:00+08:00", "2026-09-10T12:00:30Z", true),
        ("2026-09-10T12:00:00.000001Z", "2026-09-10T12:00:30Z", false),
        ("2026-09-10T12:00:00Z", "2026-09-10T12:00:29.999999Z", false),
        ("2026-09-10T12:00:00Z", "2026-09-10T11:59:00Z", false),
        ("invalid", "2026-09-10T12:00:30Z", false),
        ("2026-09-10T12:00:00Z", "invalid", false),
    ];
    let mut chunks = Vec::new();
    let mut expected = 0;
    for (index, (started, completed, long)) in cases.iter().enumerate() {
        for stamp in ["completed_at", "updated_at"] {
            let mut data = json!({"run_id": format!("{index}-{stamp}"), "status": "failed", "started_at": started});
            data[stamp] = json!(completed);
            chunks.push(frame("runs.updated", data));
            expected += usize::from(*long);
        }
    }
    chunks.push(frame(
        "runs.updated",
        json!({
            "run_id": "completed-wins", "status": "succeeded", "started_at": "2026-09-10T12:00:00Z",
            "completed_at": "2026-09-10T12:00:02Z", "updated_at": "2026-09-10T12:01:00Z",
        }),
    ));
    transport.stream(chunks, false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        vec![NotificationIntent::RunFailed; expected]
    );
    assert_eq!(transport.refetched.lock().unwrap().len(), expected);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn missing_stamps_refetch_once_per_retained_terminal_and_then_fail_closed() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let complete = RunTimestamps {
        started_at: Some("2026-09-10T12:00:00Z".into()),
        completed_at: Some("2026-09-10T12:00:30Z".into()),
        ..RunTimestamps::default()
    };
    let mut chunks = Vec::new();
    for (index, stamps) in [
        complete.clone(),
        RunTimestamps {
            started_at: None,
            ..complete.clone()
        },
        RunTimestamps {
            completed_at: None,
            ..complete.clone()
        },
        RunTimestamps::default(),
    ]
    .into_iter()
    .enumerate()
    {
        let key = index.to_string();
        transport
            .details
            .lock()
            .unwrap()
            .insert(key.clone(), stamps_only(stamps));
        let event = frame(
            "runs.updated",
            json!({"run_id": key, "status": "canceled", "run_type": "agent_run"}),
        );
        chunks.extend([event.clone(), event]);
    }
    let event = frame("runs.updated", json!({"run_id": "404", "status": "canceled"}));
    chunks.extend([event.clone(), event]);
    for (key, data) in [
        ("fill-start", json!({"completed_at": "2026-09-10T12:00:30Z"})),
        ("fill-end", json!({"started_at": "2026-09-10T12:00:00Z"})),
    ] {
        transport
            .details
            .lock()
            .unwrap()
            .insert(key.into(), stamps_only(complete.clone()));
        let mut data = data;
        data["run_id"] = json!(key);
        data["status"] = json!("canceled");
        chunks.push(frame("runs.updated", data));
    }
    transport.stream(chunks, false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        vec![NotificationIntent::RunCanceled; 3]
    );
    assert_eq!(transport.refetched.lock().unwrap().len(), 7);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn both_key_classes_evict_the_oldest_and_allow_it_to_notify_again() {
    for approval_class in [true, false] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        let event = |index| {
            if approval_class {
                approval(index, "pending")
            } else {
                run(index, "watch", 0)
            }
        };
        let mut chunks = (0..=RETAINED_KEYS).map(event).collect::<Vec<_>>();
        chunks.push(event(RETAINED_KEYS));
        chunks.push(event(0));
        transport.stream(chunks, false);
        let task = spawn(transport, sink.clone());
        settle().await;
        assert_eq!(sink.delivered.lock().unwrap().len(), RETAINED_KEYS + 2);
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn both_key_classes_expire_after_24_hours_despite_missing_transitions() {
    let filter = Arc::new(Mutex::new(NotificationFilter::default()));
    let sink = Arc::new(FakeSink::default());
    for (elapsed, expected) in [
        (Duration::ZERO, 2),
        (RETENTION - Duration::from_secs(1), 2),
        (Duration::from_secs(1), 4),
    ] {
        tokio::time::advance(elapsed).await;
        let transport = Arc::new(FakeTransport::default());
        transport.stream([approval("same", "pending"), run("same", "watch", 0)], false);
        let retained = filter.clone();
        let output = sink.clone();
        let task = tokio::spawn(async move { run_notifications(transport, retained, output).await });
        settle().await;
        assert_eq!(sink.delivered.lock().unwrap().len(), expected);
        task.abort();
        assert!(task.await.unwrap_err().is_cancelled());
    }
}

#[tokio::test(start_paused = true)]
async fn every_notification_candidate_records_one_terminal_decision() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    transport.stream(
        [
            approval("approval-1", "pending"),
            approval("approval-1", "pending"),
            frame(
                "runs.updated",
                json!({
                    "run_id": "run-1",
                    "definition_id": "task-1",
                    "status": "succeeded",
                    "run_type": "scheduled",
                    "command_cron": "0 * * * *",
                    "started_at": "2026-12-04T00:00:00Z",
                    "completed_at": "2026-12-04T00:01:00Z",
                }),
            ),
        ],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;

    let decisions = sink.decisions.lock().unwrap().clone();
    assert!(decisions.contains(&(
        "approval".into(),
        "approval-1".into(),
        NotificationDecision::Delivered,
        "system_accepted",
        NotificationTitleCategory::ApprovalRequested,
    )));
    assert!(decisions.contains(&(
        "approval".into(),
        "approval-1".into(),
        NotificationDecision::Coalesced,
        "duplicate_event",
        NotificationTitleCategory::ApprovalRequested,
    )));
    assert!(decisions.contains(&(
        "task".into(),
        "task-1".into(),
        NotificationDecision::Suppressed,
        "recurring_command_success",
        NotificationTitleCategory::RunSucceeded,
    )));
    assert_eq!(decisions.len(), 3);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn gate_suppression_is_not_a_queue_or_a_disconnect() {
    for enabled in [false, true] {
        for focused in [false, true] {
            for visible in [false, true] {
                let transport = Arc::new(FakeTransport::default());
                let sink = Arc::new(FakeSink::default());
                sink.enabled.store(enabled, Ordering::SeqCst);
                sink.focused.store(focused, Ordering::SeqCst);
                sink.visible.store(visible, Ordering::SeqCst);
                transport.stream([approval("same", "pending")], true);
                transport.stream([approval("same", "pending"), approval("new", "pending")], false);
                let task = spawn(transport.clone(), sink.clone());
                settle().await;
                let expected = usize::from(enabled && !(focused && visible));
                assert_eq!(sink.delivered.lock().unwrap().len(), expected);
                sink.enabled.store(true, Ordering::SeqCst);
                sink.focused.store(false, Ordering::SeqCst);
                tokio::time::advance(Duration::from_secs(1)).await;
                settle().await;
                assert_eq!(sink.delivered.lock().unwrap().len(), expected + 1);
                assert_eq!(transport.connected_at.lock().unwrap().len(), 2);
                task.abort();
            }
        }
    }
}

#[tokio::test(start_paused = true)]
async fn focus_is_rechecked_after_refetch_without_deferring_the_notification() {
    let transport = Arc::new(FakeTransport {
        detail_delay: Duration::from_secs(2),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    transport.details.lock().unwrap().insert(
        "run".into(),
        stamps_only(RunTimestamps {
            started_at: Some("2026-09-10T12:00:00Z".into()),
            completed_at: Some("2026-09-10T12:01:00Z".into()),
            ..RunTimestamps::default()
        }),
    );
    transport.stream(
        [frame("runs.updated", json!({"run_id": "run", "status": "succeeded"}))],
        false,
    );
    let task = spawn(transport, sink.clone());
    settle().await;
    sink.focused.store(true, Ordering::SeqCst);
    tokio::time::advance(Duration::from_secs(2)).await;
    settle().await;
    assert!(sink.delivered.lock().unwrap().is_empty());
    assert_eq!(
        sink.decisions.lock().unwrap().as_slice(),
        &[(
            "run".into(),
            "run".into(),
            NotificationDecision::Suppressed,
            "desktop_gate_closed",
            NotificationTitleCategory::RunSucceeded,
        )]
    );
    sink.focused.store(false, Ordering::SeqCst);
    settle().await;
    assert!(sink.delivered.lock().unwrap().is_empty());
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn reconnect_discards_partial_frames_keeps_dedup_and_has_no_bootstrap_dependency() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    transport.stream(
        [approval("first", "pending"), b"event: vaults.updated\ndata: {".to_vec()],
        true,
    );
    transport.stream([approval("first", "pending"), approval("second", "pending")], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(sink.delivered.lock().unwrap().len(), 1);
    tokio::time::advance(Duration::from_millis(999)).await;
    settle().await;
    assert_eq!(transport.connected_at.lock().unwrap().len(), 1);
    tokio::time::advance(Duration::from_millis(1)).await;
    settle().await;
    assert_eq!(transport.connected_at.lock().unwrap().len(), 2);
    assert_eq!(sink.delivered.lock().unwrap().len(), 2);
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    tokio::time::advance(Duration::from_secs(120)).await;
    assert_eq!(transport.connected_at.lock().unwrap().len(), 2);
}

#[test]
fn framing_is_invariant_under_byte_chunking_and_line_endings() {
    for ending in ["\n", "\r\n", "\r"] {
        let source = [
            "\u{feff}: stream connected",
            "",
            "event: vaults.updated",
            "id: ignored",
            "retry: 0",
            "data: {",
            "data: \"type\":\"vaults.updated\",\"data\":{\"request_id\":\"请求\",\"request_status\":\"pending\"}}",
            "",
            "",
        ]
        .join(ending);
        for chunk_size in 1..=source.len() {
            let mut decoder = SseDecoder::new();
            let frames = source
                .as_bytes()
                .chunks(chunk_size)
                .flat_map(|chunk| decoder.push(chunk))
                .collect::<Vec<_>>();
            assert_eq!(frames.len(), 1);
            assert_eq!(frames[0].event, "vaults.updated");
            assert_eq!(
                serde_json::from_str::<Value>(&frames[0].data).unwrap()["data"]["request_id"],
                "请求"
            );
        }
    }
}

#[test]
fn oversized_or_invalid_frames_are_discarded_until_the_next_real_blank_line() {
    let mut source = b"event: vaults.updated\ndata: ".to_vec();
    source.extend(vec![b'x'; 128 * 1024]);
    source.extend(b"\nevent: vaults.updated\ndata: hidden\n\n");
    source.extend(b"event: vaults.updated\ndata: \xff\n\n");
    source.extend(approval("valid", "pending"));
    let mut decoder = SseDecoder::new();
    let frames = source
        .chunks(71)
        .flat_map(|chunk| decoder.push(chunk))
        .collect::<Vec<_>>();
    assert_eq!(frames.len(), 1);
    assert!(frames[0].data.contains("valid"));
}

#[test]
fn reconnect_backoff_is_positive_capped_and_resettable() {
    let mut backoff = ReconnectBackoff::default();
    for expected in [1, 2, 4, 8, 16, 30, 30, 30, 30] {
        assert_eq!(backoff.next_delay(), Duration::from_secs(expected));
    }
    backoff.reset();
    assert_eq!(backoff.next_delay(), Duration::from_secs(1));
}

#[tokio::test(start_paused = true)]
async fn run_notifications_name_their_source_from_sanitized_detail_labels() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let label = |project: Option<&str>, session: Option<&str>, definition: Option<&str>| RunDetail {
        session_project_name: project.map(Into::into),
        session_label: session.map(Into::into),
        definition_name: definition.map(Into::into),
        ..RunDetail::default()
    };
    let long = "长".repeat(80);
    let cases = [
        (
            label(Some("avibe-app"), Some("桌面版检查更新"), Some("rc21 release run")),
            Some("avibe-app · 桌面版检查更新".to_owned()),
        ),
        (label(None, Some("#dev-ops"), None), Some("#dev-ops".to_owned())),
        (
            label(None, None, Some("nightly audit")),
            Some("nightly audit".to_owned()),
        ),
        (label(Some("solo"), Some("solo"), None), Some("solo".to_owned())),
        (
            label(Some(" \u{1b}[31mproj\n"), Some("line\r\nbreak\u{7}\t here"), None),
            Some("[31mproj · line break here".to_owned()),
        ),
        (label(Some(&long), None, None), Some(format!("{}…", "长".repeat(47)))),
        (label(Some("  "), Some("\n"), None), None),
        (
            label(
                Some("inv\u{202e}oice\u{2066}\u{200b}"),
                Some("a\u{2028}b\u{feff}\u{e001}"),
                None,
            ),
            Some("invoice · a b".to_owned()),
        ),
        (
            label(None, Some("👨\u{200d}👩 नम\u{200c}स्ते"), None),
            Some("👨\u{200d}👩 नम\u{200c}स्ते".to_owned()),
        ),
        (
            label(Some("\u{202e}\u{2069}"), None, Some("audit")),
            Some("audit".to_owned()),
        ),
        (RunDetail::default(), None),
    ];
    let mut chunks = Vec::new();
    let mut expected = Vec::new();
    for (index, (detail, source)) in cases.into_iter().enumerate() {
        transport.details.lock().unwrap().insert(index.to_string(), detail);
        chunks.push(run(index, "watch", 0));
        expected.push(source);
    }
    // A detail that cannot be read keeps the generic copy rather than the run.
    chunks.push(run("unreadable", "scheduled", 0));
    expected.push(None);
    transport.stream(chunks, false);
    let task = spawn(transport, sink.clone());
    settle().await;
    assert_eq!(*sink.sources.lock().unwrap(), expected);
    assert_eq!(sink.delivered.lock().unwrap().len(), expected.len());
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn slow_detail_reads_never_hold_back_the_stream_or_its_approvals() {
    // Same chunk, and one event per chunk (the Runtime's usual shape).
    let chunked = |separate: bool| {
        let mut frames = (0..5).map(|index| run(index, "watch", 0)).collect::<Vec<_>>();
        frames.push(approval("request", "pending"));
        if separate {
            frames
        } else {
            vec![frames.concat()]
        }
    };
    for separate in [false, true] {
        let transport = Arc::new(FakeTransport {
            detail_delay: Duration::from_secs(60),
            ..FakeTransport::default()
        });
        let sink = Arc::new(FakeSink::default());
        transport.stream(chunked(separate), false);
        let task = spawn(transport.clone(), sink.clone());
        settle().await;
        assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::ApprovalRequested]);
        assert_eq!(transport.refetched.lock().unwrap().len(), 5);
        tokio::time::advance(Duration::from_secs(5)).await;
        settle().await;
        let mut expected = vec![NotificationIntent::ApprovalRequested];
        expected.extend([NotificationIntent::RunSucceeded; 5]);
        assert_eq!(*sink.delivered.lock().unwrap(), expected);
        assert_eq!(*sink.sources.lock().unwrap(), vec![None; 6]);
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn runs_beyond_the_lookup_limit_queue_instead_of_being_dropped() {
    let transport = Arc::new(FakeTransport {
        detail_delay: Duration::from_secs(1),
        ..FakeTransport::default()
    });
    // Foreground runs without stamps: only their detail can qualify them.
    for index in 0..40 {
        transport.details.lock().unwrap().insert(
            format!("run-{index}"),
            stamps_only(RunTimestamps {
                started_at: Some("2026-09-10T12:00:00Z".into()),
                completed_at: Some("2026-09-10T12:00:45Z".into()),
                ..RunTimestamps::default()
            }),
        );
    }
    let sink = Arc::new(FakeSink::default());
    transport.stream(
        (0..40).map(|index| {
            frame(
                "runs.updated",
                json!({"run_id": format!("run-{index}"), "status": "succeeded"}),
            )
        }),
        false,
    );
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(transport.refetched.lock().unwrap().len(), 16);
    for _ in 0..3 {
        tokio::time::advance(Duration::from_secs(1)).await;
        settle().await;
    }
    assert_eq!(transport.refetched.lock().unwrap().len(), 40);
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        vec![NotificationIntent::RunSucceeded; 40]
    );
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn only_recurring_command_success_is_quiet_on_normal_and_overloaded_delivery() {
    // The Python store test proves this fixture is the actual terminal event,
    // not a notification-only interpretation of a Task's mutable definition.
    let fixture: Value = serde_json::from_str(include_str!("fixtures/recurring-command-run.json")).unwrap();
    for overloaded in [false, true] {
        let transport = Arc::new(FakeTransport {
            detail_delay: if overloaded {
                Duration::from_secs(60)
            } else {
                Duration::ZERO
            },
            ..FakeTransport::default()
        });
        let sink = Arc::new(FakeSink::default());
        let mut frames = Vec::new();
        if overloaded {
            // Occupy the whole lookup backlog so every following candidate
            // would reach the no-detail fallback, not the ordinary path.
            frames.extend((0..64).map(|index| run(format!("backlog-{index}"), "watch", 0)));
        }
        let mut expected = Vec::new();
        for session_id in [Value::Null, json!("ses_巡检")] {
            for (kind, command_cron) in [
                ("recurring-command", json!("*/5 * * * *")),
                ("one-shot-command", Value::Null),
                ("scheduled-agent", Value::Null),
                ("old-runtime", Value::Null),
            ] {
                for (status, intent) in [
                    ("succeeded", NotificationIntent::RunSucceeded),
                    ("failed", NotificationIntent::RunFailed),
                    ("canceled", NotificationIntent::RunCanceled),
                ] {
                    let id = format!("{session_id}-{kind}-{status}");
                    let mut event = fixture["event"].clone();
                    event["run_id"] = json!(id);
                    event["session_id"] = session_id.clone();
                    event["status"] = json!(status);
                    event["command_cron"] = command_cron.clone();
                    let metadata = match kind {
                        "recurring-command" => json!({"command": fixture["command"].clone()}),
                        "one-shot-command" => json!({"command": {"shell": "echo healthy", "argv": [], "cron": null}}),
                        "scheduled-agent" => json!({"turn_id": "agent-report"}),
                        _ => json!({}),
                    };
                    transport.details.lock().unwrap().insert(
                        id,
                        serde_json::from_value(json!({
                            "session_id": session_id, "run_type": "scheduled", "metadata": metadata,
                        }))
                        .unwrap(),
                    );
                    frames.push(frame("runs.updated", event));
                    if !(kind == "recurring-command" && status == "succeeded") {
                        expected.push(intent);
                    }
                }
            }
        }
        transport.stream(frames, false);
        let task = spawn(transport.clone(), sink.clone());
        settle().await;
        let delivered = sink.delivered.lock().unwrap().clone();
        for intent in [
            NotificationIntent::RunSucceeded,
            NotificationIntent::RunFailed,
            NotificationIntent::RunCanceled,
        ] {
            assert_eq!(
                delivered.iter().filter(|item| **item == intent).count(),
                expected.iter().filter(|item| **item == intent).count(),
                "overloaded={overloaded}, intent={intent:?}",
            );
        }
        assert_eq!(delivered.len(), expected.len());
        assert_eq!(
            transport.refetched.lock().unwrap().len(),
            if overloaded { 16 } else { expected.len() }
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn detail_cadence_can_also_suppress_success_without_suppressing_other_outcomes() {
    let fixture: Value = serde_json::from_str(include_str!("fixtures/recurring-command-run.json")).unwrap();
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let frames = ["succeeded", "failed", "canceled"].map(|status| {
        let mut event = fixture["event"].clone();
        event["run_id"] = json!(status);
        event["status"] = json!(status);
        event.as_object_mut().unwrap().remove("command_cron");
        transport.details.lock().unwrap().insert(
            status.into(),
            serde_json::from_value(json!({
                "run_type": "scheduled", "metadata": {"command": fixture["command"]},
            }))
            .unwrap(),
        );
        frame("runs.updated", event)
    });
    transport.stream(frames, false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(transport.refetched.lock().unwrap().len(), 3);
    let delivered = sink.delivered.lock().unwrap();
    assert_eq!(delivered.len(), 2);
    assert!(delivered.contains(&NotificationIntent::RunFailed));
    assert!(delivered.contains(&NotificationIntent::RunCanceled));
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn an_overloaded_backlog_is_bounded_and_falls_back_to_generic_copy() {
    let transport = Arc::new(FakeTransport {
        detail_delay: Duration::from_secs(60),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    let mut frames = (0..100).map(|index| run(index, "watch", 0)).collect::<Vec<_>>();
    frames.push(frame(
        "runs.updated",
        json!({"run_id": "unstamped", "status": "succeeded"}),
    ));
    transport.stream(frames, false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    // 64 are pending (16 reading); the other 36 known-background runs notify
    // at once without a source, and the unstamped overflow fails closed.
    assert_eq!(transport.refetched.lock().unwrap().len(), 16);
    assert_eq!(sink.delivered.lock().unwrap().len(), 36);
    for _ in 0..4 {
        tokio::time::advance(Duration::from_secs(5)).await;
        settle().await;
    }
    assert_eq!(transport.refetched.lock().unwrap().len(), 64);
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        vec![NotificationIntent::RunSucceeded; 100]
    );
    assert!(!transport.refetched.lock().unwrap().contains(&"unstamped".to_owned()));
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn stopping_the_loop_cancels_detail_reads_in_flight() {
    let transport = Arc::new(FakeTransport {
        detail_delay: Duration::from_secs(1),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    transport.stream([run("slow", "watch", 0)], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(*transport.refetched.lock().unwrap(), ["slow"]);
    task.abort();
    assert!(task.await.unwrap_err().is_cancelled());
    tokio::time::advance(Duration::from_secs(5)).await;
    settle().await;
    assert!(sink.delivered.lock().unwrap().is_empty());
}

#[tokio::test(start_paused = true)]
async fn every_connection_and_frame_refreshes_the_runtime_unread_total_at_a_bounded_rate() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    // Gated off: the badge is state, not an interruption.
    sink.enabled.store(false, Ordering::SeqCst);
    sink.focused.store(true, Ordering::SeqCst);
    *transport.unread.lock().unwrap() = Some(3);
    let gap = UNREAD_REFRESH_INTERVAL / 10;
    let events = ["message.new", "session.activity", "invented.event", "heartbeat"];
    let frames: Vec<Vec<u8>> = (0..8).map(|i| frame(events[i % events.len()], json!({}))).collect();
    transport.paced_stream(frames, false, gap);
    let start = Instant::now();
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    // The connection itself reads the current total.
    assert_eq!(*sink.unread.lock().unwrap(), [3]);
    *transport.unread.lock().unwrap() = Some(0);
    for _ in 0..30 {
        tokio::time::advance(gap).await;
        settle().await;
    }
    // Eight frames of any type inside the cooldown collapse into one trailing
    // read, and that read happens after the last of them.
    assert_eq!(*sink.unread.lock().unwrap(), [3, 0]);
    let reads = transport.unread_reads.lock().unwrap().clone();
    assert_eq!(reads.len(), 2);
    assert!(reads[1] >= start + gap * 8);
    assert!(sink.delivered.lock().unwrap().is_empty());
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn background_stream_frames_coalesce_unread_refresh_to_fallback_interval() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    sink.enabled.store(false, Ordering::SeqCst);
    *transport.unread.lock().unwrap() = Some(3);
    let gap = UNREAD_REFRESH_INTERVAL / 2;
    let frames = vec![
        frame("runs.updated", json!({"run_id": "r1", "status": "running"})),
        frame("definitions.updated", json!({})),
        frame("message.new", json!({})),
        frame(
            "session.activity",
            json!({"session_id": "s1", "event": "agent_activity"}),
        ),
        frame("workbench.events.bridge.status", json!({"connected": false})),
        frame("runtime.activity", json!({})),
        frame("invented.event", json!({})),
        frame("heartbeat", json!({})),
    ];
    transport.paced_stream(frames, false, gap);
    let start = Instant::now();
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(*sink.unread.lock().unwrap(), [3]);
    *transport.unread.lock().unwrap() = Some(1);

    // Advance past 1s urgent intervals (up to 25s): non-unread frames must NOT
    // poll `/api/inbox` every second.
    for _ in 0..50 {
        tokio::time::advance(gap).await;
        settle().await;
    }
    assert_eq!(transport.unread_reads.lock().unwrap().len(), 1);
    assert_eq!(*sink.unread.lock().unwrap(), [3]);

    // Advancing past the 30s fallback interval performs one trailing self-heal read.
    tokio::time::advance(UNREAD_FALLBACK_REFRESH_INTERVAL).await;
    settle().await;
    let reads = transport.unread_reads.lock().unwrap().clone();
    assert_eq!(reads.len(), 2);
    assert!(reads[1] >= start + UNREAD_FALLBACK_REFRESH_INTERVAL);
    assert_eq!(*sink.unread.lock().unwrap(), [3, 1]);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn unread_relevant_frame_interrupts_fallback_wait_immediately() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    sink.enabled.store(false, Ordering::SeqCst);
    *transport.unread.lock().unwrap() = Some(2);
    let frames = vec![
        frame("runs.updated", json!({"run_id": "r1", "status": "running"})),
        frame("inbox.unread.changed", json!({"session_id": "s1"})),
    ];
    // First frame at t=2s queues the 30s fallback wait; second frame at t=4s
    // must interrupt that wait immediately rather than waiting 30s.
    transport.paced_stream(frames, false, Duration::from_secs(2));
    let start = Instant::now();
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(*sink.unread.lock().unwrap(), [2]);
    *transport.unread.lock().unwrap() = Some(0);

    tokio::time::advance(Duration::from_secs(2)).await;
    settle().await;
    assert_eq!(transport.unread_reads.lock().unwrap().len(), 1);

    tokio::time::advance(Duration::from_secs(2)).await;
    settle().await;
    let reads = transport.unread_reads.lock().unwrap().clone();
    assert_eq!(reads.len(), 2);
    assert!(reads[1] < start + Duration::from_secs(6));
    assert_eq!(*sink.unread.lock().unwrap(), [2, 0]);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn bridge_reconnect_and_structural_session_activity_trigger_urgent_refresh() {
    for urgent_frame in [
        frame("workbench.events.bridge.status", json!({"data": {"connected": true}})),
        frame("session.activity", json!({"session_id": "s1", "event": "archived"})),
    ] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        sink.enabled.store(false, Ordering::SeqCst);
        *transport.unread.lock().unwrap() = Some(2);
        let frames = vec![
            frame("runs.updated", json!({"run_id": "r1", "status": "running"})),
            urgent_frame,
        ];
        // Both frames arrive inside the 1s floor (t=200ms and t=400ms):
        // Fallback at 200ms starts a 30s wait; Urgent at 400ms upgrades it and
        // fires right after the 1s floor (~1.0s), never waiting 30s.
        transport.paced_stream(frames, false, Duration::from_millis(200));
        let start = Instant::now();
        let task = spawn(transport.clone(), sink.clone());
        settle().await;
        assert_eq!(*sink.unread.lock().unwrap(), [2]);
        *transport.unread.lock().unwrap() = Some(0);

        tokio::time::advance(Duration::from_millis(200)).await;
        settle().await;
        assert_eq!(transport.unread_reads.lock().unwrap().len(), 1);

        tokio::time::advance(Duration::from_millis(200)).await;
        settle().await;
        // Still inside 1s floor at t=400ms: no read yet.
        assert_eq!(transport.unread_reads.lock().unwrap().len(), 1);

        tokio::time::advance(Duration::from_millis(700)).await;
        settle().await;
        let reads = transport.unread_reads.lock().unwrap().clone();
        assert_eq!(reads.len(), 2);
        assert!(reads[1] >= start + UNREAD_REFRESH_INTERVAL);
        assert!(reads[1] < start + Duration::from_secs(2));
        assert_eq!(*sink.unread.lock().unwrap(), [2, 0]);
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn account_switches_gate_run_categories_but_only_master_gates_vault() {
    for enabled in [false, true] {
        for bots in [false, true] {
            for sessions in [false, true] {
                let transport = Arc::new(FakeTransport::default());
                let sink = Arc::new(FakeSink::default());
                transport
                    .preferences
                    .lock()
                    .unwrap()
                    .push_back(Some(NotificationPreferences {
                        enabled,
                        bots,
                        sessions,
                    }));
                let mut chunks = vec![approval("request", "pending")];
                for category in [Some("bot"), Some("session"), Some("future"), None] {
                    let id = format!("{category:?}");
                    transport.details.lock().unwrap().insert(
                        id.clone(),
                        RunDetail {
                            notification_category: category.map(Into::into),
                            ..RunDetail::default()
                        },
                    );
                    chunks.push(run(id, "watch", 1));
                }
                // Neither an unreadable detail nor a forged event category may
                // bypass a quiet category; the HTTP detail is the authority.
                chunks.push(frame(
                    "runs.updated",
                    json!({
                        "run_id": "unreadable", "status": "succeeded", "run_type": "watch",
                        "notification_category": "session",
                    }),
                ));
                *transport.unread.lock().unwrap() = Some(9);
                transport.stream(chunks, false);
                let task = spawn(transport.clone(), sink.clone());
                settle().await;
                let delivered = sink.delivered.lock().unwrap().clone();
                assert_eq!(
                    delivered
                        .iter()
                        .filter(|&&intent| intent == NotificationIntent::ApprovalRequested)
                        .count(),
                    usize::from(enabled)
                );
                let runs = if enabled {
                    usize::from(bots) + usize::from(sessions) + 3 * usize::from(bots && sessions)
                } else {
                    0
                };
                assert_eq!(
                    delivered
                        .iter()
                        .filter(|&&intent| intent == NotificationIntent::RunSucceeded)
                        .count(),
                    runs
                );
                assert_eq!(*sink.unread.lock().unwrap(), [9]);
                assert_eq!(transport.preference_reads.load(Ordering::SeqCst), 1);
                task.abort();
            }
        }
    }
}

#[tokio::test(start_paused = true)]
async fn preference_events_refetch_not_trust_payload_keep_last_valid_and_do_not_replay() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    transport.preferences.lock().unwrap().extend([
        Some(NotificationPreferences {
            enabled: false,
            ..NotificationPreferences::default()
        }),
        None, // failed refresh must not restore defaults
        Some(NotificationPreferences::default()),
    ]);
    transport.stream(
        [
            approval("quiet", "pending"),
            run("quiet", "watch", 0),
            frame(
                "notifications.preferences.updated",
                json!({"preferences": {"enabled": true}}),
            ),
            approval("still-quiet", "pending"),
            run("still-quiet", "watch", 0),
        ],
        true,
    );
    // Reconnect re-reads the preferences even if its update event was missed.
    transport.stream(
        [
            approval("quiet", "pending"),
            run("quiet", "watch", 0),
            approval("still-quiet", "pending"),
            run("still-quiet", "watch", 0),
            approval("fresh", "pending"),
            run("fresh", "watch", 0),
        ],
        false,
    );
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert!(sink.delivered.lock().unwrap().is_empty());
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;
    assert_eq!(
        *sink.delivered.lock().unwrap(),
        [NotificationIntent::ApprovalRequested, NotificationIntent::RunSucceeded]
    );
    assert_eq!(transport.preference_reads.load(Ordering::SeqCst), 3);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn run_category_must_be_loud_at_receipt_and_after_the_detail_lookup() {
    for initially_loud in [false, true] {
        let transport = Arc::new(FakeTransport {
            detail_delay: Duration::from_secs(2),
            ..FakeTransport::default()
        });
        let sink = Arc::new(FakeSink::default());
        transport
            .preferences
            .lock()
            .unwrap()
            .extend([initially_loud, !initially_loud].map(|bots| {
                Some(NotificationPreferences {
                    bots,
                    ..NotificationPreferences::default()
                })
            }));
        transport.details.lock().unwrap().insert(
            "run".into(),
            RunDetail {
                notification_category: Some("bot".into()),
                ..RunDetail::default()
            },
        );
        transport.paced_stream(
            [
                run("run", "watch", 0),
                frame(
                    "notifications.preferences.updated",
                    json!({"preferences": {"bots": initially_loud}}),
                ),
                approval("vault", "pending"),
            ],
            false,
            Duration::from_secs(1),
        );
        let task = spawn(transport.clone(), sink.clone());
        settle().await;
        for _ in 0..4 {
            tokio::time::advance(Duration::from_secs(1)).await;
            settle().await;
        }
        assert_eq!(*transport.refetched.lock().unwrap(), ["run"]);
        assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::ApprovalRequested]);
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn in_flight_run_delivery_waits_for_an_account_refresh() {
    let transport = Arc::new(FakeTransport {
        preference_delay: Duration::from_secs(2),
        detail_delay: Duration::from_secs(2),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    transport.preferences.lock().unwrap().extend([
        Some(NotificationPreferences::default()),
        Some(NotificationPreferences {
            enabled: false,
            ..NotificationPreferences::default()
        }),
    ]);
    transport.details.lock().unwrap().insert(
        "run".into(),
        RunDetail {
            notification_category: Some("session".into()),
            ..RunDetail::default()
        },
    );
    transport.paced_stream(
        [
            run("run", "watch", 0),
            frame("notifications.preferences.updated", json!({})),
            approval("vault", "pending"),
        ],
        false,
        Duration::from_secs(1),
    );
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    // Startup read ends at t=2, run arrives at t=3, refresh at t=4.
    // Detail completes at t=5, before the master-off read finishes at t=6.
    for _ in 0..8 {
        tokio::time::advance(Duration::from_secs(1)).await;
        settle().await;
        assert!(sink.delivered.lock().unwrap().is_empty());
    }
    assert_eq!(*transport.refetched.lock().unwrap(), ["run"]);
    assert_eq!(transport.preference_reads.load(Ordering::SeqCst), 2);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn unread_and_stream_survive_a_bounded_preference_timeout() {
    let transport = Arc::new(FakeTransport {
        preference_delay: Duration::from_secs(60),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    *transport.unread.lock().unwrap() = Some(4);
    transport.stream([approval("request", "pending")], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(*sink.unread.lock().unwrap(), [4]);
    tokio::time::advance(Duration::from_secs(5)).await;
    settle().await;
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::ApprovalRequested]);
    assert_eq!(transport.connected_at.lock().unwrap().len(), 1);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn overloaded_runs_cannot_bypass_a_quiet_category() {
    let transport = Arc::new(FakeTransport {
        detail_delay: Duration::from_secs(60),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    transport
        .preferences
        .lock()
        .unwrap()
        .push_back(Some(NotificationPreferences {
            bots: false,
            ..NotificationPreferences::default()
        }));
    let mut frames = (0..100).map(|index| run(index, "watch", 0)).collect::<Vec<_>>();
    frames.push(approval("request", "pending"));
    transport.stream(frames, false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(transport.refetched.lock().unwrap().len(), 16);
    for _ in 0..4 {
        tokio::time::advance(Duration::from_secs(5)).await;
        settle().await;
    }
    assert_eq!(*sink.delivered.lock().unwrap(), [NotificationIntent::ApprovalRequested]);
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn a_failed_unread_read_keeps_the_last_total_until_the_next_frame() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    *transport.unread.lock().unwrap() = Some(5);
    transport.stream([frame("heartbeat", json!({}))], true);
    transport.stream([frame("message.new", json!({}))], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    *transport.unread.lock().unwrap() = None;
    // The first stream drops; the reconnect and its frame read and fail.
    for _ in 0..4 {
        tokio::time::advance(UNREAD_REFRESH_INTERVAL).await;
        settle().await;
    }
    assert!(transport.unread_reads.lock().unwrap().len() >= 2);
    assert_eq!(*sink.unread.lock().unwrap(), [5]);
    task.abort();
}

fn post_session(sink: &FakeSink, session: &str) -> Arc<NotificationReceipt> {
    let receipt = sink.registry.lock().unwrap().reserve(Some(session.into())).unwrap();
    receipt.confirm_workbench_session(true);
    sink.deliver(
        NotificationIntent::RunSucceeded,
        None,
        sink.presentation_generation(),
        receipt.clone(),
    );
    sink.withdraw(vec![receipt.clone()], HashMap::from([(session.into(), 1)]), 0);
    receipt
}

#[tokio::test(start_paused = true)]
async fn unread_request_captures_notification_keys_before_the_http_wait() {
    let transport = Arc::new(FakeTransport {
        unread_delay: Duration::from_secs(2),
        ..FakeTransport::default()
    });
    let sink = Arc::new(FakeSink::default());
    let old = post_session(&sink, "a");
    *transport.unread.lock().unwrap() = Some(0);
    *transport.unread_by_session.lock().unwrap() = Some(HashMap::new());
    transport.stream([], false);
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert_eq!(transport.unread_reads.lock().unwrap().len(), 1);
    let newer = post_session(&sink, "a");
    tokio::time::advance(Duration::from_secs(2)).await;
    settle().await;
    assert_eq!(*sink.withdrawn.lock().unwrap(), [old.id()]);
    assert!(old.retired());
    assert!(!newer.retired());
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn stale_generation_failed_reads_and_old_server_maps_never_withdraw() {
    for case in ["generation", "failed", "old-server"] {
        let transport = Arc::new(FakeTransport {
            unread_delay: Duration::from_secs(2),
            ..FakeTransport::default()
        });
        let sink = Arc::new(FakeSink::default());
        let old = post_session(&sink, "a");
        *transport.unread.lock().unwrap() = (case != "failed").then_some(0);
        *transport.unread_by_session.lock().unwrap() = (case != "old-server").then_some(HashMap::new());
        transport.stream([], false);
        let task = spawn(transport.clone(), sink.clone());
        settle().await;
        if case == "generation" {
            sink.generation.store(1, Ordering::SeqCst);
        }
        tokio::time::advance(Duration::from_secs(2)).await;
        settle().await;
        assert!(sink.withdrawn.lock().unwrap().is_empty(), "{case}");
        assert!(!old.retired(), "{case}");
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn resultless_terminal_notifications_require_read_evidence_before_withdrawal() {
    for (status, intent) in [
        ("succeeded", NotificationIntent::RunSucceeded),
        ("failed", NotificationIntent::RunFailed),
        ("canceled", NotificationIntent::RunCanceled),
    ] {
        let transport = Arc::new(FakeTransport::default());
        let sink = Arc::new(FakeSink::default());
        transport.details.lock().unwrap().insert(
            "run".into(),
            RunDetail {
                session_platform: Some("avibe".into()),
                ..RunDetail::default()
            },
        );
        *transport.unread.lock().unwrap() = Some(0);
        *transport.unread_by_session.lock().unwrap() = Some(HashMap::new());
        transport.stream(
            [frame(
                "runs.updated",
                json!({"run_id":"run", "session_id":"a", "run_type":"scheduled", "status":status}),
            )],
            false,
        );
        let task = spawn(transport, sink.clone());
        settle().await;

        assert_eq!(*sink.delivered.lock().unwrap(), [intent]);
        let receipt = sink.receipts.lock().unwrap()[0].clone();
        sink.withdraw(vec![receipt.clone()], HashMap::new(), 0);
        assert!(sink.withdrawn.lock().unwrap().is_empty(), "{status}");
        assert!(!receipt.retired(), "{status}");
        sink.withdraw(vec![receipt.clone()], HashMap::from([("a".into(), 1)]), 0);
        sink.withdraw(vec![receipt.clone()], HashMap::new(), 0);
        assert_eq!(receipt.retired(), status == "succeeded", "{status}");
        assert_eq!(
            sink.withdrawn.lock().unwrap().len(),
            usize::from(status == "succeeded"),
            "{status}"
        );
        task.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn remote_read_sse_withdraws_even_when_focused_or_notifications_disabled() {
    let transport = Arc::new(FakeTransport::default());
    let sink = Arc::new(FakeSink::default());
    let old = post_session(&sink, "a");
    let other = post_session(&sink, "b");
    *transport.unread.lock().unwrap() = Some(2);
    *transport.unread_by_session.lock().unwrap() = Some(HashMap::from([("a".into(), 1), ("b".into(), 1)]));
    transport.paced_stream(
        [frame("inbox.unread.changed", json!({"session_id":"a", "delta":-1}))],
        false,
        Duration::from_secs(1),
    );
    let task = spawn(transport.clone(), sink.clone());
    settle().await;
    assert!(sink.withdrawn.lock().unwrap().is_empty());
    sink.focused.store(true, Ordering::SeqCst);
    sink.enabled.store(false, Ordering::SeqCst);
    *transport.unread.lock().unwrap() = Some(0); // badge may exclude quiet b
    *transport.unread_by_session.lock().unwrap() = Some(HashMap::from([("b".into(), 1)]));
    tokio::time::advance(Duration::from_secs(1)).await;
    settle().await;
    assert_eq!(*sink.withdrawn.lock().unwrap(), [old.id()]);
    assert!(!other.retired());
    task.abort();
}

#[tokio::test(start_paused = true)]
async fn a_read_during_slow_detail_lookup_prevents_late_workbench_delivery_but_preserves_im() {
    for (platform, is_workbench, withdrawable) in [
        (Some("avibe"), None, true),
        (None, Some(true), true), // scope-less Bot Session
        (Some("slack"), Some(false), false),
        (None, None, false), // unreadable/old-server source
    ] {
        let transport = Arc::new(FakeTransport {
            detail_delay: Duration::from_secs(4),
            ..FakeTransport::default()
        });
        let sink = Arc::new(FakeSink::default());
        transport.details.lock().unwrap().insert(
            "run".into(),
            RunDetail {
                session_platform: platform.map(Into::into),
                session_is_workbench: is_workbench,
                ..RunDetail::default()
            },
        );
        *transport.unread.lock().unwrap() = Some(1);
        *transport.unread_by_session.lock().unwrap() = Some(HashMap::from([("a".into(), 1)]));
        transport.paced_stream(
            [
                frame(
                    "runs.updated",
                    json!({"run_id":"run", "session_id":"a", "run_type":"watch", "status":"succeeded"}),
                ),
                frame("inbox.unread.changed", json!({"session_id":"a", "delta":-1})),
            ],
            false,
            Duration::from_secs(1),
        );
        let task = spawn(transport.clone(), sink.clone());
        settle().await;
        tokio::time::advance(Duration::from_secs(1)).await;
        settle().await;
        assert_eq!(*transport.refetched.lock().unwrap(), ["run"]);
        *transport.unread.lock().unwrap() = Some(0);
        *transport.unread_by_session.lock().unwrap() = Some(HashMap::new());
        tokio::time::advance(Duration::from_secs(1)).await;
        settle().await;
        tokio::time::advance(Duration::from_secs(3)).await;
        settle().await;
        assert_eq!(
            sink.delivered.lock().unwrap().len(),
            usize::from(!withdrawable),
            "{platform:?}"
        );
        task.abort();
    }
}
