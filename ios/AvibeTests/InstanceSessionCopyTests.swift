import WebKit
import XCTest
@testable import Avibe

/// The instance's session, copied for a hidden client
/// (`InstanceSessionCopy`), and what the client does with it
/// (`VoiceCaptureInstanceClient`).
@MainActor
final class InstanceSessionCopyTests: XCTestCase {
    private typealias Copy = InstanceSessionCopy

    private static func cookie(
        _ name: String = InstanceSessionCopy.cookieName,
        host: String,
        path: String = "/",
        secure: Bool = true,
        httpOnly: Bool = true,
        value: String = "fixture"
    ) throws -> HTTPCookie {
        var properties: [HTTPCookiePropertyKey: Any] = [
            .name: name, .value: value, .domain: host, .path: path,
            .sameSitePolicy: HTTPCookieStringPolicy.sameSiteLax.rawValue,
        ]
        if secure { properties[.secure] = "TRUE" }
        if httpOnly { properties[HTTPCookiePropertyKey("HttpOnly")] = "TRUE" }
        return try XCTUnwrap(HTTPCookie(properties: properties))
    }

    /// Only the cookie the instance itself sets is the session: by that
    /// name, for exactly the host (not a domain cookie of it or of a
    /// parent), `Secure`, `HttpOnly`, path `/`. Two that qualify are
    /// neither.
    func testOnlyTheInstancesOwnSessionCookieForThatHostIsTheSession() throws {
        let host = "one.example"
        let session = try Self.cookie(host: host)
        XCTAssertTrue(session.isHTTPOnly && session.isSecure, "the fixture is the instance's kind")
        let others = [
            try Self.cookie("other", host: host),
            try Self.cookie(host: "two.example"),
            try Self.cookie(host: ".example"),
            try Self.cookie(host: "." + host),
            try Self.cookie(host: host, secure: false),
            try Self.cookie(host: host, httpOnly: false),
            try Self.cookie(host: host, path: "/api"),
        ]
        XCTAssertNil(Copy.session(for: host, among: others))
        XCTAssertNil(Copy.session(for: host, among: []))
        XCTAssertTrue(Copy.session(for: host, among: others + [session]) === session)
        XCTAssertTrue(Copy.session(for: "ONE.example", among: [session]) === session)
        XCTAssertNil(Copy.session(for: host, among: [session, try Self.cookie(host: host, value: "another")]))
    }

    /// A cookie store as the copy sees it: what it holds, what it was
    /// asked, and each answer on a later turn of the main thread, as
    /// WebKit's come.
    @MainActor
    private final class CookieStore {
        private(set) var cookies: [HTTPCookie]
        private(set) var reads = 0
        private(set) var writes: [HTTPCookie] = []

        init(_ cookies: [HTTPCookie] = []) {
            self.cookies = cookies
        }

        func read(_ done: @escaping @MainActor @Sendable ([HTTPCookie]) -> Void) {
            reads += 1
            let all = cookies
            Task { @MainActor in done(all) }
        }

        func store(_ cookie: HTTPCookie, _ done: @escaping @MainActor @Sendable () -> Void) {
            writes.append(cookie)
            cookies.append(cookie)
            Task { @MainActor in done() }
        }
    }

    /// The client's store is written once, with the account's session
    /// cookie itself (so its name, host, path, `HttpOnly`, `Secure` and
    /// `SameSite` are the instance's), and read never; the account's store
    /// is read once and keeps what it had. With no session for the host
    /// nothing is written. WebKit's own stores carry it the same way:
    /// `testWebKitsStoresCarryTheSessionAsTheInstanceSetIt` (nightly).
    func testTheSessionAloneIsCopiedAndTheAccountsStoreKeepsWhatItHad() async throws {
        let host = "one.example"
        let session = try Self.cookie(host: host)
        let had = [try Self.cookie("other", host: host), session, try Self.cookie(host: "two.example")]
        let account = CookieStore(had)
        let client = CookieStore()

        let copied = await Copy.copy(
            host: host, within: .seconds(30), read: { account.read($0) }, store: { client.store($0, $1) }
        )
        XCTAssertEqual(copied, .copied)
        XCTAssertEqual(client.writes.count, 1)
        XCTAssertTrue(client.writes.first === session, "the account's own cookie, as it was")
        XCTAssertEqual(client.reads, 0)
        XCTAssertEqual(account.reads, 1)
        XCTAssertTrue(account.writes.isEmpty)
        XCTAssertTrue(account.cookies.elementsEqual(had, by: ===))

        let empty = CookieStore()
        let none = await Copy.copy(
            host: "three.example", within: .seconds(30), read: { account.read($0) }, store: { empty.store($0, $1) }
        )
        XCTAssertEqual(none, .none)
        XCTAssertTrue(empty.writes.isEmpty)
        XCTAssertTrue(account.writes.isEmpty)
    }

    /// What a test is waiting for when WebKit's cookie store has not
    /// answered it within a web content launch's time.
    private struct CookieStoreSilent: Error, CustomStringConvertible {
        let asked: String
        var description: String {
            "WebKit's cookie store did not answer \(asked) within \(WebKitReadiness.webContentLaunch)"
        }
    }

    /// What a test is waiting for when WebKit has not finished an operation
    /// within a web content launch's time.
    private struct WebKitSilent: Error, CustomStringConvertible {
        let message: String
        var description: String { message }
    }

    @MainActor
    private final class FirstAnswer<Value: Sendable> {
        var continuation: CheckedContinuation<Value?, Never>?

        func settle(_ value: Value?) {
            continuation?.resume(returning: value)
            continuation = nil
        }
    }

    private static func withinLaunch<Value: Sendable>(
        onTimeout error: Error,
        _ ask: (@escaping @MainActor @Sendable (Value) -> Void) -> Void
    ) async throws -> Value {
        let first = FirstAnswer<Value>()
        let value: Value? = await withCheckedContinuation { continuation in
            first.continuation = continuation
            let timer = Task { @MainActor in
                guard (try? await Task.sleep(for: WebKitReadiness.webContentLaunch)) != nil else {
                    return
                }
                first.settle(nil)
            }
            ask {
                timer.cancel()
                first.settle($0)
            }
        }
        guard let value else {
            throw error
        }
        return value
    }

    /// One answer of a WebKit cookie store, or `CookieStoreSilent` naming
    /// what was asked: a store that stops answering ends the test with its
    /// name instead of holding it to the execution allowance.
    private static func answer<Value: Sendable>(
        _ asked: String,
        _ ask: (@escaping @MainActor @Sendable (Value) -> Void) -> Void
    ) async throws -> Value {
        try await withinLaunch(onTimeout: CookieStoreSilent(asked: asked), ask)
    }

    /// Loads a trivial page in a `WKWebsiteDataStore` so WebKit brings up the
    /// store's networking session before any cookie IPC, matching production
    /// order (`InstanceSessionCopy`: the client copies after its document has
    /// loaded, and the account store already has a live page).
    @MainActor
    private final class StoreActivation: NSObject, WKNavigationDelegate {
        private var finish: (@MainActor @Sendable (Result<Void, Error>) -> Void)?

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation?) {
            finish?(.success(()))
            finish = nil
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation?, withError error: Error) {
            finish?(.failure(error))
            finish = nil
        }

        func webView(
            _ webView: WKWebView,
            didFailProvisionalNavigation navigation: WKNavigation?,
            withError error: Error
        ) {
            finish?(.failure(error))
            finish = nil
        }

        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            finish?(.failure(WebKitSilent(message: "WebKit's web content process terminated during store activation")))
            finish = nil
        }

        static func activate(
            _ store: WKWebsiteDataStore,
            named label: String,
            baseURL: URL
        ) async throws -> WKWebView {
            let configuration = WKWebViewConfiguration()
            configuration.websiteDataStore = store
            let webView = WKWebView(frame: .zero, configuration: configuration)
            let delegate = StoreActivation()
            webView.navigationDelegate = delegate
            defer {
                webView.navigationDelegate = nil
                _ = delegate
            }
            let result: Result<Void, Error> = try await InstanceSessionCopyTests.withinLaunch(
                onTimeout: WebKitSilent(
                    message: "WebKit did not load the activation page for the \(label) store within \(WebKitReadiness.webContentLaunch)"
                )
            ) { done in
                delegate.finish = done
                webView.loadHTMLString("<!doctype html><title>ready</title>", baseURL: baseURL)
            }
            try result.get()
            return webView
        }
    }

    /// Between two of WebKit's stores, through `copy(host:within:read:store:)`
    /// with WebKit's launch budget: the client's store holds the session as the
    /// instance set it (still `HttpOnly`, `SameSite` as it was), the account's
    /// keeps its three, and with no session for the host nothing is copied.
    /// Nightly: the copy's rule is gated above; this is WebKit's round trip,
    /// whose cookie store has gone minutes without answering on the CI
    /// simulator when a fresh non-persistent store has had no WebView load
    /// (runs 46658921567, 47012910016, 47028535877). Each store loads a
    /// trivial page first to match production order, and every WebKit call is
    /// bounded at `WebKitReadiness.webContentLaunch` and named.
    func testWebKitsStoresCarryTheSessionAsTheInstanceSetIt() async throws {
        // The stores and their activation WebViews are held to the end: a
        // cookie store does not keep its data store alive.
        let account = WKWebsiteDataStore.nonPersistent()
        let client = WKWebsiteDataStore.nonPersistent()
        let empty = WKWebsiteDataStore.nonPersistent()
        let host = "one.example"
        let activationBase = try XCTUnwrap(URL(string: "https://\(host)/"))
        let accountView = try await StoreActivation.activate(account, named: "account's", baseURL: activationBase)
        let clientView = try await StoreActivation.activate(client, named: "client's", baseURL: activationBase)
        let emptyView = try await StoreActivation.activate(empty, named: "empty client's", baseURL: activationBase)
        defer { withExtendedLifetime((account, client, empty, accountView, clientView, emptyView)) {} }
        for cookie in [
            try Self.cookie(host: host), try Self.cookie(host: "two.example"), try Self.cookie("other", host: host),
        ] {
            let asked = "setting the account's cookie \(cookie.name) for \(cookie.domain)"
            let _: Void = try await Self.answer(asked) { done in
                account.httpCookieStore.setCookie(cookie) { done(()) }
            }
        }

        let outcome = await Copy.copy(
            host: host,
            within: WebKitReadiness.webContentLaunch,
            read: { account.httpCookieStore.getAllCookies($0) },
            store: { session, done in client.httpCookieStore.setCookie(session, completionHandler: done) }
        )
        XCTAssertEqual(outcome, .copied, "each answer waited for \(WebKitReadiness.webContentLaunch)")
        let copied: [HTTPCookie] = try await Self.answer("reading the client's cookies") {
            client.httpCookieStore.getAllCookies($0)
        }
        XCTAssertEqual(copied.map(\.name), [Copy.cookieName])
        XCTAssertEqual(copied.map(\.domain), [host])
        XCTAssertEqual(copied.map(\.path), ["/"])
        XCTAssertEqual(copied.map(\.isHTTPOnly), [true])
        XCTAssertEqual(copied.map(\.isSecure), [true])
        XCTAssertEqual(copied.map(\.sameSitePolicy), [.sameSiteLax], "as the instance set it")
        let kept: [HTTPCookie] = try await Self.answer("reading the account's cookies") {
            account.httpCookieStore.getAllCookies($0)
        }
        XCTAssertEqual(kept.count, 3)

        let none = await Copy.copy(
            host: "three.example",
            within: WebKitReadiness.webContentLaunch,
            read: { account.httpCookieStore.getAllCookies($0) },
            store: { session, done in empty.httpCookieStore.setCookie(session, completionHandler: done) }
        )
        XCTAssertEqual(none, .none, "each answer waited for \(WebKitReadiness.webContentLaunch)")
        let nothing: [HTTPCookie] = try await Self.answer("reading the empty client's cookies") {
            empty.httpCookieStore.getAllCookies($0)
        }
        XCTAssertTrue(nothing.isEmpty)
    }

    /// Each of the cookie store's two answers is waited for within a bound:
    /// a read or a store that never answers is `noAnswer`, never "no
    /// session", and an answer that comes after the wait is dropped.
    func testAnAnswerThatDoesNotComeInTimeIsNoAnswer() async throws {
        let host = "one.example"
        let all = [try Self.cookie(host: host), try Self.cookie(host: "two.example")]
        var stored: [HTTPCookie] = []

        var lateRead: (@MainActor @Sendable ([HTTPCookie]) -> Void)?
        let unread = await Copy.copy(
            host: host, within: .milliseconds(50), read: { lateRead = $0 }, store: { stored.append($0); $1() }
        )
        XCTAssertEqual(unread, .noAnswer)
        lateRead?(all)
        XCTAssertTrue(stored.isEmpty, "an answer after the wait copies nothing")

        var lateStore: (@MainActor @Sendable () -> Void)?
        let unstored = await Copy.copy(
            host: host, within: .milliseconds(50), read: { $0(all) }, store: { _, done in lateStore = done }
        )
        XCTAssertEqual(unstored, .noAnswer)
        lateStore?()
    }

    /// What a fixture instance was asked, by path, with each request's
    /// `Cookie` header.
    private final class Asked: @unchecked Sendable {
        private let lock = NSLock()
        private var cookies: [String: [String]] = [:]

        /// Records one request and says how many of its path there are now.
        func note(_ path: String, cookie: String) -> Int {
            lock.withLock {
                cookies[path, default: []].append(cookie)
                return cookies[path]?.count ?? 0
            }
        }

        func cookies(_ path: String) -> [String] {
            lock.withLock { cookies[path] ?? [] }
        }
    }

    /// An instance that answers `/api/x` "no session" `refusals` times and
    /// then 200, `/api/y` "no session" always, and `/api/z` 401 for another
    /// reason.
    private func instance(refusals: Int, asked: Asked) throws -> LocalHTTPServer {
        let refused: @Sendable (String) -> LocalHTTPResponse = { error in
            LocalHTTPResponse(
                status: 401, headers: [("Content-Type", "application/json")],
                body: Data(#"{"error":"\#(error)"}"#.utf8)
            )
        }
        return try LocalHTTPServer { request in
            let count = asked.note(request.path, cookie: request.headers["cookie"] ?? "")
            switch request.path {
            case "/api/csrf-token": return .json(#"{"csrf_token":"fixture"}"#)
            case "/api/x":
                return count <= refusals ? refused("remote_access_login_required") : .json(#"{"ok":true}"#)
            case "/api/y": return refused("remote_access_login_required")
            case "/api/z": return refused("session_revoked")
            default: return .json("{}")
            }
        }
    }

    private func target(_ base: URL, store: UUID) throws -> VoiceCaptureTarget {
        VoiceCaptureTarget(
            accountID: "a", instanceID: "i",
            origin: try XCTUnwrap(WebOrigin(url: base, requiresHTTPS: false)),
            storeIdentifier: store
        )
    }

    /// The client's hidden WebView is on a store of its own: a cookie of the
    /// account's store that a page on that store sends (the control) is not
    /// sent by the client. And the instance's "no session" has the session
    /// copied again and the request made once more, for each request it
    /// refuses; a 401 for another reason is the answer as it is.
    ///
    /// Not shown here: that the copied session is sent. The fixture is
    /// plain HTTP on the loopback address and the session is `Secure`; a
    /// hosted cell shows it over TLS (branch `experiment/webkit-rc6-gate`).
    func testTheClientAsksFromAStoreOfItsOwnAndCopiesTheSessionOnceMoreOnA401() async throws {
        let asked = Asked()
        let server = try instance(refusals: 1, asked: asked)
        let base = try await server.start()
        defer { server.stop() }
        let host = try XCTUnwrap(base.host)
        let store = UUID()
        var account: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: store)
        await account?.httpCookieStore.setCookie(try Self.cookie(host: host))
        await account?.httpCookieStore.setCookie(try Self.cookie("other", host: host, secure: false, httpOnly: false))

        // The control: a page on the account's store sends that cookie.
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = try XCTUnwrap(account)
        var page: WKWebView? = WKWebView(frame: .zero, configuration: configuration)
        page?.load(URLRequest(url: base.appending(path: "control")))
        try await eventually { !asked.cookies("/control").isEmpty }
        XCTAssertTrue(asked.cookies("/control")[0].contains("other=fixture"), asked.cookies("/control")[0])

        var client: VoiceCaptureInstanceClient? = VoiceCaptureInstanceClient(target: try target(base, store: store))
        // Another 401 is not about the session: asked once, nothing copied.
        let other = try await XCTUnwrap(client).request("GET", "/api/z")
        XCTAssertEqual(other.status, 401)
        XCTAssertEqual(asked.cookies("/api/z").count, 1)
        let first = try await XCTUnwrap(client).request("GET", "/api/x")
        XCTAssertEqual(first.status, 200)
        XCTAssertEqual(asked.cookies("/api/x").count, 2, "refused once, then asked again")
        // A request the instance goes on refusing is made twice, not more.
        let later = try await XCTUnwrap(client).request("GET", "/api/y")
        XCTAssertEqual(later.status, 401)
        XCTAssertEqual(asked.cookies("/api/y").count, 2)
        let fromTheClient = asked.cookies("/api/csrf-token") + asked.cookies("/api/x") + asked.cookies("/api/y")
            + asked.cookies("/api/z")
        XCTAssertFalse(fromTheClient.isEmpty)
        XCTAssertFalse(fromTheClient.contains { $0.contains("other=") }, "\(fromTheClient.count) requests")

        client?.close()
        let owners: [@MainActor () -> Bool] = [
            { [weak page] in page != nil },
            { [weak client] in client != nil },
        ]
        page = nil
        client = nil
        account = nil
        let failure = await FixtureStoreRemoval.remove(store) { owners.contains { $0() } }
        XCTAssertNil(failure, String(describing: failure))
    }

    /// With no session in the account's store there is nothing to copy:
    /// the instance's 401 is the answer, asked once. A kept take keeps its
    /// client: once the account has signed in again, that same client's
    /// next request takes the new session and is made again.
    func testAClientTakesTheSessionOfASignInMadeSinceItWasCopied() async throws {
        let asked = Asked()
        let server = try instance(refusals: 2, asked: asked)
        let base = try await server.start()
        defer { server.stop() }
        let store = UUID()
        var client: VoiceCaptureInstanceClient? = VoiceCaptureInstanceClient(target: try target(base, store: store))
        let answer = try await XCTUnwrap(client).request("GET", "/api/x")
        XCTAssertEqual(answer.status, 401)
        XCTAssertEqual(asked.cookies("/api/x").count, 1)
        XCTAssertThrowsError(try VoiceCaptureInstanceClient.check(answer)) {
            XCTAssertEqual($0 as? VoiceCaptureInstanceClient.Failure, .signIn)
        }

        // The account signs in: its store has a session now.
        var account: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: store)
        await account?.httpCookieStore.setCookie(try Self.cookie(host: try XCTUnwrap(base.host)))
        account = nil
        // The same client, with no new load: refused once more (the
        // fixture's second refusal), the session is copied, asked again.
        let retried = try await XCTUnwrap(client).request("GET", "/api/x")
        XCTAssertEqual(retried.status, 200)
        XCTAssertEqual(asked.cookies("/api/x").count, 3)
        XCTAssertEqual(asked.cookies("/api/csrf-token").count, 1, "the document was not loaded again")

        client?.close()
        let owners: [@MainActor () -> Bool] = [{ [weak client] in client != nil }]
        client = nil
        let failure = await FixtureStoreRemoval.remove(store) { owners.contains { $0() } }
        XCTAssertNil(failure, String(describing: failure))
    }
}
