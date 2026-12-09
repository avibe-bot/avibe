//! Bounded, side-channel diagnostics for `vault_window_probe` main-thread requests.
//!
//! Pure `std` so the request state machine and timeout diagnostics can be verified
//! deterministically on any platform without AppKit or Tauri dependencies.

use std::{
    fmt,
    panic::{catch_unwind, AssertUnwindSafe, Location},
    sync::{
        atomic::{AtomicU64, Ordering},
        mpsc, Arc, Mutex, OnceLock,
    },
    time::{Duration, Instant},
};

pub const MAIN_THREAD_TIMEOUT: Duration = Duration::from_secs(10);
pub const SAMPLE_WAIT_BUDGET: Duration = Duration::from_secs(20);
pub const TRACE_EXIT_RETRY_BUDGET: Duration = Duration::from_millis(250);
const TRACE_EXIT_RETRY_INTERVAL: Duration = Duration::from_millis(10);
const MAX_TRACE_BYTES: usize = 16 * 1024;
const MAX_STACK_LINES: usize = 120;
const MAX_STACK_BYTES: usize = 12 * 1024;

static EPOCH: OnceLock<Instant> = OnceLock::new();
static NEXT_REQUEST_ID: AtomicU64 = AtomicU64::new(1);
static WINDOW_SNAPSHOT: Mutex<WindowSnapshot> = Mutex::new(WindowSnapshot::new());

pub fn monotonic_ms() -> u64 {
    EPOCH.get_or_init(Instant::now).elapsed().as_millis() as u64
}

fn encode_ts(ms: u64) -> u64 {
    ms.saturating_add(1)
}

fn decode_ts(raw: u64) -> Option<u64> {
    raw.checked_sub(1)
}

/// Last known window numbers recorded during ordinary probe execution.
/// Timeout diagnostics read this snapshot without querying the blocked main thread.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct WindowSnapshot {
    pub main_window: Option<isize>,
    pub sandbox_windows: Vec<isize>,
    pub updated_at_ms: Option<u64>,
}

impl WindowSnapshot {
    const fn new() -> Self {
        Self {
            main_window: None,
            sandbox_windows: Vec::new(),
            updated_at_ms: None,
        }
    }
}

pub fn record_main_window(window_number: isize) {
    let now = monotonic_ms();
    let mut snapshot = WINDOW_SNAPSHOT.lock().unwrap_or_else(|e| e.into_inner());
    snapshot.main_window = Some(window_number);
    snapshot.updated_at_ms = Some(now);
}

pub fn record_sandbox_windows(window_numbers: &[isize]) {
    let now = monotonic_ms();
    let mut snapshot = WINDOW_SNAPSHOT.lock().unwrap_or_else(|e| e.into_inner());
    snapshot.sandbox_windows.clear();
    snapshot.sandbox_windows.extend_from_slice(window_numbers);
    snapshot.updated_at_ms = Some(now);
}

pub fn recorded_windows() -> WindowSnapshot {
    match WINDOW_SNAPSHOT.try_lock() {
        Ok(snapshot) => snapshot.clone(),
        Err(std::sync::TryLockError::WouldBlock) => WindowSnapshot::default(),
        Err(std::sync::TryLockError::Poisoned(poisoned)) => poisoned.into_inner().clone(),
    }
}

/// Reads a `Mutex`-protected value using `try_lock()` with a short hard deadline.
/// Used only at process exit to absorb ordinary transient lock contention while
/// returning `Err("unavailable (trace busy)")` under persistent contention.
pub fn try_read_with_budget<T, R>(
    mutex: &Mutex<T>,
    budget: Duration,
    read: impl FnOnce(&T) -> R,
) -> Result<R, &'static str> {
    try_read_with_budget_and_hook(mutex, budget, read, || {})
}

fn try_read_with_budget_and_hook<T, R>(
    mutex: &Mutex<T>,
    budget: Duration,
    read: impl FnOnce(&T) -> R,
    mut on_busy: impl FnMut(),
) -> Result<R, &'static str> {
    let deadline = Instant::now() + budget;
    loop {
        match mutex.try_lock() {
            Ok(guard) => return Ok(read(&guard)),
            Err(std::sync::TryLockError::Poisoned(poisoned)) => {
                let guard = poisoned.into_inner();
                return Ok(read(&guard));
            }
            Err(std::sync::TryLockError::WouldBlock) => {
                on_busy();
                let remaining = deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return Err("unavailable (trace busy)");
                }
                std::thread::sleep(remaining.min(TRACE_EXIT_RETRY_INTERVAL));
            }
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RequestPhase {
    NotStarted,
    StartedNotReturned,
    ReturnedBeforeRecv,
}

impl RequestPhase {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::NotStarted => "not_started",
            Self::StartedNotReturned => "started_not_returned",
            Self::ReturnedBeforeRecv => "returned_before_recv",
        }
    }
}

#[derive(Clone, Debug)]
pub struct MainThreadTimeout {
    pub request_id: u64,
    pub operation: &'static str,
    pub caller: &'static Location<'static>,
    pub timeout: Duration,
    pub posted_ms: u64,
    pub began_ms: Option<u64>,
    pub returned_ms: Option<u64>,
    pub timed_out_ms: u64,
    pub phase: RequestPhase,
    pub recv_disconnected: bool,
    pub windows: WindowSnapshot,
    pub main_thread_stack: String,
    pub trace_excerpt: String,
}

impl fmt::Display for MainThreadTimeout {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let waited_ms = self.timed_out_ms.saturating_sub(self.posted_ms);
        let reason = if self.recv_disconnected {
            "channel disconnected before reply"
        } else {
            "timed out waiting for reply"
        };
        writeln!(
            f,
            "main thread {reason} (budget={:?}, waited={}ms)",
            self.timeout, waited_ms
        )?;
        writeln!(f, "  request_id: {}", self.request_id)?;
        writeln!(f, "  operation: {}", self.operation)?;
        writeln!(
            f,
            "  caller: {}:{}:{}",
            self.caller.file(),
            self.caller.line(),
            self.caller.column()
        )?;
        writeln!(f, "  phase: {}", self.phase.as_str())?;
        writeln!(
            f,
            "  monotonic_ms: posted={} began={} returned={} timed_out={}",
            self.posted_ms,
            format_opt_u64(self.began_ms),
            format_opt_u64(self.returned_ms),
            self.timed_out_ms
        )?;
        writeln!(
            f,
            "  recorded_windows: main={:?} sandbox={:?} updated_at_ms={}",
            self.windows.main_window,
            self.windows.sandbox_windows,
            format_opt_u64(self.windows.updated_at_ms)
        )?;
        writeln!(f, "  main_thread_stack:")?;
        for line in self.main_thread_stack.lines() {
            writeln!(f, "    {line}")?;
        }
        writeln!(f, "  recorded_window_trace:")?;
        if self.trace_excerpt.trim().is_empty() {
            writeln!(f, "    <empty>")?;
        } else {
            for line in self.trace_excerpt.lines() {
                writeln!(f, "    {line}")?;
            }
        }
        Ok(())
    }
}

fn format_opt_u64(v: Option<u64>) -> String {
    v.map_or_else(|| "none".to_owned(), |n| n.to_string())
}

fn bound_text(text: String, max_bytes: usize) -> String {
    if text.len() <= max_bytes {
        return text;
    }
    let mut end = max_bytes;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    let mut out = text[..end].to_owned();
    out.push_str("\n... <truncated>");
    out
}

/// Posts `work` to the main thread exactly once via `post_once` and waits up to
/// `timeout` on the single shared deadline. Never retries or extends `timeout`.
/// On the success path, performs no side-channel capture or logging.
/// On timeout, gathers best-effort bounded diagnostics without masking the error.
#[track_caller]
pub fn run_on_main_request<A, T, E, Post, Work, CaptureStack, ReadTrace>(
    operation: &'static str,
    timeout: Duration,
    post_once: Post,
    work: Work,
    capture_stack: CaptureStack,
    read_trace: ReadTrace,
) -> Result<T, Box<MainThreadTimeout>>
where
    T: Send + 'static,
    E: fmt::Display,
    Post: FnOnce(Box<dyn FnOnce(A) + Send + 'static>) -> Result<(), E>,
    Work: FnOnce(A) -> T + Send + 'static,
    CaptureStack: FnOnce() -> Result<String, String>,
    ReadTrace: FnOnce() -> String,
{
    let request_id = NEXT_REQUEST_ID.fetch_add(1, Ordering::Relaxed);
    let caller = Location::caller();
    let began_slot = Arc::new(AtomicU64::new(0));
    let returned_slot = Arc::new(AtomicU64::new(0));
    let (tx, rx) = mpsc::channel();

    let posted_at = Instant::now();
    let posted_ms = monotonic_ms();
    let deadline = posted_at + timeout;

    let began_for_main = Arc::clone(&began_slot);
    let returned_for_main = Arc::clone(&returned_slot);
    if let Err(err) = post_once(Box::new(move |arg: A| {
        began_for_main.store(encode_ts(monotonic_ms()), Ordering::Release);
        let value = work(arg);
        returned_for_main.store(encode_ts(monotonic_ms()), Ordering::Release);
        let _ = tx.send(value);
    })) {
        panic!(
            "failed to post main-thread request {request_id} ({operation}) at {}:{}:{}: {err}",
            caller.file(),
            caller.line(),
            caller.column()
        );
    }

    let remaining = deadline.saturating_duration_since(Instant::now());
    match rx.recv_timeout(remaining) {
        Ok(value) => Ok(value),
        Err(recv_err) => {
            let timed_out_ms = monotonic_ms();
            let began_ms = decode_ts(began_slot.load(Ordering::Acquire));
            let returned_ms = decode_ts(returned_slot.load(Ordering::Acquire));
            let phase = match (began_ms, returned_ms) {
                (None, _) => RequestPhase::NotStarted,
                (Some(_), None) => RequestPhase::StartedNotReturned,
                (Some(_), Some(_)) => RequestPhase::ReturnedBeforeRecv,
            };
            let windows = recorded_windows();
            let main_thread_stack = match catch_unwind(AssertUnwindSafe(capture_stack)) {
                Ok(Ok(stack)) if !stack.trim().is_empty() => bound_text(stack, MAX_STACK_BYTES),
                Ok(Ok(_)) => "unavailable (empty stack output)".to_owned(),
                Ok(Err(reason)) => format!("unavailable ({reason})"),
                Err(_) => "unavailable (diagnostic stack capture panicked)".to_owned(),
            };
            let trace_excerpt = match catch_unwind(AssertUnwindSafe(read_trace)) {
                Ok(trace) => bound_text(trace, MAX_TRACE_BYTES),
                Err(_) => "unavailable (trace read panicked)".to_owned(),
            };
            Err(Box::new(MainThreadTimeout {
                request_id,
                operation,
                caller,
                timeout,
                posted_ms,
                began_ms,
                returned_ms,
                timed_out_ms,
                phase,
                recv_disconnected: matches!(recv_err, mpsc::RecvTimeoutError::Disconnected),
                windows,
                main_thread_stack,
                trace_excerpt,
            }))
        }
    }
}

/// Extracts the main-thread call graph section from macOS `sample` output,
/// bounded in line count and byte size.
pub fn extract_main_thread_sample(raw: &str) -> String {
    let mut selected = Vec::new();
    let mut in_main = false;
    for line in raw.lines() {
        if !in_main {
            if line.contains("com.apple.main-thread") {
                in_main = true;
                selected.push(line);
            }
            continue;
        }
        let trimmed = line.trim_start();
        let is_next_thread = trimmed.starts_with("Thread_")
            || trimmed
                .split_whitespace()
                .nth(1)
                .is_some_and(|token| token.starts_with("Thread_"));
        if is_next_thread || trimmed.starts_with("Total number in stack") {
            break;
        }
        selected.push(line);
        if selected.len() >= MAX_STACK_LINES {
            selected.push("... <truncated>");
            break;
        }
    }
    if selected.is_empty() {
        let fallback: Vec<&str> = raw.lines().take(60).collect();
        return bound_text(fallback.join("\n"), MAX_STACK_BYTES);
    }
    bound_text(selected.join("\n"), MAX_STACK_BYTES)
}

/// Best-effort side-channel capture of this probe process's own main-thread stack
/// on macOS via `/usr/bin/sample <own_pid> 1 50`. Does not depend on the blocked
/// main thread, never touches another process, and never escalates privileges.
#[cfg(target_os = "macos")]
pub fn capture_own_main_thread_stack() -> Result<String, String> {
    use std::{
        io::{self, Read},
        process::{Command, Stdio},
        thread,
    };

    const MAX_CAPTURE_BYTES: usize = 64 * 1024;

    fn spawn_bounded_reader(reader: Option<impl Read + Send + 'static>, cap: usize) -> thread::JoinHandle<Vec<u8>> {
        thread::spawn(move || {
            let Some(mut reader) = reader else {
                return Vec::new();
            };
            let mut buf = Vec::new();
            let _ = reader.by_ref().take(cap as u64).read_to_end(&mut buf);
            let _ = io::copy(&mut reader, &mut io::sink());
            buf
        })
    }

    let pid = std::process::id().to_string();
    let mut child = Command::new("/usr/bin/sample")
        .args([&pid, "1", "50"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|err| format!("failed to spawn /usr/bin/sample for pid {pid}: {err}"))?;

    let stdout_handle = spawn_bounded_reader(child.stdout.take(), MAX_CAPTURE_BYTES);
    let stderr_handle = spawn_bounded_reader(child.stderr.take(), 8 * 1024);

    let deadline = Instant::now() + SAMPLE_WAIT_BUDGET;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    let _ = stdout_handle.join();
                    let _ = stderr_handle.join();
                    return Err(format!(
                        "/usr/bin/sample for pid {pid} timed out after {:?}",
                        SAMPLE_WAIT_BUDGET
                    ));
                }
                thread::sleep(Duration::from_millis(25));
            }
            Err(err) => {
                let _ = child.kill();
                let _ = child.wait();
                let _ = stdout_handle.join();
                let _ = stderr_handle.join();
                return Err(format!("wait for /usr/bin/sample failed: {err}"));
            }
        }
    };

    let stdout = String::from_utf8_lossy(&stdout_handle.join().unwrap_or_default()).into_owned();
    let stderr = String::from_utf8_lossy(&stderr_handle.join().unwrap_or_default()).into_owned();
    if !status.success() {
        let detail = stderr.trim();
        let detail = if detail.is_empty() { "no stderr" } else { detail };
        return Err(format!(
            "/usr/bin/sample exited with {status} for pid {pid}: {}",
            bound_text(detail.to_owned(), 512)
        ));
    }
    Ok(extract_main_thread_sample(&stdout))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        sync::atomic::{AtomicUsize, Ordering},
        thread,
    };

    static SNAPSHOT_TEST_GUARD: Mutex<()> = Mutex::new(());

    #[test]
    fn distinguishes_not_started_from_started_not_returned_and_posts_once() {
        let _snapshot_guard = SNAPSHOT_TEST_GUARD.lock().unwrap_or_else(|e| e.into_inner());
        record_main_window(73);
        record_sandbox_windows(&[74]);

        // Case 1: posted to queue, never started on main thread.
        let post_count_not_started = Arc::new(AtomicUsize::new(0));
        let mut parked_closure: Option<Box<dyn FnOnce(()) + Send + 'static>> = None;
        let err_not_started = run_on_main_request::<(), (), &'static str, _, _, _, _>(
            "probe.queued_never_started",
            Duration::from_millis(40),
            |closure| {
                post_count_not_started.fetch_add(1, Ordering::SeqCst);
                parked_closure = Some(closure);
                Ok(())
            },
            |()| (),
            || Ok("frame_main_blocked_in_runloop".to_owned()),
            || "  [100, +10 ms] sandbox window 74 created".to_owned(),
        )
        .expect_err("queued but unstarted work must time out");

        assert_eq!(post_count_not_started.load(Ordering::SeqCst), 1);
        assert_eq!(err_not_started.phase, RequestPhase::NotStarted);
        assert_eq!(err_not_started.began_ms, None);
        assert_eq!(err_not_started.returned_ms, None);
        assert_eq!(err_not_started.operation, "probe.queued_never_started");
        assert_eq!(err_not_started.windows.main_window, Some(73));
        assert_eq!(err_not_started.windows.sandbox_windows, vec![74]);
        let rendered_not_started = err_not_started.to_string();
        assert!(
            rendered_not_started.contains("phase: not_started"),
            "{rendered_not_started}"
        );
        assert!(rendered_not_started.contains("began=none"), "{rendered_not_started}");
        assert!(rendered_not_started.contains("returned=none"), "{rendered_not_started}");
        assert!(rendered_not_started.contains("sandbox=[74]"), "{rendered_not_started}");
        drop(parked_closure);

        // Case 2: started on main thread, blocked inside work without returning.
        let post_count_started = Arc::new(AtomicUsize::new(0));
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let worker_handle = Arc::new(Mutex::new(None));
        let worker_slot = Arc::clone(&worker_handle);
        let post_counter = Arc::clone(&post_count_started);

        let err_started = run_on_main_request::<(), (), &'static str, _, _, _, _>(
            "probe.started_and_blocked",
            Duration::from_millis(80),
            move |closure| {
                post_counter.fetch_add(1, Ordering::SeqCst);
                let handle = thread::spawn(move || closure(()));
                *worker_slot.lock().unwrap() = Some(handle);
                // Ensure the closure has entered `work` before the timeout elapses.
                entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();
                Ok(())
            },
            move |()| {
                let _ = entered_tx.send(());
                let _ = release_rx.recv_timeout(Duration::from_secs(2));
            },
            || Ok("frame_main_inside_work".to_owned()),
            || "  [200, +5 ms] sandbox window 74 visible".to_owned(),
        )
        .expect_err("started but blocked work must time out");

        let _ = release_tx.send(());
        if let Some(handle) = worker_handle.lock().unwrap().take() {
            let _ = handle.join();
        }

        assert_eq!(post_count_started.load(Ordering::SeqCst), 1);
        assert_eq!(err_started.phase, RequestPhase::StartedNotReturned);
        assert!(err_started.began_ms.is_some());
        assert!(err_started.began_ms.unwrap() >= err_started.posted_ms);
        assert_eq!(err_started.returned_ms, None);
        assert_ne!(err_started.request_id, err_not_started.request_id);
        let rendered_started = err_started.to_string();
        assert!(
            rendered_started.contains("phase: started_not_returned"),
            "{rendered_started}"
        );
        assert!(rendered_started.contains("returned=none"), "{rendered_started}");
        assert!(
            rendered_started.contains("frame_main_inside_work"),
            "{rendered_started}"
        );
    }

    #[test]
    fn diagnostic_failure_or_panic_does_not_mask_original_timeout() {
        assert_eq!(SAMPLE_WAIT_BUDGET, Duration::from_secs(20));

        let mut parked_a: Option<Box<dyn FnOnce(()) + Send + 'static>> = None;
        let err_from_err = run_on_main_request::<(), (), &'static str, _, _, _, _>(
            "probe.diag_error",
            Duration::from_millis(30),
            |closure| {
                parked_a = Some(closure);
                Ok(())
            },
            |()| (),
            || Err("task_for_pid denied".to_owned()),
            || "unavailable (trace busy)".to_owned(),
        )
        .expect_err("diagnostic Err must not mask timeout");
        assert_eq!(err_from_err.phase, RequestPhase::NotStarted);
        assert!(
            err_from_err.main_thread_stack.contains("task_for_pid denied"),
            "{}",
            err_from_err.main_thread_stack
        );
        assert_eq!(err_from_err.trace_excerpt, "unavailable (trace busy)");
        drop(parked_a);

        let mut parked_b: Option<Box<dyn FnOnce(()) + Send + 'static>> = None;
        let err_from_panic = run_on_main_request::<(), (), &'static str, _, _, _, _>(
            "probe.diag_panic",
            Duration::from_millis(30),
            |closure| {
                parked_b = Some(closure);
                Ok(())
            },
            |()| (),
            || -> Result<String, String> { panic!("boom in stack capture") },
            || -> String { panic!("boom in trace read") },
        )
        .expect_err("diagnostic panic must not mask timeout");
        assert_eq!(err_from_panic.phase, RequestPhase::NotStarted);
        assert!(
            err_from_panic.main_thread_stack.contains("panicked"),
            "{}",
            err_from_panic.main_thread_stack
        );
        assert!(
            err_from_panic.trace_excerpt.contains("panicked"),
            "{}",
            err_from_panic.trace_excerpt
        );
        drop(parked_b);
    }

    #[test]
    fn success_path_posts_once_and_skips_side_channel_diagnostics() {
        assert_eq!(MAIN_THREAD_TIMEOUT, Duration::from_secs(10));
        let post_count = Arc::new(AtomicUsize::new(0));
        let capture_count = Arc::new(AtomicUsize::new(0));
        let post_counter = Arc::clone(&post_count);
        let capture_counter = Arc::clone(&capture_count);

        let result = run_on_main_request::<(), u32, &'static str, _, _, _, _>(
            "probe.fast_success",
            Duration::from_secs(1),
            move |closure| {
                post_counter.fetch_add(1, Ordering::SeqCst);
                closure(());
                Ok(())
            },
            |()| 42,
            move || {
                capture_counter.fetch_add(1, Ordering::SeqCst);
                Ok("should not run".to_owned())
            },
            || "should not run".to_owned(),
        )
        .expect("fast work must succeed");

        assert_eq!(result, 42);
        assert_eq!(post_count.load(Ordering::SeqCst), 1);
        assert_eq!(capture_count.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn extracts_main_thread_section_from_macos_sample_output() {
        let sample = "\
Sampling process 1234 for 1 seconds
Call graph:
    20 Thread_1001   DispatchQueue_1: com.apple.main-thread  (serial)
    + 20 start  (in dyld)
    +   20 CFRunLoopRunSpecific  (in CoreFoundation)
    20 Thread_1002   DispatchQueue_2: com.apple.worker
    + 20 worker_fn
Total number in stack
";
        let extracted = extract_main_thread_sample(sample);
        assert!(extracted.contains("com.apple.main-thread"), "{extracted}");
        assert!(extracted.contains("CFRunLoopRunSpecific"), "{extracted}");
        assert!(!extracted.contains("worker_fn"), "{extracted}");
    }

    #[test]
    fn try_read_with_budget_handles_transient_and_persistent_lock_contention() {
        assert_eq!(TRACE_EXIT_RETRY_BUDGET, Duration::from_millis(250));

        // Transient contention: holder releases synchronously after the first WouldBlock.
        let mutex = Arc::new(Mutex::new("recorded trace".to_owned()));
        let (locked_tx, locked_rx) = mpsc::channel();
        let (saw_busy_tx, saw_busy_rx) = mpsc::channel();
        let holder_mutex = Arc::clone(&mutex);
        let holder = thread::spawn(move || {
            let _guard = holder_mutex.lock().unwrap();
            let _ = locked_tx.send(());
            saw_busy_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        });
        locked_rx.recv_timeout(Duration::from_secs(2)).unwrap();

        let mut saw_busy_tx = Some(saw_busy_tx);
        let got = try_read_with_budget_and_hook(
            &mutex,
            Duration::from_secs(1),
            |s| s.clone(),
            || {
                if let Some(tx) = saw_busy_tx.take() {
                    let _ = tx.send(());
                }
            },
        )
        .expect("transient lock contention should recover within budget");
        holder.join().unwrap();
        assert_eq!(got, "recorded trace");

        // Persistent contention: lock held across the entire short budget fails explicitly.
        let _held = mutex.lock().unwrap();
        let err = try_read_with_budget(&mutex, Duration::from_millis(50), |s| s.clone())
            .expect_err("persistent lock contention must fail after budget");
        assert_eq!(err, "unavailable (trace busy)");
    }
}
