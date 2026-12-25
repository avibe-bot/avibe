//! macOS notifications through `UNUserNotificationCenter`: the one owner of
//! authorization, posting, withdrawal, and what the user does with a
//! notification (open its subject, or answer an Agent's question). The
//! deprecated `NSUserNotificationCenter` is no longer used, so every post and
//! every response goes through this center and its delegate.
//!
//! An executable outside an app bundle (a development build) has no
//! notification identity; [`available`] is false there and callers keep the
//! plugin path.
use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::ptr::NonNull;
use std::sync::{Arc, Mutex, OnceLock};

use avibe_runtime_host::notifications::{
    AnswerRequest, NotificationDecision, NotificationDecisionLog, NotificationObservation, NotificationReceipt,
    NotificationRegistry, NotificationSnapshot, MAX_ANSWER_OPTIONS,
};
use block2::RcBlock;
use objc2::rc::Retained;
use objc2::runtime::{Bool, ProtocolObject};
use objc2::{define_class, msg_send, sel, AnyThread, DefinedClass};
use objc2_foundation::{NSArray, NSBundle, NSDictionary, NSError, NSObject, NSObjectProtocol, NSSet, NSString};
use objc2_user_notifications::{
    UNAuthorizationOptions, UNAuthorizationStatus, UNMutableNotificationContent, UNNotification, UNNotificationAction,
    UNNotificationActionOptions, UNNotificationCategory, UNNotificationCategoryOptions,
    UNNotificationDefaultActionIdentifier, UNNotificationPresentationOptions, UNNotificationRequest,
    UNNotificationResponse, UNNotificationSettings, UNTextInputNotificationAction, UNUserNotificationCenter,
    UNUserNotificationCenterDelegate,
};
use serde::{Deserialize, Serialize};
use tauri::plugin::{Builder, TauriPlugin};
use tauri::{AppHandle, RunEvent};

use super::inspection::DeliveredNotification;
use super::{AnswerCatalog, NotificationCopy};

/// The `userInfo` key holding the `avibe://` link a click opens.
const OPENS_KEY: &str = "avibe_opens";
/// The `userInfo` key holding the question an answer action answers.
const QUESTION_KEY: &str = "avibe_question";
/// The `userInfo` key naming a shell action on click (e.g. triggering Keychain unlock).
const ACTION_KEY: &str = "avibe_action";
pub(super) const ACTION_UNLOCK_REMOTE_ACCESS: &str = "unlock_remote_access";
const CHOICE_ACTION: &str = "avibe.choice.";
const REPLY_ACTION: &str = "avibe.reply";
/// Categories are registered as one set; only the recent option sets stay.
const MAX_CATEGORIES: usize = 32;
/// macOS cuts a long action title off; keep the start of it.
const ACTION_TITLE_CHARS: usize = 40;

/// Whether this process has a bundle identity the notification center accepts.
pub(super) fn available() -> bool {
    NSBundle::mainBundle().bundleIdentifier().is_some()
}

fn center() -> Retained<UNUserNotificationCenter> {
    UNUserNotificationCenter::currentNotificationCenter()
}

/// The exact delivery key of one receipt; a newer post never replaces an older one.
pub(super) fn identifier(receipt: &NotificationReceipt) -> String {
    format!("avibe:{}:{}", receipt.session_id().unwrap_or_default(), receipt.key())
}

/// What the center's answer to "may Avibe post?" means for one post.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Permission {
    Granted,
    Refused,
    Ask,
}

fn permission(status: UNAuthorizationStatus) -> Permission {
    match status {
        UNAuthorizationStatus::NotDetermined => Permission::Ask,
        UNAuthorizationStatus::Authorized | UNAuthorizationStatus::Provisional | UNAuthorizationStatus::Ephemeral => {
            Permission::Granted
        }
        _ => Permission::Refused,
    }
}

/// Runs `then` with whether a post may be made, asking macOS once when the user
/// has not decided yet. The question is asked in context: by the first post.
fn authorized(then: impl Fn(bool) + 'static) {
    let then = Arc::new(then);
    let settings = RcBlock::new(move |settings: NonNull<UNNotificationSettings>| {
        // SAFETY: the center passes a valid settings object for the call.
        let status = unsafe { settings.as_ref() }.authorizationStatus();
        match permission(status) {
            Permission::Granted => then(true),
            Permission::Refused => then(false),
            Permission::Ask => {
                let then = then.clone();
                let answer = RcBlock::new(move |granted: Bool, _error: *mut NSError| then(granted.as_bool()));
                center().requestAuthorizationWithOptions_completionHandler(
                    UNAuthorizationOptions::Alert | UNAuthorizationOptions::Sound,
                    &answer,
                );
            }
        }
    });
    center().getNotificationSettingsWithCompletionHandler(&settings);
}

fn authorization_label(status: UNAuthorizationStatus) -> &'static str {
    match status {
        UNAuthorizationStatus::NotDetermined => "not_determined",
        status if permission(status) == Permission::Granted => "authorized",
        _ => "denied",
    }
}

/// What macOS currently allows, read without asking.
pub(super) async fn authorization() -> &'static str {
    if !available() {
        return "unavailable";
    }
    let (sender, receiver) = tokio::sync::oneshot::channel();
    {
        let sender = Mutex::new(Some(sender));
        let settings = RcBlock::new(move |settings: NonNull<UNNotificationSettings>| {
            // SAFETY: the center passes a valid settings object for the call.
            let status = unsafe { settings.as_ref() }.authorizationStatus();
            if let Some(sender) = sender.lock().expect("authorization reply").take() {
                let _ = sender.send(authorization_label(status));
            }
        });
        center().getNotificationSettingsWithCompletionHandler(&settings);
    }
    receiver.await.unwrap_or("unavailable")
}

pub(super) async fn delivered_notifications(limit: usize) -> Vec<DeliveredNotification> {
    let (sender, receiver) = tokio::sync::oneshot::channel();
    {
        let sender = Mutex::new(Some(sender));
        let delivered = RcBlock::new(move |shown: NonNull<NSArray<UNNotification>>| {
            // SAFETY: the center passes a valid array for the call.
            let mut rows = unsafe { shown.as_ref() }
                .iter()
                .map(|notification| {
                    let request = notification.request();
                    let content = request.content();
                    let seconds = notification.date().timeIntervalSince1970();
                    let delivered_at = chrono::DateTime::from_timestamp_millis((seconds * 1_000.0) as i64)
                        .map(|moment| moment.to_rfc3339_opts(chrono::SecondsFormat::Millis, true))
                        .unwrap_or_else(|| "unknown".to_owned());
                    (
                        seconds,
                        DeliveredNotification {
                            identifier: request.identifier().to_string(),
                            delivered_at,
                            title: content.title().to_string(),
                            subtitle: content.subtitle().to_string(),
                            category_identifier: content.categoryIdentifier().to_string(),
                            thread_identifier: content.threadIdentifier().to_string(),
                        },
                    )
                })
                .collect::<Vec<_>>();
            rows.sort_by(|left, right| right.0.total_cmp(&left.0));
            rows.truncate(limit);
            if let Some(sender) = sender.lock().expect("delivered notifications reply").take() {
                let _ = sender.send(rows.into_iter().map(|(_, row)| row).collect());
            }
        });
        center().getDeliveredNotificationsWithCompletionHandler(&delivered);
    }
    receiver.await.unwrap_or_default()
}

/// Avibe's own page in System Settings › Notifications.
pub(super) fn settings_url(identifier: &str) -> String {
    format!("x-apple.systempreferences:com.apple.Notifications-Settings.extension?id={identifier}")
}

/// What an answer from a notification needs to reach the Runtime: the
/// question and the options it offered with their revision. It is answered
/// only through the local Workbench, and the Runtime refuses a question it
/// does not hold, so a retained notification stays answerable after a relaunch.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Question {
    pub session_id: String,
    pub message_id: String,
    pub revision: String,
    pub options: Vec<String>,
    pub source: Option<String>,
}

/// What one post carries besides its words.
#[derive(Clone, Default)]
struct Extra {
    thread: Option<String>,
    opens: Option<String>,
    category: Option<String>,
    question: Option<String>,
    action: Option<String>,
}

fn content(copy: &NotificationCopy, extra: &Extra) -> Retained<UNMutableNotificationContent> {
    let content = UNMutableNotificationContent::new();
    content.setTitle(&NSString::from_str(&copy.title));
    if let Some(subtitle) = &copy.subtitle {
        content.setSubtitle(&NSString::from_str(subtitle));
    }
    content.setBody(&NSString::from_str(&copy.body));
    if let Some(thread) = &extra.thread {
        content.setThreadIdentifier(&NSString::from_str(thread));
    }
    if let Some(category) = &extra.category {
        content.setCategoryIdentifier(&NSString::from_str(category));
    }
    let entries = [
        (OPENS_KEY, &extra.opens),
        (QUESTION_KEY, &extra.question),
        (ACTION_KEY, &extra.action),
    ]
        .into_iter()
        .filter_map(|(key, value)| {
            value
                .as_ref()
                .map(|value| (NSString::from_str(key), NSString::from_str(value)))
        })
        .collect::<Vec<_>>();
    if !entries.is_empty() {
        let keys = entries.iter().map(|(key, _)| &**key).collect::<Vec<_>>();
        let values = entries.iter().map(|(_, value)| &**value).collect::<Vec<_>>();
        let info: Retained<NSDictionary<NSString, NSString>> = NSDictionary::from_slices(&keys, &values);
        // SAFETY: a string-to-string dictionary is a valid property list for `userInfo`.
        unsafe {
            let info: Retained<NSDictionary> = Retained::cast_unchecked(info);
            content.setUserInfo(&info);
        }
    }
    content
}

/// What a post waits on while macOS decides: whether it is still wanted once
/// permission is known (the first post may wait on the user's answer), and
/// what to do when it was posted or was not.
struct Outcome {
    still_wanted: Box<dyn Fn() -> bool + Send + Sync>,
    posted: Box<dyn Fn() + Send + Sync>,
    refused: Box<dyn Fn(PostFailure) + Send + Sync>,
}

#[derive(Clone, Copy)]
enum PostFailure {
    PermissionDenied,
    NoLongerWanted,
    SubmissionFailed,
}

impl PostFailure {
    fn reason(self) -> &'static str {
        match self {
            Self::PermissionDenied => "system_permission_denied",
            Self::NoLongerWanted => "delivery_stopped",
            Self::SubmissionFailed => "system_submission_failed",
        }
    }
}

/// Posts one notification once macOS allows it and it is still wanted. The
/// legacy center posted silently; so does this.
fn post(identifier: String, copy: NotificationCopy, extra: Extra, outcome: Outcome) {
    #[cfg(feature = "app-lock-e2e")]
    if TEST_NOTICES.with_borrow_mut(|sink| {
        let Some(sink) = sink else { return false };
        let content = content(&copy, &extra);
        sink.push(serde_json::json!({
            "title": content.title().to_string(),
            "body": content.body().to_string(),
            "opens": extra.opens,
        }));
        true
    }) {
        (outcome.posted)();
        return;
    }
    let outcome = Arc::new(outcome);
    authorized(move |granted| {
        if !granted {
            (outcome.refused)(PostFailure::PermissionDenied);
            return;
        }
        if !(outcome.still_wanted)() {
            (outcome.refused)(PostFailure::NoLongerWanted);
            return;
        }
        let request = UNNotificationRequest::requestWithIdentifier_content_trigger(
            &NSString::from_str(&identifier),
            &content(&copy, &extra),
            None,
        );
        let outcome = outcome.clone();
        let added = RcBlock::new(move |error: *mut NSError| {
            if error.is_null() {
                (outcome.posted)();
            } else {
                eprintln!("The desktop notification could not be submitted to the operating system.");
                (outcome.refused)(PostFailure::SubmissionFailed);
            }
        });
        if extra.category.is_none() {
            center().addNotificationRequest_withCompletionHandler(&request, Some(&added));
            return;
        }
        // Categories are set asynchronously. A post that names one waits for
        // the center to read the set back, so its buttons are there: on the
        // real-package probe, a post made right after the set showed no Options.
        let registered = RcBlock::new(move |_categories: NonNull<NSSet<UNNotificationCategory>>| {
            center().addNotificationRequest_withCompletionHandler(&request, Some(&added));
        });
        center().getNotificationCategoriesWithCompletionHandler(&registered);
    });
}

/// A receipt's outcome: posted marks it, anything else forgets it. Marking
/// it only once macOS accepted the post keeps the delivery grace honest.
fn tracked(
    receipt: &Arc<NotificationReceipt>,
    tracking: (Arc<Mutex<NotificationRegistry>>, NotificationDecisionLog),
    still_wanted: Box<dyn Fn() -> bool + Send + Sync>,
) -> Outcome {
    let (registry, decision_log) = tracking;
    let (posted, id) = (receipt.clone(), receipt.id());
    let failed = receipt.clone();
    let posted_log = decision_log.clone();
    Outcome {
        still_wanted,
        posted: Box::new(move || {
            posted.posted();
            if let Some(observation) = posted.observation() {
                posted_log.record(observation, NotificationDecision::Delivered, "system_accepted");
            }
        }),
        refused: Box::new(move |failure| {
            if let Some(observation) = failed.observation() {
                let (decision, reason) = if matches!(failure, PostFailure::NoLongerWanted) && failed.superseded() {
                    (NotificationDecision::Coalesced, "answer_notification")
                } else if matches!(failure, PostFailure::NoLongerWanted) && failed.retired() {
                    (NotificationDecision::Suppressed, "already_read")
                } else {
                    (NotificationDecision::Suppressed, failure.reason())
                };
                decision_log.record(observation, decision, reason);
            }
            registry.lock().expect("notification registry lock").forget(id);
        }),
    }
}

/// Posts a receipt's notification under its exact delivery key.
pub(super) fn show(
    receipt: &Arc<NotificationReceipt>,
    copy: NotificationCopy,
    tracking: (Arc<Mutex<NotificationRegistry>>, NotificationDecisionLog),
    still_wanted: Box<dyn Fn() -> bool + Send + Sync>,
) {
    let extra = Extra {
        thread: receipt.session_id().map(str::to_owned),
        opens: receipt.opens(),
        ..Extra::default()
    };
    post(
        identifier(receipt),
        copy,
        extra,
        tracked(receipt, tracking, still_wanted),
    );
}

fn action_title(option: &str) -> String {
    if option.chars().count() <= ACTION_TITLE_CHARS {
        return option.to_owned();
    }
    let mut title = option.chars().take(ACTION_TITLE_CHARS - 1).collect::<String>();
    title.truncate(title.trim_end().len());
    title.push('…');
    title
}

/// One category per distinct option set and wording: its option buttons, then the reply field.
fn category_identifier(options: &[String], labels: &AnswerCatalog) -> String {
    use sha2::{Digest, Sha256};

    let mut digest = Sha256::new();
    for part in options.iter().chain([&labels.reply, &labels.send, &labels.placeholder]) {
        digest.update((part.len() as u64).to_be_bytes());
        digest.update(part.as_bytes());
    }
    let hash = digest.finalize();
    let short = hash[..12].iter().map(|byte| format!("{byte:02x}")).collect::<String>();
    format!("avibe.answer.{short}")
}

thread_local! {
    // Registered on the main thread only, as one set.
    static CATEGORIES: RefCell<Vec<(String, Retained<UNNotificationCategory>)>> = const { RefCell::new(Vec::new()) };
}

fn register_category(options: &[String], labels: &AnswerCatalog) -> String {
    let identifier = category_identifier(options, labels);
    CATEGORIES.with(|categories| {
        let mut categories = categories.borrow_mut();
        if let Some(index) = categories.iter().position(|(known, _)| *known == identifier) {
            let entry = categories.remove(index);
            categories.push(entry);
            return;
        }
        let mut actions = options
            .iter()
            .enumerate()
            .map(|(index, option)| {
                UNNotificationAction::actionWithIdentifier_title_options(
                    &NSString::from_str(&format!("{CHOICE_ACTION}{index}")),
                    &NSString::from_str(&action_title(option)),
                    UNNotificationActionOptions::empty(),
                )
            })
            .collect::<Vec<_>>();
        actions.push(Retained::into_super(
            UNTextInputNotificationAction::actionWithIdentifier_title_options_textInputButtonTitle_textInputPlaceholder(
                &NSString::from_str(REPLY_ACTION),
                &NSString::from_str(&labels.reply),
                UNNotificationActionOptions::empty(),
                &NSString::from_str(&labels.send),
                &NSString::from_str(&labels.placeholder),
            ),
        ));
        let category = UNNotificationCategory::categoryWithIdentifier_actions_intentIdentifiers_options(
            &NSString::from_str(&identifier),
            &NSArray::from_retained_slice(&actions),
            &NSArray::from_retained_slice(&[]),
            UNNotificationCategoryOptions::empty(),
        );
        categories.push((identifier.clone(), category));
        while categories.len() > MAX_CATEGORIES {
            categories.remove(0);
        }
        let set = categories
            .iter()
            .map(|(_, category)| category.clone())
            .collect::<Vec<_>>();
        center().setNotificationCategories(&NSSet::from_retained_slice(&set));
    });
    identifier
}

/// Posts an Agent's question: the first options as buttons and a reply
/// field when the Runtime gave the option set a revision. Without one (an
/// older Runtime) it is an ordinary notification that opens the Session.
pub(super) fn show_question(
    receipt: &Arc<NotificationReceipt>,
    copy: NotificationCopy,
    request: &AnswerRequest,
    source: Option<String>,
    labels: &AnswerCatalog,
    tracking: (Arc<Mutex<NotificationRegistry>>, NotificationDecisionLog),
    still_wanted: Box<dyn Fn() -> bool + Send + Sync>,
) {
    let mut extra = Extra {
        thread: Some(request.session_id.clone()),
        opens: receipt.opens(),
        ..Extra::default()
    };
    if let Some(revision) = &request.revision {
        let shown = request
            .options
            .iter()
            .take(MAX_ANSWER_OPTIONS)
            .cloned()
            .collect::<Vec<_>>();
        extra.category = Some(register_category(&shown, labels));
        let question = Question {
            session_id: request.session_id.clone(),
            message_id: request.message_id.clone(),
            revision: revision.clone(),
            options: shown,
            source,
        };
        extra.question = serde_json::to_string(&question).ok();
    }
    post(
        identifier(receipt),
        copy,
        extra,
        tracked(receipt, tracking, still_wanted),
    );
}

/// Posts a one-off notice that no unread reconciliation tracks; a click opens `opens`.
pub(super) fn notice(
    copy: NotificationCopy,
    opens: Option<String>,
    decision_log: NotificationDecisionLog,
    observation: Arc<NotificationObservation>,
) {
    // Unique across launches, so a notice never replaces an earlier one still shown.
    static NEXT: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let started = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|elapsed| elapsed.as_nanos())
        .unwrap_or_default();
    let sequence = NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let extra = Extra {
        opens,
        ..Extra::default()
    };
    post(
        format!("avibe:notice:{started}:{sequence}"),
        copy,
        extra,
        Outcome {
            still_wanted: Box::new(|| true),
            posted: Box::new({
                let decision_log = decision_log.clone();
                let observation = observation.clone();
                move || {
                    decision_log.record(&observation, NotificationDecision::Delivered, "system_accepted");
                }
            }),
            refused: Box::new(move |failure| {
                decision_log.record(&observation, NotificationDecision::Suppressed, failure.reason());
            }),
        },
    );
}

#[derive(Default)]
struct RemovableNoticeState {
    next: u64,
    active: HashMap<String, u64>,
}

#[derive(Default)]
struct RemovableNoticeGenerations(Mutex<RemovableNoticeState>);

impl RemovableNoticeGenerations {
    fn register(&self, identifier: &str) -> u64 {
        let mut state = self.0.lock().expect("removable notice generation lock");
        state.next += 1;
        let generation = state.next;
        state.active.insert(identifier.to_owned(), generation);
        generation
    }

    fn is_active(&self, identifier: &str, generation: u64) -> bool {
        let state = self.0.lock().expect("removable notice generation lock");
        state.active.get(identifier) == Some(&generation)
    }

    fn withdraw(&self, identifier: &str) {
        let mut state = self.0.lock().expect("removable notice generation lock");
        state.active.remove(identifier);
    }
}

fn removable_generations() -> &'static RemovableNoticeGenerations {
    static GENERATIONS: OnceLock<RemovableNoticeGenerations> = OnceLock::new();
    GENERATIONS.get_or_init(RemovableNoticeGenerations::default)
}

/// Posts a shell notice under an explicit identifier so recovery can withdraw
/// it cleanly, even across Desktop relaunches or while the initial macOS
/// permission prompt is still open. Calls `on_refused` if macOS refuses
/// submission of a still-wanted notice so the caller can roll back any
/// persisted dedup state.
pub(super) fn post_removable_notice(
    identifier: String,
    copy: NotificationCopy,
    opens: Option<String>,
    action: Option<String>,
    decision_log: NotificationDecisionLog,
    observation: Arc<NotificationObservation>,
    on_refused: Box<dyn Fn() + Send + Sync>,
) {
    let generation = removable_generations().register(&identifier);
    let wanted_id = identifier.clone();
    let extra = Extra {
        opens,
        action,
        ..Extra::default()
    };
    post(
        identifier,
        copy,
        extra,
        Outcome {
            still_wanted: Box::new(move || removable_generations().is_active(&wanted_id, generation)),
            posted: Box::new({
                let decision_log = decision_log.clone();
                let observation = observation.clone();
                move || {
                    decision_log.record(&observation, NotificationDecision::Delivered, "system_accepted");
                }
            }),
            refused: Box::new(move |failure| {
                // Only roll back dedup state when macOS refused a still-wanted post; a
                // withdrawn or superseded notice already owns its state transition.
                if !matches!(failure, PostFailure::NoLongerWanted) {
                    on_refused();
                }
                decision_log.record(&observation, NotificationDecision::Suppressed, failure.reason());
            }),
        },
    );
}

/// Withdraws one explicit shell notice by its stable identifier and cancels any
/// deferred delivery still waiting on macOS notification permission.
pub(super) fn withdraw_identifier(identifier: String) {
    removable_generations().withdraw(&identifier);
    if !available() {
        return;
    }
    let key = NSString::from_str(&identifier);
    let keys = NSArray::from_retained_slice(&[key]);
    center().removeDeliveredNotificationsWithIdentifiers(&keys);
    center().removePendingNotificationRequestsWithIdentifiers(&keys);
}

/// Reconciles the snapshot with what macOS still shows: retired posts are
/// removed, and posts confirmed absent are forgotten after their grace.
pub(super) fn withdraw(receipts: NotificationSnapshot, registry: Arc<Mutex<NotificationRegistry>>) {
    let receipts = RefCell::new(Some(receipts));
    let delivered = RcBlock::new(move |shown: NonNull<NSArray<UNNotification>>| {
        let Some(receipts) = receipts.borrow_mut().take() else {
            return;
        };
        // SAFETY: the center passes a valid array for the call.
        let shown: HashSet<String> = unsafe { shown.as_ref() }
            .iter()
            .map(|notification| notification.request().identifier().to_string())
            .collect();
        let (remove, mut forgotten) =
            super::native::reconcile_posts(receipts, |receipt| shown.contains(&identifier(receipt)));
        if !remove.is_empty() {
            let keys = remove
                .iter()
                .map(|receipt| NSString::from_str(&identifier(receipt)))
                .collect::<Vec<_>>();
            center().removeDeliveredNotificationsWithIdentifiers(&NSArray::from_retained_slice(&keys));
            forgotten.extend(remove.iter().map(|receipt| receipt.id()));
        }
        let mut registry = registry.lock().expect("notification registry lock");
        for id in forgotten {
            registry.forget(id);
        }
    });
    center().getDeliveredNotificationsWithCompletionHandler(&delivered);
}

/// A string the notification a response answers carries under `key`.
fn carried(response: &UNNotificationResponse, key: &str) -> Option<String> {
    let info = response.notification().request().content().userInfo();
    let value = info.objectForKey(&NSString::from_str(key))?;
    value.downcast_ref::<NSString>().map(|value| value.to_string())
}

/// What one action on an answerable notification says.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Picked {
    Choice(String),
    Text(String),
}

/// Only an offered option or a non-empty reply is an answer.
fn picked(question: &Question, action: &str, typed: Option<String>) -> Option<Picked> {
    if action == REPLY_ACTION {
        return typed.filter(|text| !text.trim().is_empty()).map(Picked::Text);
    }
    let index = action.strip_prefix(CHOICE_ACTION)?.parse::<usize>().ok()?;
    question.options.get(index).cloned().map(Picked::Choice)
}

/// Admit one native answer before starting its transport deadline. The same
/// operation ID and question revision survive cancellation and deferred replay.
fn receive_answer(
    app: &tauri::AppHandle,
    question: Question,
    action: &str,
    typed: Option<String>,
    opens: Option<String>,
) -> Option<String> {
    let picked = picked(&question, action, typed)?;
    let id = super::answer::operation_id();
    let pending = (id.clone(), question.clone(), picked.clone(), opens.clone());
    let replaced_opens = opens.clone();
    if !crate::app_lock::defer_with_replacement(
        app,
        move |app| {
            super::answer::submit(app, pending.0, pending.1, pending.2, pending.3);
        },
        move |app| super::answer::replaced(app, replaced_opens),
    ) {
        super::answer::submit(app, id.clone(), question, picked, opens);
    }
    Some(id)
}

#[cfg(feature = "app-lock-e2e")]
thread_local! {
    static TEST_NOTICES: std::cell::RefCell<Option<Vec<serde_json::Value>>> = const { std::cell::RefCell::new(None) };
}
/// Only the standalone peer arms this final OS sink; no permission prompt or
/// notification-center writes occur. Production admission and copy still run.
#[cfg(feature = "app-lock-e2e")]
pub(crate) fn e2e_notices(reset: bool) -> serde_json::Value {
    TEST_NOTICES.with_borrow_mut(|sink| {
        if reset {
            *sink = Some(Vec::new());
        }
        serde_json::json!(sink)
    })
}

#[cfg(feature = "app-lock-e2e")]
pub(super) fn e2e_answer(
    app: &tauri::AppHandle,
    question: serde_json::Value,
    action: &str,
    typed: Option<String>,
    opens: Option<String>,
) -> Result<Option<String>, String> {
    let question = serde_json::from_value(question).map_err(|e| e.to_string())?;
    Ok(receive_answer(app, question, action, typed, opens))
}

fn typed(response: &UNNotificationResponse) -> Option<String> {
    if !response.respondsToSelector(sel!(userText)) {
        return None;
    }
    // SAFETY: a text input response answers `userText` with a string.
    let text: Option<Retained<NSString>> = unsafe { msg_send![response, userText] };
    text.map(|text| text.to_string())
}

struct DelegateState {
    app: AppHandle,
}

define_class!(
    #[unsafe(super = NSObject)]
    #[name = "AvibeNotificationDelegate"]
    #[ivars = DelegateState]
    struct Delegate;

    unsafe impl NSObjectProtocol for Delegate {}

    unsafe impl UNUserNotificationCenterDelegate for Delegate {
        // A post already passed the focus gate; show it even if Avibe became
        // active in the meantime, as the legacy center did.
        #[unsafe(method(userNotificationCenter:willPresentNotification:withCompletionHandler:))]
        fn will_present(
            &self,
            _center: &UNUserNotificationCenter,
            _notification: &UNNotification,
            completion: &block2::DynBlock<dyn Fn(UNNotificationPresentationOptions)>,
        ) {
            completion.call((UNNotificationPresentationOptions::Banner | UNNotificationPresentationOptions::List,));
        }

        // A click opens what the notification is about; an answer action hands
        // the question and the pick to the answer owner.
        #[unsafe(method(userNotificationCenter:didReceiveNotificationResponse:withCompletionHandler:))]
        fn did_receive(
            &self,
            _center: &UNUserNotificationCenter,
            response: &UNNotificationResponse,
            completion: &block2::DynBlock<dyn Fn()>,
        ) {
            let app = &self.ivars().app;
            let action = response.actionIdentifier();
            // SAFETY: a framework constant string.
            if action.isEqualToString(unsafe { UNNotificationDefaultActionIdentifier }) {
                if carried(response, ACTION_KEY).as_deref() == Some(ACTION_UNLOCK_REMOTE_ACCESS) {
                    crate::open_remote_access_devices_and_unlock(app);
                } else {
                    match carried(response, OPENS_KEY) {
                        Some(link) => crate::receive_native_deep_link(app, [link]),
                        None => crate::focus_or_restore_main_window(app),
                    }
                }
            } else if let Some(question) =
                carried(response, QUESTION_KEY).and_then(|question| serde_json::from_str::<Question>(&question).ok())
            {
                let _ = receive_answer(
                    app,
                    question,
                    &action.to_string(),
                    typed(response),
                    carried(response, OPENS_KEY),
                );
            }
            completion.call(());
        }
    }
);

impl Delegate {
    fn new(app: AppHandle) -> Retained<Self> {
        let allocated = Self::alloc().set_ivars(DelegateState { app });
        unsafe { msg_send![super(allocated), init] }
    }
}

thread_local! {
    // The center holds its delegate weakly.
    static DELEGATE: RefCell<Option<Retained<Delegate>>> = const { RefCell::new(None) };
}

/// The center's delegate is set in plugin setup, before the application
/// finishes launching, so a click that launched Avibe still reaches it.
pub fn init() -> TauriPlugin<tauri::Wry> {
    Builder::new("macos-notifications")
        .setup(|app, _| {
            if available() {
                let delegate = Delegate::new(app.clone());
                center().setDelegate(Some(ProtocolObject::from_ref(&*delegate)));
                DELEGATE.with(|current| *current.borrow_mut() = Some(delegate));
            }
            Ok(())
        })
        .on_event(|_, event| {
            if matches!(event, RunEvent::Exit) {
                DELEGATE.with(|current| {
                    if current.borrow_mut().take().is_some() {
                        center().setDelegate(None);
                    }
                });
            }
        })
        .build()
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;

    fn labels() -> AnswerCatalog {
        AnswerCatalog {
            reply: "Reply…".into(),
            send: "Send".into(),
            placeholder: "Reply to this conversation".into(),
            not_sent: String::new(),
            not_delivered: String::new(),
            answer_again: String::new(),
            already_choice: String::new(),
            already_text: String::new(),
            stale: String::new(),
            gone: String::new(),
            unavailable: String::new(),
        }
    }

    pub(in crate::notifications) fn question() -> Question {
        Question {
            session_id: "ses_a".into(),
            message_id: "m1".into(),
            revision: "0".repeat(64),
            options: vec!["✅ Merge".into(), "Not yet".into()],
            source: Some("avibe-app · Dock fix".into()),
        }
    }

    #[test]
    fn identifiers_keep_session_identity_and_do_not_replace_newer_deliveries() {
        let mut registry = NotificationRegistry::default();
        let first = registry.reserve(Some("ses_a".into())).unwrap();
        let next = registry.reserve(Some("ses_a".into())).unwrap();
        assert!(identifier(&first).starts_with("avibe:ses_a:"));
        assert_ne!(identifier(&first), identifier(&next));
    }

    #[test]
    fn an_action_picks_only_an_offered_option_or_nonempty_text() {
        let question = question();
        assert_eq!(
            picked(&question, "avibe.choice.0", None),
            Some(Picked::Choice("✅ Merge".into()))
        );
        assert_eq!(
            picked(&question, "avibe.choice.1", Some("ignored".into())),
            Some(Picked::Choice("Not yet".into()))
        );
        assert_eq!(picked(&question, "avibe.choice.2", None), None);
        assert_eq!(picked(&question, "avibe.choice.x", None), None);
        assert_eq!(
            picked(&question, "avibe.reply", Some("先补 changelog".into())),
            Some(Picked::Text("先补 changelog".into()))
        );
        assert_eq!(picked(&question, "avibe.reply", Some("  ".into())), None);
        assert_eq!(picked(&question, "avibe.reply", None), None);
        assert_eq!(
            picked(&question, "com.apple.UNNotificationDismissActionIdentifier", None),
            None
        );
    }

    #[test]
    fn a_question_round_trips_through_the_notification_it_rides_on() {
        let question = question();
        let carried = serde_json::to_string(&question).unwrap();
        assert_eq!(serde_json::from_str::<Question>(&carried).unwrap(), question);
    }

    #[test]
    fn one_category_per_option_set_and_wording() {
        let options = vec!["Yes".to_owned(), "No".to_owned()];
        let id = category_identifier(&options, &labels());
        assert!(id.starts_with("avibe.answer.") && id.len() == "avibe.answer.".len() + 24);
        assert_eq!(id, category_identifier(&options, &labels()));
        assert_ne!(id, category_identifier(&["No".to_owned(), "Yes".to_owned()], &labels()));
        assert_ne!(id, category_identifier(&["YesNo".to_owned()], &labels()));
        let mut chinese = labels();
        chinese.reply = "回复…".into();
        assert_ne!(id, category_identifier(&options, &chinese));
    }

    #[test]
    fn a_long_option_is_cut_to_a_readable_button() {
        assert_eq!(action_title("✅ Merge"), "✅ Merge");
        let long = action_title(&"选".repeat(80));
        assert_eq!(long.chars().count(), ACTION_TITLE_CHARS);
        assert!(long.ends_with('…'));
    }

    #[test]
    fn settings_report_the_decision_without_asking() {
        assert_eq!(
            authorization_label(UNAuthorizationStatus::NotDetermined),
            "not_determined"
        );
        assert_eq!(authorization_label(UNAuthorizationStatus::Authorized), "authorized");
        assert_eq!(authorization_label(UNAuthorizationStatus::Provisional), "authorized");
        assert_eq!(authorization_label(UNAuthorizationStatus::Denied), "denied");
        assert_eq!(
            settings_url("bot.avibe.desktop"),
            "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=bot.avibe.desktop"
        );
    }

    #[test]
    fn only_an_undecided_user_is_asked_and_only_a_grant_posts() {
        assert_eq!(permission(UNAuthorizationStatus::NotDetermined), Permission::Ask);
        for granted in [
            UNAuthorizationStatus::Authorized,
            UNAuthorizationStatus::Provisional,
            UNAuthorizationStatus::Ephemeral,
        ] {
            assert_eq!(permission(granted), Permission::Granted);
        }
        assert_eq!(permission(UNAuthorizationStatus::Denied), Permission::Refused);
        assert_eq!(permission(UNAuthorizationStatus(99)), Permission::Refused);
    }

    #[test]
    fn withdrawing_or_superseding_a_removable_notice_cancels_deferred_delivery() {
        let tracker = RemovableNoticeGenerations::default();
        let id = "avibe:remote-access-paused";

        let first = tracker.register(id);
        assert!(tracker.is_active(id, first));

        // Recovery before permission prompt resolves cancels deferred delivery.
        tracker.withdraw(id);
        assert!(!tracker.is_active(id, first));

        // A later pause incident supersedes an earlier pending notice cleanly.
        let second = tracker.register(id);
        let third = tracker.register(id);
        assert!(!tracker.is_active(id, second));
        assert!(tracker.is_active(id, third));
        tracker.withdraw(id);
        assert!(!tracker.is_active(id, third));
    }
}
