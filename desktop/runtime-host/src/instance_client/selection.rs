//! Catalog-bound instance OIDC. Queries/codes/cookies never enter public state.
use std::sync::Arc;

use reqwest::{header::LOCATION, Method};
use serde_json::json;
use url::Url;

use super::{
    account::{string, successful_json, AccountFlow, CONTROL_PLANE},
    protocol::*,
    transport::{Epoch, NativeSession, Transport},
};

/// `vibe/ui_server.py::REMOTE_OAUTH_DEVICE_COOKIE_NAME`.
const DEVICE_COOKIE: &str = "__Host-vibe_oauth_device";
/// `vibe/remote_access.py::SESSION_COOKIE_NAME`.
pub(super) const SESSION_COOKIE: &str = "__Host-vibe_remote_session";

/// Two codes end the account's sign-in here (`Coordinator::request`), and only
/// avibe.bot may say them. An instance, or what stands before it, can write
/// anything into its answer.
fn said_by_instance(error: ClientError) -> ClientError {
    match error.code.as_str() {
        "signed_out" | "account_changed" => ClientError::new("request_failed"),
        _ => error,
    }
}

/// What an instance says of a session this run kept (`Selection::recheck`).
pub enum Recheck {
    /// Still this account's there, and readable.
    Ready,
    /// Signed out, expired, another account's, or the instance bound again.
    Refused,
    /// No answer that says either: the session is kept and the opening fails.
    Unavailable(ClientError),
}

#[derive(Clone)]
pub struct Selection {
    pub instance: Instance,
    pub session: NativeSession,
    query: String,
    transaction_state: String,
}

impl Selection {
    /// The instance `id` as the account's current catalog lists it, and its
    /// canonical origin. Every opening asks avibe.bot again.
    pub async fn find(
        account: &mut AccountFlow,
        state: &mut ClientState,
        id: &str,
    ) -> Result<(Instance, Url), ClientError> {
        account.discover(state).await?;
        if state.account.status != AccountStatus::SignedIn {
            return Err(ClientError::new("authentication_required"));
        }
        let instance = state
            .catalog
            .instances
            .iter()
            .find(|instance| instance.id == id)
            .cloned()
            .ok_or_else(|| ClientError::new("instance_access_denied"))?;
        let origin = instance_origin(&instance)?;
        Ok((instance, origin))
    }

    /// A session this run already holds for `instance`. Nothing is shown with
    /// it until `readiness` has checked it with the instance again.
    pub fn resumed(instance: Instance, session: NativeSession) -> Self {
        Self {
            instance,
            session,
            query: String::new(),
            transaction_state: String::new(),
        }
    }

    /// Starts a new sign-in to `instance` at `origin` (from `find`). `device`
    /// is what that instance knows this app by from one run to the next: a
    /// browser keeps this cookie by itself, this app keeps no instance's.
    /// `ended` is the session the instance just refused, shown to it once more
    /// as a browser would: an owner's sign-out of it may still have to end the
    /// account's sign-in, and that is how the instance finds it.
    pub async fn begin(
        instance: Instance,
        origin: Url,
        device: Option<String>,
        ended: Option<String>,
        state: &mut ClientState,
        transport: Arc<dyn Transport>,
        epoch: Epoch,
    ) -> Result<Self, ClientError> {
        let mut session = NativeSession::new(origin.clone(), transport);
        let cookies = [(DEVICE_COOKIE, device), (SESSION_COOKIE, ended)]
            .into_iter()
            .filter_map(|(name, value)| {
                let cookie = cookie::Cookie::build((name, value?));
                Some(cookie.path("/").secure(true).http_only(true).build())
            });
        session.store_cookies(cookies.collect(), &origin);
        session.fence(epoch);
        let response = session.request(Method::GET, "/auth/login?next=/", None).await?;
        if !matches!(response.status, 302 | 303 | 307) {
            return Err(ClientError::new("instance_authorization_unavailable"));
        }
        let location = response
            .headers
            .get(LOCATION)
            .and_then(|header| header.to_str().ok())
            .ok_or_else(|| ClientError::new("invalid_authorization_redirect"))?;
        let url = Url::parse(location).map_err(|_| ClientError::new("invalid_authorization_redirect"))?;
        let control = Url::parse(CONTROL_PLANE).expect("fixed origin");
        if url.origin() != control.origin()
            || url.path() != "/oauth/authorize"
            || url.fragment().is_some()
            || !url.username().is_empty()
            || url.password().is_some()
        {
            return Err(ClientError::new("invalid_authorization_redirect"));
        }
        let transaction_state = one_query(&url, "state")?;
        let callback = Url::parse(&one_query(&url, "redirect_uri")?)
            .map_err(|_| ClientError::new("invalid_authorization_redirect"))?;
        if callback.origin() != session.origin.origin()
            || callback.path() != "/auth/callback"
            || callback.query().is_some()
            || callback.fragment().is_some()
            || !callback.username().is_empty()
            || callback.password().is_some()
        {
            return Err(ClientError::new("invalid_authorization_redirect"));
        }
        state.connection.status = ConnectionStatus::Switching;
        state.connection.pending = Some(Self::target_for(&instance)?);
        Ok(Self {
            instance,
            session,
            query: url
                .query()
                .ok_or_else(|| ClientError::new("invalid_authorization_redirect"))?
                .into(),
            transaction_state,
        })
    }

    pub fn target(&self) -> Result<ClientTarget, ClientError> {
        Self::target_for(&self.instance)
    }
    fn target_for(instance: &Instance) -> Result<ClientTarget, ClientError> {
        Ok(ClientTarget::Remote {
            name: instance.name.clone(),
            instance_id: instance.id.clone(),
            canonical_origin: instance_origin(instance)?.origin().ascii_serialization(),
        })
    }

    /// Returns true only after callback completion and current identity checks.
    pub async fn authorize(
        &mut self,
        account: &mut AccountFlow,
        state: &mut ClientState,
        decision: &str,
    ) -> Result<bool, ClientError> {
        if !matches!(decision, "inspect" | "approve" | "deny") {
            return Err(ClientError::new("invalid_action"));
        }
        let result = successful_json(
            account
                .session
                .request(
                    Method::POST,
                    "/api/desktop/instance-authorization",
                    Some(json!({"authorize_query":self.query,"decision":decision})),
                )
                .await?,
        )?;
        match result["status"].as_str() {
            Some("consent_required") if decision == "inspect" => {
                if result["account"]["id"].as_str()
                    != state.account.identity.as_ref().map(|account| account.id.as_str())
                    || result["instance"]["id"] != self.instance.id
                    || result["instance"]["host"] != self.instance.host
                {
                    return Err(ClientError::new("instance_identity_mismatch"));
                }
                state.consent = Some(ConsentState {
                    instance_id: self.instance.id.clone(),
                    instance_name: self.instance.name.clone(),
                    host: self.instance.host.clone(),
                    scope: string(&result, "scope")?.to_owned(),
                });
                Ok(false)
            }
            Some("denied") if decision == "deny" => Err(ClientError::new("consent_denied")),
            Some("authorized") if decision != "deny" => {
                let callback = Url::parse(string(&result, "redirect_url")?)
                    .map_err(|_| ClientError::new("invalid_authorization_redirect"))?;
                if callback.origin() != self.session.origin.origin()
                    || callback.path() != "/auth/callback"
                    || callback.fragment().is_some()
                    || !callback.username().is_empty()
                    || callback.password().is_some()
                    || one_query(&callback, "state")? != self.transaction_state
                    || one_query(&callback, "code")?.is_empty()
                {
                    return Err(ClientError::new("invalid_authorization_redirect"));
                }
                let response = self.session.request(Method::GET, callback.as_str(), None).await?;
                if !response.success() && !matches!(response.status, 302 | 303) {
                    if response.status == 403 {
                        // So an instance refuses an account session its owner signed
                        // out there, which avibe.bot may hear of a moment later. Only
                        // avibe.bot says that the account's sign-in ended (`discover`
                        // fails then): what stands in between can answer 403 as well.
                        for seconds in [1, 2, 4] {
                            tokio::time::sleep(std::time::Duration::from_secs(seconds)).await;
                            account.discover(state).await?;
                        }
                    }
                    return Err(said_by_instance(response.error()));
                }
                if let Some(location) = response.headers.get(LOCATION) {
                    let next = self
                        .session
                        .origin
                        .join(
                            location
                                .to_str()
                                .map_err(|_| ClientError::new("invalid_authorization_redirect"))?,
                        )
                        .map_err(|_| ClientError::new("invalid_authorization_redirect"))?;
                    if next.origin() != self.session.origin.origin()
                        || !next.username().is_empty()
                        || next.password().is_some()
                    {
                        return Err(ClientError::new("invalid_authorization_redirect"));
                    }
                    // Its owner has new devices confirmed first. It gave no
                    // session; once somebody confirmed, opening it again does.
                    if next.path() == "/new-device/wait" {
                        return Err(ClientError::new("new_device_waits"));
                    }
                }
                self.readiness(state).await?;
                state.consent = None;
                Ok(true)
            }
            _ => Err(ClientError::new("invalid_response")),
        }
    }

    pub async fn readiness(&mut self, state: &ClientState) -> Result<(), ClientError> {
        let session = successful_json(self.session.request(Method::GET, "/api/session", None).await?)
            .map_err(said_by_instance)?;
        if session.get("instance_id").is_none() {
            return Err(ClientError::new("instance_upgrade_required"));
        }
        if !self.identity_matches(&session, state) {
            return Err(ClientError::new("instance_identity_mismatch"));
        }
        self.session.runtime_cookies()?;
        Ok(())
    }

    /// `readiness` for a session this run kept: whether the instance still
    /// takes it, refuses it, or could not say.
    pub async fn recheck(&mut self, state: &ClientState) -> Recheck {
        let response = match self.session.request(Method::GET, "/api/session", None).await {
            Ok(response) => response,
            Err(error) => return Recheck::Unavailable(error),
        };
        if matches!(response.status, 401 | 403) {
            return Recheck::Refused;
        }
        if !response.success() {
            return Recheck::Unavailable(said_by_instance(response.error()));
        }
        let Ok(session) = response.json() else {
            return Recheck::Unavailable(ClientError::new("invalid_response"));
        };
        // `vibe/ui_server.py::api_session`: a signed-out, expired or revoked
        // session says so; one the instance could not check with avibe.bot
        // just now says `unavailable`; only a current one names the instance.
        if session["authenticated"] == false || session["authorization_state"] == "revoked" {
            return Recheck::Refused;
        }
        if session["authorization_state"] == "unavailable" {
            return Recheck::Unavailable(ClientError::new("instance_authorization_unavailable"));
        }
        if session["authorization_state"] == "current" && session.get("instance_id").is_none() {
            return Recheck::Unavailable(ClientError::new("instance_upgrade_required"));
        }
        if !self.identity_matches(&session, state) || self.session.runtime_cookies().is_err() {
            return Recheck::Refused;
        }
        Recheck::Ready
    }

    fn identity_matches(&self, session: &serde_json::Value, state: &ClientState) -> bool {
        session["remote"] == true
            && session["authenticated"] == true
            && session["authorization_state"] == "current"
            && session["sub"].as_str() == state.account.identity.as_ref().map(|account| account.id.as_str())
            && session["instance_id"] == self.instance.id
            && session["capabilities"]["can_read_instance"] == true
    }
}

fn one_query(url: &Url, name: &str) -> Result<String, ClientError> {
    let values: Vec<_> = url
        .query_pairs()
        .filter(|(key, _)| key == name)
        .map(|(_, value)| value.into_owned())
        .collect();
    if values.len() != 1 || values[0].is_empty() {
        return Err(ClientError::new("invalid_authorization_redirect"));
    }
    Ok(values.into_iter().next().expect("checked length"))
}
