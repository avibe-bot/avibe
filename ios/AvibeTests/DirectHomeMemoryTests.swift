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

    // MARK: The page's stores are clean under one sign-in

    private let page = PageSignIns.name(account: "acct_1", instance: "inst_1")

    /// A cleaning of the page in front, as `AppModel.cleanPage` runs it up to
    /// WebKit's confirmation of the removal.
    private func clean(_ signIns: inout PageSignIns, _ name: String) {
        let turn = signIns.begin(name, inFront: true)
        XCTAssertEqual(signIns.kept(name), PageSignIns.notClean)
        XCTAssertTrue(signIns.removed(name, turn: turn))
    }

    private func load(_ signIns: inout PageSignIns, _ name: String) {
        signIns.liveLoadStarted(name)
        signIns.liveLoadFinished(name)
    }

    func testTheHomesOwnKeyChangeUnderTheSameSignInCleansNothing() {
        var signIns = PageSignIns(defaults: defaults)
        // The first tag the public name gives is taken as it comes.
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        XCTAssertEqual(signIns.kept(page), "a")
        // Every later stay's first answer: the same sign-in, whatever endpoint key the home has now.
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        // No tag is no other tag: an instance of before sends none.
        XCTAssertEqual(signIns.named(nil, for: page), .nothing)
        XCTAssertEqual(signIns.kept(page), "a")
        XCTAssertFalse(signIns.isCut(page))
    }

    func testAnotherSignInAtThePublicNameCleansOnceAndIsKeptOnlyAfterALiveLoad() {
        var signIns = PageSignIns(defaults: defaults)
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        XCTAssertEqual(signIns.named("b", for: page), .clean(openingAgain: true))
        let turn = signIns.begin(page, inFront: true)
        // Written before anything is removed.
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        // The same answer again while that cleaning is under way: no second one.
        XCTAssertEqual(signIns.named("b", for: page), .nothing)
        XCTAssertFalse(signIns.isCut(page))
        // A load that began before the removal was confirmed may have been served by what was there.
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        XCTAssertTrue(signIns.removed(page, turn: turn))
        signIns.liveLoadFinished(page)
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(page), "b")
        XCTAssertEqual(signIns.named("b", for: page), .nothing)
    }

    func testACleaningThatWasCutIsDoneOnceMore() {
        var signIns = PageSignIns(defaults: defaults)
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        XCTAssertEqual(signIns.named("b", for: page), .clean(openingAgain: true))
        _ = signIns.begin(page, inFront: true)
        // The App ends in the middle of the removal. The next launch finds it not clean.
        var next = PageSignIns(defaults: defaults)
        XCTAssertTrue(next.isCut(page))
        XCTAssertEqual(next.named("b", for: page), .clean(openingAgain: true))
        XCTAssertEqual(next.asked(for: page), .clean(openingAgain: false))
        // The page was not in front (the App in the back, another instance), or could not be
        // opened again after the removal: the next answer cleans, also under the same tag.
        _ = next.begin(page, inFront: false)
        XCTAssertTrue(next.isCut(page))
        XCTAssertEqual(next.named("b", for: page), .clean(openingAgain: true))
        let turn = next.begin(page, inFront: true)
        XCTAssertTrue(next.removed(page, turn: turn))
        next.cut(page, turn: turn)
        XCTAssertEqual(next.named("b", for: page), .clean(openingAgain: true))
        clean(&next, page)
        load(&next, page)
        XCTAssertEqual(next.kept(page), "b")
        // Cut, and the instance then answers without a tag (one of before): done once more all
        // the same, and after its load nothing is held against the stored page.
        _ = next.begin(page, inFront: true)
        var later = PageSignIns(defaults: defaults)
        XCTAssertEqual(later.named(nil, for: page), .clean(openingAgain: true))
        let again = later.begin(page, inFront: true)
        XCTAssertEqual(later.named(nil, for: page), .nothing)
        XCTAssertTrue(later.removed(page, turn: again))
        load(&later, page)
        XCTAssertNil(later.kept(page))
    }

    func testOfTwoCleaningsThatOverlapOnlyTheLaterOneConfirmsTheRemoval() {
        var signIns = PageSignIns(defaults: defaults)
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        XCTAssertEqual(signIns.named("b", for: page), .clean(openingAgain: true))
        let first = signIns.begin(page, inFront: true)
        // A no for a path that carried, while the first removal still runs: a second cleaning,
        // which must take what was served since.
        XCTAssertEqual(signIns.no(for: page), .clean(openingAgain: true))
        let second = signIns.begin(page, inFront: true)
        // The first removal is confirmed first: it moves nothing, and a load after it does not count.
        XCTAssertFalse(signIns.removed(page, turn: first))
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        XCTAssertTrue(signIns.removed(page, turn: second))
        load(&signIns, page)
        // After a no no tag is kept, not even one that an earlier cleaning was waiting to keep:
        // the next one the public name gives is taken.
        XCTAssertNil(signIns.kept(page))
        XCTAssertEqual(signIns.named("y", for: page), .nothing)
        XCTAssertEqual(signIns.kept(page), "y")
        // A cleaning that began in front, then the page left the front, then came back: the
        // earlier removal's confirmation belongs to nobody.
        XCTAssertEqual(signIns.named("z", for: page), .clean(openingAgain: true))
        let early = signIns.begin(page, inFront: true)
        _ = signIns.begin(page, inFront: false)
        let late = signIns.begin(page, inFront: true)
        XCTAssertFalse(signIns.removed(page, turn: early))
        signIns.cut(page, turn: early)
        XCTAssertFalse(signIns.isCut(page))
        XCTAssertTrue(signIns.removed(page, turn: late))
    }

    func testALoadThatFailsAndAnotherSignInWhileACleaningWaitsForItsLoad() {
        var signIns = PageSignIns(defaults: defaults)
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        XCTAssertEqual(signIns.named("b", for: page), .clean(openingAgain: true))
        let turn = signIns.begin(page, inFront: true)
        // Another sign-in while the removal still runs: that removal covers it.
        XCTAssertEqual(signIns.named("c", for: page), .nothing)
        XCTAssertTrue(signIns.removed(page, turn: turn))
        // The live load fails or is given up: the next one is the one that counts.
        signIns.liveLoadStarted(page)
        signIns.liveLoadAbandoned(page)
        signIns.liveLoadFinished(page)
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        // Yet another sign-in after the removal was confirmed: what was loaded since is the
        // earlier one's, so it is cleaned once more, and only the last tag is kept.
        signIns.liveLoadStarted(page)
        XCTAssertEqual(signIns.named("d", for: page), .clean(openingAgain: true))
        let again = signIns.begin(page, inFront: true)
        signIns.liveLoadFinished(page)
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        XCTAssertTrue(signIns.removed(page, turn: again))
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(page), "d")
    }

    func testASignInThatIsAskedForRemovesOnceAndTheNextTagIsTakenWithoutASecondCleaning() {
        var signIns = PageSignIns(defaults: defaults)
        // Where no tag was held there is nothing of a sign-in to remove.
        XCTAssertEqual(signIns.asked(for: page), .nothing)
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        // Removed at once, and nothing loaded for it: the sign-in is the load there is.
        XCTAssertEqual(signIns.asked(for: page), .clean(openingAgain: false))
        let turn = signIns.begin(page, inFront: true)
        XCTAssertEqual(signIns.asked(for: page), .nothing)
        XCTAssertTrue(signIns.removed(page, turn: turn))
        XCTAssertEqual(signIns.asked(for: page), .nothing)
        XCTAssertFalse(signIns.loadedWhileRemoving(page))
        // Signed in again: the new tag is taken once the instance's page has loaded live.
        XCTAssertEqual(signIns.named("c", for: page), .nothing)
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(page), "c")

        // A cleaning waits for its load; a page is loaded under the sign-in of then and is
        // broken off; then a sign-in is asked for. What the broken load left is not the next
        // sign-in's: removed once more, and only then is the next tag taken.
        XCTAssertEqual(signIns.named("d", for: page), .clean(openingAgain: true))
        clean(&signIns, page)
        signIns.liveLoadStarted(page)
        signIns.liveLoadAbandoned(page)
        XCTAssertEqual(signIns.asked(for: page), .clean(openingAgain: false))
        clean(&signIns, page)
        XCTAssertEqual(signIns.asked(for: page), .nothing)
        XCTAssertEqual(signIns.named("e", for: page), .nothing)
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(page), "e")

        // Back from the sign-in before WebKit has confirmed the removal: that load does not
        // count and may have been served by what was still there, so the page is opened anew
        // after the removal although the cleaning itself loads nothing.
        XCTAssertEqual(signIns.asked(for: page), .clean(openingAgain: false))
        let quick = signIns.begin(page, inFront: true)
        load(&signIns, page)
        XCTAssertTrue(signIns.loadedWhileRemoving(page))
        XCTAssertTrue(signIns.removed(page, turn: quick))
        XCTAssertEqual(signIns.kept(page), PageSignIns.notClean)
        load(&signIns, page)
        XCTAssertNil(signIns.kept(page))
    }

    func testTwoAccountsOnOnePhoneKeepTheirOwnSignIns() {
        var signIns = PageSignIns(defaults: defaults)
        let other = PageSignIns.name(account: "acct_2", instance: "inst_1")
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        XCTAssertEqual(signIns.named("z", for: other), .nothing)
        // A no for a path of the other account's instance: its stores, and nobody else's.
        XCTAssertEqual(signIns.no(for: other), .clean(openingAgain: true))
        clean(&signIns, other)
        XCTAssertEqual(signIns.kept(page), "a")
        XCTAssertEqual(signIns.named("a", for: page), .nothing)
        load(&signIns, page)
        XCTAssertEqual(signIns.kept(other), PageSignIns.notClean)
        load(&signIns, other)
        XCTAssertNil(signIns.kept(other))
        XCTAssertEqual(signIns.named("y", for: other), .nothing)
        XCTAssertEqual(signIns.kept(other), "y")
    }
}
