//! macOS: the rendezvous request made by the instance's own WKWebView, and
//! the route that sends only that instance's host to the direct listener.
//!
//! Library functions only: which WebView, when, and for which instance is the
//! shell's decision. Everything here runs on the main thread, as WebKit
//! requires. Nothing is logged: a caller that logs keeps to families and
//! counts.

use std::{cell::RefCell, net::SocketAddrV4};

use block2::RcBlock;
use objc2::{rc::Retained, runtime::AnyObject, MainThreadMarker, Message};
use objc2_foundation::{NSDictionary, NSError, NSString};
use objc2_web_kit::{WKContentWorld, WKWebView};

use super::rendezvous::{origin_of, script, Reply, Request, WORLD};
use crate::store_routes;

/// Asks the instance how to dial it, as a same-origin request of the
/// document `webview` shows, and gives `done` the outcome. `done` runs once,
/// on the main thread.
///
/// The request runs as a fixed script in a named `WKContentWorld` of its
/// own. That world shares the document and its cookies with the page, not
/// the page's JavaScript objects: page script can neither replace what the
/// script calls nor see what it reads, and the answer comes back through
/// WebKit's completion handler, never through a message handler a page
/// could call. The request therefore carries this WebView's signed-in
/// session and meets the instance's usual Origin and CSRF checks.
///
/// `current` is the shell's own word that the selection this request was
/// started for is still the one on show: the same session and the same
/// instance view. It is asked, with the document's exact origin, before the
/// request and again when the answer arrives. A selection that is no longer
/// current answers `SelectionChanged`, whatever the instance said. A
/// document that is not the instance's (the view is loading or reloading in
/// the same selection, or a navigation committed meanwhile) answers
/// `NotReady` before the request, and has a ready answer dropped after it.
pub fn fetch_rendezvous(
    webview: &WKWebView,
    mtm: MainThreadMarker,
    request: &Request,
    current: impl Fn() -> bool + 'static,
    done: impl FnOnce(Reply) + 'static,
) {
    // Whatever is delivered, and from whichever path, is delivered for the
    // selection as it is at that moment.
    let done = move |reply: Reply, current: &dyn Fn() -> bool| done(reply.for_selection(current()));
    if !current() || !shows(webview, request.origin()) {
        done(Reply::NotReady, &current);
        return;
    }
    let arguments = request.arguments();
    let keys: Vec<Retained<NSString>> = arguments.iter().map(|(key, _)| NSString::from_str(key)).collect();
    let values: Vec<Retained<AnyObject>> = arguments
        .iter()
        .map(|(_, value)| Retained::into_super(Retained::into_super(NSString::from_str(value))))
        .collect();
    let key_refs: Vec<&NSString> = keys.iter().map(|key| &**key).collect();
    let dictionary = NSDictionary::from_retained_objects(&key_refs, &values);

    let origin = request.origin().to_owned();
    let view = webview.retain();
    let done = RefCell::new(Some(done));
    let block = RcBlock::new(move |result: *mut AnyObject, error: *mut NSError| {
        let Some(done) = done.borrow_mut().take() else { return };
        let text = if error.is_null() && !result.is_null() {
            // SAFETY: WebKit passes a live object for the duration of the call.
            unsafe { &*result }
                .downcast_ref::<NSString>()
                .map(|value| value.to_string())
        } else {
            None
        };
        let reply = Reply::read(text.as_deref());
        // The selection may have changed while the request ran: nothing
        // the instance said is then this selection's any more (`done`). A
        // navigation may have committed meanwhile: a ready answer is then
        // not this document's to give.
        let reply = match reply {
            Reply::Ready(_) if !shows(&view, &origin) => Reply::Failed,
            other => other,
        };
        done(reply, &current);
    });
    // SAFETY: Main thread; every argument is a plain NSString, the frame is
    // the main frame, and the world is this adapter's own.
    unsafe {
        let world = WKContentWorld::worldWithName(&NSString::from_str(WORLD), mtm);
        webview.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler(
            &NSString::from_str(&script()),
            Some(&dictionary),
            None,
            &world,
            Some(&block),
        );
    }
}

/// Whether the top document `webview` shows has exactly `origin`.
fn shows(webview: &WKWebView, origin: &str) -> bool {
    // SAFETY: Main thread; reading the web view's current URL.
    unsafe { webview.URL() }
        .and_then(|url| url.absoluteString())
        .and_then(|url| origin_of(&url.to_string()))
        .is_some_and(|shown| shown == origin)
}

/// Sends the connections of `webview`'s data store to `host`, and only
/// those, to the listener at `proxy`, with the listener's own credential.
/// `false` when the system cannot (before macOS 14) or refuses: nothing is
/// then changed, and the instance stays on the tunnel.
///
/// The route lives in the data store's memory: it is not written to a URL,
/// an argument, a file or a preference, and WebKit gives a page no way to
/// read a proxy or its credential. The system matches `host` and the hosts
/// below it; the listener accepts `host` alone and refuses the rest, so a
/// child host does not load through it (Known-by-design, as on iPhone).
/// Failover stays allowed: with no listener the store connects as before.
///
/// This replaces whatever proxy configurations the store had, except a route
/// that is for good (`store_routes`). The shell installs no direct route for
/// an instance that has a configured proxy.
///
/// `true` means the store took the configuration, not that any connection
/// uses it. What WebKit was measured to do (`docs/plans/remote-direct-ios.md`
/// section 2 on iOS; on macOS by `examples/direct_webview_probe.rs`, its
/// last three cases):
/// - a route written before the store's first load of the host carries the
///   page from its first request;
/// - a route written while the store has a live connection to the host is
///   not used: not by the next requests, a new navigation or a reload;
/// - once every connection to the host has closed, the next one takes it.
///
/// So the shell installs it before an instance view's first load whenever
/// it can (`wiring.rs`).
///
/// `failover`: whether the store may go to the host's own address when the
/// listener cannot be reached or refuses (`true`: every route but a
/// direct-only instance's). With `false` such a request fails; the probe
/// (`examples/direct_webview_probe.rs`) holds WebKit to that for a listener
/// that is gone and for one that answers 502.
pub fn install_route(
    webview: &WKWebView,
    mtm: MainThreadMarker,
    host: &str,
    proxy: SocketAddrV4,
    username: &str,
    password: &str,
    failover: bool,
) -> bool {
    store_routes::set(
        webview,
        mtm,
        Some(&store_routes::Route {
            host,
            listener: proxy,
            login: Some((username, password)),
            failover,
        }),
    )
}

/// Takes the route away again, for connections the store opens from now on.
/// Called before the direct client that owns the listener is dropped.
///
/// `true` means the store took the configuration without it. The same
/// measurements set its limits:
/// - emptying the route does not stop a proxy connection that is alive: the
///   store keeps using it until it closes, so dropping the client is what
///   ends those connections;
/// - after a NetworkProcess restart the emptied route came back. By then
///   the client is dropped and its port closed, and the route allows
///   failover, so the store connects on the tunnel.
pub fn remove_route(webview: &WKWebView, mtm: MainThreadMarker) -> bool {
    store_routes::set(webview, mtm, None)
}
