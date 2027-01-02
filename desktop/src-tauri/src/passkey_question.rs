//! Whether this Mac lets the app use the passkeys of the Vault's page at all.
//!
//! macOS gives an app a site's passkeys only once it has confirmed with Apple
//! that the two belong together. Right after an update, until the Mac has been
//! online, it has not, and a passkey step then ends without any sheet, which
//! the page cannot tell from a cancel. The app can ask: a request for a passkey
//! with a made-up id that only accepts what is at hand on this Mac shows
//! nothing and ends at once. macOS answers that there is no such passkey where
//! it has confirmed the app, and that it could not verify the app where not.
//!
//! The Workbench asks through the one reply handler installed here, before it
//! sends anybody to a browser. The handler takes no argument, answers only a
//! web view's main frame, with one of three words, and never learns or uses a
//! passkey. It sits on the web view that [`crate::vault_page`] serves, because
//! the page of an Avibe on another computer has no commands of the app.

use std::cell::{Cell, RefCell};
use std::ptr::NonNull;
use std::time::Duration;

use block2::{DynBlock, RcBlock};
use objc2::rc::Retained;
use objc2::runtime::{AnyObject, NSObject, ProtocolObject};
use objc2::{
    class, define_class, msg_send, AnyThread, ClassType, DefinedClass, MainThreadMarker, MainThreadOnly, Message,
};
use objc2_app_kit::NSWindow;
use objc2_authentication_services::{
    ASAuthorization, ASAuthorizationController, ASAuthorizationControllerDelegate,
    ASAuthorizationControllerPresentationContextProviding, ASAuthorizationControllerRequestOptions,
    ASAuthorizationPlatformPublicKeyCredentialDescriptor, ASAuthorizationPlatformPublicKeyCredentialProvider,
    ASAuthorizationRequest,
};
use objc2_foundation::{NSArray, NSData, NSError, NSObjectProtocol, NSString};
use objc2_web_kit::{
    WKContentWorld, WKScriptMessage, WKScriptMessageHandlerWithReply, WKUserContentController, WKWebView,
};

/// The name the Workbench finds the handler by (`ui/src/lib/desktopShell.ts`).
const HANDLER: &str = "avibeVaultPasskey";
/// How long macOS may take. Its first answer after a start took four seconds.
const LIMIT: Duration = Duration::from_secs(15);

const DOMAIN: &str = "com.apple.AuthenticationServices.AuthorizationError";
const CANCELED: isize = 1001;
const FAILED: isize = 1004;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Answer {
    /// The app may use the site's passkeys; the one asked for is not here.
    Confirmed,
    /// macOS has not confirmed that the app belongs to the site.
    Unconfirmed,
    /// Anything else, and no answer in time.
    Unknown,
}

impl Answer {
    /// `said`: macOS gave a sentence of its own. A request that is taken back,
    /// by whomever, ends with the same number and without one.
    fn from(domain: &str, code: isize, said: bool) -> Self {
        match code {
            CANCELED if domain == DOMAIN && said => Self::Confirmed,
            FAILED if domain == DOMAIN => Self::Unconfirmed,
            _ => Self::Unknown,
        }
    }

    /// Whether macOS said something itself. Where it did not, Foundation makes
    /// up a description, and that names the error's domain in every language.
    fn said(reason: Option<&str>, description: &str) -> bool {
        reason.is_some() || !description.contains(DOMAIN)
    }

    fn word(self) -> &'static str {
        match self {
            Self::Confirmed => "confirmed",
            Self::Unconfirmed => "unconfirmed",
            Self::Unknown => "unknown",
        }
    }
}

type Reply = DynBlock<dyn Fn(*mut AnyObject, *mut NSString)>;

/// The one question under way, and who waits for its answer.
struct Question {
    id: u64,
    controller: Retained<ASAuthorizationController>,
    window: Retained<NSWindow>,
    replies: Vec<RcBlock<dyn Fn(*mut AnyObject, *mut NSString)>>,
}

struct Asker {
    site: Retained<NSString>,
    asked: Cell<u64>,
    question: RefCell<Option<Question>>,
}

define_class!(
    // SAFETY: NSObject has no subclassing requirements, and the class has no Drop.
    #[unsafe(super(NSObject))]
    #[thread_kind = MainThreadOnly]
    #[ivars = Asker]
    struct Handler;

    unsafe impl NSObjectProtocol for Handler {}

    unsafe impl WKScriptMessageHandlerWithReply for Handler {
        #[unsafe(method(userContentController:didReceiveScriptMessage:replyHandler:))]
        fn asked(&self, _: &WKUserContentController, message: &WKScriptMessage, reply: &Reply) {
            // SAFETY: main thread; the message is alive for this call.
            let window = unsafe {
                message
                    .frameInfo()
                    .isMainFrame()
                    .then(|| message.webView().and_then(|webview| webview.window()))
                    .flatten()
            };
            match window {
                Some(window) => self.ask(window, reply.copy()),
                None => give(&reply.copy(), Answer::Unknown),
            }
        }
    }

    unsafe impl ASAuthorizationControllerDelegate for Handler {
        #[unsafe(method(authorizationController:didCompleteWithAuthorization:))]
        fn completed(&self, controller: &ASAuthorizationController, _: &ASAuthorization) {
            // Nobody has a passkey with an id made up a moment ago.
            self.end(controller, Answer::Unknown);
        }

        #[unsafe(method(authorizationController:didCompleteWithError:))]
        fn failed(&self, controller: &ASAuthorizationController, error: &NSError) {
            let said = Answer::said(
                error
                    .localizedFailureReason()
                    .map(|reason| reason.to_string())
                    .as_deref(),
                &error.localizedDescription().to_string(),
            );
            let answer = Answer::from(&error.domain().to_string(), error.code(), said);
            if answer != Answer::Confirmed {
                eprintln!(
                    "this Mac does not say that the app may use the Vault's passkeys: {} {}",
                    error.domain(),
                    error.code()
                );
            }
            self.end(controller, answer);
        }
    }

    unsafe impl ASAuthorizationControllerPresentationContextProviding for Handler {
        #[unsafe(method_id(presentationAnchorForAuthorizationController:))]
        fn anchor(&self, _: &ASAuthorizationController) -> Retained<NSWindow> {
            match &*self.ivars().question.borrow() {
                Some(question) => question.window.clone(),
                // Asked after the end: a window that is never shown.
                // SAFETY: main thread.
                None => unsafe { NSWindow::new(self.mtm()) },
            }
        }
    }
);

fn give(reply: &Reply, answer: Answer) {
    let word = NSString::from_str(answer.word());
    reply.call((Retained::as_ptr(&word) as *mut AnyObject, std::ptr::null_mut()));
}

impl Handler {
    fn ask(&self, window: Retained<NSWindow>, reply: RcBlock<dyn Fn(*mut AnyObject, *mut NSString)>) {
        let state = self.ivars();
        if let Some(question) = &mut *state.question.borrow_mut() {
            question.replies.push(reply);
            return;
        }
        let id = state.asked.get() + 1;
        state.asked.set(id);
        let (Ok(challenge), Ok(nobodys)) = (random(), random()) else {
            give(&reply, Answer::Unknown);
            return;
        };
        // SAFETY: main thread; every object is made here and the controller keeps what it needs.
        let controller = unsafe {
            let provider = ASAuthorizationPlatformPublicKeyCredentialProvider::initWithRelyingPartyIdentifier(
                ASAuthorizationPlatformPublicKeyCredentialProvider::alloc(),
                &state.site,
            );
            let request = provider.createCredentialAssertionRequestWithChallenge(&NSData::with_bytes(&challenge));
            request.setAllowedCredentials(&NSArray::from_retained_slice(&[
                ASAuthorizationPlatformPublicKeyCredentialDescriptor::initWithCredentialID(
                    ASAuthorizationPlatformPublicKeyCredentialDescriptor::alloc(),
                    &NSData::with_bytes(&nobodys),
                ),
            ]));
            let requests: Retained<NSArray<ASAuthorizationRequest>> = NSArray::from_slice(&[request.as_super()]);
            let controller =
                ASAuthorizationController::initWithAuthorizationRequests(ASAuthorizationController::alloc(), &requests);
            controller.setDelegate(Some(ProtocolObject::from_ref(self)));
            controller.setPresentationContextProvider(Some(ProtocolObject::from_ref(self)));
            controller
        };
        *state.question.borrow_mut() = Some(Question {
            id,
            controller: controller.clone(),
            window,
            replies: vec![reply],
        });
        // The delegate may be called before this returns, so nothing is borrowed here.
        // SAFETY: main thread; the option exists from macOS 13, and this is installed from 26 on.
        unsafe {
            controller.performRequestsWithOptions(
                ASAuthorizationControllerRequestOptions::PreferImmediatelyAvailableCredentials,
            );
        }
        self.end_late(id);
    }

    /// Ends question `id` after [`LIMIT`], if it is still the one under way.
    fn end_late(&self, id: u64) {
        let this = self.retain();
        let late = RcBlock::new(move |_: NonNull<AnyObject>| {
            let controller = match &*this.ivars().question.borrow() {
                Some(question) if question.id == id => question.controller.clone(),
                _ => return,
            };
            // Answered first: what the cancel then reports is nobody's answer any more.
            this.end(&controller, Answer::Unknown);
            // SAFETY: main thread; macOS 13.
            unsafe { controller.cancel() };
        });
        // SAFETY: a main-thread timer that fires once and keeps the block until then.
        let _: Retained<AnyObject> = unsafe {
            msg_send![
                class!(NSTimer),
                scheduledTimerWithTimeInterval: LIMIT.as_secs_f64(),
                repeats: false,
                block: &*late
            ]
        };
    }

    fn end(&self, controller: &ASAuthorizationController, answer: Answer) {
        let question = {
            let mut question = self.ivars().question.borrow_mut();
            match &*question {
                Some(one) if std::ptr::eq(&*one.controller, controller) => question.take(),
                _ => None,
            }
        };
        for reply in question.into_iter().flat_map(|question| question.replies) {
            give(&reply, answer);
        }
    }
}

fn random() -> Result<[u8; 32], getrandom::Error> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes)?;
    Ok(bytes)
}

/// Lets the pages of `webview` ask about `site`.
pub(crate) fn install(webview: &WKWebView, site: &str, mtm: MainThreadMarker) {
    let handler = mtm.alloc::<Handler>().set_ivars(Asker {
        site: NSString::from_str(site),
        asked: Cell::new(0),
        question: RefCell::new(None),
    });
    // SAFETY: main thread; the content controller keeps the handler as long as it lives.
    unsafe {
        let handler: Retained<Handler> = msg_send![super(handler), init];
        webview
            .configuration()
            .userContentController()
            .addScriptMessageHandlerWithReply_contentWorld_name(
                ProtocolObject::from_ref(&*handler),
                &WKContentWorld::pageWorld(mtm),
                &NSString::from_str(HANDLER),
            );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_sentence_of_the_systems_own_is_told_from_one_made_up_for_want_of_it() {
        // Both as a signed app got them on macOS 26.
        let nothing_here = "No credentials available for login.";
        let taken_back =
            "The operation couldn\u{2019}t be completed. (com.apple.AuthenticationServices.AuthorizationError error 1001.)";
        assert!(Answer::said(Some(nothing_here), taken_back));
        assert!(Answer::said(None, nothing_here));
        assert!(!Answer::said(None, taken_back));
    }

    #[test]
    fn only_the_systems_own_word_that_nothing_is_here_confirms_the_app() {
        assert_eq!(Answer::from(DOMAIN, 1001, true), Answer::Confirmed);
        // Taken back by somebody, so nothing was said about the app.
        assert_eq!(Answer::from(DOMAIN, 1001, false), Answer::Unknown);
        assert_eq!(Answer::from(DOMAIN, 1004, true), Answer::Unconfirmed);
        assert_eq!(Answer::from(DOMAIN, 1004, false), Answer::Unconfirmed);
        for code in [0, 1000, 1002, 1003, 1005, 1010, -1] {
            assert_eq!(Answer::from(DOMAIN, code, true), Answer::Unknown, "{code}");
        }
        for code in [1001, 1004] {
            assert_eq!(Answer::from("WKErrorDomain", code, true), Answer::Unknown, "{code}");
        }
    }
}
