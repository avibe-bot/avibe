//! The committed instance ended this app's sign-in to it: signed out there, or run out.
use std::time::Duration;

use tokio::time::{sleep, Instant};

use super::*;

/// An instance that refuses a sign-in this soon after it was made is not
/// signed in to again by itself: the list says so, and the person decides.
const AGAIN: Duration = Duration::from_secs(60);
const LONGEST_PAUSE: Duration = Duration::from_secs(5);

impl Coordinator {
    /// The committed view (`committed_view_generation`) whose instance refuses
    /// the sign-in it holds. Its document says so by asking for the sign-in
    /// page, as anything in it could; only the instance's own answer counts.
    /// While there is none, it is asked again: a line that broke is not a
    /// sign-in that ended.
    pub async fn sign_in_refused(&self) -> Option<u64> {
        let (session, instance, view) = {
            let inner = self.inner.lock().expect("client state");
            (
                inner.update_session.clone()?,
                inner.state.current_instance.clone(),
                inner.committed_view_generation?,
            )
        };
        // No longer the account's: opening it again says why.
        let Some(instance) = instance else { return Some(view) };
        let open = || {
            let now = self.inner.lock().expect("client state").update_session.clone();
            now.is_some_and(|now| Arc::ptr_eq(&now, &session))
        };
        let mut pause = Duration::from_secs(1);
        while open() {
            let epoch = self.epoch();
            // The document's cookies, which its instance may have renewed
            // since, are the ones in question.
            let (native, checked, origin) = (self.view.clone(), epoch.clone(), session.origin());
            let cookies = tokio::task::spawn_blocking(move || native.instance_cookies(&checked, &origin)).await;
            if let Ok(Some(cookies)) = cookies {
                session.adopt(cookies);
            }
            let mut asked = session.session();
            asked.fence(epoch);
            let answer = Selection::resumed(instance.clone(), asked).recheck(&self.state()).await;
            match answer {
                _ if !open() => return None,
                Recheck::Ready => return None,
                Recheck::Refused => return Some(view),
                Recheck::Unavailable(_) => sleep(pause).await,
            }
            pause = (pause * 2).min(LONGEST_PAUSE);
        }
        None
    }

    /// Leaves the instance of this committed view for this computer, so that
    /// nothing opened with the ended sign-in can be seen or returned to, and
    /// opens it again as
    /// if chosen from the list: every way that can go (signed in, a question, a
    /// device to confirm, a failure and its Retry) is an ordinary opening's.
    /// An account that ended as well is signed out here, as in any opening.
    pub async fn open_again(&self, view: u64) -> Result<(), ClientError> {
        // Held to the end: the view this opens may be refused before that, and
        // has to find that it was just opened.
        let mut reopened = self.reopened.lock().await;
        let (owner, generation, instance_id, name) = {
            let inner = self.inner.lock().expect("client state");
            let ClientTarget::Remote { instance_id, name, .. } = &inner.state.connection.committed else {
                return Err(ClientError::new("stale_generation"));
            };
            if inner.committed_view_generation != Some(view) {
                return Err(ClientError::new("stale_generation"));
            }
            let owner = self.action_generation.load(Ordering::SeqCst);
            (owner, inner.state.generation, instance_id.clone(), name.clone())
        };
        let just_opened = reopened
            .take()
            .is_some_and(|(id, at)| id == instance_id && at.elapsed() < AGAIN);
        let operation = self.show_operation(false, None);
        let left = self
            .escape_outcome(
                ClientAction::ReturnLocal,
                Some(generation),
                Some(owner),
                Some(RestoreDestination::SignedOut),
            )
            .await;
        operation.settle(self.view.settle_retired().await.err());
        // What could not be shown or written down on the way is told by the
        // opening that follows, if it stands in its way at all.
        let (mut owner, _) = left?;
        if just_opened {
            self.switch_refused(owner, instance_id, name);
            return self.account_still_signed_in(owner).await;
        }
        loop {
            let epoch = self.presentation_epoch(owner)?;
            let request = ClientRequest {
                version: 1,
                request_id: "native-sign-in-ended".into(),
                expected_generation: epoch.value,
                action: ClientAction::SelectInstance {
                    instance_id: instance_id.clone(),
                },
            };
            let steps = Steps::default();
            let operation = self.show_operation(false, None);
            let error = self.request_noted(request, false, &steps).await.error;
            operation.settle(self.view.settle_retired().await.err());
            self.tell_account_ended(&steps);
            if let Some("busy" | "stale_generation") = error.as_ref().map(|error| error.code.as_str()) {
                // Not admitted, and nobody chose anything since: another step is
                // just ending. Or admitted, and only this computer's Runtime
                // moved since. Anything else is somebody's own choice.
                if let Some(still) = [owner, steps.became.into_inner()]
                    .into_iter()
                    .find(|owner| self.presentation_epoch(*owner).is_ok())
                {
                    owner = still;
                    sleep(Duration::from_millis(200)).await;
                    continue;
                }
            }
            return match error {
                Some(error) => Err(error),
                None => {
                    *reopened = Some((instance_id, Instant::now()));
                    Ok(())
                }
            };
        }
    }

    /// Asks avibe.bot, which may hear of a sign-out at the instance a moment
    /// after the instance refuses. An account that ended is signed out here.
    async fn account_still_signed_in(&self, owner: u64) -> Result<(), ClientError> {
        for seconds in [0, 1, 2, 4] {
            sleep(Duration::from_secs(seconds)).await;
            let request = ClientRequest {
                version: 1,
                request_id: "native-sign-in-ended".into(),
                expected_generation: self.presentation_epoch(owner)?.value,
                action: ClientAction::RefreshInstances,
            };
            if let Some(error) = self.request(request).await.error {
                if matches!(error.code.as_str(), "signed_out" | "account_changed") {
                    return Err(error);
                }
            }
            self.presentation_epoch(owner)?;
        }
        Ok(())
    }
}
