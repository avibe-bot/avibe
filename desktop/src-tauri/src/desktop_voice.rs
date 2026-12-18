//! macOS Desktop native voice capture (`AVAudioEngine` + `AVAudioConverter`).
//!
//! Eliminates WKWebView CoreAudio cold-start clock freezes by capturing 16 kHz
//! mono Int16LE PCM natively on a shared serial queue and delivering pure ASCII
//! Base64 chunks only to the owning Workbench or Desktop Mini WebView.

use std::collections::{HashMap, VecDeque};
#[cfg(any(target_os = "macos", test))]
use std::sync::{Arc, Mutex};
#[cfg(target_os = "macos")]
use std::time::Duration;

use base64::Engine as _;
use serde::Serialize;
use tauri::{AppHandle, Webview};
use tokio::sync::oneshot;

#[cfg(target_os = "macos")]
use tauri::Manager;

/// Advertises macOS native desktop voice capture to trusted top-level HTTP(S)
/// Workbench and Desktop Mini documents (never `/show/*`, `tauri://`, or
/// subframes) before any page script executes.
#[cfg(target_os = "macos")]
pub const MARKER: &str =
    "if (window.self === window.top && (location.protocol === 'http:' || location.protocol === 'https:') && !location.pathname.startsWith('/show/')) Object.defineProperty(window, '__AVIBE_DESKTOP_VOICE__', { value: 1 });";

#[cfg(not(target_os = "macos"))]
pub const MARKER: &str = "";

/// The six Tauri permissions granted by `capabilities/main-desktop-voice.json`
/// and by `remote_voice_capability` for remote instances.
pub const VOICE_PERMISSIONS: [&str; 6] = [
    "allow-desktop-voice-permission",
    "allow-desktop-voice-prepare",
    "allow-desktop-voice-start",
    "allow-desktop-voice-adopt",
    "allow-desktop-voice-stop",
    "allow-desktop-voice-list-devices",
];

pub const SAMPLE_RATE: u32 = 16_000;
pub const MAX_EARLY_BUFFER_BYTES: usize = 160_000; // 5 seconds of 16 kHz mono Int16LE
pub const EARLY_WATCHDOG_MS: u64 = 3_500;
pub const LIVE_TIMEOUT_MS: u64 = 5_000;

/// Escapes URLPattern metacharacters in a URL host string (notably `:` in IPv6
/// literals such as `[2001:db8::1]`) so `urlpattern` matches the literal host
/// rather than interpreting segments as named capture groups.
fn escape_url_pattern_host(host: &str) -> String {
    let mut escaped = String::with_capacity(host.len());
    for ch in host.chars() {
        if matches!(ch, '+' | '*' | '?' | ':' | '{' | '}' | '(' | ')' | '\\') {
            escaped.push('\\');
        }
        escaped.push(ch);
    }
    escaped
}

/// Grants macOS native voice capture permissions to a single remote-instance
/// Workbench WebView for its one `http`/`https` origin only.
pub fn remote_voice_capability(label: &str, destination: &url::Url) -> Option<tauri::ipc::CapabilityBuilder> {
    if destination.scheme() != "https" && destination.scheme() != "http" {
        return None;
    }
    let host = escape_url_pattern_host(destination.host_str()?);
    let origin = match destination.port() {
        Some(port) => format!("{}://{host}:{port}/*", destination.scheme()),
        None => format!("{}://{host}/*", destination.scheme()),
    };
    let mut capability = tauri::ipc::CapabilityBuilder::new(format!("remote-desktop-voice-{label}"))
        .webview(label)
        .remote(origin)
        .local(false)
        .platform(tauri::utils::platform::Target::MacOS);
    for permission in VOICE_PERMISSIONS {
        capability = capability.permission(permission);
    }
    Some(capability)
}

/// Applies `remote_voice_capability` to a remote-instance Workbench WebView.
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
pub fn grant_remote_voice<R: tauri::Runtime>(app: &AppHandle<R>, label: &str, destination: &url::Url) {
    if let Some(capability) = remote_voice_capability(label, destination) {
        let _ = app.add_capability(capability);
    }
}

/// Validates a take identifier: 1..=64 ASCII `[A-Za-z0-9_-]` characters.
pub fn valid_take_id(take: &str) -> bool {
    !take.is_empty()
        && take.len() <= 64
        && take
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'-')
}

/// Validates a CoreAudio input device UID: 1..=256 UTF-8 bytes with no NUL or
/// control characters.
pub fn valid_device_uid(uid: &str) -> bool {
    !uid.is_empty()
        && uid.len() <= 256
        && !uid.bytes().any(|byte| byte == 0 || byte < 0x20 || byte == 0x7f)
        && !uid.chars().any(char::is_control)
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct DesktopVoicePermission {
    pub state: &'static str,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct DesktopVoiceDevice {
    pub uid: String,
    pub label: String,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct DesktopVoiceStarted {
    pub sample_rate: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub early: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub engine_ms: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub first_buffer_ms: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub buffered_bytes: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub device_fallback: Option<bool>,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct DesktopVoiceEvent {
    pub take: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pcm: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ended: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<&'static str>,
}

/// Builds a pure-ASCII top-frame CustomEvent dispatch script for a validated
/// voice event payload.
pub fn voice_event_script(event: &DesktopVoiceEvent) -> String {
    let json = serde_json::to_string(event).expect("voice event JSON");
    debug_assert!(json.is_ascii(), "voice event JSON must be pure ASCII");
    format!(
        "if (window.self === window.top) window.dispatchEvent(new CustomEvent('avibe:desktop-voice', {{ detail: {json} }}));"
    )
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct LiveMetrics {
    first_buffer_ms: u32,
    engine_ms: u32,
    device_fallback: bool,
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
#[derive(Debug)]
enum TakeMode {
    Early {
        buffered_chunks: Vec<Vec<u8>>,
        buffered_bytes: usize,
    },
    Live,
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
struct ActiveTake<H> {
    take_id: String,
    owner_label: String,
    generation: u64,
    mode: TakeMode,
    adopting: bool,
    live: Option<LiveMetrics>,
    live_waiters: Vec<oneshot::Sender<Result<LiveMetrics, String>>>,
    watchdog_cancel: Option<oneshot::Sender<()>>,
    handle: Option<H>,
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
struct DrainingTake {
    take_id: String,
    owner_label: String,
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
struct VoiceCore<H> {
    active: Option<ActiveTake<H>>,
    draining: HashMap<u64, DrainingTake>,
    outbound: VecDeque<(String, String)>,
    next_generation: u64,
    global_epoch: u64,
    webview_epochs: HashMap<String, u64>,
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
enum AdoptDecision {
    Immediate {
        metrics: LiveMetrics,
        buffered_bytes: usize,
    },
    Wait {
        generation: u64,
        rx: oneshot::Receiver<Result<LiveMetrics, String>>,
    },
}

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
type BeginTakeResult<H> = (u64, Option<H>, Option<oneshot::Receiver<Result<LiveMetrics, String>>>);

#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
impl<H> VoiceCore<H> {
    fn new() -> Self {
        Self {
            active: None,
            draining: HashMap::new(),
            outbound: VecDeque::new(),
            next_generation: 0,
            global_epoch: 0,
            webview_epochs: HashMap::new(),
        }
    }

    fn snapshot_epochs(&self, owner_label: &str) -> (u64, u64) {
        (
            self.global_epoch,
            self.webview_epochs.get(owner_label).copied().unwrap_or(0),
        )
    }

    fn enqueue_event(&mut self, owner_label: &str, event: DesktopVoiceEvent) {
        let script = voice_event_script(&event);
        self.outbound.push_back((owner_label.to_owned(), script));
    }

    fn begin_take(
        &mut self,
        owner_label: &str,
        take_id: &str,
        early: bool,
        expected_epochs: (u64, u64),
    ) -> Result<BeginTakeResult<H>, String> {
        if self.snapshot_epochs(owner_label) != expected_epochs {
            return Err("background".into());
        }
        let mut replaced_handle = None;
        if let Some(existing) = &self.active {
            let can_replace = matches!(existing.mode, TakeMode::Early { .. })
                && !existing.adopting
                && existing.owner_label == owner_label;
            if !can_replace {
                return Err("busy".into());
            }
            if let Some(mut old) = self.active.take() {
                if let Some(cancel) = old.watchdog_cancel.take() {
                    let _ = cancel.send(());
                }
                for waiter in old.live_waiters.drain(..) {
                    let _ = waiter.send(Err("gone".into()));
                }
                replaced_handle = old.handle.take();
            }
        }

        self.next_generation = self.next_generation.wrapping_add(1).max(1);
        let generation = self.next_generation;
        let mut live_waiters = Vec::new();
        let live_rx = if early {
            None
        } else {
            let (tx, rx) = oneshot::channel();
            live_waiters.push(tx);
            Some(rx)
        };
        let mode = if early {
            TakeMode::Early {
                buffered_chunks: Vec::new(),
                buffered_bytes: 0,
            }
        } else {
            TakeMode::Live
        };
        self.active = Some(ActiveTake {
            take_id: take_id.to_owned(),
            owner_label: owner_label.to_owned(),
            generation,
            mode,
            adopting: false,
            live: None,
            live_waiters,
            watchdog_cancel: None,
            handle: None,
        });
        Ok((generation, replaced_handle, live_rx))
    }

    fn attach_handle(&mut self, generation: u64, handle: H) -> Option<H> {
        if let Some(active) = self.active.as_mut().filter(|take| take.generation == generation) {
            active.handle = Some(handle);
            None
        } else {
            Some(handle)
        }
    }

    fn attach_watchdog(&mut self, generation: u64, cancel: oneshot::Sender<()>) {
        if let Some(active) = self.active.as_mut().filter(|take| take.generation == generation) {
            if matches!(active.mode, TakeMode::Early { .. }) && !active.adopting {
                active.watchdog_cancel = Some(cancel);
            } else {
                let _ = cancel.send(());
            }
        } else {
            let _ = cancel.send(());
        }
    }

    fn on_live(&mut self, generation: u64, metrics: LiveMetrics) {
        if let Some(active) = self.active.as_mut().filter(|take| take.generation == generation) {
            if active.live.is_none() {
                active.live = Some(metrics);
                for waiter in active.live_waiters.drain(..) {
                    let _ = waiter.send(Ok(metrics));
                }
            }
        }
    }

    /// Returns a handle to stop outside the lock if an early take overflowed.
    fn on_pcm(&mut self, generation: u64, bytes: &[u8]) -> Option<H> {
        if bytes.is_empty() {
            return None;
        }
        if let Some(active) = self.active.as_mut().filter(|take| take.generation == generation) {
            match &mut active.mode {
                TakeMode::Early {
                    buffered_chunks,
                    buffered_bytes,
                } => {
                    if buffered_bytes.saturating_add(bytes.len()) > MAX_EARLY_BUFFER_BYTES {
                        let mut overflowed = self.active.take().expect("checked active");
                        if let Some(cancel) = overflowed.watchdog_cancel.take() {
                            let _ = cancel.send(());
                        }
                        for waiter in overflowed.live_waiters.drain(..) {
                            let _ = waiter.send(Err("gone".into()));
                        }
                        return overflowed.handle.take();
                    }
                    buffered_chunks.push(bytes.to_vec());
                    *buffered_bytes += bytes.len();
                    return None;
                }
                TakeMode::Live => {
                    let owner = active.owner_label.clone();
                    let take = active.take_id.clone();
                    let pcm = base64::engine::general_purpose::STANDARD.encode(bytes);
                    self.enqueue_event(
                        &owner,
                        DesktopVoiceEvent {
                            take,
                            pcm: Some(pcm),
                            ended: None,
                            reason: None,
                        },
                    );
                    return None;
                }
            }
        }
        if let Some(draining) = self.draining.get(&generation) {
            let owner = draining.owner_label.clone();
            let take = draining.take_id.clone();
            let pcm = base64::engine::general_purpose::STANDARD.encode(bytes);
            self.enqueue_event(
                &owner,
                DesktopVoiceEvent {
                    take,
                    pcm: Some(pcm),
                    ended: None,
                    reason: None,
                },
            );
        }
        None
    }

    /// Returns any attached native handle so the caller drops/stops it outside
    /// the core lock.
    fn on_ended(&mut self, generation: u64, reason: Option<&'static str>) -> Option<H> {
        if let Some(active) = self.active.as_ref().filter(|take| take.generation == generation) {
            let should_emit = matches!(active.mode, TakeMode::Live) && active.live.is_some();
            let mut finished = self.active.take().expect("checked active");
            if let Some(cancel) = finished.watchdog_cancel.take() {
                let _ = cancel.send(());
            }
            let err_reason = reason.unwrap_or("failed").to_owned();
            for waiter in finished.live_waiters.drain(..) {
                let _ = waiter.send(Err(err_reason.clone()));
            }
            if should_emit {
                self.enqueue_event(
                    &finished.owner_label,
                    DesktopVoiceEvent {
                        take: finished.take_id,
                        pcm: None,
                        ended: Some(true),
                        reason,
                    },
                );
            }
            return finished.handle.take();
        }
        if let Some(draining) = self.draining.remove(&generation) {
            self.enqueue_event(
                &draining.owner_label,
                DesktopVoiceEvent {
                    take: draining.take_id,
                    pcm: None,
                    ended: Some(true),
                    reason,
                },
            );
        }
        None
    }

    fn begin_adopt(&mut self, owner_label: &str, take_id: &str) -> Result<AdoptDecision, String> {
        let Some(active) = self.active.as_mut() else {
            return Err("gone".into());
        };
        if active.take_id != take_id || active.owner_label != owner_label {
            return Err("gone".into());
        }
        if !matches!(active.mode, TakeMode::Early { .. }) {
            return Err("gone".into());
        }
        if active.adopting {
            return Err("busy".into());
        }
        // Cancel the early watchdog immediately so an active adopt wait is never aborted.
        if let Some(cancel) = active.watchdog_cancel.take() {
            let _ = cancel.send(());
        }
        if let Some(metrics) = active.live {
            let buffered_bytes = self.flush_early_to_live();
            return Ok(AdoptDecision::Immediate {
                metrics,
                buffered_bytes,
            });
        }
        active.adopting = true;
        let generation = active.generation;
        let (tx, rx) = oneshot::channel();
        active.live_waiters.push(tx);
        Ok(AdoptDecision::Wait { generation, rx })
    }

    fn finish_adopt(&mut self, generation: u64, owner_label: &str, take_id: &str) -> Result<usize, String> {
        let valid = self.active.as_ref().is_some_and(|take| {
            take.generation == generation
                && take.owner_label == owner_label
                && take.take_id == take_id
                && matches!(take.mode, TakeMode::Early { .. })
        });
        if !valid {
            return Err("gone".into());
        }
        Ok(self.flush_early_to_live())
    }

    fn flush_early_to_live(&mut self) -> usize {
        let Some(active) = self.active.as_mut() else {
            return 0;
        };
        active.adopting = false;
        let prev = std::mem::replace(&mut active.mode, TakeMode::Live);
        let owner = active.owner_label.clone();
        let take = active.take_id.clone();
        match prev {
            TakeMode::Early {
                buffered_chunks,
                buffered_bytes,
            } => {
                for chunk in buffered_chunks {
                    if chunk.is_empty() {
                        continue;
                    }
                    let pcm = base64::engine::general_purpose::STANDARD.encode(chunk);
                    self.enqueue_event(
                        &owner,
                        DesktopVoiceEvent {
                            take: take.clone(),
                            pcm: Some(pcm),
                            ended: None,
                            reason: None,
                        },
                    );
                }
                buffered_bytes
            }
            TakeMode::Live => 0,
        }
    }

    /// Stops an active take owned by `owner_label` matching `take_id`.
    /// Returns `(handle, flush_tail)`: `true` for a graceful live stop (which
    /// also moves the take into `draining` so its final flushed tail and
    /// `ended` event still reach the owning WebView), and `false` for early.
    fn stop_take(&mut self, owner_label: &str, take_id: &str) -> Option<(H, bool)> {
        let matches = self
            .active
            .as_ref()
            .is_some_and(|take| take.owner_label == owner_label && take.take_id == take_id);
        if !matches {
            return None;
        }
        let mut active = self.active.take().expect("checked active");
        if let Some(cancel) = active.watchdog_cancel.take() {
            let _ = cancel.send(());
        }
        for waiter in active.live_waiters.drain(..) {
            let _ = waiter.send(Err("gone".into()));
        }
        let handle = active.handle.take();
        let is_live = matches!(active.mode, TakeMode::Live);
        if is_live {
            if handle.is_some() {
                self.draining.insert(
                    active.generation,
                    DrainingTake {
                        take_id: active.take_id,
                        owner_label: active.owner_label,
                    },
                );
            } else if active.live.is_some() {
                self.enqueue_event(
                    &active.owner_label,
                    DesktopVoiceEvent {
                        take: active.take_id,
                        pcm: None,
                        ended: Some(true),
                        reason: None,
                    },
                );
            }
        }
        handle.map(|h| (h, is_live))
    }

    fn abort_generation(&mut self, generation: u64, err_reason: &str) -> Option<H> {
        if self.active.as_ref().is_none_or(|take| take.generation != generation) {
            return None;
        }
        let mut active = self.active.take().expect("checked active");
        if let Some(cancel) = active.watchdog_cancel.take() {
            let _ = cancel.send(());
        }
        for waiter in active.live_waiters.drain(..) {
            let _ = waiter.send(Err(err_reason.to_owned()));
        }
        active.handle.take()
    }

    fn expire_early(&mut self, generation: u64) -> Option<H> {
        let should_expire = self.active.as_ref().is_some_and(|take| {
            take.generation == generation && matches!(take.mode, TakeMode::Early { .. }) && !take.adopting
        });
        if !should_expire {
            return None;
        }
        self.abort_generation(generation, "gone")
    }

    fn stop_all(&mut self, reason: &'static str) -> Option<H> {
        self.global_epoch = self.global_epoch.wrapping_add(1);
        self.draining.clear();
        let mut active = self.active.take()?;
        if let Some(cancel) = active.watchdog_cancel.take() {
            let _ = cancel.send(());
        }
        for waiter in active.live_waiters.drain(..) {
            let _ = waiter.send(Err(reason.to_owned()));
        }
        if matches!(active.mode, TakeMode::Live) && active.live.is_some() {
            self.enqueue_event(
                &active.owner_label,
                DesktopVoiceEvent {
                    take: active.take_id,
                    pcm: None,
                    ended: Some(true),
                    reason: Some(reason),
                },
            );
        }
        active.handle.take()
    }

    fn stop_for_webview(&mut self, label: &str, reason: &'static str) -> Option<H> {
        let entry = self.webview_epochs.entry(label.to_owned()).or_insert(0);
        *entry = entry.wrapping_add(1);
        self.draining.retain(|_, draining| draining.owner_label != label);
        self.outbound.retain(|(owner, _)| owner != label);
        let owned = self.active.as_ref().is_some_and(|take| take.owner_label == label);
        if !owned {
            return None;
        }
        let mut active = self.active.take().expect("checked active");
        if let Some(cancel) = active.watchdog_cancel.take() {
            let _ = cancel.send(());
        }
        for waiter in active.live_waiters.drain(..) {
            let _ = waiter.send(Err(reason.to_owned()));
        }
        active.handle.take()
    }
}

#[cfg(target_os = "macos")]
mod macos {
    use super::*;
    use std::ffi::{c_char, c_void, CStr, CString};
    use std::ptr::NonNull;

    type PermissionCb = unsafe extern "C" fn(ctx: *mut c_void, granted: bool);
    type DeviceCb = unsafe extern "C" fn(ctx: *mut c_void, uid: *const c_char, name: *const c_char);
    type LiveCb = unsafe extern "C" fn(ctx: *mut c_void, first_buffer_ms: u32, engine_ms: u32, device_fallback: bool);
    type PcmCb = unsafe extern "C" fn(ctx: *mut c_void, bytes: *const u8, len: usize);
    type EndedCb = unsafe extern "C" fn(ctx: *mut c_void, reason: *const c_char);
    type ReleaseCb = unsafe extern "C" fn(ctx: *mut c_void);

    extern "C" {
        fn avibe_macos_voice_permission_status() -> i32;
        fn avibe_macos_voice_request_permission(ctx: *mut c_void, cb: PermissionCb);
        fn avibe_macos_voice_list_input_devices(ctx: *mut c_void, cb: DeviceCb);
        fn avibe_macos_voice_start(
            handle_out: *mut *mut c_void,
            device_uid: *const c_char,
            ctx: *mut c_void,
            on_live: LiveCb,
            on_pcm: PcmCb,
            on_ended: EndedCb,
            on_release: ReleaseCb,
        ) -> i32;
        fn avibe_macos_voice_stop(handle: *mut c_void, flush_tail: bool);
    }

    pub struct NativeHandle {
        ptr: Option<NonNull<c_void>>,
    }

    // SAFETY: `avibe_macos_voice_stop` is thread-safe and dispatches teardown
    // onto the shared serial GCD queue.
    unsafe impl Send for NativeHandle {}

    impl NativeHandle {
        pub fn stop_flushing(mut self, flush_tail: bool) {
            if let Some(ptr) = self.ptr.take() {
                // SAFETY: `ptr` was produced by `avibe_macos_voice_start` and
                // consumed at most once via `Option::take`.
                unsafe { avibe_macos_voice_stop(ptr.as_ptr(), flush_tail) };
            }
        }
    }

    impl Drop for NativeHandle {
        fn drop(&mut self) {
            if let Some(ptr) = self.ptr.take() {
                // SAFETY: balances the `CFBridgingRetain` from start if
                // `stop_flushing()` was not called explicitly.
                unsafe { avibe_macos_voice_stop(ptr.as_ptr(), false) };
            }
        }
    }

    pub struct Inner {
        pub core: Mutex<VoiceCore<NativeHandle>>,
        pub drain_lock: Mutex<()>,
    }

    impl Inner {
        pub fn new() -> Self {
            Self {
                core: Mutex::new(VoiceCore::new()),
                drain_lock: Mutex::new(()),
            }
        }

        pub fn drain_outbound(&self, app: &AppHandle) {
            let _guard = self.drain_lock.lock().expect("voice drain lock");
            loop {
                let next = self.core.lock().expect("voice core").outbound.pop_front();
                let Some((owner_label, script)) = next else {
                    break;
                };
                if let Some(webview) = app.get_webview(&owner_label) {
                    let _ = webview.eval(&script);
                }
            }
        }
    }

    struct CallbackContext {
        app: AppHandle,
        inner: Arc<Inner>,
        generation: u64,
    }

    unsafe extern "C" fn permission_cb(ctx: *mut c_void, granted: bool) {
        if ctx.is_null() {
            return;
        }
        let tx = Box::from_raw(ctx.cast::<oneshot::Sender<bool>>());
        let _ = tx.send(granted);
    }

    unsafe extern "C" fn device_cb(ctx: *mut c_void, uid: *const c_char, name: *const c_char) {
        if ctx.is_null() || uid.is_null() || name.is_null() {
            return;
        }
        let devices = &mut *ctx.cast::<Vec<DesktopVoiceDevice>>();
        if let (Ok(uid), Ok(label)) = (CStr::from_ptr(uid).to_str(), CStr::from_ptr(name).to_str()) {
            if !uid.is_empty() && !label.is_empty() {
                devices.push(DesktopVoiceDevice {
                    uid: uid.to_owned(),
                    label: label.to_owned(),
                });
            }
        }
    }

    unsafe extern "C" fn on_live_cb(ctx: *mut c_void, first_buffer_ms: u32, engine_ms: u32, device_fallback: bool) {
        if ctx.is_null() {
            return;
        }
        let state = &*ctx.cast::<CallbackContext>();
        state.inner.core.lock().expect("voice core").on_live(
            state.generation,
            LiveMetrics {
                first_buffer_ms,
                engine_ms,
                device_fallback,
            },
        );
    }

    unsafe extern "C" fn on_pcm_cb(ctx: *mut c_void, bytes: *const u8, len: usize) {
        if ctx.is_null() || bytes.is_null() || len == 0 {
            return;
        }
        let state = &*ctx.cast::<CallbackContext>();
        let slice = std::slice::from_raw_parts(bytes, len);
        let overflow_handle = state
            .inner
            .core
            .lock()
            .expect("voice core")
            .on_pcm(state.generation, slice);
        if let Some(handle) = overflow_handle {
            handle.stop_flushing(false);
        }
        state.inner.drain_outbound(&state.app);
    }

    fn map_ended_reason(raw: *const c_char) -> Option<&'static str> {
        if raw.is_null() {
            return None;
        }
        let text = unsafe { CStr::from_ptr(raw) }.to_str().ok()?;
        Some(match text {
            "route" => "route",
            "interrupted" => "interrupted",
            "background" => "background",
            "overflow" => "overflow",
            "no_device" => "no_device",
            "failed" => "failed",
            _ => "other",
        })
    }

    unsafe extern "C" fn on_ended_cb(ctx: *mut c_void, reason: *const c_char) {
        if ctx.is_null() {
            return;
        }
        let state = &*ctx.cast::<CallbackContext>();
        let mapped = map_ended_reason(reason);
        let stale_handle = state
            .inner
            .core
            .lock()
            .expect("voice core")
            .on_ended(state.generation, mapped);
        // Drop/release the Objective-C handle strictly outside the core lock.
        if let Some(handle) = stale_handle {
            handle.stop_flushing(false);
        }
        state.inner.drain_outbound(&state.app);
    }

    unsafe extern "C" fn on_release_cb(ctx: *mut c_void) {
        if ctx.is_null() {
            return;
        }
        drop(Box::from_raw(ctx.cast::<CallbackContext>()));
    }

    pub fn permission_raw() -> i32 {
        // SAFETY: side-effect-free query of TCC audio authorization status.
        unsafe { avibe_macos_voice_permission_status() }
    }

    pub fn permission_state() -> &'static str {
        match permission_raw() {
            3 => "granted",
            1 | 2 => "denied",
            _ => "undetermined",
        }
    }

    pub async fn request_permission() -> bool {
        let (tx, rx) = oneshot::channel();
        let ctx = Box::into_raw(Box::new(tx)).cast::<c_void>();
        // SAFETY: `ctx` is reclaimed exactly once inside `permission_cb`.
        unsafe { avibe_macos_voice_request_permission(ctx, permission_cb) };
        rx.await.unwrap_or(false)
    }

    pub fn list_devices() -> Vec<DesktopVoiceDevice> {
        let mut devices = Vec::new();
        let ctx = (&mut devices as *mut Vec<DesktopVoiceDevice>).cast::<c_void>();
        // SAFETY: `avibe_macos_voice_list_input_devices` invokes `device_cb`
        // synchronously before returning.
        unsafe { avibe_macos_voice_list_input_devices(ctx, device_cb) };
        devices
    }

    pub fn start_native(
        app: AppHandle,
        inner: Arc<Inner>,
        generation: u64,
        device_uid: Option<&str>,
    ) -> Result<NativeHandle, &'static str> {
        let c_uid = match device_uid {
            Some(uid) => Some(CString::new(uid).map_err(|_| "invalid_device")?),
            None => None,
        };
        let ctx = Box::into_raw(Box::new(CallbackContext { app, inner, generation })).cast::<c_void>();
        let mut raw_handle: *mut c_void = std::ptr::null_mut();
        // SAFETY: on `0`, Objective-C takes ownership of `ctx` and guarantees
        // calling `on_release_cb(ctx)` once; on non-zero, `ctx` is never used
        // and we reclaim it immediately below.
        let code = unsafe {
            avibe_macos_voice_start(
                &mut raw_handle,
                c_uid.as_ref().map_or(std::ptr::null(), |s| s.as_ptr()),
                ctx,
                on_live_cb,
                on_pcm_cb,
                on_ended_cb,
                on_release_cb,
            )
        };
        if code != 0 {
            unsafe { drop(Box::from_raw(ctx.cast::<CallbackContext>())) };
            return Err(match code {
                1 => "permission",
                _ => "failed",
            });
        }
        let Some(ptr) = NonNull::new(raw_handle) else {
            return Err("failed");
        };
        Ok(NativeHandle { ptr: Some(ptr) })
    }

    pub fn ensure_voice_caller(webview: &Webview) -> Result<(), String> {
        let app = webview.app_handle();
        if crate::app_lock::is_locked(app) {
            return Err("locked".into());
        }
        if crate::pet::is_pet_webview(webview) {
            return Ok(());
        }
        if crate::instance_client::enabled(app) {
            let Some((view, origin)) = crate::instance_client::current_workbench(app) else {
                return Err("unavailable".into());
            };
            if view.label() != webview.label() {
                return Err("unavailable".into());
            }
            let Ok(actual) = webview.url() else {
                return Err("unavailable".into());
            };
            let matches = matches!(actual.scheme(), "http" | "https")
                && actual.origin() == origin.origin()
                && actual.username().is_empty()
                && actual.password().is_none()
                && !actual.path().starts_with("/show/");
            if matches {
                return Ok(());
            }
            return Err("unavailable".into());
        }
        if crate::pet::is_workbench(webview) && webview.url().is_ok_and(|url| !url.path().starts_with("/show/")) {
            Ok(())
        } else {
            Err("unavailable".into())
        }
    }
}

/// Managed Tauri state owning the single macOS Desktop native capture session.
pub struct DesktopVoice {
    #[cfg(target_os = "macos")]
    inner: Arc<macos::Inner>,
}

impl DesktopVoice {
    pub fn new() -> Self {
        Self {
            #[cfg(target_os = "macos")]
            inner: Arc::new(macos::Inner::new()),
        }
    }
}

impl Default for DesktopVoice {
    fn default() -> Self {
        Self::new()
    }
}

/// Stops any active native capture across the whole Desktop app (used on App
/// Lock and process exit).
pub fn stop_all(app: &AppHandle, reason: &'static str) {
    #[cfg(target_os = "macos")]
    {
        if let Some(state) = app.try_state::<DesktopVoice>() {
            let handle = state.inner.core.lock().expect("voice core").stop_all(reason);
            if let Some(handle) = handle {
                handle.stop_flushing(false);
            }
            state.inner.drain_outbound(app);
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (app, reason);
    }
}

/// Stops any active native capture owned by a specific WebView (used on page
/// navigation, WebView hide/retirement, and window destruction).
pub fn stop_for_webview(app: &AppHandle, label: &str, reason: &'static str) {
    #[cfg(target_os = "macos")]
    {
        if let Some(state) = app.try_state::<DesktopVoice>() {
            let handle = state
                .inner
                .core
                .lock()
                .expect("voice core")
                .stop_for_webview(label, reason);
            if let Some(handle) = handle {
                handle.stop_flushing(false);
            }
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (app, label, reason);
    }
}

#[cfg(not(target_os = "macos"))]
const UNSUPPORTED: &str = "Desktop native voice capture is unavailable on this platform.";

#[tauri::command]
pub fn desktop_voice_permission(window: Webview) -> Result<DesktopVoicePermission, String> {
    #[cfg(target_os = "macos")]
    {
        macos::ensure_voice_caller(&window)?;
        Ok(DesktopVoicePermission {
            state: macos::permission_state(),
        })
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = window;
        Err(UNSUPPORTED.into())
    }
}

#[tauri::command]
pub fn desktop_voice_prepare(window: Webview) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        macos::ensure_voice_caller(&window)?;
        let _ = macos::permission_raw();
        Ok(())
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = window;
        Err(UNSUPPORTED.into())
    }
}

#[tauri::command]
pub fn desktop_voice_list_devices(window: Webview) -> Result<Vec<DesktopVoiceDevice>, String> {
    #[cfg(target_os = "macos")]
    {
        macos::ensure_voice_caller(&window)?;
        Ok(macos::list_devices())
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = window;
        Err(UNSUPPORTED.into())
    }
}

#[tauri::command]
pub async fn desktop_voice_start(
    window: Webview,
    take: String,
    early: Option<bool>,
    device_uid: Option<String>,
) -> Result<DesktopVoiceStarted, String> {
    #[cfg(target_os = "macos")]
    {
        macos::ensure_voice_caller(&window)?;
        if !valid_take_id(&take) {
            return Err("invalid_take".into());
        }
        if let Some(uid) = device_uid.as_deref() {
            if !valid_device_uid(uid) {
                return Err("invalid_device".into());
            }
        }
        let app = window.app_handle().clone();
        let owner_label = window.label().to_owned();
        let state = app.state::<DesktopVoice>();
        let inner = Arc::clone(&state.inner);
        let epochs = inner.core.lock().expect("voice core").snapshot_epochs(&owner_label);

        let is_early = early == Some(true);
        let status = macos::permission_raw();
        if is_early {
            if status != 3 {
                return Err("permission".into());
            }
        } else {
            match status {
                3 => {}
                1 | 2 => return Err("permission".into()),
                0 => {
                    let granted = macos::request_permission().await;
                    if !granted {
                        return Err("permission".into());
                    }
                    // Re-verify caller after the asynchronous macOS TCC dialog.
                    macos::ensure_voice_caller(&window)?;
                }
                _ => return Err("failed".into()),
            }
        }

        let (generation, replaced_handle, mut live_rx) =
            inner
                .core
                .lock()
                .expect("voice core")
                .begin_take(&owner_label, &take, is_early, epochs)?;
        if let Some(old) = replaced_handle {
            old.stop_flushing(false);
        }

        let handle = match macos::start_native(app.clone(), Arc::clone(&inner), generation, device_uid.as_deref()) {
            Ok(handle) => handle,
            Err(err) => {
                let _ = inner.core.lock().expect("voice core").abort_generation(generation, err);
                return Err(err.into());
            }
        };

        if let Some(orphan) = inner.core.lock().expect("voice core").attach_handle(generation, handle) {
            orphan.stop_flushing(false);
            if let Some(Ok(Err(reason))) = live_rx.as_mut().map(oneshot::Receiver::try_recv) {
                return Err(reason);
            }
            return Err("gone".into());
        }

        if is_early {
            let (cancel_tx, cancel_rx) = oneshot::channel();
            inner
                .core
                .lock()
                .expect("voice core")
                .attach_watchdog(generation, cancel_tx);
            let watchdog_inner = Arc::clone(&inner);
            tauri::async_runtime::spawn(async move {
                tokio::select! {
                    _ = cancel_rx => {}
                    _ = tokio::time::sleep(Duration::from_millis(EARLY_WATCHDOG_MS)) => {
                        let expired = watchdog_inner
                            .core
                            .lock()
                            .expect("voice core")
                            .expire_early(generation);
                        if let Some(handle) = expired {
                            handle.stop_flushing(false);
                        }
                    }
                }
            });
            return Ok(DesktopVoiceStarted {
                sample_rate: SAMPLE_RATE,
                early: Some(true),
                engine_ms: None,
                first_buffer_ms: None,
                buffered_bytes: None,
                device_fallback: None,
            });
        }

        let rx = live_rx.expect("direct start awaits live");
        match tokio::time::timeout(Duration::from_millis(LIVE_TIMEOUT_MS), rx).await {
            Ok(Ok(Ok(metrics))) => Ok(DesktopVoiceStarted {
                sample_rate: SAMPLE_RATE,
                early: None,
                engine_ms: Some(metrics.engine_ms),
                first_buffer_ms: Some(metrics.first_buffer_ms),
                buffered_bytes: None,
                device_fallback: Some(metrics.device_fallback),
            }),
            Ok(Ok(Err(reason))) => {
                let stale = inner
                    .core
                    .lock()
                    .expect("voice core")
                    .abort_generation(generation, &reason);
                if let Some(handle) = stale {
                    handle.stop_flushing(false);
                }
                Err(reason)
            }
            Ok(Err(_)) | Err(_) => {
                let timed_out = inner
                    .core
                    .lock()
                    .expect("voice core")
                    .abort_generation(generation, "failed");
                if let Some(handle) = timed_out {
                    handle.stop_flushing(false);
                }
                Err("failed".into())
            }
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (window, take, early, device_uid);
        Err(UNSUPPORTED.into())
    }
}

#[tauri::command]
pub async fn desktop_voice_adopt(window: Webview, take: String) -> Result<DesktopVoiceStarted, String> {
    #[cfg(target_os = "macos")]
    {
        macos::ensure_voice_caller(&window)?;
        if !valid_take_id(&take) {
            return Err("invalid_take".into());
        }
        let app = window.app_handle().clone();
        let owner_label = window.label().to_owned();
        let state = app.state::<DesktopVoice>();
        let inner = Arc::clone(&state.inner);

        let decision = inner
            .core
            .lock()
            .expect("voice core")
            .begin_adopt(&owner_label, &take)?;

        match decision {
            AdoptDecision::Immediate {
                metrics,
                buffered_bytes,
            } => {
                inner.drain_outbound(&app);
                Ok(DesktopVoiceStarted {
                    sample_rate: SAMPLE_RATE,
                    early: None,
                    engine_ms: Some(metrics.engine_ms),
                    first_buffer_ms: Some(metrics.first_buffer_ms),
                    buffered_bytes: Some(buffered_bytes),
                    device_fallback: Some(metrics.device_fallback),
                })
            }
            AdoptDecision::Wait { generation, rx } => {
                match tokio::time::timeout(Duration::from_millis(LIVE_TIMEOUT_MS), rx).await {
                    Ok(Ok(Ok(metrics))) => {
                        if let Err(err) = macos::ensure_voice_caller(&window) {
                            let handle = inner
                                .core
                                .lock()
                                .expect("voice core")
                                .abort_generation(generation, &err);
                            if let Some(handle) = handle {
                                handle.stop_flushing(false);
                            }
                            return Err(err);
                        }
                        let buffered_bytes =
                            inner
                                .core
                                .lock()
                                .expect("voice core")
                                .finish_adopt(generation, &owner_label, &take)?;
                        inner.drain_outbound(&app);
                        Ok(DesktopVoiceStarted {
                            sample_rate: SAMPLE_RATE,
                            early: None,
                            engine_ms: Some(metrics.engine_ms),
                            first_buffer_ms: Some(metrics.first_buffer_ms),
                            buffered_bytes: Some(buffered_bytes),
                            device_fallback: Some(metrics.device_fallback),
                        })
                    }
                    Ok(Ok(Err(_))) | Ok(Err(_)) | Err(_) => {
                        let stale = inner
                            .core
                            .lock()
                            .expect("voice core")
                            .abort_generation(generation, "gone");
                        if let Some(handle) = stale {
                            handle.stop_flushing(false);
                        }
                        Err("gone".into())
                    }
                }
            }
        }
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (window, take);
        Err(UNSUPPORTED.into())
    }
}

#[tauri::command]
pub fn desktop_voice_stop(window: Webview, take: String) -> Result<(), String> {
    #[cfg(target_os = "macos")]
    {
        // Stop relies on Tauri's capability ACL + valid_take_id + exact
        // (owner_label, take_id) matching so hiding behind Account/staging or
        // locking can never prevent the owning WebView from releasing the mic.
        if !valid_take_id(&take) {
            return Err("invalid_take".into());
        }
        let app = window.app_handle();
        let state = app.state::<DesktopVoice>();
        let stopped = state
            .inner
            .core
            .lock()
            .expect("voice core")
            .stop_take(window.label(), &take);
        if let Some((handle, flush_tail)) = stopped {
            handle.stop_flushing(flush_tail);
        }
        state.inner.drain_outbound(app);
        Ok(())
    }
    #[cfg(not(target_os = "macos"))]
    {
        let _ = (window, take);
        Err(UNSUPPORTED.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[derive(Clone)]
    struct FakeHandle {
        id: u64,
        stopped: Arc<Mutex<Vec<(u64, bool)>>>,
    }

    impl FakeHandle {
        fn stop_flushing(self, flush_tail: bool) {
            self.stopped.lock().unwrap().push((self.id, flush_tail));
        }
    }

    fn fake_handle(id: u64, stopped: &Arc<Mutex<Vec<(u64, bool)>>>) -> FakeHandle {
        FakeHandle {
            id,
            stopped: Arc::clone(stopped),
        }
    }

    #[test]
    fn validates_take_ids_and_device_uids() {
        assert!(valid_take_id("h1234_abc-XYZ"));
        assert!(valid_take_id(&"a".repeat(64)));
        assert!(!valid_take_id(""));
        assert!(!valid_take_id(&"a".repeat(65)));
        assert!(!valid_take_id("bad id"));
        assert!(!valid_take_id("bad'quote"));
        assert!(!valid_take_id("bad\nline"));

        assert!(valid_device_uid("BuiltInMicrophoneDevice"));
        assert!(valid_device_uid("AppleUSBAudioEngine:Mic:1234"));
        assert!(valid_device_uid("AirPods Pro’s Mic"));
        assert!(valid_device_uid(&"u".repeat(256)));
        assert!(!valid_device_uid(""));
        assert!(!valid_device_uid(&"u".repeat(257)));
        assert!(!valid_device_uid("has\0nul"));
        assert!(!valid_device_uid("has\nnewline"));
        assert!(!valid_device_uid("has\x7fdel"));
    }

    #[test]
    fn voice_event_script_is_pure_ascii_and_top_frame_only() {
        let script = voice_event_script(&DesktopVoiceEvent {
            take: "take_01".into(),
            pcm: Some(base64::engine::general_purpose::STANDARD.encode([1u8, 2, 3, 4])),
            ended: None,
            reason: None,
        });
        assert!(script.is_ascii());
        assert!(script.starts_with(
            "if (window.self === window.top) window.dispatchEvent(new CustomEvent('avibe:desktop-voice', { detail: "
        ));
        assert!(script.contains("\"take\":\"take_01\""));
        assert!(script.contains("\"pcm\":\"AQIDBA==\""));
        assert!(!script.contains("ended"));

        let ended = voice_event_script(&DesktopVoiceEvent {
            take: "take_01".into(),
            pcm: None,
            ended: Some(true),
            reason: Some("route"),
        });
        assert!(ended.is_ascii());
        assert!(ended.contains("\"ended\":true"));
        assert!(ended.contains("\"reason\":\"route\""));
    }

    #[test]
    fn epoch_change_cancels_pending_start_after_navigation_or_stop_all() {
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs_main = core.snapshot_epochs("main");
        let epochs_pet = core.snapshot_epochs("pet");
        // Navigation/reload on `main` increments only `main`'s webview epoch.
        assert!(core.stop_for_webview("main", "background").is_none());
        assert_eq!(
            core.begin_take("main", "take_stale", false, epochs_main)
                .err()
                .as_deref(),
            Some("background")
        );
        assert!(core.active.is_none());
        // `pet` is unaffected by `main`'s navigation.
        assert!(core.begin_take("pet", "take_pet", false, epochs_pet).is_ok());
        core.stop_for_webview("pet", "background");

        // `stop_all` (App Lock / exit) increments global epoch for every webview.
        let fresh_main = core.snapshot_epochs("main");
        assert!(core.stop_all("interrupted").is_none());
        assert_eq!(
            core.begin_take("main", "take_locked", false, fresh_main)
                .err()
                .as_deref(),
            Some("background")
        );
        assert!(core.active.is_none());
    }

    #[test]
    fn early_to_adopt_flushes_buffered_pcm_in_fifo_order() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs = core.snapshot_epochs("main");
        let (gen, replaced, rx) = core.begin_take("main", "take_early", true, epochs).unwrap();
        assert!(replaced.is_none());
        assert!(rx.is_none());
        assert!(core.attach_handle(gen, fake_handle(1, &stopped)).is_none());

        let (wd_tx, mut wd_rx) = oneshot::channel();
        core.attach_watchdog(gen, wd_tx);

        // First buffer arrives and buffers two chunks before adopt.
        let metrics = LiveMetrics {
            first_buffer_ms: 42,
            engine_ms: 18,
            device_fallback: false,
        };
        core.on_live(gen, metrics);
        assert!(core.on_pcm(gen, &[1, 0, 2, 0]).is_none());
        assert!(core.on_pcm(gen, &[3, 0, 4, 0]).is_none());
        assert!(core.outbound.is_empty(), "early chunks must not emit before adopt");

        let decision = core.begin_adopt("main", "take_early").unwrap();
        // Watchdog must be cancelled upon adopt.
        assert!(wd_rx.try_recv().is_ok());
        match decision {
            AdoptDecision::Immediate {
                metrics: got,
                buffered_bytes,
            } => {
                assert_eq!(got, metrics);
                assert_eq!(buffered_bytes, 8);
            }
            AdoptDecision::Wait { .. } => panic!("already live should adopt immediately"),
        }

        // Subsequent live chunk follows buffered chunks in FIFO order.
        assert!(core.on_pcm(gen, &[5, 0, 6, 0]).is_none());
        assert_eq!(core.outbound.len(), 3);
        let scripts: Vec<String> = core
            .outbound
            .drain(..)
            .map(|(owner, s)| {
                assert_eq!(owner, "main");
                s
            })
            .collect();
        assert!(scripts[0].contains(&base64::engine::general_purpose::STANDARD.encode([1u8, 0, 2, 0])));
        assert!(scripts[1].contains(&base64::engine::general_purpose::STANDARD.encode([3u8, 0, 4, 0])));
        assert!(scripts[2].contains(&base64::engine::general_purpose::STANDARD.encode([5u8, 0, 6, 0])));
    }

    #[test]
    fn begin_adopt_before_attach_watchdog_cancels_watchdog_and_blocks_expiry() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs = core.snapshot_epochs("main");
        let (gen, _, _) = core.begin_take("main", "take_race", true, epochs).unwrap();
        assert!(core.attach_handle(gen, fake_handle(5, &stopped)).is_none());

        // Adopt starts BEFORE attach_watchdog runs and before live arrives.
        let decision = core.begin_adopt("main", "take_race").unwrap();
        assert!(matches!(decision, AdoptDecision::Wait { .. }));
        // A second concurrent adopt is rejected as busy.
        assert_eq!(core.begin_adopt("main", "take_race").err().as_deref(), Some("busy"));

        // Watchdog attached afterwards is immediately cancelled, and expire_early is a no-op.
        let (wd_tx, mut wd_rx) = oneshot::channel();
        core.attach_watchdog(gen, wd_tx);
        assert!(wd_rx.try_recv().is_ok());
        assert!(core.expire_early(gen).is_none());
        assert!(core.active.is_some());
    }

    #[test]
    fn on_ended_before_on_live_emits_no_dom_event_and_returns_handle_for_outside_drop() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs = core.snapshot_epochs("main");
        let (gen, _, rx) = core.begin_take("main", "take_fail", false, epochs).unwrap();
        let mut rx = rx.unwrap();
        assert!(core.attach_handle(gen, fake_handle(9, &stopped)).is_none());

        // Failure occurs before first buffer (`on_live` never fired).
        let handle = core.on_ended(gen, Some("no_device")).expect("returns handle");
        assert!(core.outbound.is_empty(), "must not emit ended DOM event before live");
        assert_eq!(rx.try_recv().unwrap(), Err("no_device".into()));
        // Handle released outside core lock.
        handle.stop_flushing(false);
        assert_eq!(*stopped.lock().unwrap(), vec![(9, false)]);
    }

    #[test]
    fn early_buffer_overflow_auto_stops_engine_and_rejects_adopt() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs = core.snapshot_epochs("main");
        let (gen, _, _) = core.begin_take("main", "take_over", true, epochs).unwrap();
        assert!(core.attach_handle(gen, fake_handle(7, &stopped)).is_none());

        let chunk = vec![0x11u8; MAX_EARLY_BUFFER_BYTES];
        assert!(core.on_pcm(gen, &chunk).is_none());
        // One more byte exceeds MAX_EARLY_BUFFER_BYTES and stops the engine.
        let overflow_handle = core.on_pcm(gen, &[0x22, 0x33]).expect("overflow returns handle");
        overflow_handle.stop_flushing(false);
        assert_eq!(*stopped.lock().unwrap(), vec![(7, false)]);
        assert_eq!(core.begin_adopt("main", "take_over").err().as_deref(), Some("gone"));
    }

    #[test]
    fn early_stop_before_adopt_tears_down_silently_without_tail_flush() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs = core.snapshot_epochs("main");
        let (gen, _, _) = core.begin_take("main", "take_short", true, epochs).unwrap();
        assert!(core.attach_handle(gen, fake_handle(2, &stopped)).is_none());
        assert!(core.on_pcm(gen, &[1, 2, 3, 4]).is_none());

        let (handle, flush_tail) = core.stop_take("main", "take_short").expect("stop returns handle");
        assert!(!flush_tail);
        handle.stop_flushing(flush_tail);
        assert_eq!(*stopped.lock().unwrap(), vec![(2, false)]);
        assert!(core.outbound.is_empty(), "unadopted early stop emits no page event");
        assert_eq!(core.begin_adopt("main", "take_short").err().as_deref(), Some("gone"));
    }

    #[test]
    fn adopt_rejects_missing_or_wrong_owner_and_live_rejects_busy() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        assert_eq!(core.begin_adopt("main", "missing").err().as_deref(), Some("gone"));

        let epochs_main = core.snapshot_epochs("main");
        let epochs_pet = core.snapshot_epochs("pet");
        let (gen, _, _) = core.begin_take("main", "take_a", true, epochs_main).unwrap();
        assert!(core.attach_handle(gen, fake_handle(10, &stopped)).is_none());
        // Different owner cannot adopt or replace early take.
        assert_eq!(core.begin_adopt("pet", "take_a").err().as_deref(), Some("gone"));
        assert_eq!(
            core.begin_take("pet", "take_b", false, epochs_pet).err().as_deref(),
            Some("busy")
        );

        // Same owner CAN replace an unadopted early take cleanly.
        let (gen2, replaced, _rx) = core.begin_take("main", "take_b", false, epochs_main).unwrap();
        replaced.expect("old early handle").stop_flushing(false);
        assert_eq!(*stopped.lock().unwrap(), vec![(10, false)]);
        assert!(core.attach_handle(gen2, fake_handle(11, &stopped)).is_none());

        // While a live take is active, even the same owner gets `busy`.
        assert_eq!(
            core.begin_take("main", "take_c", false, epochs_main).err().as_deref(),
            Some("busy")
        );
        assert_eq!(
            core.begin_take("main", "take_c", true, epochs_main).err().as_deref(),
            Some("busy")
        );
    }

    #[test]
    fn stop_all_and_stop_for_webview_teardown_cleanly() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs_main = core.snapshot_epochs("main");
        let (gen1, _, _) = core.begin_take("main", "take_live", false, epochs_main).unwrap();
        assert!(core.attach_handle(gen1, fake_handle(21, &stopped)).is_none());
        core.on_live(
            gen1,
            LiveMetrics {
                first_buffer_ms: 10,
                engine_ms: 5,
                device_fallback: false,
            },
        );
        core.stop_all("interrupted")
            .expect("stop_all returns handle")
            .stop_flushing(false);
        assert_eq!(*stopped.lock().unwrap(), vec![(21, false)]);
        assert_eq!(core.outbound.len(), 1);
        assert!(core.outbound[0].1.contains("\"reason\":\"interrupted\""));
        core.outbound.clear();

        let epochs_pet = core.snapshot_epochs("pet");
        let (gen2, _, _) = core.begin_take("pet", "take_pet", false, epochs_pet).unwrap();
        assert!(core.attach_handle(gen2, fake_handle(22, &stopped)).is_none());
        // Stopping another webview does not disturb pet's take.
        assert!(core.stop_for_webview("main", "background").is_none());
        // Stopping pet tears down its take.
        core.stop_for_webview("pet", "background")
            .expect("stop_for_webview returns handle")
            .stop_flushing(false);
        assert_eq!(*stopped.lock().unwrap(), vec![(21, false), (22, false)]);
    }

    #[test]
    fn live_stop_drains_tail_and_ended_while_allowing_next_take() {
        let stopped = Arc::new(Mutex::new(Vec::new()));
        let mut core = VoiceCore::<FakeHandle>::new();

        let epochs = core.snapshot_epochs("main");
        let (gen1, _, _) = core.begin_take("main", "take_1", false, epochs).unwrap();
        assert!(core.attach_handle(gen1, fake_handle(31, &stopped)).is_none());
        let (handle1, flush_tail) = core.stop_take("main", "take_1").expect("stop handle");
        assert!(flush_tail);
        handle1.stop_flushing(flush_tail);
        assert_eq!(*stopped.lock().unwrap(), vec![(31, true)]);

        // A new take can start immediately while take_1 drains its tail.
        let (gen2, _, _) = core.begin_take("main", "take_2", false, epochs).unwrap();
        assert!(core.attach_handle(gen2, fake_handle(32, &stopped)).is_none());

        // Tail PCM and ended from take_1 still deliver cleanly.
        assert!(core.on_pcm(gen1, &[9, 9]).is_none());
        assert!(core.on_ended(gen1, None).is_none());
        assert_eq!(core.outbound.len(), 2);
        assert!(core.outbound[0].1.contains("\"take\":\"take_1\""));
        assert!(core.outbound[0].1.contains("\"pcm\":"));
        assert!(core.outbound[1].1.contains("\"take\":\"take_1\""));
        assert!(core.outbound[1].1.contains("\"ended\":true"));
        assert!(core.active.as_ref().is_some_and(|t| t.take_id == "take_2"));
    }

    #[test]
    fn remote_voice_capability_is_strictly_scoped_including_ipv6_hosts() {
        let count = AtomicUsize::new(0);
        let built = |raw: &str| {
            let label = format!("main-runtime-{}", count.fetch_add(1, Ordering::Relaxed));
            remote_voice_capability(&label, &raw.parse().unwrap()).map(|c| {
                match tauri::ipc::RuntimeCapability::build(c) {
                    tauri::utils::acl::capability::CapabilityFile::Capability(cap) => {
                        serde_json::to_value(cap).unwrap()
                    }
                    _ => panic!("expected one capability"),
                }
            })
        };
        let https = built("https://studio.avibe.bot/chat/1?x=2").unwrap();
        assert_eq!(
            https["remote"]["urls"],
            serde_json::json!(["https://studio.avibe.bot/*"])
        );
        assert_eq!(https["local"], false);
        assert_eq!(https["platforms"], serde_json::json!(["macOS"]));
        assert_eq!(https["permissions"], serde_json::json!(VOICE_PERMISSIONS));
        assert!(built("tauri://localhost/").is_none());
        assert!(built("file:///tmp/index.html").is_none());

        // IPv6 hosts escape colons so RemoteUrlPattern parses without panic and
        // matches only the exact literal IPv6 host (never wildcard groups).
        for (raw, expected_pattern, allowed, rejected) in [
            (
                "https://[2001:db8::1]:8443/chat",
                "https://[2001\\:db8\\:\\:1]:8443/*",
                "https://[2001:db8::1]:8443/session/1",
                "https://[2001:db8::2]:8443/session/1",
            ),
            (
                "http://[::1]:5123/",
                "http://[\\:\\:1]:5123/*",
                "http://[::1]:5123/chat",
                "http://[::2]:5123/chat",
            ),
            (
                "https://[2001:db8:cafe:babe:face:dead:beef:aaaa]/",
                "https://[2001\\:db8\\:cafe\\:babe\\:face\\:dead\\:beef\\:aaaa]/*",
                "https://[2001:db8:cafe:babe:face:dead:beef:aaaa]/chat",
                "https://[2001:db8:0000:1111:2222:3333:4444:5555]/chat",
            ),
        ] {
            let cap = built(raw).unwrap();
            let pattern_str = cap["remote"]["urls"][0].as_str().unwrap();
            assert_eq!(pattern_str, expected_pattern);
            let parsed: tauri::utils::acl::RemoteUrlPattern = pattern_str.parse().unwrap();
            assert!(parsed.test(&url::Url::parse(allowed).unwrap()), "{allowed}");
            assert!(!parsed.test(&url::Url::parse(rejected).unwrap()), "{rejected}");
        }
    }
}
