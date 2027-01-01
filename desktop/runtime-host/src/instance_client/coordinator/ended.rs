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
        let mut pause = Duration::from_secs(1);
        loop {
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
            let open = self.inner.lock().expect("client state").update_session.clone();
            if open.is_none_or(|open| !Arc::ptr_eq(&open, &session)) {
                return None;
            }
            match answer {
                Recheck::Ready => return None,
                Recheck::Refused => return Some(view),
                Recheck::Unavailable(_) => sleep(pause).await,
            }
            pause = (pause * 2).min(LONGEST_PAUSE);
        }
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
        let (owner, left) = left?;
        left?;
        if just_opened {
            self.switch_refused(owner, instance_id, name);
            return Ok(());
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
            let error = self.request(request).await.error;
            // Not admitted, and nobody chose anything else meanwhile: another
            // step is just ending, or this computer's Runtime moved.
            let waits = error
                .as_ref()
                .is_some_and(|error| matches!(error.code.as_str(), "busy" | "stale_generation"));
            if waits && self.presentation_epoch(owner).is_ok() {
                sleep(Duration::from_millis(200)).await;
                continue;
            }
            *reopened = Some((instance_id, Instant::now()));
            return error.map_or(Ok(()), Err);
        }
    }
}
