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
        var properties: [HTTPCookiePropertyKey: Any] = [.name: name, .value: value, .domain: host, .path: path]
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

    /// Between two WebKit stores: the client's store gets that one cookie,
    /// as it was (still `HttpOnly`), and the account's store keeps what it
    /// had. With no session for the host nothing is copied.
    func testTheSessionAloneIsCopiedAndTheAccountsStoreKeepsWhatItHad() async throws {
        let account = WKWebsiteDataStore.nonPersistent().httpCookieStore
        let host = "one.example"
        for cookie in [
            try Self.cookie(host: host), try Self.cookie(host: "two.example"), try Self.cookie("other", host: host),
        ] {
            await account.setCookie(cookie)
        }
        let client = WKWebsiteDataStore.nonPersistent().httpCookieStore
        let outcome = await Copy.copy(from: account, to: client, host: host)
        XCTAssertEqual(outcome, .copied)
        let copied = await client.allCookies()
        XCTAssertEqual(copied.map(\.name), [Copy.cookieName])
        XCTAssertEqual(copied.map(\.domain), [host])
        XCTAssertEqual(copied.map(\.path), ["/"])
        XCTAssertEqual(copied.map(\.isHTTPOnly), [true])
        XCTAssertEqual(copied.map(\.isSecure), [true])
        let kept = await account.allCookies()
        XCTAssertEqual(kept.count, 3)

        let empty = WKWebsiteDataStore.nonPersistent().httpCookieStore
        let none = await Copy.copy(from: account, to: empty, host: "three.example")
        XCTAssertEqual(none, .none)
        let nothing = await empty.allCookies()
        XCTAssertTrue(nothing.isEmpty)
    }

    /// Each of the cookie store's two answers is waited for within a bound:
    /// a read or a store that never answers is `noAnswer`, never "no
    /// session", and an answer that comes after the wait is dropped. The
    /// client's store is given the session alone, and nothing when the
    /// account has none.
    func testAnAnswerThatDoesNotComeInTimeIsNoAnswer() async throws {
        let host = "one.example"
        let session = try Self.cookie(host: host)
        let all = [try Self.cookie("other", host: host), session, try Self.cookie(host: "two.example")]
        var stored: [HTTPCookie] = []

        let copied = await Copy.copy(
            host: host, within: .seconds(30), read: { $0(all) }, store: { stored.append($0); $1() }
        )
        XCTAssertEqual(copied, .copied)
        XCTAssertEqual(stored.count, 1)
        XCTAssertTrue(stored.first === session)

        stored = []
        let none = await Copy.copy(
            host: "three.example", within: .seconds(30), read: { $0(all) }, store: { stored.append($0); $1() }
        )
        XCTAssertEqual(none, .none)
        XCTAssertTrue(stored.isEmpty)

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
    /// copied once more and the request made again, once in the client's
    /// life: a later one is the answer, and so is a 401 for another reason.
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
        // Asked after the second copy: nothing more to copy, 401 is the answer.
        let later = try await XCTUnwrap(client).request("GET", "/api/y")
        XCTAssertEqual(later.status, 401)
        XCTAssertEqual(asked.cookies("/api/y").count, 1)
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

    /// The order, and what a cookie store that does not answer makes of a
    /// request. The session is asked for only once the client's document
    /// has loaded (a process with no WebView yet is told "no cookies").
    /// With no answer at the load nothing is asked of the instance and the
    /// request is unreachable, not signed out. With no answer at the second
    /// copy the instance's 401 stands: it refused the request before doing
    /// anything with it, so the request's fate is known.
    func testTheSessionIsCopiedAfterTheDocumentAndNoAnswerIsNeverARequestOfUnknownFate() async throws {
        let asked = Asked()
        let server = try instance(refusals: 1, asked: asked)
        let base = try await server.start()
        defer { server.stop() }
        let store = UUID()
        var copies = 0
        var documentsBeforeTheCopy: [Int] = []
        var answers: [InstanceSessionCopy.Outcome] = [.noAnswer, .none, .noAnswer]
        var client: VoiceCaptureInstanceClient? = VoiceCaptureInstanceClient(
            target: try target(base, store: store),
            sessionCopy: { _, _, _ in
                copies += 1
                documentsBeforeTheCopy.append(asked.cookies("/api/csrf-token").count)
                return answers.removeFirst()
            }
        )
        // No answer at the load: unreachable, and the instance is not asked.
        do {
            _ = try await XCTUnwrap(client).request("POST", "/api/x", json: [:])
            XCTFail("nothing is known of the session")
        } catch {
            XCTAssertEqual(error as? VoiceCaptureInstanceClient.Failure, .offline)
        }
        XCTAssertEqual(asked.cookies("/api/x").count, 0)
        XCTAssertTrue(client?.failures.last?.contains("session no_answer") == true, "\(client?.failures ?? [])")
        // The next request loads again and copies again (no session there);
        // the instance says so, and the second copy gets no answer: the
        // 401 is returned, the request is not made again, nothing is thrown.
        let refused = try await XCTUnwrap(client).request("POST", "/api/x", json: [:])
        XCTAssertEqual(refused.status, 401)
        XCTAssertEqual(asked.cookies("/api/x").count, 1)
        XCTAssertEqual(copies, 3)
        XCTAssertTrue(client?.failures.last?.contains("session no_answer after 401") == true, "\(client?.failures ?? [])")
        XCTAssertEqual(documentsBeforeTheCopy, [1, 2, 2], "each first copy follows its document's load")

        client?.close()
        let owners: [@MainActor () -> Bool] = [{ [weak client] in client != nil }]
        client = nil
        let failure = await FixtureStoreRemoval.remove(store) { owners.contains { $0() } }
        XCTAssertNil(failure, String(describing: failure))
    }

    /// With no session in the account's store there is nothing to copy:
    /// the instance's 401 is the answer, asked once.
    func testWithNoSessionInTheAccountsStoreA401IsTheAnswer() async throws {
        let asked = Asked()
        let server = try instance(refusals: 1, asked: asked)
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

        client?.close()
        let owners: [@MainActor () -> Bool] = [{ [weak client] in client != nil }]
        client = nil
        let failure = await FixtureStoreRemoval.remove(store) { owners.contains { $0() } }
        XCTAssertNil(failure, String(describing: failure))
    }
}
