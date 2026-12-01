import Foundation
import WebKit

/// The instance's session, copied for one hidden client.
///
/// The App's own requests to an instance (a voice take, the Lock Screen
/// card's registration) are made by a hidden WebView
/// (`VoiceCaptureInstanceClient`). On the account's store that view shares
/// WebKit's connection pool with the instance page: with the App's port
/// closed in the background its request goes by a connection of WebKit's
/// own, and after the return every request of the page rides that
/// connection, which no hand-over can close (measured 2026-11-29,
/// docs/plans/remote-direct-ios.md section 8). So the hidden view has a
/// store of its own, in memory only, and from the account's store the one
/// thing that makes its requests the signed-in user's: the instance's
/// session cookie, for the one host it asks.
///
/// This is the only native code of the App that is handed that cookie. What
/// it keeps to:
/// - the cookie goes from the account's cookie store to the client's and
///   nowhere else: it is not logged, not described, not kept in a property,
///   and never written to disk by this App (the client's store is in memory
///   and is released with its WebView);
/// - WebKit's cookie store can only be asked for all of a store's cookies,
///   so all of the account's pass through `copy` as it runs: none is read
///   but for its name, domain, path and flags, and all but the one are
///   dropped as it returns;
/// - only the cookie the instance itself sets (`vibe/ui_server.py`): named
///   `cookieName`, for exactly this host and no other domain, `Secure`,
///   `HttpOnly`, path `/`. Anything else under that name is left where it
///   is;
/// - it is read only after something has been loaded in this process: a
///   process that has made no WebView yet is answered "no cookies" at once,
///   whatever the store holds, so the client copies after its document has
///   loaded (`VoiceCaptureInstanceClient.load`);
/// - nothing is copied back. The instance renews a session by sliding: the
///   cookie a client was given stays valid until its own expiry, and the
///   page's next request gets the page's own renewal. Sign-out revokes the
///   session by its id, which every copy carries.
@MainActor
enum InstanceSessionCopy {
    /// `SESSION_COOKIE_NAME` in `vibe/remote_access.py`.
    static let cookieName = "__Host-vibe_remote_session"

    /// How long WebKit's cookie store is waited for, for each of its two
    /// answers. It answers within milliseconds; a store that never does must
    /// not hold a take for ever.
    static let answerWait: Duration = .seconds(3)

    enum Outcome: String, Equatable, Sendable {
        /// The client's store holds the session.
        case copied
        /// The account's store has no session for the host: the instance
        /// answers the client 401, as it would the page.
        case none
        /// WebKit's cookie store did not answer in time. Nothing is known,
        /// so nothing may be made of it: not a missing session.
        case noAnswer = "no_answer"
    }

    /// The session cookie for `host` among `cookies`, if there is exactly
    /// one that is the instance's own kind.
    static func session(for host: String, among cookies: [HTTPCookie]) -> HTTPCookie? {
        let host = host.lowercased()
        let found = cookies.filter {
            $0.name == cookieName && $0.domain.lowercased() == host && $0.isSecure && $0.isHTTPOnly && $0.path == "/"
        }
        return found.count == 1 ? found[0] : nil
    }

    /// Copies `host`'s session from the account's store to the client's.
    ///
    /// It takes the stores, not their cookie stores, and so holds both
    /// until it returns: a `WKHTTPCookieStore` does not keep its data store
    /// alive, and one whose store has gone answers at once with nothing
    /// and stores nothing (seen in this change's first simulator run, with
    /// two stores in memory that only their cookie stores still named).
    static func copy(
        from account: WKWebsiteDataStore,
        to client: WKWebsiteDataStore,
        host: String
    ) async -> Outcome {
        await copy(
            host: host,
            within: answerWait,
            read: { account.httpCookieStore.getAllCookies($0) },
            store: { session, done in client.httpCookieStore.setCookie(session, completionHandler: done) }
        )
    }

    /// The copy, by what reads the account's cookies and what stores one in
    /// the client's store (WebKit's two calls; tests give their own). Each
    /// is waited for `wait` at most, and `store` is given the session and
    /// nothing else, only when there is one.
    static func copy(
        host: String,
        within wait: Duration,
        read: (@escaping @MainActor @Sendable ([HTTPCookie]) -> Void) -> Void,
        store: (HTTPCookie, @escaping @MainActor @Sendable () -> Void) -> Void
    ) async -> Outcome {
        let cookies: [HTTPCookie]? = await answer(within: wait, read)
        guard let cookies else {
            return .noAnswer
        }
        guard let session = session(for: host, among: cookies) else {
            return .none
        }
        let stored: Bool? = await answer(within: wait) { done in store(session) { done(true) } }
        return stored == true ? .copied : .noAnswer
    }

    /// One answer of WebKit's cookie store, or `nil` when it has not come
    /// within `wait`. WebKit answers on the main thread. An answer that
    /// comes after the wait is dropped.
    private static func answer<Value: Sendable>(
        within wait: Duration,
        _ ask: (@escaping @MainActor @Sendable (Value) -> Void) -> Void
    ) async -> Value? {
        await withCheckedContinuation { (continuation: CheckedContinuation<Value?, Never>) in
            let once = Once(continuation)
            once.timer = Task { @MainActor in
                guard (try? await Task.sleep(for: wait)) != nil else {
                    return
                }
                once.settle(nil)
            }
            ask { once.settle($0) }
        }
    }

    /// Resumes its continuation with the first answer only, and ends the
    /// wait for it.
    @MainActor
    private final class Once<Value: Sendable> {
        private var continuation: CheckedContinuation<Value?, Never>?
        var timer: Task<Void, Never>?

        init(_ continuation: CheckedContinuation<Value?, Never>) {
            self.continuation = continuation
        }

        func settle(_ value: Value?) {
            continuation?.resume(returning: value)
            continuation = nil
            timer?.cancel()
            timer = nil
        }
    }
}
