import Security
import XCTest
@testable import Avibe

/// What the App remembers of an instance's endpoint, the public name's word
/// on it, and the words for a dial that ended without a link
/// (docs/plans/remote-direct-rendezvous.md, sections 4a and 6a).
@MainActor
final class DirectHomeMemoryTests: XCTestCase {
    private var keychain: DirectHomeMemoryKeychain!
    private var defaults: UserDefaults!
    private var suite: String!
    private var clock = Date(timeIntervalSince1970: 1_800_000_000)

    override func setUp() async throws {
        keychain = DirectHomeMemoryKeychain()
        suite = "DirectHomeMemoryTests." + UUID().uuidString
        defaults = UserDefaults(suiteName: suite)
        clock = Date(timeIntervalSince1970: 1_800_000_000)
    }

    override func tearDown() async throws {
        defaults.removePersistentDomain(forName: suite)
    }

    private func launch() -> DirectHomeKeys {
        DirectHomeKeys(
            store: DirectHomeKeychainStore(itemAccess: keychain),
            defaults: defaults,
            makeKey: {
                DirectIrohLaunchKey(
                    secret: Data(repeating: 3, count: 32),
                    endpointID: DirectEndpointID(bytes: Data(repeating: 0x83, count: 32))!
                )
            },
            now: { [unowned self] in self.clock }
        )
    }

    private let home = DirectHomeBinding(accountID: "acct_1", instanceID: "inst_1")
    private let host = "alice-app.avibe.bot"
    private let endpoint = DirectEndpointID(bytes: Data(repeating: 0xAA, count: 32))!
    private let tag = String(repeating: "1f", count: 16)

    private func offer(
        endpoint: DirectEndpointID? = nil,
        lasting: Bool = true,
        signIn: String? = String(repeating: "1f", count: 16),
        generation: String = "boot:1"
    ) -> DirectRendezvousOffer {
        DirectRendezvousOffer(
            generation: generation,
            endpointID: endpoint ?? self.endpoint,
            addresses: [DirectCandidateAddress.admit(kind: "lan", address: "192.168.1.20:51234")!],
            relay: nil,
            lifetimeSeconds: 300,
            isLasting: lasting,
            signIn: signIn
        )
    }

    /// A key, the Local Network mark, a remembered endpoint and the public name's yes.
    private func remembering() -> DirectHomeKeys {
        let keys = launch()
        _ = keys.key(for: home)
        keys.noteLocalDial()
        XCTAssertTrue(keys.remember(offer(), for: home, host: host))
        keys.confirmed(endpoint, for: home)
        return keys
    }

    // MARK: What is remembered

    func testAnEndpointIsDialledFromMemoryOnlyOnceThePublicNameHasConfirmedIt() throws {
        let keys = launch()
        _ = try XCTUnwrap(keys.key(for: home))
        keys.noteLocalDial()
        // Remembered, and not yet confirmed: asked for, never dialled.
        XCTAssertTrue(keys.remember(offer(), for: home, host: host))
        XCTAssertNil(keys.remembered(for: home, host: host))
        // A yes about another endpoint is not about this one.
        keys.confirmed(DirectEndpointID(bytes: Data(repeating: 0xBB, count: 32))!, for: home)
        XCTAssertNil(keys.remembered(for: home, host: host))
        keys.confirmed(endpoint, for: home)
        let remembered = try XCTUnwrap(launch().remembered(for: home, host: host))
        XCTAssertEqual(remembered.offer, offer())
        XCTAssertTrue(remembered.offer.isLasting)
        XCTAssertTrue(remembered.confirmedRecently)
        // The same answer again keeps the confirmation, and says so.
        XCTAssertFalse(keys.remember(offer(), for: home, host: host))
        XCTAssertNotNil(keys.remembered(for: home, host: host))
        // For this host only, and this account and instance only.
        XCTAssertNil(keys.remembered(for: home, host: "bob-app.avibe.bot"))
        XCTAssertNil(keys.remembered(for: DirectHomeBinding(accountID: "acct_1", instanceID: "inst_2"), host: host))
    }

    func testOnlyALastingAnswerOfTheKeptKeyWithASignInTagIsRemembered() throws {
        let keys = launch()
        keys.noteLocalDial()
        // No kept key yet: nothing is admitted without a request, so nothing is remembered.
        XCTAssertFalse(keys.remember(offer(), for: home, host: host))
        _ = try XCTUnwrap(keys.key(for: home))
        XCTAssertFalse(keys.remember(offer(lasting: false), for: home, host: host))
        XCTAssertFalse(keys.remember(offer(signIn: nil), for: home, host: host))
        keys.confirmed(endpoint, for: home)
        XCTAssertNil(keys.remembered(for: home, host: host))
    }

    func testSevenDaysFromThePublicNamesLastYesAndAClockSetBackLengthensNothing() throws {
        let keys = remembering()
        let confirmed = clock
        // A yes of the last quarter of an hour lets a path carry at once; an older one does not.
        clock = confirmed.addingTimeInterval(DirectHomeKeys.recentYes - 1)
        XCTAssertEqual(keys.remembered(for: home, host: host)?.confirmedRecently, true)
        clock = confirmed.addingTimeInterval(DirectHomeKeys.recentYes)
        XCTAssertEqual(keys.remembered(for: home, host: host)?.confirmedRecently, false)
        clock = confirmed.addingTimeInterval(6 * 24 * 3600)
        XCTAssertEqual(keys.remembered(for: home, host: host)?.confirmedRecently, false)
        // Day eight: not dialled. The record is kept; only a new yes makes it count again.
        clock = confirmed.addingTimeInterval(DirectHomeKeys.memoryLifetime)
        XCTAssertNil(keys.remembered(for: home, host: host))
        clock = confirmed.addingTimeInterval(8 * 24 * 3600)
        XCTAssertNil(launch().remembered(for: home, host: host))
        // The clock is set back to before the yes: that must not make it young again.
        clock = confirmed.addingTimeInterval(-60)
        XCTAssertNil(keys.remembered(for: home, host: host))
        // An answer that names it again moves neither clock; the public name's yes moves both.
        clock = confirmed.addingTimeInterval(8 * 24 * 3600)
        XCTAssertFalse(keys.remember(offer(), for: home, host: host))
        XCTAssertNil(keys.remembered(for: home, host: host))
        keys.confirmed(endpoint, for: home)
        XCTAssertEqual(keys.remembered(for: home, host: host)?.confirmedRecently, true)
        // The yes is kept with the record and ends with it.
        keys.forget(home)
        XCTAssertTrue(keys.remember(offer(), for: home, host: host))
        XCTAssertNil(keys.remembered(for: home, host: host))
    }

    func testAnotherSignInOrAnotherEndpointIsUnconfirmedAgain() throws {
        let keys = remembering()
        // The same endpoint under another sign-in: what was confirmed belonged to the other one.
        XCTAssertTrue(keys.remember(offer(signIn: String(repeating: "2e", count: 16)), for: home, host: host))
        XCTAssertNil(keys.remembered(for: home, host: host))
        keys.confirmed(endpoint, for: home)
        XCTAssertNotNil(keys.remembered(for: home, host: host))
        // Another endpoint key.
        let other = DirectEndpointID(bytes: Data(repeating: 0xBB, count: 32))!
        XCTAssertTrue(keys.remember(offer(endpoint: other, signIn: String(repeating: "2e", count: 16)), for: home, host: host))
        XCTAssertNil(keys.remembered(for: home, host: host))
        // The yes for the old endpoint arrives late: it is not this one's.
        keys.confirmed(endpoint, for: home)
        XCTAssertNil(keys.remembered(for: home, host: host))
    }

    func testNothingIsDialledFromMemoryBeforeThisInstallationHasDialledLocallyUnderAnAnswer() throws {
        let keys = launch()
        _ = try XCTUnwrap(keys.key(for: home))
        XCTAssertTrue(keys.remember(offer(), for: home, host: host))
        keys.confirmed(endpoint, for: home)
        // Remembered and confirmed, and still not dialled: this dial must never be the first
        // to bring up the Local Network question.
        XCTAssertNil(keys.remembered(for: home, host: host))
        keys.noteLocalDial()
        XCTAssertNotNil(launch().remembered(for: home, host: host))
        // The App deleted and installed again: the mark is gone with its preferences, and what
        // outlived it in the Keychain is erased unread.
        defaults.removePersistentDomain(forName: suite)
        let fresh = launch()
        XCTAssertFalse(fresh.hasDialledLocally)
        XCTAssertNil(fresh.remembered(for: home, host: host))
        fresh.noteLocalDial()
        XCTAssertNil(fresh.remembered(for: home, host: host))
    }

    func testWhatIsRememberedEndsWithItsKeyAndCanBeForgottenAlone() throws {
        let keys = remembering()
        let key = try XCTUnwrap(keys.key(for: home))
        keys.forget(home)
        XCTAssertNil(keys.remembered(for: home, host: host))
        XCTAssertEqual(launch().key(for: home)?.endpointID, key.endpointID)
        // Signing out, and a list that no longer names the instance, end both.
        for event in [HealthAccountEvent.signedOut(explicit: true), .authenticated(accountID: "acct_1", instanceIDs: ["inst_9"])] {
            let again = remembering()
            XCTAssertNotNil(again.remembered(for: home, host: host))
            again.accountEvent(event)
            XCTAssertNil(launch().remembered(for: home, host: host))
            XCTAssertFalse(launch().isKept(key.endpointID, for: home) && launch().remembered(for: home, host: host) != nil)
        }
        // The public name's no forgets only the endpoint it was asked about.
        let rejecting = remembering()
        rejecting.reject(DirectEndpointID(bytes: Data(repeating: 0xBB, count: 32))!, for: home)
        XCTAssertNotNil(rejecting.remembered(for: home, host: host))
        rejecting.reject(endpoint, for: home)
        XCTAssertNil(launch().remembered(for: home, host: host))
        // While the item cannot be read, what is remembered cannot have changed: the no is owed.
        let unread = remembering()
        keychain.status = errSecInteractionNotAllowed
        unread.reject(endpoint, for: home)
        keychain.status = nil
        XCTAssertNil(launch().remembered(for: home, host: host))
        // Forgetting while the iPhone is locked (the Keychain can be neither read nor written) is
        // owed, and done before anything is read again, after a relaunch too.
        let locked = remembering()
        keychain.status = errSecInteractionNotAllowed
        locked.forget(home)
        XCTAssertNil(locked.remembered(for: home, host: host))
        keychain.status = nil
        XCTAssertNil(launch().remembered(for: home, host: host))
        XCTAssertNil(locked.remembered(for: home, host: host))
        // The key itself was not what was forgotten.
        XCTAssertEqual(launch().key(for: home)?.endpointID, key.endpointID)
        // A write that fails while the item can be read is owed the same way.
        let failing = remembering()
        keychain.failsWrites = true
        failing.forget(home)
        keychain.failsWrites = false
        XCTAssertNil(launch().remembered(for: home, host: host))
    }

    func testTheMarkOfWhatAPathCarriedOutlivesTheRecordAndEndsWithTheYesTheCleaningOrTheKey() throws {
        // Gate deputy on 34b51d96: whoever answers on a path from memory can end it before the
        // public name's word comes. What says that it carried must not end with the path.
        let other = DirectEndpointID(bytes: Data(repeating: 0xBB, count: 32))!
        let keys = remembering()
        XCTAssertEqual(keys.carried(for: home), .nothing)
        XCTAssertTrue(keys.markCarried(endpoint, for: home))
        XCTAssertTrue(keys.markCarried(endpoint, for: home))
        // Reader on 58f413f8: the mark of one endpoint is not written over by another's. What
        // the first carried is still unsettled, and the second path has to wait.
        XCTAssertFalse(keys.markCarried(other, for: home))
        XCTAssertEqual(keys.carried(for: home), .endpoint(endpoint))
        // It is there after a new launch, and after the record is forgotten: by the public name's
        // no, by an answer without a direct path, by a sign-in that is asked for.
        XCTAssertEqual(launch().carried(for: home), .endpoint(endpoint))
        launch().reject(endpoint, for: home)
        XCTAssertNil(launch().remembered(for: home, host: host))
        XCTAssertEqual(launch().carried(for: home), .endpoint(endpoint))
        launch().forget(home)
        XCTAssertEqual(launch().carried(for: home), .endpoint(endpoint))
        // Remembering an endpoint again does not take it away; nor does a yes for another one.
        XCTAssertTrue(launch().remember(offer(endpoint: other), for: home, host: host))
        launch().confirmed(other, for: home)
        XCTAssertEqual(launch().carried(for: home), .endpoint(endpoint))
        // Nor does a cleaning that was begun for another endpoint.
        launch().unmarkCarried(other, for: home)
        XCTAssertEqual(launch().carried(for: home), .endpoint(endpoint))
        // The public name's yes for it does, with or without a record of it.
        launch().confirmed(endpoint, for: home)
        XCTAssertEqual(launch().carried(for: home), .nothing)
        XCTAssertNotNil(launch().remembered(for: home, host: host))
        // So does the cleaning of the page.
        XCTAssertTrue(launch().markCarried(other, for: home))
        launch().unmarkCarried(other, for: home)
        XCTAssertEqual(launch().carried(for: home), .nothing)
        // Where it cannot be written, it does not stand: the path has to wait for the yes. And
        // a Keychain that cannot be read does not say that there is no mark.
        XCTAssertTrue(launch().markCarried(endpoint, for: home))
        keychain.status = errSecInteractionNotAllowed
        XCTAssertFalse(launch().markCarried(endpoint, for: home))
        XCTAssertEqual(launch().carried(for: home), .unreadable)
        keychain.status = nil
        XCTAssertEqual(launch().carried(for: home), .endpoint(endpoint))
        launch().unmarkCarried(endpoint, for: home)
        keychain.failsWrites = true
        XCTAssertFalse(launch().markCarried(endpoint, for: home))
        keychain.failsWrites = false
        XCTAssertEqual(launch().carried(for: home), .nothing)
        // It ends with the key: signing out, and a list that no longer names the instance.
        for event in [HealthAccountEvent.signedOut(explicit: true), .authenticated(accountID: "acct_1", instanceIDs: ["inst_9"])] {
            let again = remembering()
            XCTAssertTrue(again.markCarried(endpoint, for: home))
            again.accountEvent(event)
            XCTAssertEqual(launch().carried(for: home), .nothing)
        }
    }

    func testAnAddressOrARelayThisBuildWouldNotTakeFromAnAnswerIsNotTakenFromMemory() throws {
        let keys = remembering()
        let name = try XCTUnwrap(keychain.items.keys.first)
        let data = try XCTUnwrap(keychain.items[name]?[kSecValueData as String] as? Data)
        var text = try XCTUnwrap(String(data: data, encoding: .utf8))
        XCTAssertTrue(text.contains("192.168.1.20:51234"))
        // The item was changed where it lies: a public address, and a relay outside the pinned map.
        text = text.replacingOccurrences(of: "192.168.1.20:51234", with: "8.8.8.8:53")
        keychain.items[name]?[kSecValueData as String] = Data(text.utf8)
        XCTAssertNil(keys.remembered(for: home, host: host))
    }

    // MARK: The public name's word

    func testOnlyTheInstancesOwnTwoAnswersAreAYesOrANo() {
        let json = "application/json"
        let read = { (status: Int, server: String?, mime: String?, body: String) in
            DirectHomeConfirmer.read(status: status, server: server, mimeType: mime, body: Data(body.utf8))
        }
        XCTAssertEqual(read(200, "cloudflare", json, #"{"current":true}"#), .current)
        XCTAssertEqual(read(200, "cloudflare", json, #"{"current": false}"#), .another)
        XCTAssertEqual(read(200, nil, "application/json; charset=utf-8", #"{"current":false}"#), .another)
        // The edge itself says that it cannot reach the instance: certain at once.
        for status in [530, 502, 504, 521, 522, 523] {
            XCTAssertEqual(read(status, "cloudflare", "text/html", "<html>error code: 1033</html>"), .unreachable, "\(status)")
            XCTAssertEqual(read(status, "cloudflare", "text/plain", "error code: 1033"), .unreachable, "\(status)")
        }
        // Something alive at the public name that said neither yes nor no.
        let alive: [(Int, String?, String?, String)] = [
            // The instance's own answers, through the same edge.
            (503, "cloudflare", json, #"{"ok":false,"error":"direct_not_published"}"#),
            (404, "cloudflare", json, #"{"ok":false,"error":"not_found"}"#),
            // The instance's limit, which others can fill from anywhere: never silence.
            (429, "cloudflare", "text/plain", "Too Many Requests"),
            (429, "cloudflare", json, #"{"ok":false,"error":"rate_limited"}"#),
            // An ordinary answer of the edge that is not its "cannot reach".
            (403, "cloudflare", "text/html", "<html>Forbidden</html>"),
            (400, "cloudflare", json, #"{"ok":false,"error":"invalid_request"}"#),
            (500, "cloudflare", "text/html", "<html>Internal Server Error</html>"),
            (502, "cloudflare", json, #"{"ok":false}"#),
            // Not the edge: the same status from anything else is no news of the public origin.
            (530, "nginx", "text/html", "<html>error</html>"),
            (502, nil, "text/html", "<html>Bad Gateway</html>"),
            // A portal's page, and answers that only look like ours.
            (200, "cloudflare", "text/html", "<html>Sign in to the hotel network</html>"),
            (200, "cloudflare", "text/html", #"{"current":false}"#),
            (200, "cloudflare", nil, #"{"current":false}"#),
            (200, "cloudflare", "application/jsonp", #"{"current":false}"#),
            (404, "cloudflare", json, #"{"current":false}"#),
            (302, "cloudflare", "text/html", ""),
            (200, "cloudflare", json, #"{"current":"false"}"#),
            (200, "cloudflare", json, #"{"current":0}"#),
            (200, "cloudflare", json, #"{"current":false,"ok":true}"#),
            (200, "cloudflare", json, #"[false]"#),
            (200, "cloudflare", json, ""),
            (200, "cloudflare", json, String(repeating: " ", count: 300) + #"{"current":false}"#),
        ]
        for (status, server, mime, body) in alive {
            let word = read(status, server, mime, body)
            XCTAssertEqual(word, .alive, "\(status) \(server ?? "nil") \(mime ?? "nil") \(body.prefix(30))")
            XCTAssertTrue(word.isNoWord)
        }
    }

    func testARequestWithoutAnAnswerIsUnreachableOnlyWhereThatIsCertain() {
        let read = { (code: URLError.Code) in DirectHomeConfirmer.read(failure: URLError(code)) }
        for code in [URLError.Code.cannotFindHost, .dnsLookupFailed, .cannotConnectToHost, .notConnectedToInternet,
                     .networkConnectionLost] {
            XCTAssertEqual(read(code), .unreachable, "\(code.rawValue)")
        }
        // No answer whatever in the three seconds: the only silence.
        XCTAssertEqual(read(.timedOut), .silence)
        // Reader on ec5619f4: whatever else ends a request ends it at once and says nothing of
        // the public origin. It must not let a held path carry.
        for code in [URLError.Code.cancelled, .badURL, .unsupportedURL, .cannotDecodeContentData, .cannotDecodeRawData,
                     .zeroByteResource, .dataLengthExceedsMaximum, .clientCertificateRequired,
                     .clientCertificateRejected, .appTransportSecurityRequiresSecureConnection, .unknown] {
            XCTAssertEqual(read(code), .alive, "\(code.rawValue)")
        }
        XCTAssertEqual(DirectHomeConfirmer.read(failure: CancellationError()), .alive)
        // What answers does not hold the public name's certificate (a portal, a router that
        // answers every name itself when its line is down): the public origin is not reached.
        for code in [URLError.Code.serverCertificateUntrusted, .serverCertificateHasUnknownRoot,
                     .serverCertificateHasBadDate, .serverCertificateNotYetValid, .secureConnectionFailed] {
            XCTAssertEqual(read(code), .unreachable, "\(code.rawValue)")
        }
        // Under the name's certificate, and not an answer of ours.
        for code in [URLError.Code.httpTooManyRedirects, .badServerResponse, .cannotParseResponse] {
            XCTAssertEqual(read(code), .alive, "\(code.rawValue)")
        }
    }

    func testTheQuestionShowsAHashOfTheRememberedEndpointAndNothingElse() throws {
        // The instance's own vector (`direct_rendezvous.confirm_proof`).
        let nonce = Data(repeating: 0x5A, count: 32)
        XCTAssertEqual(
            DirectHomeConfirmer.proof(nonce: nonce, endpointID: endpoint),
            "21bb143a1f676e51faf621d0666814df5ff6e5fb37c56faf3799658f16c84fb3"
        )
        let url = try XCTUnwrap(DirectHomeConfirmer.url(host: host, nonce: nonce, endpointID: endpoint))
        XCTAssertEqual(
            url.absoluteString,
            "https://alice-app.avibe.bot/api/direct/confirm?n=" + String(repeating: "5a", count: 32)
                + "&p=21bb143a1f676e51faf621d0666814df5ff6e5fb37c56faf3799658f16c84fb3"
        )
        XCTAssertFalse(url.absoluteString.contains(endpoint.hex))
    }

    // MARK: Words for a dial that ended without a link

    func testDialFaultsAreCountedByWordAndSourceAndCarriedOnce() {
        let faults = DirectDialFaults()
        XCTAssertEqual(faults.pending, [])
        for _ in 0..<15 {
            faults.record(.noAnswer, from: .answer)
        }
        faults.record(.keyChanged, from: .memory)
        faults.record(.noAnswer, from: .memory)
        let rows = faults.pending
        XCTAssertEqual(rows.map(\.json), [
            #"{"word":"no_answer","from":"answer","count":15}"#,
            #"{"word":"no_answer","from":"memory","count":1}"#,
            #"{"word":"key_changed","from":"memory","count":1}"#,
        ])
        // Counted while the request was on its way: carried by the next one.
        faults.record(.noAnswer, from: .answer)
        faults.answered(rows)
        XCTAssertEqual(faults.pending.map(\.json), [#"{"word":"no_answer","from":"answer","count":1}"#])
        faults.answered(rows)
        XCTAssertEqual(faults.pending.count, 1)
        // Never more rows than the instance takes.
        for fault in DirectDialFault.allCases {
            faults.record(fault, from: .memory)
            faults.record(fault, from: .answer)
        }
        XCTAssertEqual(faults.pending.count, DirectDialFaults.limit)
    }
}
