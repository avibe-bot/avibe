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
        XCTAssertEqual(remembered, offer())
        XCTAssertTrue(remembered.isLasting)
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
        clock = confirmed.addingTimeInterval(6 * 24 * 3600)
        XCTAssertNotNil(keys.remembered(for: home, host: host))
        // Day eight: not dialled. The record is kept; only a new yes makes it count again.
        clock = confirmed.addingTimeInterval(DirectHomeKeys.memoryLifetime)
        XCTAssertNil(keys.remembered(for: home, host: host))
        clock = confirmed.addingTimeInterval(8 * 24 * 3600)
        XCTAssertNil(launch().remembered(for: home, host: host))
        // The clock is set back to before the yes: that must not make it young again.
        clock = confirmed.addingTimeInterval(-60)
        XCTAssertNil(keys.remembered(for: home, host: host))
        // An answer that names it again does not move the seven days; the public name's yes does.
        clock = confirmed.addingTimeInterval(8 * 24 * 3600)
        XCTAssertFalse(keys.remember(offer(), for: home, host: host))
        XCTAssertNil(keys.remembered(for: home, host: host))
        keys.confirmed(endpoint, for: home)
        XCTAssertNotNil(keys.remembered(for: home, host: host))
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

    func testTheEdgesWordCountsOnlyForAnInstanceTheAccountsListOfThisLaunchNames() throws {
        // Gate deputy, 2027-01-01: an instance that was taken out of the account may still
        // answer a dial, and the edge has no line to it either. So the edge's word counts only
        // once avibe.bot has listed the instance for this account since the App began.
        let keys = remembering()
        XCTAssertFalse(keys.isListed(home))
        keys.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_1", "inst_2"]))
        XCTAssertTrue(keys.isListed(home))
        XCTAssertNotNil(keys.remembered(for: home, host: host))
        XCTAssertFalse(keys.isListed(DirectHomeBinding(accountID: "acct_2", instanceID: "inst_1")))
        // Never stored: another launch has heard no list yet.
        XCTAssertFalse(launch().isListed(home))
        // A list without the instance: not listed, and what was remembered of it is gone
        // before anything can be dialled.
        keys.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_2"]))
        XCTAssertFalse(keys.isListed(home))
        XCTAssertNil(keys.remembered(for: home, host: host))
        XCTAssertNil(launch().remembered(for: home, host: host))
        // Signing out ends it too; a lapsed session says nothing.
        let again = remembering()
        again.accountEvent(.authenticated(accountID: "acct_1", instanceIDs: ["inst_1"]))
        again.accountEvent(.signedOut(explicit: false))
        XCTAssertTrue(again.isListed(home))
        again.accountEvent(.signedOut(explicit: true))
        XCTAssertFalse(again.isListed(home))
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

    func testOnlyTheInstancesTwoAnswersAndTheEdgesOneMeanAnything() {
        let json = "application/json"
        let read = { (status: Int, server: String?, mime: String?, body: String) in
            DirectHomeConfirmer.read(status: status, server: server, mimeType: mime, body: Data(body.utf8))
        }
        XCTAssertEqual(read(200, "cloudflare", json, #"{"current":true}"#), .current)
        XCTAssertEqual(read(200, "cloudflare", json, #"{"current": false}"#), .another)
        XCTAssertEqual(read(200, nil, "application/json; charset=utf-8", #"{"current":false}"#), .another)
        // The edge's one answer, as measured against a stopped tunnel on 2027-01-01: 530,
        // Server cloudflare, text/plain, the body "error code: 1033".
        XCTAssertEqual(read(530, "cloudflare", "text/plain; charset=UTF-8", "error code: 1033"), .edgeDown)
        XCTAssertEqual(read(530, "Cloudflare", "text/plain", "error code: 1033\n"), .edgeDown)
        // Everything else under the name's certificate is alive and has said neither.
        let alive: [(Int, String?, String?, String)] = [
            // Not the edge's "no line": another status, another server, another code, another body.
            (502, "cloudflare", "text/plain", "error code: 1033"),
            (504, "cloudflare", "text/html", "<html>error code: 504</html>"),
            (522, "cloudflare", "text/plain", "error code: 522"),
            (524, "cloudflare", "text/plain", "error code: 524"),
            (530, "nginx", "text/plain", "error code: 1033"),
            (530, nil, "text/plain", "error code: 1033"),
            (530, "cloudflare", "text/plain", "error code: 1016"),
            (530, "cloudflare", "text/html", "<html>error code: 1033</html>"),
            (530, "cloudflare", "text/plain", "error code: 1033 and more"),
            (530, "cloudflare", json, #"{"error code":1033}"#),
            (200, "cloudflare", "text/plain", "error code: 1033"),
            // The instance's own answers, through the same edge.
            (503, "cloudflare", json, #"{"ok":false,"error":"direct_not_published"}"#),
            (404, "cloudflare", json, #"{"ok":false,"error":"not_found"}"#),
            // The instance's limit, which others can fill from anywhere.
            (429, "cloudflare", "text/plain", "Too Many Requests"),
            (429, "cloudflare", json, #"{"ok":false,"error":"rate_limited"}"#),
            (403, "cloudflare", "text/html", "<html>Forbidden</html>"),
            (400, "cloudflare", json, #"{"ok":false,"error":"invalid_request"}"#),
            (500, "cloudflare", "text/html", "<html>Internal Server Error</html>"),
            // Answers that only look like ours.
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
            XCTAssertEqual(
                read(status, server, mime, body), .alive,
                "\(status) \(server ?? "nil") \(mime ?? "nil") \(body.prefix(30))"
            )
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
