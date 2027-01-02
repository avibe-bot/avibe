//! AUTH-SETUP-171. The actual coordinator owns the document, the revision and
//! the HTTP grant. Hold the two external responses independently. No UI,
//! platform credentials, actual helper process, network, or user profile.
use super::super::{decision::DecisionOutcome, *};
use crate::instance_client::{
    account::Passkeys,
    coordinator::ClientView,
    machine::tests::peer,
    protocol::{ClientState, ClientTarget},
    storage::{ConnectionStore, Credentials},
    transport::{NativeSession, Request, Response, Transport},
};
mod enroll;
mod factor;
mod observation;
mod output;
mod passkey;
mod recovery;
mod review;
mod save;
use tokio::sync::Notify;

struct NoPlatform;
impl Credentials for NoPlatform {
    fn read(&self, _: &str) -> Result<Option<Vec<u8>>> {
        panic!("unexpected credential read")
    }
    fn write(&self, _: &str, _: &[u8]) -> Result<()> {
        panic!("unexpected credential write")
    }
    fn erase(&self, _: &str) -> Result<()> {
        panic!("unexpected credential erase")
    }
}
#[async_trait::async_trait]
impl Passkeys for NoPlatform {
    async fn assert(&self, _: Value, _: Epoch) -> Result<Value> {
        panic!("unexpected passkey request")
    }
}
#[async_trait::async_trait]
impl ClientView for NoPlatform {
    fn changed(&self, _: &ClientState) {
        panic!("private decision broadcast")
    }
    fn invalidate(&self, _: u64) {}
    async fn commit(
        &self,
        _: Epoch,
        _: ClientTarget,
        _: Vec<cookie::Cookie<'static>>,
        _: crate::instance_client::transport::NativeRendezvous,
    ) -> Result<()> {
        panic!("unexpected view commit")
    }
    async fn restore(
        &self,
        _: Epoch,
        _: ClientTarget,
        _: crate::instance_client::protocol::RestoreDestination,
    ) -> Result<()> {
        panic!("unexpected view restore")
    }
    async fn signed_out(&self, _: Epoch, _: ClientTarget, _: bool) -> Result<()> {
        panic!("unexpected view change")
    }
}
struct Hosted {
    expiry: String,
    grant: Mutex<Option<oneshot::Receiver<()>>>,
    sent: Notify,
    require_proof: bool,
    config: Mutex<Option<oneshot::Receiver<()>>>,
    discovering: Notify,
    mails: AtomicU64,
    start: Mutex<Option<oneshot::Receiver<()>>>,
    starting: Notify,
    forward: Mutex<Option<oneshot::Receiver<()>>>,
    forwarding: Notify,
    starts_sent: AtomicU64,
    codes_sent: AtomicU64,
    reads: AtomicU64,
    unknown: bool,
    review: Option<&'static str>,
    grants: AtomicU64,
    publication_case: &'static str,
    owner_reads: AtomicU64,
    observing: Notify,
    resume_observation: Notify,
    ticket_reads: AtomicU64,
    renewals: AtomicU64,
    factors: AtomicU64,
    factor_accepted: std::sync::atomic::AtomicBool,
    factor_entered: Notify,
    factor_release: Notify,
    factor_publication_read: Notify,
    release_publication_read: Notify,
    setups: AtomicU64,
    setup_entered: Notify,
    setup_release: Notify,
    platform: passkey::Platform,
}
/// avibe.bot signs the session anew for every authenticated request, so the jar differs after each
/// answer (its `middleware.ts`; the first-party ceremony and the public configuration are outside).
/// Here the answers of every second-code case do the same. A renewed value carries the plain one, and
/// the rest of the fixture sees only that.
#[async_trait::async_trait]
impl Transport for Hosted {
    async fn send(&self, mut req: Request) -> Result<Response> {
        use reqwest::header::{COOKIE, SET_COOKIE};
        let path = req.url.path();
        let renews = self.require_proof
            && req.url.origin().ascii_serialization() == "https://avibe.bot"
            && !path.starts_with("/api/auth/first-party/")
            && path != "/api/config/auth";
        let mut sessions = Vec::new();
        if let Some(raw) = req.headers.get(COOKIE).map(|v| v.to_str().unwrap().to_owned()) {
            let pairs: Vec<_> = raw
                .split("; ")
                .map(|pair| {
                    let (name, value) = pair.split_once('=').unwrap();
                    if !matches!(name, "session" | "ordinary") {
                        return pair.to_owned();
                    }
                    let plain = value.rsplit('.').next().unwrap().to_owned();
                    sessions.push((name.to_owned(), plain.clone()));
                    format!("{name}={plain}")
                })
                .collect();
            req.headers.insert(COOKIE, pairs.join("; ").parse().unwrap());
        }
        let mut reply = self.answer(req).await?;
        for (name, plain) in sessions.into_iter().filter(|_| renews) {
            // What the route itself writes takes precedence over the renewal (`commitAuthCookies`).
            let written = reply
                .headers
                .get_all(SET_COOKIE)
                .iter()
                .any(|raw| raw.to_str().unwrap().starts_with(&format!("{name}=")));
            if !written {
                let n = self.renewals.fetch_add(1, Ordering::SeqCst);
                let renewed = format!("{name}=renewed-{n}.{plain}; Path=/; Secure; HttpOnly");
                reply.headers.append(SET_COOKIE, renewed.parse().unwrap());
            }
        }
        Ok(reply)
    }
}
/// The plain value of a session, whatever the last answer renewed it to.
trait Plain {
    fn plain_value(&self, name: &str) -> Option<String>;
}
impl Plain for NativeSession {
    fn plain_value(&self, name: &str) -> Option<String> {
        self.cookie_value(name)
            .map(|value| value.rsplit('.').next().unwrap().to_owned())
    }
}
impl Hosted {
    async fn answer(&self, req: Request) -> Result<Response> {
        let mut status = 200;
        let mut headers = reqwest::header::HeaderMap::new();
        if (self.publication_case.starts_with("monitor_") || self.publication_case.starts_with("proof_start_monitor_"))
            && req.url.path() == "/api/desktop/local-instance"
        {
            assert_eq!(req.method, reqwest::Method::GET);
            self.observing.notify_one();
            self.resume_observation.notified().await;
            return Err(ClientError::new("local_runtime_unavailable"));
        }
        let raced_name = self.publication_case.starts_with("name_race_");
        let owed = self.review.is_some_and(|s| s.starts_with("factor_"));
        let verified = owed && self.factor_accepted.load(Ordering::SeqCst);
        let ordinary = if verified {
            "ordinary=after-factor"
        } else {
            "ordinary=new"
        };
        let publication = req.url.path() == "/api/mobile/session"
            && self.grants.load(Ordering::SeqCst) >= if self.require_proof { 2 } else { 1 };
        if publication {
            assert_eq!(self.owner_reads.fetch_add(1, Ordering::SeqCst), 0);
            assert_eq!(req.url.as_str(), "https://avibe.bot/api/mobile/session");
            assert_eq!(req.method, reqwest::Method::GET);
            assert!(req.body.is_none());
            assert_eq!(
                req.headers[reqwest::header::COOKIE],
                if self.require_proof {
                    ordinary
                } else {
                    "session=synthetic"
                }
            );
            assert!(!req.headers.contains_key(reqwest::header::AUTHORIZATION));
            headers.insert(
                reqwest::header::SET_COOKIE,
                "ordinary=discard; Secure; Path=/".parse().unwrap(),
            );
            if self.publication_case == "publication_read_changed" {
                self.observing.notify_one();
                self.resume_observation.notified().await;
            }
            let rows = match self.publication_case {
                "publication_offline" | "publication_error_replaced" => {
                    return Err(ClientError::new("network_unavailable"))
                }
                "publication_shared" => {
                    json!([{ "id":"fixture-published", "relationship":"shared" }, {"id":"other", "relationship":"owner", "host":"desk-app.avibe.bot"}])
                }
                "publication_absent" => json!([]),
                _ => json!([{ "id":"fixture-published", "relationship":"owner" }]),
            };
            let body = json!({"account":{"id":"fixture-a","email":"fixture@example.test"},"instances":rows});
            return Ok(Response {
                status: 200,
                headers,
                body: serde_json::to_vec(&body).unwrap(),
            });
        }
        let claims_cookie = match req.url.path() {
            "/api/mobile/session" if self.publication_case.starts_with("read_refresh_") => {
                assert_eq!(req.url.as_str(), "https://avibe.bot/api/mobile/session");
                assert_eq!(req.method, reqwest::Method::GET);
                assert!(req.body.is_none());
                assert_eq!(self.reads.fetch_add(1, Ordering::SeqCst), 0);
                assert_eq!(
                    req.headers[reqwest::header::COOKIE],
                    if self.publication_case == "read_refresh_before_reply" {
                        "session=synthetic"
                    } else {
                        "session=from-review"
                    }
                );
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    "session=successor; Path=/; Secure".parse().unwrap(),
                );
                return Ok(Response {
                    status: 200,
                    headers,
                    body: serde_json::to_vec(
                        &json!({"account":{"id":"fixture-a","email":"fixture@example.test"},"instances":[]}),
                    )
                    .unwrap(),
                });
            }
            "/api/v1/claims/read" => Some(
                if self.ticket_reads.fetch_add(1, Ordering::SeqCst) == 0
                    || raced_name
                    || self.publication_case.starts_with("monitor_check_")
                    || self.publication_case.starts_with("check_error_")
                {
                    "session=synthetic"
                } else {
                    ordinary
                },
            ),
            "/api/v1/claims/grant" => Some(if self.grants.fetch_add(1, Ordering::SeqCst) == 0 || raced_name {
                "session=synthetic"
            } else if verified {
                "ordinary=after-factor; __Host-avibe-sign-in-proof=fixture.proof"
            } else {
                "ordinary=new; __Host-avibe-sign-in-proof=fixture.proof"
            }),
            _ => None,
        };
        if let Some(expected) = claims_cookie {
            assert_eq!(req.headers[reqwest::header::COOKIE], expected);
        } else if req.url.path() == "/api/auth/first-party/email-code" {
            assert_eq!(
                req.headers[reqwest::header::COOKIE],
                if self.codes_sent.load(Ordering::SeqCst) == 0 {
                    "__Host-avibe-sign-in-start=fixture"
                } else {
                    "__Host-avibe-sign-in-start=retry"
                }
            );
        } else if req.url.path() == "/api/mobile/session" {
            assert_eq!(req.method, reqwest::Method::GET);
            assert!(req.body.is_none());
            assert_eq!(req.headers[reqwest::header::COOKIE], ordinary);
        } else if matches!(
            req.url.path(),
            "/api/two-factor/verify"
                | "/api/two-factor/passkey-challenge"
                | "/api/two-factor/totp/setup"
                | "/api/two-factor/totp"
        ) {
            assert_eq!(req.headers[reqwest::header::COOKIE], "ordinary=new");
        } else {
            assert!(!req.headers.contains_key(reqwest::header::COOKIE));
        }
        let body = match req.url.as_str() {
            "https://avibe.bot/api/v1/claims/read" => {
                let again = self.ticket_reads.load(Ordering::SeqCst) == 2;
                assert_eq!(
                    req.body,
                    Some(if again {
                        json!({"user_code":"ABCD234567","prefix":if raced_name {"spare"}else{"desk"}})
                    } else {
                        json!({"user_code":"ABCD234567"})
                    })
                );
                if again && self.publication_case.starts_with("check_error_") {
                    // Valid refusal with unprojectable extra fields, or malformed hosted JSON.
                    return Ok(Response {
                        status: 403,
                        headers,
                        body: if self.publication_case == "check_error_malformed" {
                            b"fixture-private-diagnostic: not JSON".to_vec()
                        } else {
                            serde_json::to_vec(&json!({"error":"two_factor_required", "detail":"fixture-private-diagnostic", "retry_after_seconds":47})).unwrap()
                        },
                    });
                }
                if again {
                    assert!(raced_name || self.review.is_some() || self.publication_case.starts_with("monitor_check_"));
                }
                let mut projection = json!({"mode":"desktop","locale":"en","expires_at":self.expiry,"device_name":"fixture computer","account_subject":"fixture-a","account_email":"fixture@example.test","state":"new","prefilled_prefix":"desk","prefix":"desk","taken":false});
                if again && self.review.is_some_and(|r| !matches!(r, "ok" | "refused" | "target")) {
                    // Same selected hostname and target, different displayed suggestion.
                    projection["prefilled_prefix"] = json!("changed-suggestion");
                }
                if again && raced_name {
                    projection["prefix"] = json!("spare");
                }
                if self.publication_case.starts_with("read_refresh_") {
                    headers.insert(
                        reqwest::header::SET_COOKIE,
                        "session=from-review; Path=/; Secure".parse().unwrap(),
                    );
                    if self.publication_case == "read_refresh_before_reply" {
                        self.observing.notify_one();
                        self.resume_observation.notified().await;
                    }
                }
                if self.publication_case.starts_with("conflict_") {
                    headers.insert(
                        reqwest::header::SET_COOKIE,
                        "session=discard; Path=/; Secure".parse().unwrap(),
                    );
                    return Ok(Response { status, headers, body: serde_json::to_vec(&json!({
                        "mode":"desktop", "locale":"en", "expires_at":self.expiry, "device_name":"fixture computer",
                        "account_subject":"fixture-a", "account_email":"fixture@example.test", "state":"other_account",
                        "owner_hint":"x***@y***"
                    })).unwrap() });
                }
                if again && self.review == Some("monitor_reread") {
                    self.observing.notify_one();
                    self.resume_observation.notified().await;
                }
                if again && self.review == Some("target") {
                    let v = projection.as_object_mut().unwrap();
                    v.remove("prefilled_prefix");
                    v.remove("taken");
                    v.insert("state".into(), json!("existing"));
                    v.insert("hostname".into(), json!("desk-app.avibe.bot"));
                    v.insert("existing_instance_id".into(), json!("other-fixture"));
                }
                projection
            }
            "https://avibe.bot/api/v1/claims/grant" => {
                let first = self.grants.load(Ordering::SeqCst) == 1;
                assert_eq!(
                    req.body,
                    Some(
                        json!({"user_code":"ABCD234567","mode":"desktop","confirm_device":true,"prefix":if raced_name && !first {"spare"}else{"desk"},"expected_subject":"fixture-a","existing_instance_id":null})
                    )
                );
                if first {
                    let wait = self.grant.lock().unwrap().take().expect("first grant");
                    self.sent.notify_one();
                    wait.await.map_err(|_| stale())?;
                } else {
                    assert!(
                        raced_name
                            || matches!(
                                self.review,
                                Some(
                                    "ok" | "refused"
                                        | "factor_ok"
                                        | "email_retry"
                                        | "factor_recovery"
                                        | "factor_totp_retry"
                                        | "factor_recovery_retry"
                                        | "factor_pk_ok"
                                        | "factor_pk_os_retry"
                                        | "factor_pk_denied_retry"
                                )
                            )
                            || self.review.is_some_and(|r| r.starts_with("factor_enroll_"))
                    );
                    assert_eq!(self.grants.load(Ordering::SeqCst), 2);
                }
                if first && raced_name {
                    status = 409;
                    headers.insert(
                        reqwest::header::SET_COOKIE,
                        "session=unattributed; Secure; Path=/".parse().unwrap(),
                    );
                    json!({"error":"taken"})
                } else if self.publication_case.starts_with("grant_denied_") {
                    status = 409;
                    json!({"error":"binding_unavailable", "reason":"paired_installation_loopback_required"})
                } else if (first && self.require_proof) || self.review == Some("refused") {
                    status = 403;
                    if self.publication_case == "proof_offer_refreshed" {
                        headers.insert(
                            reqwest::header::SET_COOKIE,
                            "session=from-refusal; Secure; Path=/".parse().unwrap(),
                        );
                    }
                    json!({"error":"first_factor_reauthentication_required"})
                } else {
                    json!({"status":"granted","hostname":if raced_name {"spare-app.avibe.bot"}else{"desk-app.avibe.bot"}})
                }
            }
            "https://avibe.bot/api/config/auth" if self.require_proof => {
                let wait = self.config.lock().unwrap().take().expect("replayed discovery");
                self.discovering.notify_one();
                wait.await.map_err(|_| stale())?;
                json!({"supabase_url":"https://issuer.test","supabase_anon_key":"fixture"})
            }
            _ if self.require_proof
                && req.url.origin().ascii_serialization() == "https://issuer.test"
                && req.url.path() == "/auth/v1/otp" =>
            {
                assert_eq!(
                    req.body,
                    Some(json!({"email":"fixture@example.test","create_user":false}))
                );
                assert_eq!(self.mails.fetch_add(1, Ordering::SeqCst), 0);
                if self.publication_case.starts_with("proof_mail_limited") {
                    status = 429;
                    headers.insert(reqwest::header::RETRY_AFTER, "47".parse().unwrap());
                }
                json!({})
            }
            "https://avibe.bot/api/auth/first-party/start" => {
                assert_eq!(
                    req.body,
                    Some(json!({"kind":"email_code", "email":"fixture@example.test", "expected_subject":"fixture-a"}))
                );
                let n = self.starts_sent.fetch_add(1, Ordering::SeqCst);
                if n == 0 {
                    let wait = self.start.lock().unwrap().take().expect("start replayed");
                    self.starting.notify_one();
                    wait.await.map_err(|_| stale())?;
                } else {
                    assert!(
                        n == 1 && (self.review == Some("email_retry") || self.publication_case == "proof_start_limit"),
                        "unexpected start"
                    );
                }
                if self.publication_case.starts_with("proof_start_limit") {
                    headers.insert(reqwest::header::RETRY_AFTER, "280".parse().unwrap());
                    return Ok(Response {
                        status: 429,
                        headers,
                        body: b"{}".to_vec(),
                    });
                }
                let cookie = if n == 0 { "fixture" } else { "retry" };
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    format!("__Host-avibe-sign-in-start={cookie}; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=600")
                        .parse()
                        .unwrap(),
                );
                json!({"transaction":if n == 0 { "t" } else { "u" }.repeat(43)})
            }
            "https://avibe.bot/api/auth/first-party/email-code" => {
                let n = self.codes_sent.fetch_add(1, Ordering::SeqCst);
                assert!(
                    n == 0 || (self.review == Some("email_retry") && n == 1),
                    "email code replayed"
                );
                assert_eq!(
                    req.body,
                    Some(
                        json!({"email":"fixture@example.test", "transaction":if n == 0 { "t" } else { "u" }.repeat(43), "code":if n == 0 { "000001" } else { "000003" }})
                    )
                );
                if n == 0 {
                    let wait = self.forward.lock().unwrap().take().expect("code replayed");
                    self.forwarding.notify_one();
                    wait.await.map_err(|_| stale())?;
                    if self.review == Some("email_retry") {
                        return Ok(Response {
                            status: 403,
                            headers,
                            body: br#"{"error":"verification_invalid"}"#.to_vec(),
                        });
                    }
                }
                if self.publication_case == "proof_start_unknown_limited" {
                    headers.insert(reqwest::header::RETRY_AFTER, "47".parse().unwrap());
                    return Ok(Response {
                        status: 429,
                        headers,
                        body: br#"{"error":"rate_limited"}"#.to_vec(),
                    });
                }
                if self.unknown {
                    return Err(ClientError::new("network_unavailable"));
                }
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    "ordinary=new; Path=/; Secure; HttpOnly".parse().unwrap(),
                );
                headers.append(
                    reqwest::header::SET_COOKIE,
                    "__Host-avibe-sign-in-proof=fixture.proof; Secure; HttpOnly; SameSite=Lax; Path=/; Max-Age=600"
                        .parse()
                        .unwrap(),
                );
                json!({"bound":true})
            }
            "https://avibe.bot/api/two-factor/totp" => {
                assert_eq!(req.method, reqwest::Method::POST);
                let n = self.factors.fetch_add(1, Ordering::SeqCst);
                let retry = self.review == Some("factor_enroll_retry") && n == 1;
                assert!(n == 0 || retry, "enrollment replay");
                assert_eq!(
                    req.body,
                    Some(json!({"token":"fixture-setup-token", "code": if retry { "000003" } else { "000002" }}))
                );
                self.factor_entered.notify_one();
                self.factor_release.notified().await;
                if n == 0 && matches!(self.review, Some("factor_enroll_retry" | "factor_enroll_expired")) {
                    let reason = if self.review == Some("factor_enroll_retry") {
                        "invalid"
                    } else {
                        "expired"
                    };
                    return Ok(Response {
                        status: 400,
                        headers,
                        body: serde_json::to_vec(&json!({"error":reason})).unwrap(),
                    });
                }
                if matches!(
                    self.review,
                    Some("factor_enroll_unknown" | "factor_enroll_unknown_late")
                ) {
                    return Err(ClientError::new("network_unavailable"));
                }
                self.factor_accepted.store(true, Ordering::SeqCst);
                status = 201;
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    "ordinary=after-factor; Path=/; Secure; HttpOnly".parse().unwrap(),
                );
                let mut result = json!({"method":{"kind":"totp", "id":"tfm_fixture", "name":"Authenticator app", "createdAt":"2026-11-22T00:00:00Z", "lastUsedAt":null}});
                if self.review != Some("factor_enroll_absent") {
                    result["recoveryCodes"] = if self.review == Some("factor_enroll_bad_codes") {
                        json!(["unexpected upstream data"])
                    } else {
                        json!(enroll::codes())
                    };
                }
                result
            }
            "https://avibe.bot/api/two-factor/totp/setup" => {
                assert_eq!(req.method, reqwest::Method::POST);
                assert_eq!(req.body, Some(json!({})));
                assert_eq!(self.setups.fetch_add(1, Ordering::SeqCst), 0);
                self.setup_entered.notify_one();
                self.setup_release.notified().await;
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    "ordinary=setup-only; Path=/; Secure; HttpOnly".parse().unwrap(),
                );
                json!({"token":"fixture-setup-token", "secret": if self.review == Some("factor_setup_invalid") {"not a base32 key"} else {enroll::KEY},
                    "uri":"https://unused.invalid/untrusted-setup-uri", "qrSvg":"<svg>untrusted-setup-markup</svg>"})
            }
            "https://avibe.bot/api/two-factor/passkey-challenge" => {
                assert_eq!(req.method, reqwest::Method::POST);
                assert_eq!(req.body, Some(json!({})));
                assert_eq!(self.platform.challenges.fetch_add(1, Ordering::SeqCst), 0);
                self.platform.challenging.notify_one();
                self.platform.issue.notified().await;
                // Challenge cookies must never replace the ordinary credential.
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    "ordinary=unused; Path=/; Secure; HttpOnly".parse().unwrap(),
                );
                let mut options = passkey::options();
                if self.review == Some("factor_pk_nolist") {
                    options.as_object_mut().unwrap().remove("allowCredentials");
                }
                json!({"options": options, "token":"fixture-factor-token"})
            }
            "https://avibe.bot/api/two-factor/verify" => {
                assert!(owed);
                assert_eq!(req.method, reqwest::Method::POST);
                let n = self.factors.fetch_add(1, Ordering::SeqCst);
                let retry_case = matches!(
                    self.review,
                    Some("factor_pk_denied_retry" | "factor_totp_retry" | "factor_recovery_retry")
                );
                let after_refusal = retry_case && n == 1;
                assert!(n == 0 || after_refusal, "MFA replay");
                assert_eq!(
                    req.body,
                    Some(if self.review == Some("factor_totp_retry") && after_refusal {
                        json!({"method":"totp","code":"000003"})
                    } else if self.review == Some("factor_recovery_retry") && !after_refusal {
                        json!({"method":"recovery","code":"fixture-wrong"})
                    } else if after_refusal || self.review == Some("factor_pk_os_retry") {
                        json!({"method":"recovery","code":"fixture-backup"})
                    } else if self.review.is_some_and(|r| r.starts_with("factor_pk_")) {
                        json!({"method":"passkey","token":"fixture-factor-token","response":passkey::assertion()})
                    } else if self.review == Some("factor_recovery") {
                        json!({"method":"recovery","code":"fixture-backup"})
                    } else {
                        json!({"method":"totp","code":"000002"})
                    })
                );
                self.factor_entered.notify_one();
                self.factor_release.notified().await;
                if n == 0 && retry_case {
                    return Ok(Response {
                        status: 400,
                        headers,
                        body: br#"{"error":"invalid"}"#.to_vec(),
                    });
                }
                if matches!(
                    self.review,
                    Some("factor_unknown" | "factor_unknown_late" | "factor_pk_unknown")
                ) {
                    return Err(ClientError::new("network_unavailable"));
                }
                if self.review == Some("factor_malformed") {
                    return Ok(Response {
                        status: 200,
                        headers,
                        body: br#"{"ok":true,"error":"unexpected"}"#.to_vec(),
                    });
                }
                headers.insert(
                    reqwest::header::SET_COOKIE,
                    "ordinary=after-factor; Path=/; Secure; HttpOnly".parse().unwrap(),
                );
                self.factor_accepted.store(true, Ordering::SeqCst);
                json!({"ok":true})
            }
            "https://avibe.bot/api/mobile/session" => {
                let n = self.reads.fetch_add(1, Ordering::SeqCst);
                if n == 0 && !self.publication_case.starts_with("proof_start_auto_save") {
                    return Err(ClientError::new("network_unavailable"));
                }
                if owed && n == 1 {
                    status = 403;
                    if self
                        .review
                        .is_some_and(|r| r.starts_with("factor_setup_") || r.starts_with("factor_enroll_"))
                    {
                        if self.review == Some("factor_setup_path") {
                            headers.insert(
                                reqwest::header::SET_COOKIE,
                                "narrow=fixture; Path=/api/two-factor/totp/setup; Secure; HttpOnly"
                                    .parse()
                                    .unwrap(),
                            );
                        }
                        return Ok(Response { status, headers, body: serde_json::to_vec(&json!({"error":"two_factor_required", "email":"fixture@example.test", "gate":"enroll", "methods":[]})).unwrap() });
                    }
                    if self.review == Some("factor_pk_path") {
                        headers.insert(
                            reqwest::header::SET_COOKIE,
                            "narrow=fixture; Path=/api/two-factor/passkey-challenge; Secure; HttpOnly"
                                .parse()
                                .unwrap(),
                        );
                    } else if self.review == Some("factor_path") {
                        headers.insert(
                            reqwest::header::SET_COOKIE,
                            "narrow=fixture; Path=/api/two-factor; Secure; HttpOnly"
                                .parse()
                                .unwrap(),
                        );
                    }
                    return Ok(Response { status, headers, body: serde_json::to_vec(&json!({"error":"two_factor_required","email":"fixture@example.test","gate":"challenge","methods": if self.review.is_some_and(|r| r.starts_with("factor_recovery") || r.starts_with("factor_pk_")) {json!(["passkey"])} else {json!(["totp"])}})).unwrap() });
                }
                if owed && n == 2 {
                    if self.review == Some("factor_pk_denied_retry") {
                        self.factor_publication_read.notify_one();
                        self.release_publication_read.notified().await;
                    }
                    return Err(ClientError::new("network_unavailable"));
                }
                if n == 2 && matches!(self.review, Some("mfa" | "mfa_late_credential" | "mfa_late_successor")) {
                    return Ok(Response {
                        status: 403,
                        headers,
                        body: serde_json::to_vec(&json!({"error":"two_factor_required"})).unwrap(),
                    });
                }
                let subject = if (n == 2 && self.review == Some("subject"))
                    || (n == 3 && self.review == Some("factor_subject"))
                {
                    "other-fixture"
                } else {
                    "fixture-a"
                };
                json!({"account":{"id":subject,"email":"fixture@example.test"},"instances":[]})
            }
            _ => panic!("unexpected route"),
        };
        Ok(Response {
            status,
            headers,
            body: serde_json::to_vec(&body).unwrap(),
        })
    }
}
#[tokio::test]
async fn only_a_released_review_can_submit_and_neither_external_wait_owns_a_coordinator_lock() {
    for cut in [
        "http",
        "busy_after_grant",
        "monitor_confirm_live",
        "monitor_confirm_retired",
        "monitor_grant_live",
        "monitor_grant_retired",
        "no_saved_owner_at_confirm",
        "machine",
        "publication_offline",
        "name_race_edit",
        "name_race_drop",
        "name_race_credential",
        "name_race_replaced",
        "grant_denied_live",
        "grant_denied_replaced",
        "decline_live",
        "decline_replaced",
        "decline_changed_jar",
        "publication_error_replaced",
        "publication_absent",
        "publication_shared",
        "publication_read_changed",
        "publication_cancel",
        "publication_changed_jar",
        "publication_ack_failed",
        "publication_drop",
        "delivery_changed_document",
        "delivery_successor",
        "delivery_changed_adoption",
        "complete",
        "proof_send",
        "proof_cancel",
        "proof_busy",
        "proof_start_cancel",
        "proof_start_busy",
        "proof_start_monitor_live",
        "proof_start_monitor_retired",
        "proof_start_drop",
        "proof_start_no_owner",
        "proof_start_retired",
        "proof_start_bound",
        "proof_start_auto_save",
        "proof_start_auto_save_refused",
        "proof_start_save_drop",
        "proof_start_save_stale",
        "proof_start_save_mismatch",
        "proof_start_save_absent_prior",
        "proof_start_save_invalid_prior",
        "proof_start_save_rollback_late_error",
        "proof_start_save_changed_before_undo",
        "proof_start_save_rollback_error",
        "proof_start_unknown",
        "proof_start_unknown_live",
        "proof_start_unknown_limited",
        "proof_start_unknown_credential",
        "proof_start_unknown_successor",
        "proof_start_auto_save_direct",
        "proof_start_auto_save_direct_changed",
        "proof_start_review_unsaved",
        "proof_start_review_ok",
        "proof_start_review_email_retry",
        "proof_start_review_refused",
        "proof_start_review_subject",
        "proof_start_review_mfa",
        "proof_start_review_mfa_late_credential",
        "proof_start_review_mfa_late_successor",
        "proof_start_review_target",
        "proof_start_review_monitor_reread",
        "proof_start_review_close",
        "proof_start_review_replaced",
        "proof_start_review_factor_ok",
        "proof_start_review_factor_recovery",
        "proof_start_review_factor_recovery_retry",
        "proof_start_review_factor_totp_retry",
        "proof_start_review_factor_close",
        "proof_start_review_factor_subject",
        "proof_start_review_factor_unknown",
        "proof_start_review_factor_unknown_late",
        "proof_start_review_factor_malformed",
        "proof_start_review_factor_path",
        "proof_start_review_factor_pk_ok",
        "proof_start_review_factor_pk_cancel",
        "proof_start_review_factor_pk_drop",
        "proof_start_review_factor_pk_replaced",
        "proof_start_review_factor_pk_nolist",
        "proof_start_review_factor_pk_path",
        "proof_start_review_factor_pk_before_sheet",
        "proof_start_review_factor_pk_wrong_id",
        "proof_start_review_factor_pk_close",
        "proof_start_review_factor_setup_ok",
        "proof_start_review_factor_enroll_retry",
        "proof_start_review_factor_enroll_expired",
        "proof_start_review_factor_setup_cancel",
        "proof_start_review_factor_setup_replaced",
        "proof_start_review_factor_setup_drop",
        "proof_start_review_factor_setup_invalid",
        "proof_start_review_factor_setup_path",
        "proof_start_review_factor_enroll_ok",
        "proof_start_review_factor_enroll_absent",
        "proof_start_review_factor_enroll_bad_codes",
        "proof_start_review_factor_enroll_unknown",
        "proof_start_review_factor_enroll_unknown_late",
        "proof_start_review_factor_enroll_close",
        "proof_start_review_factor_enroll_drop",
        "proof_start_review_factor_enroll_replaced",
    ] {
        tokio::time::timeout(Duration::from_secs(5), check_cut(cut))
            .await
            .expect("decision did not release");
    }
}
#[tokio::test]
async fn a_name_check_waits_for_the_descriptor_monitor_but_not_past_its_document() {
    for cut in ["monitor_check_live", "monitor_check_retired"] {
        tokio::time::timeout(Duration::from_secs(5), check_cut(cut))
            .await
            .unwrap();
    }
}

#[tokio::test]
async fn ordinary_read_refresh_stays_with_its_account_transaction_and_document() {
    for cut in [
        "read_refresh_before_reply",
        "read_refresh_before_delivery",
        "read_refresh_delivered",
        "read_refresh_cancel_replaced",
    ] {
        tokio::time::timeout(Duration::from_secs(5), check_cut(cut))
            .await
            .unwrap();
    }
}

async fn refresh_same_generation(c: &Coordinator, memory: &save::Memory, generation: u64) {
    use crate::instance_client::protocol::{ClientAction, ClientRequest};
    memory.allow_one_save();
    let reply = c
        .request(ClientRequest {
            version: 1,
            request_id: "refresh-fixture".into(),
            expected_generation: generation,
            action: ClientAction::RefreshInstances,
        })
        .await;
    assert!(reply.ok && reply.state.generation == generation);
    assert_eq!(reply.state.account.identity.unwrap().id, "fixture-a");
    let stored = memory.read("fixture-a").unwrap().unwrap();
    assert_eq!(
        NativeSession::restore_account(c.transport.clone(), &stored)
            .unwrap()
            .plain_value("session")
            .as_deref(),
        Some("successor")
    );
}

#[tokio::test]
async fn owner_conflict_is_only_a_read_by_the_original_credential_in_the_original_document() {
    for cut in [
        "conflict_read_path",
        "conflict_changed_before_finish",
        "conflict_changed_before_delivery",
        "conflict_closed",
        "conflict_delivered",
    ] {
        tokio::time::timeout(Duration::from_secs(5), check_cut(cut))
            .await
            .unwrap();
    }
}

#[tokio::test(start_paused = true)]
async fn a_qualified_proof_refusal_needs_its_original_delivery_and_a_separate_mail_action() {
    for cut in [
        "proof_offer_drop",
        "proof_offer_successor",
        "proof_offer_account",
        "proof_offer_credential",
        "proof_offer_expired",
        "proof_offer_refreshed",
        "proof_offer_before_mail",
        "proof_mail_drop",
        "proof_mail_replaced",
        "proof_mail_credential",
        "proof_mail_limited",
        "proof_mail_limited_replaced",
        "proof_mail_limited_credential",
        "proof_start_limit",
        "proof_start_limit_replaced",
        "proof_start_limit_credential",
        "proof_start_limit_drop",
    ] {
        // The fixture ticket lasts five minutes. Advancing only Tokio's clock
        // exercises its real monotonic deadline, without sleeping or changing the ticket.
        tokio::time::timeout(Duration::from_secs(330), check_cut(cut))
            .await
            .unwrap_or_else(|_| panic!("timed out at {cut}"));
    }
}

#[tokio::test(start_paused = true)]
async fn an_undelivered_publication_expires_without_holding_the_next_claim() {
    tokio::time::timeout(Duration::from_secs(60), check_cut("delivery_expired"))
        .await
        .unwrap();
}

async fn check_cut(cut: &'static str) {
    let root = tempfile::tempdir().unwrap();
    let store = ConnectionStore::new(root.path().join("connection.json"));
    let mut record = store.load("fixture computer").unwrap();
    let review = cut.strip_prefix("proof_start_review_");
    let monitors_descriptor = cut.starts_with("monitor_") || cut.starts_with("proof_start_monitor_");
    let adopting = monitors_descriptor
        || cut == "proof_start_bound"
        || cut.starts_with("proof_start_auto_save")
        || cut.starts_with("proof_start_save_")
        || review.is_some()
        || cut.starts_with("read_refresh_");
    let memory = Arc::new(save::Memory::default());
    let mut state = ClientState::new("fixture computer".into(), "0.1.0".into(), json!({}));
    let a = Account {
        id: "fixture-a".into(),
        email: "fixture@example.test".into(),
    };
    state.account.identity = Some(a.clone());
    state.account.email = Some(a.email.clone());
    state.account.status = AccountStatus::SignedIn;
    let (m, mut peer, expiry) = peer(&a.id);
    let (reply, wait) = oneshot::channel();
    let (config_reply, config_wait) = oneshot::channel();
    let (start_reply, start_wait) = oneshot::channel();
    let (forward_reply, forward_wait) = oneshot::channel();
    let hosted = Arc::new(Hosted {
        expiry,
        grant: Mutex::new(Some(wait)),
        sent: Notify::new(),
        require_proof: cut.starts_with("proof_"),
        config: Mutex::new(Some(config_wait)),
        discovering: Notify::new(),
        mails: AtomicU64::new(0),
        start: Mutex::new(Some(start_wait)),
        starting: Notify::new(),
        forward: Mutex::new(Some(forward_wait)),
        forwarding: Notify::new(),
        starts_sent: AtomicU64::new(0),
        codes_sent: AtomicU64::new(0),
        reads: AtomicU64::new(0),
        unknown: cut.starts_with("proof_start_unknown"),
        review,
        grants: AtomicU64::new(0),
        publication_case: cut,
        owner_reads: AtomicU64::new(0),
        observing: Notify::new(),
        resume_observation: Notify::new(),
        ticket_reads: AtomicU64::new(0),
        renewals: AtomicU64::new(0),
        factors: AtomicU64::new(0),
        factor_accepted: std::sync::atomic::AtomicBool::new(false),
        factor_entered: Notify::new(),
        factor_release: Notify::new(),
        factor_publication_read: Notify::new(),
        release_publication_read: Notify::new(),
        setups: AtomicU64::new(0),
        setup_entered: Notify::new(),
        setup_release: Notify::new(),
        platform: Default::default(),
    });
    record.account_id = Some(a.id.clone());
    store.save(&record).unwrap();
    let credentials: Arc<dyn Credentials> = if adopting { memory.clone() } else { Arc::new(NoPlatform) };
    let view: Arc<dyn ClientView> = if adopting { memory.clone() } else { Arc::new(NoPlatform) };
    let c = Arc::new(Coordinator::new(
        state,
        record,
        store,
        hosted.clone(),
        credentials,
        if review.is_some_and(|r| r.starts_with("factor_pk_")) {
            hosted.clone()
        } else {
            Arc::new(NoPlatform)
        },
        view,
    ));
    if monitors_descriptor {
        // Seed the fixture before its first document; no navigation or view invalidation.
        c.inner.lock().unwrap().local = Some(NativeSession::new(
            "http://127.0.0.1:1984".parse().unwrap(),
            hosted.clone(),
        ));
    }
    let generation = c.state().generation;
    let doc = c.claim_document(generation).unwrap();
    let caller = doc.caller().unwrap();
    let epoch = Epoch::new(c.generation.clone(), generation);
    let (mut flow, state) = {
        let mut i = c.inner.lock().unwrap();
        i.record.account_id = Some(a.id.clone());
        i.account.resumes = Some(a.id.clone());
        let origin = i.account.session.origin.clone();
        let mut fixture = NativeSession::new(origin.clone(), hosted.clone());
        fixture.store_cookies(
            vec![cookie::Cookie::parse("session=synthetic; Path=/; HttpOnly; Secure")
                .unwrap()
                .into_owned()],
            &origin,
        );
        if cut == "conflict_read_path" {
            fixture.store_cookies(
                vec![cookie::Cookie::parse("narrow=fixture; Path=/api/mobile; Secure")
                    .unwrap()
                    .into_owned()],
                &origin,
            );
        }
        let saved = fixture.persist().unwrap();
        i.account.session = NativeSession::restore_account(hosted.clone(), &saved).unwrap();
        if adopting {
            memory.seed(saved);
        }
        (i.account.for_claim(epoch.clone()), i.state.account.clone())
    };
    let open = c
        .reserve_claim(&caller, epoch.clone())
        .unwrap()
        .deliver()
        .unwrap()
        .unwrap();
    let receipt = opaque(open["receipt"].as_str().unwrap()).unwrap();
    let _stop = c
        .claims
        .lock()
        .unwrap()
        .begin(receipt, &a, oneshot::channel().0)
        .unwrap();
    let mut claim = HostedClaim::new(m, epoch.clone(), caller.epoch.clone(), &state).unwrap();
    let read = {
        let pending = claim.read(&mut flow, &state, claim.revision(), None);
        tokio::pin!(pending);
        if cut == "read_refresh_before_reply" {
            tokio::select! { _ = &mut pending => panic!("held review returned"), _ = hosted.observing.notified() => () }
            refresh_same_generation(&c, &memory, generation).await;
            hosted.resume_observation.notify_one();
        }
        pending.await
    };
    if cut == "read_refresh_before_reply" {
        assert!(read.is_err() && caller.check().is_err());
        assert!(c
            .confirm_claim(&caller, generation, receipt, claim.revision())
            .await
            .is_err());
        assert_eq!(
            c.inner
                .lock()
                .unwrap()
                .account
                .session
                .plain_value("session")
                .as_deref(),
            Some("successor")
        );
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        peer.assert_unarmed(); // This fixture still holds the borrowed review.
        drop(claim);
        assert!(peer.arm().await.is_err());
        return;
    }
    if cut == "conflict_read_path" {
        assert_eq!(read.err().unwrap().code, "decision_changed");
        peer.assert_unarmed();
        return;
    }
    read.unwrap();
    let revision = claim.revision();
    let replace_credential = || {
        let mut inner = c.inner.lock().unwrap();
        let origin = inner.account.session.origin.clone();
        let mut jar = NativeSession::new(origin.clone(), hosted.clone());
        jar.store_cookies(
            vec![cookie::Cookie::parse("session=successor; Path=/; Secure")
                .unwrap()
                .into_owned()],
            &origin,
        );
        inner.account.session = NativeSession::restore_account(hosted.clone(), &jar.persist().unwrap()).unwrap();
    };
    if cut == "conflict_changed_before_finish" {
        replace_credential();
    }
    let mut borrow = Borrow {
        owner: &c.claims,
        receipt,
        returned: false,
    };
    let read_reply = c.finish_claim_review(&caller, epoch, claim, flow, &mut borrow, None);
    drop(borrow);
    if cut == "conflict_changed_before_finish" {
        assert!(read_reply.is_err());
        assert_eq!(
            c.inner
                .lock()
                .unwrap()
                .account
                .session
                .plain_value("session")
                .as_deref(),
            Some("successor")
        );
        assert!(peer.arm().await.is_err());
        return;
    }
    let read_reply = read_reply.unwrap();
    if cut.starts_with("read_refresh_") {
        peer.assert_unarmed();
        assert_eq!(
            c.inner
                .lock()
                .unwrap()
                .account
                .session
                .plain_value("session")
                .as_deref(),
            Some("from-review")
        );
        // Receipt plus revision is not confirmation until this reply passes delivery.
        assert!(c.confirm_claim(&caller, generation, receipt, revision).await.is_err());
        match cut {
            "read_refresh_delivered" => {
                let view = read_reply.deliver().unwrap().unwrap();
                assert_eq!(opaque(view["revision"].as_str().unwrap()).unwrap(), revision);
                assert_eq!(view["screen"]["state"], "new");
                peer.assert_unarmed();
            }
            "read_refresh_cancel_replaced" => {
                c.claims.lock().unwrap().cancel(receipt).unwrap();
                let next_doc = c.claim_document(generation).unwrap();
                let next = next_doc.caller().unwrap();
                let opened = c
                    .reserve_claim(&next, Epoch::new(c.generation.clone(), generation))
                    .unwrap()
                    .deliver()
                    .unwrap()
                    .unwrap();
                let successor = opaque(opened["receipt"].as_str().unwrap()).unwrap();
                assert!(read_reply.deliver().is_err());
                assert!(c.confirm_claim(&next, generation, successor, revision).await.is_err());
                assert!(next.monitoring() && peer.arm().await.is_err());
            }
            "read_refresh_before_delivery" => {
                refresh_same_generation(&c, &memory, generation).await;
                assert!(read_reply.deliver().is_err());
                assert!(c.confirm_claim(&caller, generation, receipt, revision).await.is_err());
                assert!(peer.arm().await.is_err());
                assert_eq!(
                    c.inner
                        .lock()
                        .unwrap()
                        .account
                        .session
                        .plain_value("session")
                        .as_deref(),
                    Some("successor")
                );
            }
            _ => unreachable!(),
        }
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        return;
    }
    if cut.starts_with("conflict_") {
        peer.assert_unarmed();
        assert_eq!(
            c.inner
                .lock()
                .unwrap()
                .account
                .session
                .plain_value("session")
                .as_deref(),
            Some("synthetic")
        );
        if cut == "conflict_changed_before_delivery" {
            replace_credential();
        }
        if cut == "conflict_closed" {
            caller.retire();
        }
        let delivered = read_reply.deliver();
        if cut == "conflict_delivered" {
            let value = delivered.unwrap().unwrap();
            assert_eq!(
                value,
                json!({"revision":revision.to_string(),"account_email":"fixture@example.test",
                                    "device_name":"fixture computer","screen":{"state":"owner_conflict"}})
            );
            // Delivering this revision did not authorize a decision or prefix edit.
            // Both must refuse before borrowing the helper, not as a terminal reply
            // which consumes the original receipt when the shell drops it.
            for action in [
                json!({"type":"confirm", "receipt":receipt.to_string(), "revision":revision.to_string()}),
                json!({"type":"check", "revision":revision.to_string(), "prefix":"spare"}),
            ] {
                assert!(output::dispatch(&c, &caller, generation, action).await.is_err());
                assert!(caller.monitoring());
                peer.assert_unarmed();
            }
            assert_eq!(hosted.ticket_reads.load(Ordering::SeqCst), 1);
            let cancelled = output::dispatch(
                &c,
                &caller,
                generation,
                json!({"type":"cancel", "receipt":receipt.to_string()}),
            )
            .await
            .unwrap();
            assert!(cancelled.deliver().unwrap().is_none());
            assert!(peer.arm().await.is_err());
        } else {
            assert!(delivered.is_err());
        }
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        return;
    }
    if cut.starts_with("monitor_check_") {
        read_reply.deliver().unwrap().unwrap();
        let refresh = c.refresh_local();
        tokio::pin!(refresh);
        tokio::select! { _ = &mut refresh => panic!("descriptor read not held"), _ = hosted.observing.notified() => () }
        let check = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type":"check", "revision":revision.to_string(), "prefix":"desk"}),
        );
        tokio::pin!(check);
        tokio::select! { biased; _ = &mut check => panic!("check did not queue behind monitor"), _ = tokio::task::yield_now() => () }
        assert_eq!(hosted.ticket_reads.load(Ordering::SeqCst), 1);
        if cut == "monitor_check_retired" {
            caller.retire();
        }
        hosted.resume_observation.notify_one();
        refresh.await;
        if cut == "monitor_check_retired" {
            assert!(check.await.is_err());
            assert_eq!(hosted.ticket_reads.load(Ordering::SeqCst), 1);
        } else {
            let reply = check.await.unwrap().deliver().unwrap().unwrap();
            assert!(reply["revision"].is_string());
            assert_eq!(hosted.ticket_reads.load(Ordering::SeqCst), 2);
        }
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        return;
    }
    if cut.starts_with("check_error_") {
        read_reply.deliver().unwrap().unwrap();
        output::check(&c, &caller, generation, receipt, revision, cut).await;
        assert!(peer.arm().await.is_err());
        assert_eq!(hosted.ticket_reads.load(Ordering::SeqCst), 2);
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        return;
    }
    let host = output::host();
    let dispatch = |action| {
        c.claim_review(
            &host,
            &caller,
            "en",
            ClaimRequest {
                expected_generation: generation,
                action,
            },
        )
    };
    let confirm = |r: Uuid| {
        dispatch(ClaimAction::Confirm {
            receipt: r.to_string(),
            revision: revision.to_string(),
        })
    };
    assert!(confirm(receipt).await.is_err()); // generated but not released
    assert!(read_reply.deliver().unwrap().is_some());
    assert!(confirm(Uuid::new_v4()).await.is_err());
    if cut == "no_saved_owner_at_confirm" {
        c.inner.lock().unwrap().record.account_id = None;
        assert!(confirm(receipt).await.is_err());
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        peer.assert_unarmed();
        return;
    }
    let decision = confirm(receipt);
    tokio::pin!(decision);
    if cut.starts_with("monitor_confirm_") {
        let refresh = c.refresh_local();
        tokio::pin!(refresh);
        tokio::select! { _ = &mut refresh => panic!("descriptor read was not held"), _ = hosted.observing.notified() => () }
        tokio::select! { biased; _ = &mut decision => panic!("confirm did not wait"), _ = tokio::task::yield_now() => () }
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
        peer.assert_unarmed();
        if cut == "monitor_confirm_retired" {
            caller.retire();
        }
        hosted.resume_observation.notify_one();
        refresh.await;
        if cut == "monitor_confirm_retired" {
            assert!(decision.await.is_err());
            assert_eq!(hosted.grants.load(Ordering::SeqCst), 0);
            assert!(peer.arm().await.is_err());
            return;
        }
    }
    tokio::select! { _ = &mut decision => panic!("grant response was held"), _ = hosted.sent.notified() => () }
    let unlocked = || {
        assert!(c.operation.try_lock().is_ok());
        assert!(c.credential_io.try_lock().is_ok());
        assert!(c.inner.try_lock().is_ok());
        assert!(c.claims.try_lock().is_ok());
    };
    unlocked();
    assert!(confirm(receipt).await.is_err());
    if cut == "http" {
        c.claims.lock().unwrap().cancel(receipt).unwrap();
        let next = c.claim_document(generation).unwrap();
        let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
        reply.send(()).unwrap();
        assert!(decision.await.is_err());
        assert!(peer.arm().await.is_err());
        assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
        drop(next);
        return;
    }
    if cut.starts_with("monitor_grant_") {
        let refresh = c.refresh_local();
        tokio::pin!(refresh);
        tokio::select! { _ = &mut refresh => panic!("descriptor read was not held"), _ = hosted.observing.notified() => () }
        reply.send(()).unwrap();
        tokio::select! { biased; _ = &mut decision => panic!("grant did not wait for descriptor read"), _ = tokio::task::yield_now() => () }
        peer.assert_unarmed();
        if cut == "monitor_grant_retired" {
            caller.retire();
            assert!(decision.await.is_err());
            hosted.resume_observation.notify_one();
            refresh.await;
            assert!(peer.arm().await.is_err());
        } else {
            hosted.resume_observation.notify_one();
            refresh.await;
            tokio::select! { _ = &mut decision => panic!("missing arm"), arm = peer.arm() => { arm.unwrap(); } }
            peer.finish.send(Ok(MachineOutcome::Declined)).ok().unwrap();
            assert_eq!(
                decision.await.unwrap().deliver().unwrap(),
                Some(json!({"state":"declined"}))
            );
        }
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
        return;
    }
    if cut == "busy_after_grant" {
        let _ordinary_transaction = c.operation.try_lock().unwrap();
        reply.send(()).unwrap();
        assert_eq!(decision.await.err().unwrap().code, "stale_generation");
        assert!(peer.arm().await.is_err());
        assert!(!caller.monitoring());
        return;
    }
    reply.send(()).unwrap();
    if cut.starts_with("name_race_") {
        let pending = decision.await.unwrap();
        peer.assert_unarmed();
        assert!(confirm(receipt).await.is_err());
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
        let check = |r: Uuid| {
            dispatch(ClaimAction::Check {
                revision: r.to_string(),
                prefix: "spare".into(),
            })
        };
        assert!(check(revision).await.is_err());
        if cut == "name_race_drop" {
            drop(pending);
            assert!(peer.arm().await.is_err());
            return;
        }
        if cut == "name_race_replaced" {
            caller.retire();
            let next = c.claim_document(generation).unwrap();
            assert_eq!(pending.deliver().unwrap_err().code, "stale_generation");
            assert!(next.caller().unwrap().monitoring() && peer.arm().await.is_err());
            return;
        }
        if cut == "name_race_credential" {
            replace_credential();
            assert_eq!(pending.deliver().unwrap_err().code, "stale_generation");
            assert!(peer.arm().await.is_err());
            return;
        }
        let taken = pending.deliver().unwrap().unwrap();
        let edit = opaque(taken["revision"].as_str().unwrap()).unwrap();
        assert_eq!(taken, json!({"state":"name_taken","revision":edit.to_string()}));
        assert_ne!(edit, revision);
        let accept = |r: Uuid| {
            dispatch(ClaimAction::Confirm {
                receipt: receipt.to_string(),
                revision: r.to_string(),
            })
        };
        assert!(accept(edit).await.is_err() && check(revision).await.is_err());
        assert_eq!(hosted.ticket_reads.load(Ordering::SeqCst), 1);
        let fresh = check(edit).await.unwrap().deliver().unwrap().unwrap();
        let replacement = opaque(fresh["revision"].as_str().unwrap()).unwrap();
        assert_eq!(fresh["screen"]["prefix"], "spare");
        assert_ne!(replacement, edit);
        assert!(accept(edit).await.is_err());
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
        peer.assert_unarmed();
        let second = accept(replacement);
        tokio::pin!(second);
        let arm = tokio::select! { _=&mut second=>panic!("unreleased machine result"), arm=peer.arm()=>arm.unwrap() };
        assert_eq!(arm["hostname"], "spare-app.avibe.bot");
        peer.finish.send(Ok(MachineOutcome::Declined)).ok().unwrap();
        assert_eq!(
            second.await.unwrap().deliver().unwrap(),
            Some(json!({"state":"declined"}))
        );
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 2);
        return;
    }
    if hosted.require_proof {
        let pending_offer = decision.await.unwrap();
        assert!(caller.monitoring());
        peer.assert_unarmed();
        let send = |id: Uuid| {
            dispatch(ClaimAction::SendProofCode {
                receipt: receipt.to_string(),
                offer: id.to_string(),
            })
        };
        assert!(send(revision).await.is_err());
        assert!(confirm(receipt).await.is_err());
        assert!(hosted.config.lock().unwrap().is_some());
        assert_eq!(hosted.mails.load(Ordering::SeqCst), 0);
        if matches!(
            cut,
            "proof_offer_drop"
                | "proof_offer_successor"
                | "proof_offer_account"
                | "proof_offer_credential"
                | "proof_offer_expired"
        ) {
            match cut {
                "proof_offer_drop" => drop(pending_offer),
                "proof_offer_successor" => {
                    c.claims.lock().unwrap().cancel(receipt).unwrap();
                    let next = c.claim_document(generation).unwrap();
                    let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
                    assert!(pending_offer.deliver().is_err());
                    assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
                    drop(next);
                }
                _ => {
                    match cut {
                        "proof_offer_account" => {
                            c.inner.lock().unwrap().state.account.identity = Some(Account {
                                id: "fixture-b".into(),
                                email: a.email.clone(), // Same mailbox is not the original account.
                            });
                        }
                        "proof_offer_credential" => replace_credential(),
                        "proof_offer_expired" => tokio::time::advance(Duration::from_secs(301)).await,
                        _ => unreachable!(),
                    }
                    assert!(pending_offer.deliver().is_err());
                }
            }
            assert!(!caller.monitoring());
            assert!(peer.arm().await.is_err());
            assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
            assert!(hosted.config.lock().unwrap().is_some() && hosted.mails.load(Ordering::SeqCst) == 0);
            return;
        }
        let offered = pending_offer.deliver().unwrap().unwrap();
        let offer = opaque(offered["offer"].as_str().unwrap()).unwrap();
        assert_eq!(
            offered,
            json!({"state":"confirmation_required", "offer":offer.to_string()})
        );
        assert_ne!(offer, revision);
        assert!(hosted.config.lock().unwrap().is_some() && hosted.mails.load(Ordering::SeqCst) == 0);
        if cut == "proof_offer_refreshed" {
            assert_eq!(
                c.inner
                    .lock()
                    .unwrap()
                    .account
                    .session
                    .plain_value("session")
                    .as_deref(),
                Some("from-refusal")
            );
        }
        let sending = send(offer);
        tokio::pin!(sending);
        tokio::select! { _ = &mut sending => panic!("discovery was held"), _ = hosted.discovering.notified() => () }
        unlocked();
        assert!(send(offer).await.is_err());
        if cut == "proof_cancel" {
            c.claims.lock().unwrap().cancel(receipt).unwrap();
            let next = c.claim_document(generation).unwrap();
            let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
            config_reply.send(()).unwrap();
            assert!(sending.await.is_err());
            assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
            drop(next);
        } else if cut == "proof_offer_before_mail" {
            replace_credential();
            config_reply.send(()).unwrap();
            assert_eq!(sending.await.unwrap().deliver().unwrap_err().code, "stale_generation");
            assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
        } else if cut == "proof_busy" {
            let _ordinary_transaction = c.operation.try_lock().unwrap();
            config_reply.send(()).unwrap();
            assert_eq!(sending.await.unwrap().deliver().unwrap_err().code, "stale_generation");
        } else {
            config_reply.send(()).unwrap();
            let mail = sending.await.unwrap();
            // No code submission is admitted on the mail handle, including while
            // the issuer has already answered but the shell has not released it.
            assert!(c
                .prepare_proof_code(&caller, generation, receipt, offer, "000001")
                .await
                .is_err());
            assert!(send(offer).await.is_err());
            if cut.starts_with("proof_mail_") {
                assert!(hosted.start.lock().unwrap().is_some());
                if cut == "proof_mail_drop" {
                    drop(mail);
                } else if cut.ends_with("replaced") {
                    caller.retire();
                    let next = c.claim_document(generation).unwrap();
                    let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
                    let err = mail.deliver().unwrap_err();
                    assert_eq!((err.code.as_str(), err.retry_after_seconds), ("stale_generation", None));
                    assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
                    drop(next);
                } else {
                    if cut.ends_with("credential") {
                        replace_credential();
                    }
                    let err = mail.deliver().unwrap_err();
                    let expected = if cut == "proof_mail_limited" {
                        ("rate_limited", Some(47))
                    } else {
                        ("stale_generation", None)
                    };
                    assert_eq!((err.code.as_str(), err.retry_after_seconds), expected);
                }
                assert!(send(offer).await.is_err());
                assert!(!caller.monitoring());
                assert!(peer.arm().await.is_err());
                assert_eq!(hosted.mails.load(Ordering::SeqCst), 1);
                return;
            }
            let accepted = if cut == "proof_start_monitor_live" {
                let refresh = c.refresh_local();
                tokio::pin!(refresh);
                tokio::select! { _ = &mut refresh => panic!("descriptor not held"), _ = hosted.observing.notified() => () }
                // Direct delivery is synchronous. A monitor does not write the
                // account and must not make this original reply undeliverable.
                let before = memory.changed.load(Ordering::SeqCst);
                let accepted = mail.deliver().unwrap().unwrap();
                assert_eq!(
                    memory.changed.load(Ordering::SeqCst),
                    before,
                    "private mail receipt broadcast"
                );
                hosted.resume_observation.notify_one();
                refresh.await;
                assert_eq!(
                    memory.changed.load(Ordering::SeqCst),
                    before + 1,
                    "descriptor publication"
                );
                accepted
            } else {
                mail.deliver().unwrap().unwrap()
            };
            let delivery = opaque(accepted["delivery"].as_str().unwrap()).unwrap();
            assert_eq!(
                accepted,
                json!({"state":"mail_accepted", "delivery":delivery.to_string()})
            );
            assert_ne!(delivery, offer);
            assert!(send(offer).await.is_err());
            assert!(send(delivery).await.is_err());
            assert!(confirm(receipt).await.is_err());
            peer.assert_unarmed();
            if cut.starts_with("proof_start_") {
                if matches!(cut, "proof_start_drop" | "proof_start_no_owner") {
                    let preparing = c.prepare_proof_code(&caller, generation, receipt, delivery, "000001");
                    tokio::pin!(preparing);
                    tokio::select! { _ = &mut preparing => panic!("start was held"), _ = hosted.starting.notified() => () }
                    start_reply.send(()).unwrap();
                    let proof::StartOutcome::Ready(prepared) = preparing.await.unwrap() else {
                        panic!("expected a prepared start")
                    };
                    if cut == "proof_start_no_owner" {
                        c.inner.lock().unwrap().account.resumes = None;
                        assert!(c.forward_proof_code(*prepared).await.is_err());
                    } else {
                        drop(prepared);
                    }
                    assert!(hosted.forward.lock().unwrap().is_some());
                    assert_eq!(hosted.mails.load(Ordering::SeqCst), 1);
                    assert!(peer.arm().await.is_err());
                    return;
                }
                let submit = |code: &str| {
                    dispatch(ClaimAction::SubmitProofCode {
                        receipt: receipt.to_string(),
                        delivery: delivery.to_string(),
                        code: code.to_owned(),
                    })
                };
                assert_eq!(submit("０００００１").await.err().unwrap().code, "invalid_or_expired");
                let start = submit("000001");
                tokio::pin!(start);
                tokio::select! { _ = &mut start => panic!("start was held"), _ = hosted.starting.notified() => () }
                unlocked();
                assert!(submit("000001").await.is_err());
                match cut {
                    limited if limited.starts_with("proof_start_limit") => {
                        start_reply.send(()).unwrap();
                        let refusal = start.await.expect("admitted refusal, not a shell admission error");
                        assert!(submit("000001").await.is_err());
                        match limited {
                            "proof_start_limit" => {
                                let err = refusal.deliver().unwrap_err();
                                assert_eq!(
                                    (err.code.as_str(), err.retry_after_seconds),
                                    ("rate_limited", Some(280))
                                );
                                assert_eq!(serde_json::to_value(&err).unwrap()["retry_after_seconds"], 280);
                                tokio::time::advance(Duration::from_secs(255)).await;
                                let remaining = submit("000001").await.err().expect("still cooling down");
                                assert_eq!(remaining.retry_after_seconds, Some(25));
                                assert_eq!(hosted.starts_sent.load(Ordering::SeqCst), 1);
                                tokio::time::advance(Duration::from_secs(26)).await;
                                assert_eq!(hosted.starts_sent.load(Ordering::SeqCst), 1);
                                assert_eq!(
                                    submit("000001").await.unwrap().deliver().unwrap_err().code,
                                    "rate_limited"
                                );
                                assert_eq!(hosted.starts_sent.load(Ordering::SeqCst), 2);
                                // The second delivered refusal keeps the original delivery and
                                // helper live. An empty arm channel is not a closed channel.
                                peer.assert_unarmed();
                                assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
                                c.claims.lock().unwrap().cancel(receipt).unwrap();
                            }
                            "proof_start_limit_replaced" => {
                                caller.retire();
                                let _next = c.claim_document(generation).unwrap();
                                let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
                                let err = refusal.deliver().unwrap_err();
                                assert_eq!((err.code.as_str(), err.retry_after_seconds), ("stale_generation", None));
                                assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
                            }
                            "proof_start_limit_credential" => {
                                replace_credential();
                                let err = refusal.deliver().unwrap_err();
                                assert_eq!((err.code.as_str(), err.retry_after_seconds), ("stale_generation", None));
                            }
                            _ => {
                                drop(refusal);
                                assert!(submit("000001").await.is_err());
                            }
                        }
                        assert_eq!(hosted.codes_sent.load(Ordering::SeqCst), 0);
                        assert_eq!(hosted.mails.load(Ordering::SeqCst), 1);
                        assert!(peer.arm().await.is_err());
                        return;
                    }
                    "proof_start_cancel" => {
                        c.claims.lock().unwrap().cancel(receipt).unwrap();
                        let next = c.claim_document(generation).unwrap();
                        let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
                        start_reply.send(()).unwrap();
                        assert!(start.await.is_err());
                        assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
                        drop(next);
                    }
                    "proof_start_monitor_live" | "proof_start_monitor_retired" => {
                        let refresh = c.refresh_local();
                        tokio::pin!(refresh);
                        tokio::select! { _ = &mut refresh => panic!("descriptor not held"), _ = hosted.observing.notified() => () }
                        assert!(c.operation.try_lock().is_err()); // still excludes an ordinary transaction
                        assert!(c.operation.claim.try_lock().is_ok()); // not an account writer
                        start_reply.send(()).unwrap();
                        tokio::select! { biased; _ = &mut start => panic!("prepared result did not wait"), _ = tokio::task::yield_now() => () }
                        assert_eq!(hosted.codes_sent.load(Ordering::SeqCst), 0);
                        if cut == "proof_start_monitor_retired" {
                            caller.retire();
                            assert!(start.await.is_err());
                            hosted.resume_observation.notify_one();
                            refresh.await;
                            assert_eq!(hosted.codes_sent.load(Ordering::SeqCst), 0);
                        } else {
                            hosted.resume_observation.notify_one();
                            refresh.await;
                            tokio::select! { _ = &mut start => panic!("forward not held"), _ = hosted.forwarding.notified() => () }
                            forward_reply.send(()).unwrap();
                            drop(start.await.unwrap());
                            assert_eq!(hosted.codes_sent.load(Ordering::SeqCst), 1);
                        }
                        assert_eq!(hosted.starts_sent.load(Ordering::SeqCst), 1);
                        assert_eq!(hosted.mails.load(Ordering::SeqCst), 1);
                        assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
                        return;
                    }
                    "proof_start_busy" => {
                        let _ordinary = c.operation.try_lock().unwrap();
                        start_reply.send(()).unwrap();
                        assert!(start.await.is_err());
                    }
                    _ => {
                        start_reply.send(()).unwrap();
                        assert!(confirm(receipt).await.is_err());
                        tokio::select! { _ = &mut start => panic!("code response was held"), _ = hosted.forwarding.notified() => () }
                        unlocked();
                        let late_failure = cut.starts_with("proof_start_unknown_");
                        let after_save = cut.starts_with("proof_start_auto_save_direct");
                        if review.is_none() && !late_failure && !after_save {
                            caller.retire();
                        } // sheet closure cannot cancel a dispatched account transaction
                        if cut == "proof_start_retired" {
                            let _inner = c.inner.lock().unwrap();
                            c.supersede_binding(); // same account, same generation, different transaction
                        }
                        if cut == "proof_start_auto_save_refused" {
                            memory.refuse_one_save();
                        } else if cut.starts_with("proof_start_auto_save") {
                            memory.allow_one_save();
                        }
                        forward_reply.send(()).unwrap();
                        let mut direct = start.await.unwrap();
                        if review == Some("email_retry") {
                            assert!(submit("000003").await.is_err(), "wrong-code result still undelivered");
                            assert_eq!(direct.deliver().unwrap_err().code, "invalid_or_expired");
                            assert_eq!(hosted.starts_sent.load(Ordering::SeqCst), 1);
                            assert_eq!(hosted.codes_sent.load(Ordering::SeqCst), 1);
                            direct = submit("000003").await.unwrap();
                            assert_eq!(hosted.mails.load(Ordering::SeqCst), 1);
                            assert_eq!(hosted.starts_sent.load(Ordering::SeqCst), 2);
                            assert_eq!(hosted.codes_sent.load(Ordering::SeqCst), 2);
                        }
                        assert!(dispatch(ClaimAction::ReviewAfterProof {
                            receipt: receipt.to_string(),
                            submission: delivery.to_string()
                        })
                        .await
                        .is_err());
                        if adopting {
                            if after_save {
                                recovery::auto(&c, &hosted, &memory, false).await;
                                if cut.ends_with("_changed") {
                                    replace_credential();
                                    assert_eq!(direct.deliver().unwrap_err().code, "stale_generation");
                                } else {
                                    output::submission(direct.deliver().unwrap());
                                    // its own publication, not the old jar
                                }
                                assert!(submit("000001").await.is_err());
                                return;
                            }
                            let projected = direct.deliver();
                            let submitted = if review.is_some() {
                                Some(output::submission(projected.unwrap()))
                            } else {
                                assert_eq!(projected.unwrap_err().code, "stale_generation");
                                None
                            };
                            if cut.starts_with("proof_start_auto_save") {
                                recovery::auto(&c, &hosted, &memory, cut.ends_with("_refused")).await;
                                assert!(peer.arm().await.is_err());
                                return;
                            }
                            let saved_stage = recovery::read_once(&c).await;
                            assert_eq!(saved_stage["state"], "available");
                            assert_eq!(hosted.reads.load(Ordering::SeqCst), 2);
                            if let Some(cut) = review {
                                review::exercise(
                                    &c,
                                    &memory,
                                    &hosted,
                                    peer,
                                    &caller,
                                    (receipt, revision, submitted.unwrap()),
                                    cut,
                                )
                                .await;
                                return;
                            }
                            save::exercise(&c, &memory, cut).await;
                            assert_eq!(hosted.reads.load(Ordering::SeqCst), 2);
                        } else {
                            if cut.ends_with("_credential") {
                                replace_credential();
                            }
                            let next = (cut == "proof_start_unknown_successor").then(|| {
                                caller.retire();
                                let doc = c.claim_document(generation).unwrap();
                                let next = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
                                (doc, next)
                            });
                            let error = direct.deliver().unwrap_err();
                            assert_eq!(
                                error.code,
                                if matches!(cut, "proof_start_unknown_live" | "proof_start_unknown_limited") {
                                    "code_delivery_unknown"
                                } else {
                                    "stale_generation"
                                }
                            );
                            if let Some((_doc, next)) = next {
                                assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, next);
                            }
                            assert!(submit("000001").await.is_err());
                            assert!(!c.binding.lock().unwrap().occupied());
                            assert_eq!(hosted.reads.load(Ordering::SeqCst), 0);
                        }
                    }
                }
            } else {
                c.claims.lock().unwrap().cancel(receipt).unwrap();
            }
        }
        assert_eq!(
            hosted.mails.load(Ordering::SeqCst),
            if matches!(cut, "proof_cancel" | "proof_busy" | "proof_offer_before_mail") {
                0
            } else {
                1
            }
        );
        assert!(peer.arm().await.is_err());
        return;
    }
    if cut.starts_with("grant_denied_") {
        let pending = decision.await.unwrap();
        assert!(peer.arm().await.is_err());
        assert!(caller.monitoring());
        if cut == "grant_denied_replaced" {
            caller.retire();
            let next = c.claim_document(generation).unwrap();
            let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
            assert_eq!(pending.deliver().unwrap_err().code, "stale_generation");
            assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
            drop(next);
        } else {
            assert_eq!(
                pending.deliver().unwrap_err().code,
                "paired_installation_loopback_required"
            );
        }
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
        return;
    }
    let arm =
        tokio::select! { _ = &mut decision => panic!("machine result was held"), frame = peer.arm() => frame.unwrap() };
    assert_eq!(arm["hostname"], "desk-app.avibe.bot");
    unlocked();
    if cut == "machine" {
        c.window_destroyed();
    }
    if cut.starts_with("decline_") {
        peer.finish.send(Ok(MachineOutcome::Declined)).ok().unwrap();
        let pending = decision.await.unwrap();
        assert!(caller.monitoring());
        if cut == "decline_replaced" {
            caller.retire();
            let next = c.claim_document(generation).unwrap();
            let successor = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
            assert_eq!(pending.deliver().unwrap_err().code, "stale_generation");
            assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, successor);
            drop(next);
        } else if cut == "decline_changed_jar" {
            replace_credential();
            assert_eq!(pending.deliver().unwrap_err().code, "stale_generation");
        } else {
            assert_eq!(pending.deliver().unwrap().unwrap(), json!({"state":"declined"}));
        }
        assert_eq!(hosted.owner_reads.load(Ordering::SeqCst), 0);
        assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
        return;
    }
    let (adoption, nonce, ack) = peer.published();
    if cut == "machine" {
        assert!(decision.await.is_err());
        assert_eq!(hosted.owner_reads.load(Ordering::SeqCst), 0);
    } else if matches!(
        cut,
        "publication_offline"
            | "publication_error_replaced"
            | "publication_absent"
            | "publication_shared"
            | "publication_read_changed"
    ) {
        if cut == "publication_read_changed" {
            tokio::select! { _ = &mut decision => panic!("account GET held"), _ = hosted.observing.notified() => () };
            unlocked();
            c.inner.lock().unwrap().account.session = NativeSession::account(hosted.clone());
            hosted.resume_observation.notify_one();
        }
        let outcome = decision.await;
        if cut == "publication_read_changed" {
            assert_eq!(outcome.err().unwrap().code, "stale_generation");
        } else {
            let pending = outcome.unwrap();
            if cut == "publication_error_replaced" {
                caller.retire();
            }
            let expected = match cut {
                "publication_error_replaced" => "stale_generation",
                "publication_offline" => "account_observation_unavailable",
                _ => "binding_owner_unconfirmed",
            };
            assert_eq!(pending.deliver().unwrap_err().code, expected);
        }
        assert!(nonce.await.is_err()); // not even a readback dispatched on ineligible account evidence
        assert_eq!(hosted.owner_reads.load(Ordering::SeqCst), 1);
    } else {
        let challenge =
            tokio::select! { biased; _=&mut decision=>panic!("original check not acknowledged"), n=nonce=>n.unwrap() };
        assert_eq!(challenge.len(), 32);
        unlocked();
        if cut == "publication_cancel" {
            caller.retire();
        }
        if cut == "publication_changed_jar" {
            // Same subject, record, document and public generation; different ordinary request credential.
            c.inner.lock().unwrap().account.session = NativeSession::account(hosted.clone());
        }
        let _ = ack.send(if cut == "publication_ack_failed" {
            Err(stale())
        } else {
            Ok(())
        });
        let result = decision.await;
        if matches!(cut, "publication_cancel" | "publication_changed_jar") {
            assert!(result.is_err());
        } else {
            let reply = result.unwrap();
            if cut == "delivery_expired" {
                tokio::time::advance(Duration::from_secs(41)).await;
                assert!(!caller.monitoring()); // even retaining the reply cannot keep an expired claim active
            }
            if cut == "delivery_successor" {
                caller.retire();
                let next = c.claim_document(generation).unwrap();
                let next_receipt = c.claims.lock().unwrap().reserve(a.clone()).unwrap();
                assert!(reply.deliver().is_err());
                assert_eq!(c.claims.lock().unwrap().active.as_ref().unwrap().receipt, next_receipt);
                drop(next);
                return;
            }
            if cut == "delivery_changed_document" {
                caller.retire();
            }
            if cut == "delivery_changed_adoption" {
                adoption.send_replace(false);
            }
            if cut == "publication_drop" {
                drop(reply);
            } else if matches!(cut, "complete" | "monitor_confirm_live") {
                assert_eq!(reply.deliver().unwrap().unwrap(), json!({"state":"bound"}));
            } else {
                assert!(reply.deliver().is_err());
            }
        }
    }
    assert_eq!(hosted.grants.load(Ordering::SeqCst), 1);
    assert!(c.claims.lock().unwrap().active.is_none());
}

#[tokio::test]
async fn open_elsewhere_cancels_only_an_idle_choices_review_and_never_interrupts_confirm() {
    struct ChoicesHosted {
        expiry: String,
        choices: Option<Value>,
        hold_grant: Mutex<Option<oneshot::Receiver<()>>>,
        grant_entered: Notify,
    }
    #[async_trait::async_trait]
    impl Transport for ChoicesHosted {
        async fn send(&self, req: Request) -> Result<Response> {
            let mut body = match req.url.path() {
                "/api/v1/claims/read" => json!({
                    "mode": "desktop",
                    "locale": "en",
                    "expires_at": self.expiry,
                    "device_name": "fixture computer",
                    "account_subject": "fixture-a",
                    "account_email": "fixture@example.test",
                    "state": "new",
                    "prefilled_prefix": "desk",
                    "prefix": "desk",
                    "taken": false,
                }),
                "/api/v1/claims/grant" => {
                    self.grant_entered.notify_one();
                    let wait = self.hold_grant.lock().unwrap().take();
                    if let Some(wait) = wait {
                        let _ = wait.await;
                    }
                    json!({"status": "granted", "hostname": "desk-app.avibe.bot"})
                }
                "/api/mobile/session" => json!({
                    "account": {"id": "fixture-a", "email": "fixture@example.test"},
                    "instances": [{"id": "fixture-published", "relationship": "owner"}],
                }),
                other => panic!("unexpected path {other}"),
            };
            if req.url.path() == "/api/v1/claims/read" {
                if let Some(choices) = &self.choices {
                    assert_eq!(
                        req.headers.get("x-avibe-asks").and_then(|v| v.to_str().ok()),
                        Some("choices")
                    );
                    body["choices_on_computer"] = choices.clone();
                }
            }
            Ok(Response {
                status: 200,
                headers: reqwest::header::HeaderMap::new(),
                body: serde_json::to_vec(&body).unwrap(),
            })
        }
    }

    async fn setup_review(
        page_choices: bool,
        choices: Option<Value>,
        hold_grant: Option<oneshot::Receiver<()>>,
    ) -> (
        Arc<Coordinator>,
        ClaimDocument,
        ClaimCaller,
        u64,
        Uuid,
        Uuid,
        crate::instance_client::machine::tests::Peer,
        Arc<ChoicesHosted>,
    ) {
        let (m, peer, expiry) = crate::instance_client::machine::tests::peer_with_choices("fixture-a", page_choices);
        let hosted = Arc::new(ChoicesHosted {
            expiry,
            choices,
            hold_grant: Mutex::new(hold_grant),
            grant_entered: Notify::new(),
        });
        let a = Account {
            id: "fixture-a".into(),
            email: "fixture@example.test".into(),
        };
        let mut client_state = ClientState::new("fixture computer".into(), "0.1.0".into(), json!({}));
        client_state.account.identity = Some(a.clone());
        client_state.account.email = Some(a.email.clone());
        client_state.account.status = AccountStatus::SignedIn;
        let dir = tempfile::tempdir().unwrap();
        let store = ConnectionStore::new(dir.path().join("state.json"));
        let mut record = store.load("fixture computer").unwrap();
        record.account_id = Some(a.id.clone());
        store.save(&record).unwrap();
        let c = Arc::new(Coordinator::new(
            client_state,
            record,
            store,
            hosted.clone(),
            Arc::new(NoPlatform),
            Arc::new(NoPlatform),
            Arc::new(NoPlatform),
        ));
        let generation = {
            let mut i = c.inner.lock().unwrap();
            i.account.resumes = Some(a.id.clone());
            let origin = i.account.session.origin.clone();
            let mut fixture = NativeSession::new(origin.clone(), hosted.clone());
            fixture.store_cookies(
                vec![cookie::Cookie::parse("session=synthetic; Path=/; HttpOnly; Secure")
                    .unwrap()
                    .into_owned()],
                &origin,
            );
            let saved = fixture.persist().unwrap();
            i.account.session = NativeSession::restore_account(hosted.clone(), &saved).unwrap();
            i.state.generation
        };
        let doc = c.claim_document(generation).unwrap();
        let caller = doc.caller().unwrap();
        let epoch = Epoch::new(c.generation.clone(), generation);
        let (mut flow, state) = {
            let i = c.inner.lock().unwrap();
            (i.account.for_claim(epoch.clone()), i.state.account.clone())
        };
        let open = c
            .reserve_claim(&caller, epoch.clone())
            .unwrap()
            .deliver()
            .unwrap()
            .unwrap();
        let receipt = opaque(open["receipt"].as_str().unwrap()).unwrap();
        let _stop = c
            .claims
            .lock()
            .unwrap()
            .begin(receipt, &a, oneshot::channel().0)
            .unwrap();
        let mut claim = HostedClaim::new(m, epoch.clone(), caller.epoch.clone(), &state).unwrap();
        claim.read(&mut flow, &state, claim.revision(), None).await.unwrap();
        let revision = claim.revision();
        let mut borrow = Borrow {
            owner: &c.claims,
            receipt,
            returned: false,
        };
        let review = c
            .finish_claim_review(&caller, epoch, claim, flow, &mut borrow, None)
            .unwrap();
        drop(borrow);
        review.deliver().unwrap().unwrap();
        (c, doc, caller, generation, receipt, revision, peer, hosted)
    }

    // 1. Happy path: awake + choices_on_computer=true cancels the claim and returns the native loopback origin.
    {
        let (c, _doc, caller, generation, receipt, revision, mut peer, _) =
            setup_review(true, Some(json!(true)), None).await;
        let reply = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .unwrap();
        let DeliveredClaim::OpenElsewhere(origin) = reply.deliver_action().unwrap() else {
            panic!("expected OpenElsewhere delivery");
        };
        assert_eq!(origin.as_str(), "http://127.0.0.1:5123");
        assert!(c.claims.lock().unwrap().active.is_none());
        assert!(peer.arm().await.is_err());
        // Cannot repeat or confirm after cancellation.
        assert!(output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .is_err());
        assert!(c.confirm_claim(&caller, generation, receipt, revision).await.is_err());
    }

    // 2. Refused when choices were not offered (false or asleep), leaving the claim intact.
    for (page_choices, choices) in [(true, Some(json!(false))), (false, None)] {
        let (c, _doc, caller, generation, receipt, _, mut peer, _) = setup_review(page_choices, choices, None).await;
        assert!(output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .is_err());
        assert!(c.claims.lock().unwrap().active.is_some());
        peer.assert_unarmed();
    }

    // 3. Refused when Confirm was pressed first: opens nothing, does not cancel Confirm, Confirm finishes bound.
    {
        let (release_grant, hold_grant) = oneshot::channel();
        let (c, _doc, caller, generation, receipt, revision, mut peer, hosted) =
            setup_review(true, Some(json!(true)), Some(hold_grant)).await;
        let confirm = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "confirm", "receipt": receipt.to_string(), "revision": revision.to_string()}),
        );
        tokio::pin!(confirm);
        tokio::select! {
            _ = &mut confirm => panic!("grant was held"),
            _ = hosted.grant_entered.notified() => (),
        }
        // Pressing elsewhere while Confirm is in flight is refused and leaves Confirm intact.
        assert!(output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .is_err());
        assert!(c.claims.lock().unwrap().active.is_some());
        let _ = release_grant.send(());
        let arm = tokio::select! {
            _ = &mut confirm => panic!("publication held"),
            r = peer.arm() => r.unwrap(),
        };
        assert_eq!(arm["hostname"], "desk-app.avibe.bot");
        let (_adoption, nonce, ack) = peer.published();
        let _ = tokio::select! {
            _ = &mut confirm => panic!("recheck held"),
            n = nonce => n.unwrap(),
        };
        ack.send(Ok(())).unwrap();
        assert_eq!(
            confirm.await.unwrap().deliver().unwrap(),
            Some(json!({"state": "bound"}))
        );
    }

    // 4. Undelivered read (Delivery::Unreleased): OpenElsewhere is refused with claim_in_progress
    //    and leaves the pending review deliverable.
    {
        let (m, _peer, expiry) = crate::instance_client::machine::tests::peer_with_choices("fixture-a", true);
        let hosted = Arc::new(ChoicesHosted {
            expiry,
            choices: Some(json!(true)),
            hold_grant: Mutex::new(None),
            grant_entered: Notify::new(),
        });
        let a = Account {
            id: "fixture-a".into(),
            email: "fixture@example.test".into(),
        };
        let mut client_state = ClientState::new("fixture computer".into(), "0.1.0".into(), json!({}));
        client_state.account.identity = Some(a.clone());
        client_state.account.email = Some(a.email.clone());
        client_state.account.status = AccountStatus::SignedIn;
        let dir = tempfile::tempdir().unwrap();
        let store = ConnectionStore::new(dir.path().join("state.json"));
        let mut record = store.load("fixture computer").unwrap();
        record.account_id = Some(a.id.clone());
        store.save(&record).unwrap();
        let c = Arc::new(Coordinator::new(
            client_state,
            record,
            store,
            hosted.clone(),
            Arc::new(NoPlatform),
            Arc::new(NoPlatform),
            Arc::new(NoPlatform),
        ));
        let generation = {
            let mut i = c.inner.lock().unwrap();
            i.account.resumes = Some(a.id.clone());
            let origin = i.account.session.origin.clone();
            let mut fixture = NativeSession::new(origin.clone(), hosted.clone());
            fixture.store_cookies(
                vec![cookie::Cookie::parse("session=synthetic; Path=/; HttpOnly; Secure")
                    .unwrap()
                    .into_owned()],
                &origin,
            );
            let saved = fixture.persist().unwrap();
            i.account.session = NativeSession::restore_account(hosted.clone(), &saved).unwrap();
            i.state.generation
        };
        let doc = c.claim_document(generation).unwrap();
        let caller = doc.caller().unwrap();
        let epoch = Epoch::new(c.generation.clone(), generation);
        let (mut flow, state) = {
            let i = c.inner.lock().unwrap();
            (i.account.for_claim(epoch.clone()), i.state.account.clone())
        };
        let open = c
            .reserve_claim(&caller, epoch.clone())
            .unwrap()
            .deliver()
            .unwrap()
            .unwrap();
        let receipt = opaque(open["receipt"].as_str().unwrap()).unwrap();
        let _stop = c
            .claims
            .lock()
            .unwrap()
            .begin(receipt, &a, oneshot::channel().0)
            .unwrap();
        let mut claim = HostedClaim::new(m, epoch.clone(), caller.epoch.clone(), &state).unwrap();
        claim.read(&mut flow, &state, claim.revision(), None).await.unwrap();
        let mut borrow = Borrow {
            owner: &c.claims,
            receipt,
            returned: false,
        };
        let review = c
            .finish_claim_review(&caller, epoch, claim, flow, &mut borrow, None)
            .unwrap();
        drop(borrow);
        // Before review.deliver(), Delivery is Unreleased: OpenElsewhere must refuse and not cancel it.
        let err = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .err()
        .unwrap();
        assert_eq!(err.code, "claim_in_progress");
        assert!(review.deliver().unwrap().is_some());
    }

    // 5. Window between OpenElsewhere admission and deliver_action(): Confirm overtakes.
    {
        let (release_grant, hold_grant) = oneshot::channel();
        let (c, _doc, caller, generation, receipt, revision, mut peer, hosted) =
            setup_review(true, Some(json!(true)), Some(hold_grant)).await;
        let pending_elsewhere = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .unwrap();
        let confirm = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "confirm", "receipt": receipt.to_string(), "revision": revision.to_string()}),
        );
        tokio::pin!(confirm);
        tokio::select! {
            _ = &mut confirm => panic!("grant was held"),
            _ = hosted.grant_entered.notified() => (),
        }
        // Delivering the already-admitted OpenElsewhere after Confirm took over must fail
        // with claim_in_progress and must NOT cancel Confirm.
        assert_eq!(
            pending_elsewhere.deliver_action().err().unwrap().code,
            "claim_in_progress"
        );
        assert!(c.claims.lock().unwrap().active.is_some());
        let _ = release_grant.send(());
        let arm = tokio::select! {
            _ = &mut confirm => panic!("publication held"),
            r = peer.arm() => r.unwrap(),
        };
        assert_eq!(arm["hostname"], "desk-app.avibe.bot");
        let (_adoption, nonce, ack) = peer.published();
        let _ = tokio::select! {
            _ = &mut confirm => panic!("recheck held"),
            n = nonce => n.unwrap(),
        };
        ack.send(Ok(())).unwrap();
        assert_eq!(
            confirm.await.unwrap().deliver().unwrap(),
            Some(json!({"state": "bound"}))
        );
    }

    // 6. Window between admission and deliver_action(): operation.claim lock held -> claim_in_progress,
    //    leaving the claim intact.
    {
        let (c, _doc, caller, generation, receipt, _, mut peer, _) = setup_review(true, Some(json!(true)), None).await;
        let pending_elsewhere = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .unwrap();
        let held = c.operation.claim.lock().await;
        assert_eq!(
            pending_elsewhere.deliver_action().err().unwrap().code,
            "claim_in_progress"
        );
        drop(held);
        assert!(c.claims.lock().unwrap().active.is_some());
        peer.assert_unarmed();
    }

    // 7. Window between admission and deliver_action(): account generation advances -> stale_generation.
    {
        let (c, _doc, caller, generation, receipt, _, _peer, _) = setup_review(true, Some(json!(true)), None).await;
        let pending_elsewhere = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .unwrap();
        c.generation.fetch_add(1, Ordering::SeqCst);
        assert_eq!(
            pending_elsewhere.deliver_action().err().unwrap().code,
            "stale_generation"
        );
    }

    // 8. Window between admission and deliver_action(): claim expires -> expired, no OpenElsewhere.
    {
        tokio::time::pause();
        let (c, _doc, caller, generation, receipt, _, _peer, _) = setup_review(true, Some(json!(true)), None).await;
        let pending_elsewhere = output::dispatch(
            &c,
            &caller,
            generation,
            json!({"type": "open_elsewhere", "receipt": receipt.to_string()}),
        )
        .await
        .unwrap();
        tokio::time::advance(Duration::from_secs(6 * 60)).await;
        assert_eq!(pending_elsewhere.deliver_action().err().unwrap().code, "expired");
        assert!(c.claims.lock().unwrap().active.is_none());
    }
}
