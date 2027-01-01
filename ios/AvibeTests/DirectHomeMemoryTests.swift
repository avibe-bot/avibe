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
            // The key itself is gone, not only what was remembered with it.
            XCTAssertFalse(launch().isKept(key.endpointID, for: home))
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

    func testAnAddressOrARelayThisBuildWouldNotTakeFromAnAnswerIsNotTakenFromMemory() throws {
        let keys = remembering()
        let name = try XCTUnwrap(keychain.items.keys.first)
        let data = try XCTUnwrap(keychain.items[name]?[kSecValueData as String] as? Data)
        var text = try XCTUnwrap(String(data: data, encoding: .utf8))
        XCTAssertTrue(text.contains("192.168.1.20:51234"))
        // The item was changed where it lies: a public address.
        text = text.replacingOccurrences(of: "192.168.1.20:51234", with: "8.8.8.8:53")
        keychain.items[name]?[kSecValueData as String] = Data(text.utf8)
        XCTAssertNil(keys.remembered(for: home, host: host))
    }

    // MARK: The public name's word

    func testOnlyTheInstancesOwnTwoAnswersAreAYesOrANo() {
        let json = "application/json"
        let read = { (status: Int, mime: String?, body: String) in
            DirectHomeConfirmer.read(status: status, mimeType: mime, body: Data(body.utf8))
        }
        XCTAssertEqual(read(200, json, #"{"current":true}"#), .current)
        XCTAssertEqual(read(200, json, #"{"current": false}"#), .another)
        XCTAssertEqual(read(200, "application/json; charset=utf-8", #"{"current":false}"#), .another)
        // Everything else is neither, whoever sent it.
        let neither: [(Int, String?, String)] = [
            // The instance's own other answers.
            (503, json, #"{"ok":false,"error":"direct_not_published"}"#),
            (404, json, #"{"ok":false,"error":"not_found"}"#),
            (429, "text/plain", "Too Many Requests"),
            (400, json, #"{"ok":false,"error":"invalid_request"}"#),
            (500, "text/html", "<html>Internal Server Error</html>"),
            // The edge in front of it, with the tunnel down and otherwise.
            (530, "text/plain; charset=UTF-8", "error code: 1033"),
            (502, "text/html", "<html>Bad Gateway</html>"),
            (403, "text/html", "<html>Forbidden</html>"),
            // A portal's page, and answers that only look like ours.
            (200, "text/html", "<html>Sign in to the hotel network</html>"),
            (200, "text/html", #"{"current":false}"#),
            (200, nil, #"{"current":false}"#),
            (200, "application/jsonp", #"{"current":false}"#),
            (404, json, #"{"current":false}"#),
            (302, "text/html", ""),
            (200, json, #"{"current":"false"}"#),
            (200, json, #"{"current":0}"#),
            (200, json, #"{"current":1}"#),
            (200, json, #"{"current":false,"ok":true}"#),
            (200, json, #"[false]"#),
            (200, json, ""),
            (200, json, String(repeating: " ", count: 300) + #"{"current":false}"#),
        ]
        for (status, mime, body) in neither {
            XCTAssertEqual(read(status, mime, body), .nothing, "\(status) \(mime ?? "nil") \(body.prefix(30))")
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

    // MARK: Words for a rendezvous request that ended without an accepted answer

    func testRequestFaultsAreCountedByWordAndWhatStoodAndCarriedOnce() {
        let faults = DirectRequestFaults()
        XCTAssertEqual(faults.pending, [])
        for _ in 0..<3 {
            faults.record(.pageNotReady, with: .path)
        }
        faults.record(.failed, with: .nothing)
        faults.record(.refused401, with: .dial)
        let rows = faults.pending
        XCTAssertEqual(rows.map(\.json), [
            #"{"word":"page_not_ready","with":"path","count":3}"#,
            #"{"word":"refused_401","with":"dial","count":1}"#,
            #"{"word":"failed","with":"none","count":1}"#,
        ])
        // Counted while the request was on its way: carried by the next one.
        faults.record(.pageNotReady, with: .path)
        faults.answered(rows)
        XCTAssertEqual(faults.pending.map(\.json), [#"{"word":"page_not_ready","with":"path","count":1}"#])
        faults.answered(rows)
        XCTAssertEqual(faults.pending.count, 1)
        // Never more rows than the instance takes.
        for fault in DirectRequestFault.allCases {
            for standing in DirectRequestStanding.allCases {
                faults.record(fault, with: standing)
            }
        }
        XCTAssertEqual(faults.pending.count, DirectRequestFaults.limit)
    }

    // MARK: The page's stores are clean under one sign-in

    private let page = PageSignIns.name(account: "acct_1", instance: "inst_1")

    /// The page in front, no take under way: whether it is opened anew now.
    private func opens(_ signIns: inout PageSignIns, _ name: String) -> Bool {
        signIns.opensAnew(name, inFront: true, taking: false)
    }

    func testTheHomesOwnKeyChangeUnderTheSameSignInCleansNothing() {
        var signIns = PageSignIns(defaults: defaults)
        // The first tag the public name gives is taken as it comes.
        signIns.named("a", for: page)
        XCTAssertEqual(signIns.kept(page), "a")
        // Every later stay's first answer: the same sign-in, whatever endpoint key the home has now.
        signIns.named("a", for: page)
        // No tag is no other tag: an instance of before sends none.
        signIns.named(nil, for: page)
        XCTAssertEqual(signIns.kept(page), "a")
        XCTAssertFalse(signIns.isNotClean(page))
        XCTAssertFalse(opens(&signIns, page))
    }

    func testAnotherSignInAtThePublicNameIsNotCleanUntilTheRemovalIsConfirmed() {
        var signIns = PageSignIns(defaults: defaults)
        signIns.named("a", for: page)
        signIns.named("b", for: page)
        // Written at once, before anything is removed.
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        // The page is opened anew for it, once; the same answer again opens nothing more.
        XCTAssertTrue(opens(&signIns, page))
        signIns.named("b", for: page)
        XCTAssertFalse(opens(&signIns, page))
        // WebKit confirmed the removal while no view of the instance was open: clean under "b".
        signIns.cleaned(page)
        XCTAssertEqual(signIns.kept(page), "b")
        signIns.named("b", for: page)
        XCTAssertFalse(signIns.isNotClean(page))
        // The last tag named while it was not clean is the one kept.
        signIns.named("c", for: page)
        signIns.named("d", for: page)
        signIns.cleaned(page)
        XCTAssertEqual(signIns.kept(page), "d")
    }

    func testWhereWebKitDoesNotConfirmThePageIsOpenedAnewOnceAndNeverAgainForIt() {
        var signIns = PageSignIns(defaults: defaults)
        signIns.named("a", for: page)
        signIns.named("b", for: page)
        XCTAssertTrue(opens(&signIns, page))
        // No confirmation: it stays not clean. Whatever comes now (the same answer, another
        // sign-in, a sign-in asked for, the page coming back to the front) opens nothing again.
        for _ in 0..<3 {
            signIns.named("b", for: page)
            XCTAssertFalse(opens(&signIns, page))
            signIns.named("c", for: page)
            XCTAssertFalse(opens(&signIns, page))
            signIns.asked(for: page)
            XCTAssertFalse(opens(&signIns, page))
        }
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        // The next ordinary open tries again, and when WebKit confirms, it is clean.
        signIns.cleaned(page)
        XCTAssertNil(signIns.kept(page))
    }

    func testACleaningThatWasCutIsDoneAtTheNextOpenAndOpenedAnewOnceInALife() {
        var signIns = PageSignIns(defaults: defaults)
        signIns.named("a", for: page)
        signIns.named("b", for: page)
        XCTAssertTrue(opens(&signIns, page))
        // The App ends in the middle of the removal. The next launch finds it not clean; its
        // first open removes before anything is loaded, and needs no opening anew.
        var next = PageSignIns(defaults: defaults)
        XCTAssertTrue(next.isNotClean(page))
        next.cleaned(page)
        XCTAssertNil(next.kept(page))
        next.named("b", for: page)
        XCTAssertEqual(next.kept(page), "b")
        // Cut again, and this launch's first open is not confirmed: the first answer opens the
        // page anew once in this life, then nothing more.
        next.named("c", for: page)
        var later = PageSignIns(defaults: defaults)
        later.named("c", for: page)
        XCTAssertTrue(opens(&later, page))
        later.named("c", for: page)
        XCTAssertFalse(opens(&later, page))
        later.cleaned(page)
        XCTAssertEqual(later.kept(page), "c")
    }

    func testASignInThatIsAskedForCleansOnceForOneLapse() {
        var signIns = PageSignIns(defaults: defaults)
        // Where no tag was held there is nothing of a sign-in to clean.
        signIns.asked(for: page)
        XCTAssertNil(signIns.kept(page))
        XCTAssertFalse(opens(&signIns, page))
        signIns.named("a", for: page)
        signIns.asked(for: page)
        XCTAssertTrue(opens(&signIns, page))
        // The page that was opened anew is asked to sign in again, and again while he waits
        // for a code: nothing more, whether or not WebKit has confirmed.
        signIns.asked(for: page)
        XCTAssertFalse(opens(&signIns, page))
        signIns.cleaned(page)
        XCTAssertNil(signIns.kept(page))
        signIns.asked(for: page)
        XCTAssertFalse(signIns.isNotClean(page))
        XCTAssertFalse(opens(&signIns, page))
        // Signed in: the tag that follows is taken without a second cleaning.
        signIns.named("c", for: page)
        XCTAssertEqual(signIns.kept(page), "c")
        XCTAssertFalse(opens(&signIns, page))
    }

    func testANoOnAPathThatCarriedCleansWhetherOrNotATagWasHeldAndKeepsNone() {
        var signIns = PageSignIns(defaults: defaults)
        // No tag held yet (an instance of before, or the first seconds after a sign-in).
        signIns.no(for: page)
        XCTAssertTrue(signIns.isNotClean(page))
        XCTAssertTrue(opens(&signIns, page))
        signIns.cleaned(page)
        XCTAssertNil(signIns.kept(page))
        // A tag was waiting to be kept: after a no none is.
        signIns.named("a", for: page)
        signIns.named("b", for: page)
        XCTAssertTrue(opens(&signIns, page))
        signIns.no(for: page)
        // Every no is a cause of its own: the page that talked to that endpoint is opened anew.
        XCTAssertTrue(opens(&signIns, page))
        XCTAssertFalse(opens(&signIns, page))
        signIns.cleaned(page)
        XCTAssertNil(signIns.kept(page))
        signIns.named("y", for: page)
        XCTAssertEqual(signIns.kept(page), "y")
    }

    func testTheOpeningAnewWaitsForAVoiceTakeAndForThePageToBeInFront() {
        var signIns = PageSignIns(defaults: defaults)
        signIns.named("a", for: page)
        signIns.named("b", for: page)
        // He is speaking: the page is not closed under his sentence, and the opening is still owed.
        XCTAssertFalse(signIns.opensAnew(page, inFront: true, taking: true))
        XCTAssertFalse(signIns.opensAnew(page, inFront: true, taking: true))
        XCTAssertTrue(signIns.isNotClean(page))
        // The App in the back, another instance or another screen in front: owed as well.
        XCTAssertFalse(signIns.opensAnew(page, inFront: false, taking: false))
        // The take is written down and the page is in front: now, once.
        XCTAssertTrue(signIns.opensAnew(page, inFront: true, taking: false))
        XCTAssertFalse(signIns.opensAnew(page, inFront: true, taking: false))
    }

    func testTwoAccountsOnOnePhoneKeepTheirOwnSignIns() {
        var signIns = PageSignIns(defaults: defaults)
        let other = PageSignIns.name(account: "acct_2", instance: "inst_1")
        signIns.named("a", for: page)
        signIns.named("z", for: other)
        // A no for a path of the other account's instance: its stores, and nobody else's.
        signIns.no(for: other)
        XCTAssertEqual(signIns.kept(page), "a")
        XCTAssertFalse(opens(&signIns, page))
        XCTAssertTrue(opens(&signIns, other))
        signIns.cleaned(page)
        XCTAssertEqual(signIns.kept(other), PageSignIns.notClean)
        signIns.cleaned(other)
        XCTAssertNil(signIns.kept(other))
        XCTAssertEqual(signIns.kept(page), "a")
    }
    // MARK: Reading ahead of the yes

    private func endpoint(_ byte: UInt8) -> DirectEndpointID {
        DirectEndpointID(bytes: Data(repeating: byte, count: 32))!
    }

    func testReadingAheadNeedsAPathThatCarriedOnAYesWhenTheStayBeforeEnded() {
        let home = endpoint(0xA1)
        var rule = DirectReadAhead()
        // A fresh App: nothing carried before, and a yes alone opens nothing.
        XCTAssertFalse(rule.mayBegin(home, now: 1_000, sinceReturn: 100))
        XCTAssertFalse(rule.yes(home, now: 1_000))
        XCTAssertFalse(rule.mayBegin(home, now: 2_000, sinceReturn: 100))
        // The stay ends with a path to it carrying: the next return may.
        rule.stayEnded(carrying: home)
        XCTAssertTrue(rule.mayBegin(home, now: 60_000, sinceReturn: 100))
        // Only to that very endpoint.
        XCTAssertFalse(rule.mayBegin(endpoint(0xB2), now: 60_000, sinceReturn: 100))
        // A stay in which nothing carried breaks the chain.
        rule.stayEnded(carrying: nil)
        XCTAssertFalse(rule.mayBegin(home, now: 61_000, sinceReturn: 100))
    }

    func testReadingAheadNeedsAYesYoungerThanTenMinutesAndAPathThatStandsAtOnce() {
        let home = endpoint(0xA1)
        var rule = DirectReadAhead()
        _ = rule.yes(home, now: 10_000)
        rule.stayEnded(carrying: home)
        XCTAssertTrue(rule.mayBegin(home, now: 10_000 + DirectReadAhead.windowMs - 1, sinceReturn: 0))
        XCTAssertFalse(rule.mayBegin(home, now: 10_000 + DirectReadAhead.windowMs, sinceReturn: 0))
        // A clock that went back opens nothing.
        XCTAssertFalse(rule.mayBegin(home, now: 9_999, sinceReturn: 0))
        // The path must stand while the page still holds its first requests.
        XCTAssertTrue(rule.mayBegin(home, now: 20_000, sinceReturn: DirectReadAhead.standMs))
        XCTAssertFalse(rule.mayBegin(home, now: 20_000, sinceReturn: DirectReadAhead.standMs + 1))
        XCTAssertFalse(rule.mayBegin(home, now: 20_000, sinceReturn: -1))
        // The yes of another endpoint is not this one's.
        _ = rule.yes(endpoint(0xB2), now: 20_000)
        XCTAssertFalse(rule.mayBegin(home, now: 21_000, sinceReturn: 0))
    }

    func testReadingAheadEndsAtTheYesOrAfterThreeSecondsAndOnceInAStay() {
        let home = endpoint(0xA1)
        var rule = DirectReadAhead()
        _ = rule.yes(home, now: 10_000)
        rule.stayEnded(carrying: home)
        XCTAssertFalse(rule.isOwed)
        rule.began(home, now: 50_000)
        XCTAssertTrue(rule.isOwed)
        // Not a second time while it lasts.
        XCTAssertFalse(rule.mayBegin(home, now: 50_001, sinceReturn: 1))
        XCTAssertFalse(rule.isOver(now: 50_000 + DirectReadAhead.owedMs - 1))
        XCTAssertTrue(rule.isOver(now: 50_000 + DirectReadAhead.owedMs))
        XCTAssertTrue(rule.isOver(now: 49_999))
        // The yes of another endpoint ends nothing; its own does, once.
        XCTAssertFalse(rule.yes(endpoint(0xB2), now: 50_500))
        XCTAssertTrue(rule.isOwed)
        XCTAssertTrue(rule.yes(home, now: 51_200))
        XCTAssertFalse(rule.isOwed)
        XCTAssertFalse(rule.isOver(now: 99_000))
        XCTAssertFalse(rule.yes(home, now: 51_300))
        // The answer and the three seconds at one moment: whichever is told
        // first decides, and the other finds nothing to end.
        rule.stayEnded(carrying: home)
        rule.began(home, now: 60_000)
        let at = 60_000 + DirectReadAhead.owedMs
        XCTAssertTrue(rule.isOver(now: at))
        rule.ended()
        XCTAssertFalse(rule.yes(home, now: at))
        XCTAssertFalse(rule.isOwed)
        // Closed without a yes: the next return has no window, although the
        // yes came afterwards, until a path has carried on a yes again.
        rule.stayEnded(carrying: nil)
        XCTAssertFalse(rule.mayBegin(home, now: at + 1_000, sinceReturn: 0))
    }

    func testAStayThatEndsWhileTheYesIsOwedOpensNoWindowAndForgettingOpensNone() {
        let home = endpoint(0xA1)
        var rule = DirectReadAhead()
        _ = rule.yes(home, now: 10_000)
        rule.stayEnded(carrying: home)
        rule.began(home, now: 20_000)
        // He leaves again inside the three seconds: the path carried reads,
        // but on no yes of that stay.
        rule.stayEnded(carrying: home)
        XCTAssertFalse(rule.isOwed)
        XCTAssertFalse(rule.mayBegin(home, now: 21_000, sinceReturn: 0))
        // A no, a sign-out, stores that are not clean.
        _ = rule.yes(home, now: 30_000)
        rule.stayEnded(carrying: home)
        XCTAssertTrue(rule.mayBegin(home, now: 31_000, sinceReturn: 0))
        rule.forget()
        XCTAssertFalse(rule.mayBegin(home, now: 31_000, sinceReturn: 0))
        rule.stayEnded(carrying: home)
        XCTAssertFalse(rule.mayBegin(home, now: 32_000, sinceReturn: 0))
    }
}
