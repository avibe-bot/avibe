import ActivityKit
import XCTest
import SwiftUI
import WebKit
@testable import Avibe

@MainActor
final class TurnActivityTests: XCTestCase {
    private var defaults: UserDefaults!
    private var suite: String!
    private var cards: [FakeTurnActivity] = []
    private var calls: [(String, String, [String: Any]?)] = []
    private let target = TurnActivityCoordinator.Target(accountID: "account-a", instanceOrigin: "https://one.example", storeID: UUID())
    private let initial: [String: Any] = ["turn_id": "turn-1", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000900]

    override func setUp() {
        super.setUp()
        suite = "TurnActivityTests.\(UUID())"
        defaults = UserDefaults(suiteName: suite)!
        cards = []; calls = []
    }
    override func tearDown() {
        defaults.removePersistentDomain(forName: suite)
        defaults = nil
        super.tearDown()
    }
    private func coordinator(enabled: Bool = true, now: @escaping @MainActor () -> Date = { Date() }, response: TurnActivityCoordinator.Request? = nil,
                             mayRequest: @escaping @MainActor (TurnActivityCoordinator.Target) -> Bool = { _ in true },
                             active: @escaping @MainActor () -> Bool = { true },
                             onCreate: @escaping @MainActor (FakeTurnActivity) throws -> Void = { _ in },
                             background: @escaping TurnActivityCoordinator.BackgroundTask = { _ in {} }) -> TurnActivityCoordinator {
        let owner = TurnActivityCoordinator(defaults: defaults, now: now, enabled: { enabled }, activities: { self.cards }, create: { attributes, state in
            let card = FakeTurnActivity(attributes: attributes, content: state)
            try onCreate(card)
            self.cards.append(card)
            return card
        }, request: { target, method, path, body in
            self.calls.append((method, path, body))
            if let response { return try await response(target, method, path, body) }
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 200, json: ["activity": self.initial.merging(["status": "tracking"]) { _, new in new }], redirected: false)
        }, mayRequest: mayRequest, available: true, isActive: active, beginBackgroundTask: background,
           pathUse: DirectPathUse(seconds: { 0 }, app: "103.1"), prefetchRetryDelay: 0)
        owner.selectTarget(target)
        return owner
    }
    private func observe(_ owner: TurnActivityCoordinator, sessionID: String = "session-1", running: Bool = true) async {
        await owner.observe(.init(sessionID: sessionID, agentName: "首席安全官", sessionTitle: "依赖审计 · avault 🔒", running: running, target: target))
    }
    private func start(_ owner: TurnActivityCoordinator) async {
        await owner.setSetting(true)
        await observe(owner)
        await owner.willDeactivate(registrationID: "registration-1")?.value
    }

    func testEveryRelayVectorDecodesAsUnixSeconds() throws {
        let url = try XCTUnwrap(Bundle(for: Self.self).url(forResource: "contract_vectors", withExtension: "json"))
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        let cases = try XCTUnwrap(fixture["relay_cases"] as? [[String: Any]])
        XCTAssertFalse(cases.isEmpty)
        for item in cases {
            let apns = try XCTUnwrap(item["apns"] as? [String: Any])
            let payload = try XCTUnwrap(apns["body_utf8"] as? String)
            struct Envelope: Decodable {
                struct APS: Decodable {
                    let content: TurnActivityAttributes.ContentState
                    enum CodingKeys: String, CodingKey { case content = "content-state" }
                }
                let aps: APS
            }
            let state = try JSONDecoder().decode(Envelope.self, from: Data(payload.utf8)).aps.content
            let request = try XCTUnwrap(item["request"] as? [String: Any])
            XCTAssertEqual(state.startedAt, request["started_at"] as? Int)
            XCTAssertEqual(state.confirmedAt, request["confirmed_at"] as? Int)
            XCTAssertEqual(state.endedAt, request["ended_at"] as? Int)
            XCTAssertEqual(state.phase.rawValue, request["phase"] as? String)
        }
    }

    func testStartKeepsNamesLocalAndRegistersOnlyContractFields() async throws {
        let owner = coordinator()
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        XCTAssertEqual(card.attributes.agentName, "首席安全官")
        // Chat titles never enter new Live Activity cards, locked or unlocked.
        XCTAssertNil(card.attributes.sessionTitle)
        // A card encoded by an older App carrying sessionTitle still decodes cleanly.
        let legacyJSON = #"{"agentName":"首席安全官","sessionTitle":"依赖审计 · avault 🔒","accountID":"a","instanceOrigin":"https://one.example","sessionID":"s","turnID":"t"}"#
        let decodedLegacy = try JSONDecoder().decode(TurnActivityAttributes.self, from: Data(legacyJSON.utf8))
        XCTAssertEqual(decodedLegacy.agentName, "首席安全官")
        XCTAssertEqual(decodedLegacy.sessionTitle, "依赖审计 · avault 🔒")
        let put = try XCTUnwrap(calls.first { $0.0 == "PUT" }?.2)
        XCTAssertEqual(Set(put.keys), ["session_id", "turn_id", "push_registration_id", "activity_token", "requested_at"])
        XCTAssertEqual(put["activity_token"] as? String, "0102ff")
        await owner.endAll(reason: "logout")
    }


    func testDismissedTurnNeverRecreatedAcrossRelaunch() async throws {
        let owner = coordinator()
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        card.state = .dismissed
        await owner.reconcile(target: target)
        let relaunched = coordinator()
        await relaunched.reconcile(target: target)
        XCTAssertEqual(cards.count, 1)
        await start(relaunched)
        XCTAssertEqual(cards.count, 1)
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.2?["reason"] as? String == "dismissed" })
        await relaunched.endAll(reason: "logout")
    }

    func testMissingCardAfterRelaunchRetiresServerTracking() async {
        let owner = coordinator()
        await start(owner)
        _ = owner.invalidateRequests()
        cards.removeAll()
        let relaunched = coordinator()
        await relaunched.reconcile(target: target)
        XCTAssertTrue(cards.isEmpty)
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" })
        await start(relaunched)
        await relaunched.endAll(reason: "logout")
    }

    /// A row kept from an earlier launch names an instance address. Once the
    /// session no longer vouches for that address (it left the account's
    /// list, or avibe.bot has not confirmed the session within its
    /// lifetime), nothing is sent to it: the row goes, with no request.
    func testAKeptRowSendsNothingToAnAddressTheSessionNoLongerVouchesFor() async {
        let owner = coordinator()
        await start(owner)
        _ = owner.invalidateRequests()
        cards.removeAll()
        calls.removeAll()
        var asked: [TurnActivityCoordinator.Target] = []
        let relaunched = coordinator(mayRequest: { target in
            asked.append(target)
            return false
        })
        await relaunched.reconcile(target: target)
        XCTAssertFalse(asked.isEmpty)
        XCTAssertTrue(asked.allSatisfy { $0 == target })
        XCTAssertTrue(calls.isEmpty)
        // The row is gone: a later launch asks nothing more for it.
        calls.removeAll()
        let later = coordinator()
        await later.reconcile(target: target)
        XCTAssertTrue(calls.isEmpty)
    }

    func testAccountAndInstanceBoundariesEndEveryCardImmediately() async {
        for reason in ["logout", "account_switch", "instance_switch", "disabled"] {
            defaults.removePersistentDomain(forName: suite)
            let owner = coordinator()
            await start(owner)
            await owner.endAll(reason: reason)
            XCTAssertTrue(cards.allSatisfy { $0.state == .dismissed })
            XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.2?["reason"] as? String == reason })
            cards.removeAll()
        }
    }

    func testRemovedInstanceEndsCardEvenAfterSelectionWasCleared() async throws {
        let owner = coordinator()
        await start(owner)
        owner.selectTarget(nil)
        await owner.removeInstances(outside: [], accountID: target.accountID)
        XCTAssertEqual(try XCTUnwrap(cards.first).state, .dismissed)
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.2?["reason"] as? String == "instance_switch" })
    }


    func testSelectionChangeWhileTurnFetchSuspendedCannotCreateCard() async {
        var resume: CheckedContinuation<Void, Never>?
        let owner = coordinator(response: { _, _, _, _ in
            await withCheckedContinuation { resume = $0 }
            return .init(status: 200, json: ["turn": self.initial], redirected: false)
        })
        let task = Task { await self.start(owner) }
        while resume == nil { await Task.yield() }
        owner.selectTarget(.init(accountID: "account-b", instanceOrigin: "https://two.example", storeID: UUID()))
        resume?.resume()
        await task.value
        XCTAssertTrue(cards.isEmpty)
        XCTAssertFalse(calls.contains { $0.0 == "PUT" })
    }

    func testEndedPutAppliesFinalContentAndOneHourDismissal() async throws {
        let owner = coordinator(response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 409, json: ["error": "turn_not_active", "activity": [
                "phase": "done", "started_at": 1795000000, "ended_at": 1795003600,
                "confirmed_at": 1795003601, "status": "ended"]], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        XCTAssertEqual(card.state, .ended)
        XCTAssertEqual(card.content.dismissalDate.timeIntervalSince1970, 1795007200)
        XCTAssertFalse(card.endedImmediately)
        await owner.endAll(reason: "logout")
    }

    func testDeepLinkOnlyResolvesAnOwnedLocalActivity() async throws {
        let owner = coordinator()
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        XCTAssertEqual(owner.attributes(for: URL(string: "avibe-app://live-activity/\(card.id)")!)?.sessionID, "session-1")
        for raw in ["avibe-app://live-activity/unknown", "https://live-activity/\(card.id)", "avibe-app://live-activity/\(card.id)?session=other", "avibe-app://live-activity/../session"] {
            XCTAssertNil(owner.attributes(for: URL(string: raw)!))
        }
        await owner.endAll(reason: "logout")
    }

    func testTokenRotationReplacesTokenWithoutTransmittingNames() async throws {
        let rotated = expectation(description: "rotated token registered")
        let owner = coordinator(response: { _, method, path, body in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            if method == "PUT", body?["activity_token"] as? String == "aabb" { rotated.fulfill() }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        while card.tokenContinuation == nil { await Task.yield() }
        card.token = Data([0xaa, 0xbb])
        card.tokenContinuation?.yield(card.token!)
        await fulfillment(of: [rotated], timeout: 2)
        for call in calls where call.0 == "PUT" {
            XCTAssertEqual(Set(call.2!.keys), ["session_id", "turn_id", "push_registration_id", "activity_token", "requested_at"])
        }
        await owner.endAll(reason: "logout")
    }

    func testFailedRotatedTokenBecomesUnregisteredAcrossRelaunch() async throws {
        let rotated = expectation(description: "rotated token attempted")
        let owner = coordinator(response: { _, method, path, body in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            if method == "PUT", body?["activity_token"] as? String == "aabb" {
                rotated.fulfill()
                return .init(status: 503, json: ["error": "service_unavailable"], redirected: false)
            }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        while card.tokenContinuation == nil { await Task.yield() }
        card.token = Data([0xaa, 0xbb])
        card.tokenContinuation?.yield(card.token!)
        await fulfillment(of: [rotated], timeout: 2)
        _ = owner.invalidateRequests()
        calls.removeAll()
        let relaunched = coordinator()
        await relaunched.reconcile(target: target)
        XCTAssertEqual(calls.map { $0.0 }, ["PUT"])
        XCTAssertEqual(calls.first?.2?["activity_token"] as? String, "aabb")
        await relaunched.endAll(reason: "logout")
    }

    func testServiceUnavailablePreservesCardAndForegroundRetries() async throws {
        var unavailable = true
        let retry = expectation(description: "foreground retried registration")
        let owner = coordinator(response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            if unavailable { return .init(status: 503, json: ["error": "service_unavailable"], redirected: false) }
            if method == "PUT" { retry.fulfill() }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        XCTAssertEqual(card.state, .active)
        // Observing the initial token must not duplicate the first PUT.
        for _ in 0..<30 { await Task.yield() }
        unavailable = false
        await owner.reconcile(target: target)
        await fulfillment(of: [retry], timeout: 2)
        XCTAssertEqual(card.state, .active)
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" })
        await owner.endAll(reason: "logout")
    }

    func testRegisteredForegroundOnlyGetsAcrossRelaunch() async throws {
        let owner = coordinator()
        await start(owner)
        _ = owner.invalidateRequests()
        calls.removeAll()
        let relaunched = coordinator()
        await relaunched.reconcile(target: target)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls.map { $0.0 }, ["GET"])
        await relaunched.endAll(reason: "logout")
    }

    func testForegroundRegistersTokenRotatedWhileTerminatedBeforeGettingStoppedRow() async throws {
        let owner = coordinator()
        await start(owner)
        _ = owner.invalidateRequests()
        let card = try XCTUnwrap(cards.first)
        card.token = Data([0xaa, 0xbb]) // No stream event while the process was absent.
        calls.removeAll()
        let relaunched = coordinator(response: { _, method, _, _ in
            let status = method == "GET" ? "stopped" : "tracking"
            return .init(status: 200, json: ["activity": self.initial.merging(["status": status]) { _, new in new }], redirected: false)
        })
        await relaunched.reconcile(target: target)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls.map { $0.0 }, ["PUT"])
        XCTAssertEqual(calls.first?.2?["activity_token"] as? String, "aabb")
        XCTAssertEqual(card.state, .active)
        await relaunched.endAll(reason: "logout")
    }

    func testForegroundRotation503PersistsUnregisteredTokenForNextLaunch() async throws {
        let owner = coordinator()
        await start(owner)
        _ = owner.invalidateRequests()
        let card = try XCTUnwrap(cards.first)
        card.token = Data([0xaa, 0xbb])
        calls.removeAll()
        let offline = coordinator(response: { _, _, _, _ in
            .init(status: 503, json: ["error": "service_unavailable"], redirected: false)
        })
        await offline.reconcile(target: target)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls.map { $0.0 }, ["PUT"])
        XCTAssertEqual(card.state, .active)
        _ = offline.invalidateRequests()
        calls.removeAll()
        let recovered = coordinator()
        await recovered.reconcile(target: target)
        XCTAssertEqual(calls.map { $0.0 }, ["PUT"])
        XCTAssertEqual(calls.first?.2?["activity_token"] as? String, "aabb")
        XCTAssertEqual(card.state, .active)
        calls.removeAll()
        await recovered.reconcile(target: target)
        XCTAssertEqual(calls.map { $0.0 }, ["GET"])
        await recovered.endAll(reason: "logout")
    }

    func testStoppedGetForOldTokenCannotRetireNewRegistration() async throws {
        let fetching = expectation(description: "registered GET suspended")
        let rotated = expectation(description: "replacement token registered")
        var resumeGet: CheckedContinuation<Void, Never>?
        let owner = coordinator(response: { _, method, path, body in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            if method == "GET" {
                await withCheckedContinuation { resumeGet = $0; fetching.fulfill() }
                return .init(status: 200, json: ["activity": self.initial.merging(["status": "stopped"]) { _, new in new }], redirected: false)
            }
            if method == "PUT", body?["activity_token"] as? String == "aabb" { rotated.fulfill() }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        let reconciliation = Task { await owner.reconcile(target: target) }
        await fulfillment(of: [fetching], timeout: 2)
        card.token = Data([0xaa, 0xbb])
        card.tokenContinuation?.yield(card.token!)
        await fulfillment(of: [rotated], timeout: 2)
        resumeGet?.resume()
        await reconciliation.value
        XCTAssertEqual(card.state, .active)
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" })
        await owner.endAll(reason: "logout")
    }

    func testStoppedPutForOldTokenCannotRetireQueuedReplacement() async throws {
        let registering = expectation(description: "old token PUT suspended")
        let rotated = expectation(description: "latest token registered")
        var resumePut: CheckedContinuation<Void, Never>?
        let owner = coordinator(response: { _, method, path, body in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            if method == "PUT", body?["activity_token"] as? String == "aabb" {
                await withCheckedContinuation { resumePut = $0; registering.fulfill() }
                return .init(status: 200, json: ["activity": self.initial.merging(["status": "stopped"]) { _, new in new }], redirected: false)
            }
            if method == "PUT", body?["activity_token"] as? String == "ccdd" { rotated.fulfill() }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        card.token = Data([0xaa, 0xbb])
        card.tokenContinuation?.yield(card.token!)
        await fulfillment(of: [registering], timeout: 2)
        card.token = Data([0xcc, 0xdd])
        card.tokenContinuation?.yield(card.token!)
        resumePut?.resume()
        await fulfillment(of: [rotated], timeout: 2)
        XCTAssertEqual(card.state, .active)
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" })
        await owner.endAll(reason: "logout")
    }

    func testUnregisteredNetworkFailurePersistsAndRetriesPutAcrossRelaunch() async throws {
        let owner = coordinator(response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            throw URLError(.notConnectedToInternet)
        })
        await start(owner)
        XCTAssertEqual(try XCTUnwrap(cards.first).state, .active)
        _ = owner.invalidateRequests()
        calls.removeAll()
        let relaunched = coordinator()
        await relaunched.reconcile(target: target)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls.map { $0.0 }, ["PUT"])
        calls.removeAll()
        await relaunched.reconcile(target: target)
        XCTAssertEqual(calls.map { $0.0 }, ["GET"])
        await relaunched.endAll(reason: "logout")
    }

    func testWebKitStatusZeroKeepsUnregisteredCard() async throws {
        let owner = coordinator(response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 0, json: nil, redirected: false)
        })
        await start(owner)
        XCTAssertEqual(try XCTUnwrap(cards.first).state, .active)
        calls.removeAll()
        await owner.reconcile(target: target)
        // No answer at once is a lost connection: made once more, and no
        // more than that.
        XCTAssertEqual(calls.map { $0.0 }, ["PUT", "PUT"])
        await owner.endAll(reason: "logout")
    }

    /// The card's hidden WebView does not hold off the instance page's
    /// direct hand-over, so a hand-over may close the connection one of its
    /// requests was about to use. That request gets no answer at once and
    /// is made once more; the card is registered by the second.
    func testARequestThatGotNoAnswerAtOnceIsMadeOnceMore() async throws {
        try await registersOnTheSecondRequest(afterTheFirst: { .init(status: 0, json: nil, redirected: false) })
    }

    func testARequestWhoseDocumentWasLostAtOnceIsMadeOnceMore() async throws {
        try await registersOnTheSecondRequest(afterTheFirst: { throw VoiceCaptureInstanceClient.Failure.offline })
    }

    private func registersOnTheSecondRequest(
        afterTheFirst lost: @escaping @MainActor () throws -> VoiceCaptureInstanceClient.Response
    ) async throws {
        var puts = 0
        let owner = coordinator(response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            if method == "PUT" {
                puts += 1
                if puts == 1 { return try lost() }
            }
            return .init(status: 200, json: ["activity": self.initial.merging(["status": "tracking"]) { _, new in new }], redirected: false)
        })
        await start(owner)
        XCTAssertEqual(puts, 2)
        // Registered: the next foreground reads the row, it does not
        // register again.
        calls.removeAll()
        await owner.reconcile(target: target)
        XCTAssertEqual(calls.map { $0.0 }, ["GET"])
        await owner.endAll(reason: "logout")
    }

    /// A redirect (to sign-in, say) is not followed and so carries no
    /// status either, but it is the instance's answer: not made again.
    func testARedirectAtOnceIsAnAnswerAndIsNotMadeAgain() async throws {
        var puts = 0
        let owner = coordinator(response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            guard method == "PUT" else { return .init(status: 200, json: nil, redirected: false) }
            puts += 1
            return .init(status: 0, json: nil, redirected: true)
        })
        await start(owner)
        XCTAssertEqual(puts, 1)
        await owner.endAll(reason: "logout")
    }

    /// A request that waited out its deadline is not made again: the
    /// instance is not answering, and a second wait helps nobody.
    func testARequestThatRanOutOfTimeWithNoAnswerIsNotMadeAgain() async throws {
        try await registersOnce(whenEvery: { .init(status: 0, json: nil, redirected: false) })
    }

    func testARequestWhoseDocumentWasLostAfterItsWaitIsNotMadeAgain() async throws {
        try await registersOnce(whenEvery: { throw VoiceCaptureInstanceClient.Failure.offline })
    }

    private func registersOnce(
        whenEvery slow: @escaping @MainActor () throws -> VoiceCaptureInstanceClient.Response
    ) async throws {
        var clock = Date(timeIntervalSince1970: 1795001000)
        var puts = 0
        let owner = coordinator(now: { clock }, response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            guard method == "PUT" else { return .init(status: 200, json: nil, redirected: false) }
            puts += 1
            // The request took as long as a lost connection never does.
            clock += TurnActivityCoordinator.lostConnectionWithin
            return try slow()
        })
        await start(owner)
        XCTAssertEqual(puts, 1)
        await owner.endAll(reason: "logout")
    }

    /// The App's hidden client has a store of its own, so it is no other
    /// document of the page's store: neither a voice take's nor the card's
    /// holds off the instance page's direct hand-over.
    func testAHiddenClientIsNoOtherDocumentOfThePagesStore() async throws {
        let store = UUID()
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = WKWebsiteDataStore(forIdentifier: store)
        var page: WKWebView? = WKWebView(frame: .zero, configuration: configuration)
        DirectWebViewRegistry.shared.register(try XCTUnwrap(page), as: .runtime)
        var client: VoiceCaptureInstanceClient? = VoiceCaptureInstanceClient(
            target: VoiceCaptureTarget(
                accountID: "account-a", instanceID: "",
                origin: try XCTUnwrap(WebOrigin.parseConfigured("https://one.invalid")),
                storeIdentifier: store
            )
        )
        // Nothing answers at that name: the load fails, and the client
        // keeps its WebView until it is closed.
        _ = try? await client?.request("GET", "/api/web-push/live-activities/turn")
        XCTAssertNotNil(client?.releaseBarrier, "the client holds a WebView")
        let answer = DirectWebViewRegistry.shared.otherDocument(than: try XCTUnwrap(page), host: "one.invalid")
        XCTAssertEqual(answer, .sole, answer.rawValue)

        // Both WebViews this case made are let go, and the named store is
        // removed (or left to WebKit, which alone may still hold it).
        client?.close()
        let owners: [@MainActor () -> Bool] = [
            { [weak page] in page != nil },
            { [weak client] in client != nil },
        ]
        page = nil
        client = nil
        let failure = await FixtureStoreRemoval.remove(store) { owners.contains { $0() } }
        XCTAssertNil(failure, String(describing: failure))
    }

    func testUnregisteredExpiresAfterEightHoursWithoutAdvancingStaleDate() async throws {
        var clock = Date(timeIntervalSince1970: 1795001000)
        let owner = coordinator(now: { clock }, response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 503, json: ["error": "service_unavailable"], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        clock = clock.addingTimeInterval(28799)
        await owner.reconcile(target: target)
        XCTAssertEqual(card.state, .active)
        XCTAssertEqual(card.content.confirmedAt, self.initial["confirmed_at"] as? Int)
        clock = clock.addingTimeInterval(1)
        await owner.reconcile(target: target)
        XCTAssertEqual(card.state, .dismissed)
    }

    func testInitialRegistrationRefusalsEndImmediately() async throws {
        for (status, error) in [(403, "registration_not_owned"),
                                          (404, "not_found"),
                                          (400, "invalid_live_activity"),
                                          (409, "activity_conflict"),
                                          (409, "activity_expired")] {
            defaults.removePersistentDomain(forName: suite)
            let owner = coordinator(response: { _, _, path, _ in
                if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
                return .init(status: status, json: ["error": error], redirected: false)
            })
            await start(owner)
            XCTAssertEqual(try XCTUnwrap(cards.last).state, .dismissed)
            _ = owner.invalidateRequests()
            cards.removeAll()
        }
    }

    func testRequestedAtStaysFixedAcrossRelaunchRetriesAndRotation() async throws {
        var clock = Date(timeIntervalSince1970: 1795001000.9)
        let owner = coordinator(now: { clock }, response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 503, json: ["error": "service_unavailable"], redirected: false)
        })
        await start(owner)
        XCTAssertEqual(calls.first { $0.0 == "PUT" }?.2?["requested_at"] as? Int, 1795001000)
        _ = owner.invalidateRequests()
        clock = clock.addingTimeInterval(7200)
        let rotated = expectation(description: "new token carries original request time")
        let relaunched = coordinator(now: { clock }, response: { _, method, _, body in
            if method == "PUT", body?["activity_token"] as? String == "aabb" { rotated.fulfill() }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await relaunched.reconcile(target: target)
        let card = try XCTUnwrap(cards.first)
        card.token = Data([0xaa, 0xbb])
        card.tokenContinuation?.yield(card.token!)
        await fulfillment(of: [rotated], timeout: 2)
        let puts = calls.filter { $0.0 == "PUT" }
        XCTAssertEqual(puts.count, 3)
        XCTAssertTrue(puts.allSatisfy { $0.2?["requested_at"] as? Int == 1795001000 })
        await relaunched.endAll(reason: "logout")
    }

    func testPutStoppedRetiresCardImmediatelyEvenWithTerminalContent() async throws {
        let owner = coordinator(response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 200, json: ["activity": ["status": "stopped", "phase": "done",
                "started_at": 1795000000, "ended_at": 1795001000, "confirmed_at": 1795001000]], redirected: false)
        })
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        XCTAssertEqual(card.state, .dismissed)
        XCTAssertTrue(card.endedImmediately)
        calls.removeAll()
        await owner.reconcile(target: target)
        XCTAssertTrue(calls.isEmpty)
    }

    func testRegisteredStoppedOverridesNewerContentAndTerminalPhase() async throws {
        var stopped = false
        let owner = coordinator(response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            let body = stopped ? ["status": "stopped", "phase": "done", "started_at": 1795000000,
                                  "ended_at": 1795000100, "confirmed_at": 1795000100] : self.initial
            return .init(status: 200, json: ["activity": body], redirected: false)
        })
        await start(owner)
        stopped = true
        await owner.reconcile(target: target)
        XCTAssertEqual(try XCTUnwrap(cards.first).state, .dismissed)
    }

    func testRegistered503KeepsContentAndDoesNotPut() async throws {
        var unavailable = false
        let owner = coordinator(response: { _, _, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return unavailable ? .init(status: 503, json: ["error": "service_unavailable"], redirected: false)
                : .init(status: 200, json: ["activity": self.initial], redirected: false)
        })
        await start(owner)
        calls.removeAll()
        unavailable = true
        await owner.reconcile(target: target)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(calls.map { $0.0 }, ["GET"])
        XCTAssertEqual(try XCTUnwrap(cards.first).state, .active)
        await owner.endAll(reason: "logout")
    }

    func testSystemEndRetainsCardAcrossForegroundAndRelaunch() async throws {
        let owner = coordinator()
        await start(owner)
        let card = try XCTUnwrap(cards.first)
        while card.stateContinuation == nil { await Task.yield() }
        card.state = .ended
        card.content.phase = .done
        card.content.endedAt = card.content.confirmedAt
        card.stateContinuation?.yield(.ended)
        for _ in 0..<30 { await Task.yield() }
        let relaunched = coordinator()
        await relaunched.reconcile(target: target)
        XCTAssertEqual(card.state, .ended)
        XCTAssertFalse(card.endedImmediately)
        XCTAssertNotNil(relaunched.attributes(for: URL(string: "avibe-app://live-activity/\(card.id)")!))
        await relaunched.endAll(reason: "logout")
    }


    /// Lock Screen progress ships v2 (partner conversation + temporary Agent);
    /// legacy v1 `liveActivities` stays absent and methods stay recognized.
    func testLockScreenProgressCapabilityReplacesLegacyCapability() {
        XCTAssertEqual(NativeShellMetadata.capabilities["lockScreenProgress"], 2)
        XCTAssertNil(NativeShellMetadata.capabilities["liveActivities"])
        for method in ["setting", "setSetting", "observe", "openSettings", "status", "start", "stop"] {
            guard case .success(let request) = NativeBridgeRequest.parse(["method": "liveActivity." + method, "params": [:]]) else {
                XCTFail("Missing bridge method: " + method); continue
            }
            XCTAssertEqual(request.method.rawValue, "liveActivity." + method)
        }
    }

    func testBridgeRefusesV1AndDispatchesOnlyV2() async throws {
        let origin = try XCTUnwrap(WebOrigin(url: URL(string: target.instanceOrigin)!))
        var received: [NativeBridgeMethod] = []
        let webView = WKWebView(frame: .zero, configuration: NativeBridgeConfiguration.make(
            instanceOrigin: origin, websiteDataStore: .nonPersistent(), setOuterScrollLocked: { _, _ in false },
            liveActivity: { request, _ in
                received.append(request.method)
                return ["ok": true]
            }))
        let loader = TurnActivityPageLoader()
        webView.navigationDelegate = loader
        try await loader.loadHTML("<!doctype html><title>Live Activity bridge</title>", baseURL: origin.url, in: webView)
        let result = try await webView.callAsyncJavaScript("""
            const codes = [];
            for (const [method, params] of [
              ['liveActivity.status', {sessionId: 'session-1'}],
              ['liveActivity.start', {sessionId: 'session-1', agentName: 'Agent', sessionTitle: null}],
              ['liveActivity.stop', {sessionId: 'session-1'}],
              ['liveActivity.setting', {}],
              ['liveActivity.setSetting', {enabled: true}],
              ['liveActivity.observe', {sessionId: null}],
              ['liveActivity.openSettings', {}],
            ]) {
              try { await window.avibeNative.call(method, params); codes.push('ok'); }
              catch (error) { codes.push(error.code); }
            }
            return codes;
            """, arguments: [:], in: nil, contentWorld: .page)
        XCTAssertEqual(result as? [String], ["unsupported", "unsupported", "unsupported", "ok", "ok", "ok", "ok"])
        XCTAssertEqual(received, [.liveActivitySetting, .liveActivitySetSetting, .liveActivityObserve, .liveActivityOpenSettings])
    }

    /// At launch every card an earlier build left ends at once, and the
    /// ledger goes, with no instance request then or at a later sign-out.
    func testEndingAllLocallyDismissesEveryCardAndForgetsTheLedgerWithoutRequests() async throws {
        let owner = coordinator()
        await start(owner)
        XCTAssertFalse(cards.isEmpty)
        calls.removeAll()

        await owner.endAllLocally()

        for card in cards {
            XCTAssertEqual(card.state, .dismissed)
        }
        XCTAssertTrue(calls.isEmpty)
        let stored = try XCTUnwrap(defaults.data(forKey: "avibe.liveActivities.turns.v1"))
        let ledger = try XCTUnwrap(JSONSerialization.jsonObject(with: stored) as? [String: Any])
        XCTAssertEqual((ledger["records"] as? [String: Any])?.isEmpty, true)

        await owner.endAll(reason: "logout")
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" })
    }


    /// The shipped coordinator is switched on (12-31): defaults on once
    /// (recovering devices forced off by 55.1/56.1) and starts a card on leave.
    func testTheShippedCoordinatorStartsACardAndHonorsUserToggleOff() async {
        XCTAssertTrue(TurnActivityCoordinator.shipsLockScreenProgress)
        defaults.set(false, forKey: "avibe.liveActivities.enabled")
        let owner = shippedCoordinator()
        XCTAssertTrue(owner.deviceEnabled)
        XCTAssertEqual(owner.setting()["enabled"] as? Bool, true)
        await observe(owner)
        await owner.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)
        XCTAssertTrue(calls.contains { $0.0 == "PUT" })
        // Once the user explicitly toggles it off, a relaunch keeps it off.
        await owner.setSetting(false)
        XCTAssertFalse(shippedCoordinator().deviceEnabled)
    }

    /// Switched on (`available: true`), the feature the switch restores: a
    /// setting stored on stays on, and leaving the App while an observed Turn
    /// runs starts its card.
    func testSwitchedOnTheCoordinatorStartsACard() async {
        defaults.set(true, forKey: "avibe.liveActivities.enabled")
        let owner = shippedCoordinator(available: true)
        XCTAssertTrue(owner.deviceEnabled)
        XCTAssertTrue(defaults.bool(forKey: "avibe.liveActivities.enabled"))
        XCTAssertEqual(owner.setting()["enabled"] as? Bool, true)
        await observe(owner)
        await owner.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)
        XCTAssertEqual(cards.first?.state, .active)
        XCTAssertTrue(calls.contains { $0.0 == "PUT" }, "The card is registered with the instance")
    }

    /// Switched off (`available: false`): a setting an earlier build stored on
    /// reads off; turning it on, an observation and a departure start nothing
    /// and never register or delete anything (only dry-run turn prefetch runs).
    func testSwitchedOffTheCoordinatorRefusesEveryStart() async {
        defaults.set(true, forKey: "avibe.liveActivities.enabled")
        let owner = shippedCoordinator(available: false)
        XCTAssertFalse(owner.deviceEnabled)
        await owner.setSetting(true)
        XCTAssertEqual(owner.setting()["enabled"] as? Bool, false)
        await observe(owner)
        XCTAssertNil(owner.willDeactivate(registrationID: "registration-1"))
        await owner.foreground(target: target)
        await owner.reconcile(target: target)
        XCTAssertTrue(cards.isEmpty)
        XCTAssertTrue(calls.allSatisfy { $0.0 == "GET" && $0.1.contains("/turn?") })
    }

    /// A user who switched the setting on, then ran a switched-off build, then
    /// a switched-on one, finds it on again: the switched-off build stores no
    /// forced value (55.1 and 56.1 did).
    func testASwitchedOffBuildKeepsTheUsersSettingForTheNextSwitchedOnBuild() async {
        let before = shippedCoordinator(available: true)
        await before.setSetting(true)
        XCTAssertTrue(before.deviceEnabled)

        let off = shippedCoordinator(available: false)
        XCTAssertFalse(off.deviceEnabled)
        XCTAssertEqual(off.setting()["enabled"] as? Bool, false)
        await off.setSetting(true)
        await off.foreground(target: target)
        await off.endAllLocally()

        let on = shippedCoordinator(available: true)
        XCTAssertTrue(on.deviceEnabled)
        XCTAssertEqual(on.setting()["enabled"] as? Bool, true)
    }

    /// Switched off: a card an earlier build started ends at launch (what the
    /// App runs with the setting off) and, if one shows again, when the App
    /// comes to the front.
    func testSwitchedOffTheCoordinatorEndsRunningCardsAtLaunchAndInTheForeground() async {
        let earlier = coordinator()
        await start(earlier)
        XCTAssertEqual(cards.count, 1)
        XCTAssertEqual(cards.first?.state, .active)

        let relaunched = shippedCoordinator(available: false)
        XCTAssertFalse(relaunched.deviceEnabled)
        await relaunched.endAllLocally()
        XCTAssertEqual(cards.first?.state, .dismissed)

        let later = FakeTurnActivity(attributes: cards[0].attributes, content: cards[0].content)
        cards.append(later)
        await relaunched.foreground(target: target)
        XCTAssertNotEqual(later.state, .active)
    }

    /// The coordinator as the App builds it: no `available` argument, so it
    /// follows `shipsLockScreenProgress`, unless a test passes one.
    private func shippedCoordinator(
        available: Bool? = nil,
        enabled: @escaping @MainActor () -> Bool = { true },
        now: @escaping @MainActor () -> Date = { Date() },
        response: TurnActivityCoordinator.Request? = nil,
        mayRequest: @escaping @MainActor (TurnActivityCoordinator.Target) -> Bool = { _ in true },
        active: @escaping @MainActor () -> Bool = { true },
        pathUse: DirectPathUse = DirectPathUse(seconds: { 0 }, app: "92.2")
    ) -> TurnActivityCoordinator {
        let owner = TurnActivityCoordinator(defaults: defaults, now: now, enabled: enabled, activities: { self.cards }, create: { attributes, state in
            let card = FakeTurnActivity(attributes: attributes, content: state)
            self.cards.append(card)
            return card
        }, request: { target, method, path, body in
            self.calls.append((method, path, body))
            if let response { return try await response(target, method, path, body) }
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": self.initial], redirected: false) }
            return .init(status: 200, json: ["activity": self.initial.merging(["status": "tracking"]) { _, new in new }], redirected: false)
        }, mayRequest: mayRequest, available: available ?? TurnActivityCoordinator.shipsLockScreenProgress,
           isActive: active, beginBackgroundTask: { _ in {} }, pathUse: pathUse, prefetchRetryDelay: 0)
        owner.selectTarget(target)
        return owner
    }

    private final class SendableClock: @unchecked Sendable {
        private let lock = NSLock()
        private var date: Date
        init(_ date: Date = Date(timeIntervalSince1970: 1795001000)) { self.date = date }
        var now: Date { lock.withLock { date } }
        var seconds: Int { lock.withLock { Int(date.timeIntervalSince1970) } }
        func advance(_ interval: TimeInterval) { lock.withLock { date = date.addingTimeInterval(interval) } }
    }

    func testTurnObservationCapabilityIsAdvertisedWithoutLockScreenProgress() {
        XCTAssertEqual(NativeShellMetadata.capabilities["turnObservation"], 1)
        XCTAssertEqual(NativeShellMetadata.capabilities["lockScreenProgress"], 2)
        XCTAssertNil(NativeShellMetadata.capabilities["liveActivities"])
    }

    func testDryRunSettingFalseOrUnsetMakesNoRequestAndRecordsOnlyWithConversationOnScreen() async throws {
        let clock = SendableClock()
        let use = DirectPathUse(seconds: { clock.seconds }, app: "92.2")
        let scope = DirectPathUse.Scope(store: target.storeID, host: "one.example")

        for settingValue in [nil, false] as [Bool?] {
            defaults.removePersistentDomain(forName: suite)
            if let settingValue { defaults.set(settingValue, forKey: "avibe.liveActivities.enabled") }
            calls.removeAll()
            let owner = shippedCoordinator(available: false, now: { clock.now }, pathUse: use)
            // No conversation on screen: departure emits nothing and sends nothing.
            XCTAssertNil(owner.willDeactivate(registrationID: "registration-1"))
            XCTAssertEqual(use.takePendingTurnCards(for: scope), [])

            // Running conversation on screen with setting off/unset: no prefetch request.
            await observe(owner, running: true)
            clock.advance(1.25)
            XCTAssertNil(owner.willDeactivate(registrationID: "registration-1"))
            await owner.foreground(target: target)
            XCTAssertTrue(cards.isEmpty)
            XCTAssertTrue(calls.isEmpty)
            XCTAssertNil(defaults.data(forKey: "avibe.liveActivities.turns.v1"))
            XCTAssertEqual(defaults.object(forKey: "avibe.liveActivities.enabled") as? Bool, settingValue)

            let rows = use.takePendingTurnCards(for: scope)
            XCTAssertEqual(rows.count, 1)
            let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(rows[0].utf8)) as? [String: Any])
            XCTAssertEqual(obj["outcome"] as? String, "setting_off")
            XCTAssertEqual(obj["lookup"] as? String, "none")
            XCTAssertEqual(obj["lookup_ms"] as? Int, -1)
            XCTAssertEqual(obj["running_ms"] as? Int, 1250)

            // Leaving the chat clears observation; next departure emits nothing.
            await owner.observe(nil)
            XCTAssertNil(owner.willDeactivate(registrationID: "registration-1"))
            XCTAssertEqual(use.takePendingTurnCards(for: scope), [])
        }
    }

    func testDryRunRecordsEveryOutcomeWithoutCreatingRegisteringSavingOrEnding() async throws {
        let clock = SendableClock()
        let use = DirectPathUse(seconds: { clock.seconds }, app: "92.2")
        let scope = DirectPathUse.Scope(store: target.storeID, host: "one.example")
        let otherTarget = TurnActivityCoordinator.Target(
            accountID: target.accountID,
            instanceOrigin: "https://two.example",
            storeID: target.storeID
        )
        let otherScope = DirectPathUse.Scope(store: target.storeID, host: "two.example")

        var systemEnabled = true
        var isActive = true
        var confirmed = true
        var turnStatus = 200
        var turnJSON: [String: Any]? = ["turn": initial]
        var createCount = 0

        defaults.set(true, forKey: "avibe.liveActivities.enabled")
        let existingCard = FakeTurnActivity(
            attributes: TurnActivityAttributes(
                agentName: "Existing", sessionTitle: nil,
                accountID: target.accountID, instanceOrigin: target.instanceOrigin,
                sessionID: "old-session", turnID: "old-turn"
            ),
            content: .init(phase: .working, startedAt: 1795000000, endedAt: nil, confirmedAt: 1795000000)
        )
        cards = [existingCard]

        let owner = TurnActivityCoordinator(
            defaults: defaults,
            now: { clock.now },
            enabled: { systemEnabled },
            activities: { self.cards },
            create: { attributes, state in
                createCount += 1
                let card = FakeTurnActivity(attributes: attributes, content: state)
                self.cards.append(card)
                return card
            },
            request: { _, method, path, body in
                self.calls.append((method, path, body))
                clock.advance(0.05)
                return .init(status: turnStatus, json: turnJSON, redirected: false)
            },
            mayRequest: { _ in confirmed },
            available: false,
            isActive: { isActive },
            beginBackgroundTask: { _ in { XCTFail("dry run must not take a background lease") } },
            pathUse: use
        )
        owner.selectTarget(target)

        func takeSingle(from targetScope: DirectPathUse.Scope = scope) throws -> (String, [String: Any]) {
            let rows = use.takePendingTurnCards(for: targetScope)
            XCTAssertEqual(rows.count, 1)
            let obj = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(rows[0].utf8)) as? [String: Any])
            return (rows[0], obj)
        }

        // 1. setting_off
        defaults.set(false, forKey: "avibe.liveActivities.enabled")
        await observe(owner, sessionID: "secret-session-id", running: true)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        XCTAssertEqual(try takeSingle().1["outcome"] as? String, "setting_off")
        defaults.set(true, forKey: "avibe.liveActivities.enabled")
        await owner.observe(nil)

        // 2. system_off
        systemEnabled = false
        await observe(owner, sessionID: "secret-session-id", running: true)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        XCTAssertEqual(try takeSingle().1["outcome"] as? String, "system_off")
        systemEnabled = true

        // 3. not_active
        isActive = false
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        XCTAssertEqual(try takeSingle().1["outcome"] as? String, "not_active")
        isActive = true

        // 4. not_running
        await observe(owner, sessionID: "secret-session-id", running: false)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        let notRunning = try takeSingle().1
        XCTAssertEqual(notRunning["outcome"] as? String, "not_running")
        XCTAssertEqual(notRunning["lookup"] as? String, "none")
        XCTAssertEqual(notRunning["lookup_ms"] as? Int, -1)
        XCTAssertEqual(notRunning["running_ms"] as? Int, -1)

        // 5. other_instance
        await observe(owner, sessionID: "secret-session-id", running: true)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id", target: otherTarget))
        XCTAssertEqual(try takeSingle(from: otherScope).1["outcome"] as? String, "other_instance")

        // 6. not_confirmed (both via mayRequest == false and via bootstrap confirmed == false)
        confirmed = false
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        XCTAssertEqual(try takeSingle().1["outcome"] as? String, "not_confirmed")
        confirmed = true
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id", confirmed: false))
        XCTAssertEqual(try takeSingle().1["outcome"] as? String, "not_confirmed")

        // 7. no_turn
        turnStatus = 409
        turnJSON = ["error": "no_active_turn"]
        await observe(owner, sessionID: "secret-session-id-2", running: true)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        let noTurn = try takeSingle().1
        XCTAssertEqual(noTurn["outcome"] as? String, "no_turn")
        XCTAssertEqual(noTurn["lookup"] as? String, "no_active_turn")

        // 8. no_push_registration (does NOT consume turn in dryRunShownTurns)
        turnStatus = 200
        turnJSON = ["turn": initial]
        await observe(owner, sessionID: "secret-session-id-3", running: true)
        XCTAssertNil(owner.willDeactivate(registrationID: nil))
        let noPush = try takeSingle().1
        XCTAssertEqual(noPush["outcome"] as? String, "no_push_registration")
        XCTAssertEqual(noPush["lookup"] as? String, "ok")

        // 9. would_start (consumes turn in in-memory dryRunShownTurns only)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        clock.advance(12)
        let (rawWouldStart, wouldStart) = try takeSingle()
        XCTAssertEqual(wouldStart["outcome"] as? String, "would_start")
        XCTAssertEqual(wouldStart["lookup"] as? String, "ok")
        XCTAssertEqual(wouldStart["lookup_ms"] as? Int, 50)
        XCTAssertEqual(wouldStart["age_s"] as? Int, 12)
        // No private text (ids, names, titles, hosts, registration) ever enters the record.
        for privateText in ["secret-session-id", "首席安全官", "依赖审计", "one.example", "turn-1", "secret-reg-id"] {
            XCTAssertFalse(rawWouldStart.contains(privateText), "leaked \(privateText) in \(rawWouldStart)")
        }

        // 10. already_shown (second departure on same Turn)
        XCTAssertNil(owner.willDeactivate(registrationID: "secret-reg-id"))
        XCTAssertEqual(try takeSingle().1["outcome"] as? String, "already_shown")

        // Dry run never created, registered, saved to ledger/defaults, or ended existing cards.
        XCTAssertEqual(createCount, 0)
        XCTAssertEqual(cards.count, 1)
        XCTAssertEqual(existingCard.state, .active)
        XCTAssertTrue(calls.allSatisfy { $0.0 == "GET" && $0.1.contains("/turn?") })
        XCTAssertNil(defaults.data(forKey: "avibe.liveActivities.turns.v1"))
        XCTAssertTrue(defaults.bool(forKey: "avibe.liveActivities.enabled"))

        // A relaunched switched-on coordinator still sees turn-1 as NOT shown in the persisted ledger.
        let onLater = shippedCoordinator(available: true, now: { clock.now }, pathUse: use)
        await observe(onLater, sessionID: "secret-session-id-3", running: true)
        await onLater.willDeactivate(registrationID: "secret-reg-id")?.value
        XCTAssertEqual(cards.count, 2)
        await onLater.endAll(reason: "logout")
    }

    func testDryRunLookupStatesAndTimingsDistinguishPendingNoActiveTurnRefusedNoAnswerAndBadAnswer() async throws {
        let clock = SendableClock()
        let use = DirectPathUse(seconds: { clock.seconds }, app: "92.2")
        let scope = DirectPathUse.Scope(store: target.storeID, host: "one.example")
        defaults.set(true, forKey: "avibe.liveActivities.enabled")

        // 1. Pending lookup: leave occurs while GET /turn is still suspended.
        var resumePending: CheckedContinuation<Void, Never>?
        let pendingOwner = shippedCoordinator(
            available: false,
            now: { clock.now },
            response: { _, _, _, _ in
                await withCheckedContinuation { resumePending = $0 }
                clock.advance(0.3)
                return .init(status: 200, json: ["turn": self.initial], redirected: false)
            },
            pathUse: use
        )
        let observeTask = Task { await self.observe(pendingOwner, sessionID: "ses-pending", running: true) }
        while resumePending == nil { await Task.yield() }
        clock.advance(0.24)
        XCTAssertNil(pendingOwner.willDeactivate(registrationID: "r"))
        resumePending?.resume()
        await observeTask.value

        let pendingRow = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(XCTUnwrap(use.takePendingTurnCards(for: scope).first).utf8)) as? [String: Any]
        )
        XCTAssertEqual(pendingRow["outcome"] as? String, "no_turn")
        XCTAssertEqual(pendingRow["lookup"] as? String, "pending")
        XCTAssertEqual(pendingRow["lookup_ms"] as? Int, 240)
        XCTAssertEqual(pendingRow["running_ms"] as? Int, 240)

        // 2. Finished lookup words: no_active_turn, refused (401 + redirect), no_answer (503 + throw), bad_answer (200 invalid + 500).
        let cases: [(String, @MainActor () throws -> VoiceCaptureInstanceClient.Response, String)] = [
            ("ses-409", { .init(status: 409, json: ["error": "no_active_turn"], redirected: false) }, "no_active_turn"),
            ("ses-401", { .init(status: 401, json: ["error": "remote_access_login_required"], redirected: false) }, "refused"),
            ("ses-redir", { .init(status: 0, json: nil, redirected: true) }, "refused"),
            ("ses-503", { .init(status: 503, json: ["error": "service_unavailable"], redirected: false) }, "no_answer"),
            ("ses-err", { throw URLError(.notConnectedToInternet) }, "no_answer"),
            ("ses-bad200", { .init(status: 200, json: ["turn": ["turn_id": ""]], redirected: false) }, "bad_answer"),
            ("ses-500", { .init(status: 500, json: nil, redirected: false) }, "bad_answer"),
        ]
        for (sid, makeResponse, expectedLookup) in cases {
            let owner = shippedCoordinator(
                available: false,
                now: { clock.now },
                response: { _, _, _, _ in
                    clock.advance(0.085)
                    return try makeResponse()
                },
                pathUse: use
            )
            await observe(owner, sessionID: sid, running: true)
            clock.advance(1.5)
            XCTAssertNil(owner.willDeactivate(registrationID: "r"))
            let row = try XCTUnwrap(
                JSONSerialization.jsonObject(with: Data(XCTUnwrap(use.takePendingTurnCards(for: scope).first).utf8)) as? [String: Any]
            )
            XCTAssertEqual(row["outcome"] as? String, "no_turn", sid)
            XCTAssertEqual(row["lookup"] as? String, expectedLookup, sid)
            XCTAssertEqual(row["lookup_ms"] as? Int, 85, sid)
            XCTAssertEqual(row["running_ms"] as? Int, 1585, sid)
        }

        // 3. Local mayRequest refusal during observe leaves lookup as `none` (not asked), not `refused`.
        var mayAsk = false
        let localUnconfirmedOwner = shippedCoordinator(
            available: false,
            now: { clock.now },
            mayRequest: { _ in mayAsk },
            pathUse: use
        )
        await observe(localUnconfirmedOwner, sessionID: "ses-unasked", running: true)
        mayAsk = true
        XCTAssertNil(localUnconfirmedOwner.willDeactivate(registrationID: "r"))
        let unaskedRow = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(XCTUnwrap(use.takePendingTurnCards(for: scope).first).utf8)) as? [String: Any]
        )
        XCTAssertEqual(unaskedRow["outcome"] as? String, "no_turn")
        XCTAssertEqual(unaskedRow["lookup"] as? String, "none")
        XCTAssertEqual(unaskedRow["lookup_ms"] as? Int, -1)

        // 4. Dry-run foreground asks again when stored setting is on.
        var foregroundStatus = 409
        var foregroundJSON: [String: Any]? = ["error": "no_active_turn"]
        let fgOwner = shippedCoordinator(
            available: false,
            now: { clock.now },
            response: { _, _, _, _ in
                clock.advance(0.04)
                return .init(status: foregroundStatus, json: foregroundJSON, redirected: false)
            },
            pathUse: use
        )
        await observe(fgOwner, sessionID: "ses-fg", running: true)
        XCTAssertNil(fgOwner.willDeactivate(registrationID: "r"))
        let fgFirst = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(XCTUnwrap(use.takePendingTurnCards(for: scope).first).utf8)) as? [String: Any]
        )
        XCTAssertEqual(fgFirst["outcome"] as? String, "no_turn")
        XCTAssertEqual(fgFirst["lookup"] as? String, "no_active_turn")

        foregroundStatus = 200
        foregroundJSON = ["turn": initial]
        await fgOwner.foreground(target: target)
        XCTAssertNil(fgOwner.willDeactivate(registrationID: "r"))
        let fgSecond = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(XCTUnwrap(use.takePendingTurnCards(for: scope).first).utf8)) as? [String: Any]
        )
        XCTAssertEqual(fgSecond["outcome"] as? String, "would_start")
        XCTAssertEqual(fgSecond["lookup"] as? String, "ok")
        XCTAssertEqual(fgSecond["lookup_ms"] as? Int, 40)

        // 5. running_ms persists across title updates on the same running conversation and caps at 600000.
        let capOwner = shippedCoordinator(available: false, now: { clock.now }, pathUse: use)
        await capOwner.observe(.init(sessionID: "ses-cap", agentName: "Vibey", sessionTitle: "A", running: true, target: target))
        clock.advance(700)
        await capOwner.observe(.init(sessionID: "ses-cap", agentName: "Vibey", sessionTitle: "B", running: true, target: target))
        XCTAssertNil(capOwner.willDeactivate(registrationID: "r"))
        let capRow = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(XCTUnwrap(use.takePendingTurnCards(for: scope).first).utf8)) as? [String: Any]
        )
        XCTAssertEqual(capRow["outcome"] as? String, "would_start")
        XCTAssertEqual(capRow["lookup"] as? String, "ok")
        XCTAssertEqual(capRow["running_ms"] as? Int, 600_000)
    }

    func testRealPathRefusesDifferentTargetAndUnconfirmedBootstrap() async {
        defaults.set(true, forKey: "avibe.liveActivities.enabled")
        let owner = shippedCoordinator(available: true)
        let otherTarget = TurnActivityCoordinator.Target(
            accountID: target.accountID,
            instanceOrigin: "https://two.example",
            storeID: target.storeID
        )
        await observe(owner)
        calls.removeAll()

        XCTAssertNil(owner.willDeactivate(registrationID: "registration-1", target: otherTarget))
        XCTAssertNil(owner.willDeactivate(registrationID: "registration-1", target: target, confirmed: false))
        XCTAssertTrue(cards.isEmpty)
        XCTAssertTrue(calls.isEmpty)

        await owner.willDeactivate(registrationID: "registration-1", target: target, confirmed: true)?.value
        XCTAssertEqual(cards.count, 1)
        XCTAssertTrue(calls.contains { $0.0 == "PUT" })
        await owner.endAll(reason: "logout")
    }

    func testDeviceSettingDefaultsOnAndTurningOffStopsStarts() async {
        let owner = coordinator()
        XCTAssertEqual(owner.setting()["enabled"] as? Bool, TurnActivityCoordinator.defaultLockScreenProgressEnabled)
        XCTAssertEqual(owner.setting()["systemEnabled"] as? Bool, true)
        await owner.setSetting(false)
        XCTAssertFalse(coordinator().deviceEnabled)
        await observe(owner)
        calls.removeAll()
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertTrue(cards.isEmpty)
        XCTAssertTrue(calls.isEmpty)
        await owner.setSetting(true)
        XCTAssertTrue(coordinator().deviceEnabled)
    }

    func testDepartureNeedsActiveAppSystemPermissionAndPushRegistration() async {
        for (systemEnabled, active, registration) in [(false, true, "r" as String?), (true, false, "r"), (true, true, nil)] {
            let owner = coordinator(enabled: systemEnabled, active: { active })
            await owner.setSetting(true)
            await observe(owner)
            calls.removeAll()
            XCTAssertNil(owner.willDeactivate(registrationID: registration))
            XCTAssertTrue(cards.isEmpty)
            XCTAssertTrue(calls.isEmpty)
        }
    }

    func testRepeatedDepartureAndForegroundNeverStartSameTurnTwice() async {
        let owner = coordinator()
        await owner.setSetting(true)
        await observe(owner)
        XCTAssertTrue(cards.isEmpty)
        let task = owner.willDeactivate(registrationID: "r")
        XCTAssertEqual(cards.count, 1) // Created before this synchronous call returns.
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        await task?.value
        await owner.foreground(target: target)
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertEqual(cards.count, 1)
        await owner.endAll(reason: "logout")
    }

    func testNewTurnCreatesSynchronouslyBeforeDisplacedCardEnds() async throws {
        var turn = initial
        var leaseBegins = 0
        var leaseEnds = 0
        let owner = coordinator(response: { _, _, path, _ in
            .init(status: 200, json: [path.contains("/turn?") ? "turn" : "activity": turn], redirected: false)
        }, onCreate: { _ in
            if let previous = self.cards.last { XCTAssertEqual(previous.state, .active) }
        }, background: { _ in
            leaseBegins += 1
            return { leaseEnds += 1 }
        })
        await start(owner)
        let old = try XCTUnwrap(cards.first)
        turn["turn_id"] = "turn-2"
        await owner.foreground(target: target)
        let task = owner.willDeactivate(registrationID: "r")
        XCTAssertEqual(cards.count, 2)
        XCTAssertEqual(old.state, .active)
        XCTAssertEqual(leaseBegins, 2)
        await task?.value
        XCTAssertEqual(old.state, .dismissed)
        XCTAssertEqual(leaseEnds, 2)
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.2?["reason"] as? String == "replaced" })
        await owner.endAll(reason: "logout")
    }

    func testTurningOffEndsCardAndReenableCannotRepeatTurn() async {
        let owner = coordinator()
        await start(owner)
        await owner.setSetting(false)
        XCTAssertEqual(cards.first?.state, .dismissed)
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.2?["reason"] as? String == "disabled" })
        await owner.setSetting(true)
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertEqual(cards.count, 1)
    }

    func testReplacementFencesSuspendedGetBeforeOldCardFinishesEnding() async throws {
        var turn = initial
        var resumeGet: CheckedContinuation<Void, Never>?
        var resumeEnd: CheckedContinuation<Void, Never>?
        let owner = coordinator(response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": turn], redirected: false) }
            if method == "GET" {
                await withCheckedContinuation { resumeGet = $0 }
                return .init(status: 200, json: ["activity": self.initial.merging([
                    "phase": "done", "ended_at": 1795001000, "confirmed_at": 1795001000
                ]) { _, new in new }], redirected: false)
            }
            return .init(status: 200, json: ["activity": turn], redirected: false)
        })
        await start(owner)
        let old = try XCTUnwrap(cards.first)
        let reconciliation = Task { await owner.reconcile(target: target) }
        while resumeGet == nil { await Task.yield() }
        turn["turn_id"] = "turn-2"
        await observe(owner, sessionID: "session-2")
        old.beforeEnd = { await withCheckedContinuation { resumeEnd = $0 } }
        let departure = owner.willDeactivate(registrationID: "r")
        let saved = try XCTUnwrap(defaults.data(forKey: "avibe.liveActivities.turns.v1"))
        let ledger = try XCTUnwrap(JSONSerialization.jsonObject(with: saved) as? [String: Any])
        let records = try XCTUnwrap(ledger["records"] as? [String: Any])
        XCTAssertNil(records[old.id], "A relaunch must not restore the displaced registration")
        while resumeEnd == nil { await Task.yield() }
        resumeGet?.resume()
        await reconciliation.value
        XCTAssertEqual(old.state, .active)
        XCTAssertEqual(old.content.phase, .working)
        old.beforeEnd = nil
        resumeEnd?.resume()
        await departure?.value
        XCTAssertEqual(old.state, .dismissed)
        XCTAssertTrue(old.endedImmediately)
        await owner.endAll(reason: "logout")
    }

    func testObserveDeduplicatesAndForegroundRefreshesWithoutCreating() async {
        let owner = coordinator()
        await owner.setSetting(true)
        await observe(owner)
        await observe(owner)
        XCTAssertEqual(calls.count, 1)
        await owner.foreground(target: target)
        XCTAssertEqual(calls.count, 2)
        await observe(owner, running: false)
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        await observe(owner)
        await owner.observe(nil)
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertEqual(calls.count, 3)
        XCTAssertTrue(cards.isEmpty)
    }

    func testPrefetchFailuresClearPreviouslyCachedTurn() async {
        var status = 200
        let owner = coordinator(response: { _, _, _, _ in
            if status == 0 { throw URLError(.notConnectedToInternet) }
            return .init(status: status, json: ["turn": self.initial], redirected: false)
        })
        await owner.setSetting(true)
        for failure in [404, 409, 503, 0] {
            status = 200
            await observe(owner)
            await owner.foreground(target: target)
            status = failure
            await owner.foreground(target: target)
            XCTAssertNil(owner.willDeactivate(registrationID: "r"))
            XCTAssertTrue(cards.isEmpty)
        }
    }

    func testStalePrefetchCannotReplaceNewObservation() async {
        var resume: CheckedContinuation<Void, Never>?
        let owner = coordinator(response: { _, _, _, _ in
            await withCheckedContinuation { resume = $0 }
            return .init(status: 200, json: ["turn": self.initial], redirected: false)
        })
        await owner.setSetting(true)
        let old = Task { await self.observe(owner) }
        while resume == nil { await Task.yield() }
        await owner.observe(nil)
        resume?.resume()
        await old.value
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertTrue(cards.isEmpty)
    }

    func testRequestFailureDoesNotConsumeTurnAndCanRetryDeparture() async {
        var fail = true
        let owner = coordinator(onCreate: { _ in if fail { throw URLError(.unknown) } })
        await owner.setSetting(true)
        await observe(owner)
        await owner.willDeactivate(registrationID: "r")?.value
        XCTAssertTrue(cards.isEmpty)
        fail = false
        await owner.willDeactivate(registrationID: "r")?.value
        XCTAssertEqual(cards.count, 1)
        await owner.endAll(reason: "logout")
    }

    func testExpiryOfBackgroundTaskRetiresNewCardButKeepsTurnConsumed() async {
        var expire: (@MainActor () -> Void)?
        var ended = false
        let owner = coordinator(onCreate: { card in card.token = nil }, background: { callback in
            expire = callback
            return { ended = true }
        })
        await owner.setSetting(true)
        await observe(owner)
        let task = owner.willDeactivate(registrationID: "r")
        expire?()
        await task?.value
        XCTAssertEqual(cards.first?.state, .dismissed)
        XCTAssertTrue(ended)
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertFalse(calls.contains { $0.0 == "PUT" })
        await owner.endAll(reason: "logout")
    }

    func testFailedReplacementPreservesOldCardAndTokenAndStateObservers() async throws {
        var fail = false
        var turn = initial
        let rotated = expectation(description: "old card still registers token rotations")
        let dismissed = expectation(description: "old card still observes dismissal")
        let owner = coordinator(response: { _, method, path, body in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": turn], redirected: false) }
            if method == "PUT", body?["activity_token"] as? String == "aabb" { rotated.fulfill() }
            if method == "DELETE", body?["reason"] as? String == "dismissed" { dismissed.fulfill() }
            return .init(status: 200, json: ["activity": self.initial], redirected: false)
        }, onCreate: { _ in if fail { throw URLError(.unknown) } })
        await start(owner)
        let old = try XCTUnwrap(cards.first)
        turn["turn_id"] = "turn-2"
        await observe(owner, sessionID: "session-2")
        fail = true
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
        XCTAssertEqual(cards.count, 1)
        XCTAssertEqual(old.state, .active)
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" })
        old.token = Data([0xaa, 0xbb])
        old.tokenContinuation?.yield(old.token!)
        await fulfillment(of: [rotated], timeout: 2)
        old.state = .dismissed
        old.stateContinuation?.yield(.dismissed)
        await fulfillment(of: [dismissed], timeout: 2)
    }

    func testTurnThatOutlivesActivityLimitStaysConsumedAfterRelaunch() async {
        var clock = Date(timeIntervalSince1970: 1795001000)
        let owner = coordinator(now: { clock })
        await start(owner)
        await owner.endAll(reason: "system_ended")
        _ = owner.invalidateRequests()
        clock = clock.addingTimeInterval(9 * 3600)
        let relaunched = coordinator(now: { clock })
        await observe(relaunched)
        XCTAssertNil(relaunched.willDeactivate(registrationID: "r"))
        XCTAssertEqual(cards.count, 1)
    }

    func testLegacyLedgerCleanupKeepsShownTurnAndRemovesTokensWithoutRequests() async throws {
        let owner = coordinator()
        await start(owner)
        _ = owner.invalidateRequests()
        let data = try XCTUnwrap(defaults.data(forKey: "avibe.liveActivities.turns.v1"))
        var old = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        old.removeValue(forKey: "shownTurns") // Released v1 ledger shape.
        defaults.set(try JSONSerialization.data(withJSONObject: old), forKey: "avibe.liveActivities.turns.v1")
        defaults.removeObject(forKey: "avibe.liveActivities.enabled")
        calls.removeAll()
        let relaunched = coordinator()
        XCTAssertFalse(relaunched.deviceEnabled)
        await relaunched.endAllLocally()
        await relaunched.reconcile(target: target)
        XCTAssertTrue(calls.isEmpty)
        XCTAssertEqual(cards.first?.state, .dismissed)
        await relaunched.setSetting(true)
        await observe(relaunched)
        XCTAssertNil(relaunched.willDeactivate(registrationID: "r"))
        XCTAssertEqual(cards.count, 1)
    }

    func testTokenTimeoutEndsCardAndConsumesTurn() async {
        let owner = coordinator(onCreate: { $0.token = nil })
        await start(owner)
        XCTAssertEqual(cards.first?.state, .dismissed)
        XCTAssertFalse(calls.contains { $0.0 == "PUT" })
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
    }

    func testSelectionSwitchClearsObservationAndEndsOldInstanceCard() async {
        let owner = coordinator()
        await start(owner)
        let other = TurnActivityCoordinator.Target(accountID: "other", instanceOrigin: "https://other.example", storeID: UUID())
        owner.selectTarget(other)
        await owner.reconcile(target: other)
        XCTAssertEqual(cards.first?.state, .dismissed)
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.2?["reason"] as? String == "instance_switch" })
        await observe(owner) // Old instance cannot repopulate the observation.
        XCTAssertNil(owner.willDeactivate(registrationID: "r"))
    }

    func testCardDetailsResolveKeysAndRequestedLanguage() throws {
        for phase in [TurnActivityAttributes.Phase.working, .needsYou, .done, .failed, .stopped] {
            let shown = TurnActivityShown(state: .init(phase: phase, startedAt: 1795000000,
                endedAt: phase.isRunning ? nil : 1795000600, confirmedAt: 1795000600), isStale: false)
            let english = try XCTUnwrap(shown.detail(locale: Locale(identifier: "en")))
            let chinese = try XCTUnwrap(shown.detail(locale: Locale(identifier: "zh-Hans")))
            XCTAssertFalse(english.contains("turn."))
            XCTAssertFalse(chinese.contains("turn."))
            XCTAssertNotEqual(english, chinese)
            if phase == .failed {
                // One line, no running time (Product, 11-27).
                XCTAssertEqual(english, "Open Avibe to see why")
                XCTAssertEqual(chinese, "打开 Avibe 查看原因")
            } else if !phase.isRunning {
                XCTAssertTrue(english.contains("10"))
                XCTAssertTrue(chinese.contains("10"))
            }
        }
        let stale = TurnActivityShown(state: .init(phase: .working, startedAt: 1795000000, confirmedAt: 1795000600), isStale: true)
        XCTAssertTrue(try XCTUnwrap(stale.detail(locale: Locale(identifier: "zh-Hans"))).contains("后没有更新"))

        // Partner copy: bare 「正在忙」 / "At work" (no detail), 「中断了」, 「已停止」 without duration, no clock.
        let partnerWorking = TurnActivityShown(state: .init(phase: .working, startedAt: 1795000000, confirmedAt: 1795000600), isStale: false, isPartner: true)
        XCTAssertFalse(partnerWorking.runsTimer)
        XCTAssertEqual(partnerWorking.statusKey, "partner.working")
        XCTAssertNil(partnerWorking.detail(locale: Locale(identifier: "zh-Hans")))
        let partnerFailed = TurnActivityShown(state: .init(phase: .failed, startedAt: 1795000000, endedAt: 1795000600, confirmedAt: 1795000600), isStale: false, isPartner: true)
        XCTAssertEqual(partnerFailed.statusKey, "partner.failed")
        XCTAssertEqual(partnerFailed.detail(locale: Locale(identifier: "zh-Hans")), "打开 Avibe 查看原因")
        let partnerStopped = TurnActivityShown(state: .init(phase: .stopped, startedAt: 1795000000, endedAt: 1795000600, confirmedAt: 1795000600), isStale: false, isPartner: true)
        XCTAssertEqual(partnerStopped.detail(locale: Locale(identifier: "zh-Hans")), "轻点打开对话")
    }

    func testCardRenderMatrix() throws {
        let attributes = TurnActivityAttributes(agentName: "首席安全官", sessionTitle: "依赖审计 · avault 🔒",
            accountID: "a", instanceOrigin: "https://one.example", sessionID: "s", turnID: "t")
        for language in ["en", "zh-Hans"] {
            for dark in [false, true] {
                let rows = VStack(spacing: 12) {
                    ForEach(["working", "needsYou", "done", "failed", "stopped", "stale"], id: \.self) { phase in
                        let state = TurnActivityAttributes.ContentState(phase: .init(rawValue: phase) ?? .working,
                            startedAt: Int(Date().timeIntervalSince1970) - 600,
                            endedAt: ["done", "failed", "stopped"].contains(phase) ? Int(Date().timeIntervalSince1970) : nil,
                            confirmedAt: Int(Date().timeIntervalSince1970) - 10)
                        TurnActivityCard(attributes: attributes, state: state, isStale: phase == "stale")
                            .padding(16).background(Color(uiColor: .secondarySystemBackground), in: RoundedRectangle(cornerRadius: 24))
                    }
                }.padding(12).frame(width: 390)
                    .background(Color(uiColor: .systemBackground))
                    .environment(\.locale, Locale(identifier: language))
                    .environment(\.colorScheme, dark ? .dark : .light)
                let renderer = ImageRenderer(content: rows)
                renderer.scale = 2
                let image = try XCTUnwrap(renderer.uiImage)
                let attachment = XCTAttachment(image: image)
                attachment.name = "turn-cards-\(language)-\(dark ? "dark" : "light")"
                attachment.lifetime = .keepAlways
                add(attachment)
            }
        }
    }

    func testNamesUseGraphemeLimitsAndStaleRunningStateStopsTimer() {
        let name = String(repeating: "👨‍👩‍👧‍👦", count: 41)
        XCTAssertEqual(TurnActivityAttributes.displayName(name, limit: 40).count, 40)
        XCTAssertNil(TurnActivityAttributes.displayTitle(" Agent ", agentName: "Agent"))
        for phase in [TurnActivityAttributes.Phase.working, .needsYou] {
            let shown = TurnActivityShown(state: .init(phase: phase, startedAt: 1, confirmedAt: 10), isStale: true)
            XCTAssertFalse(shown.runsTimer)
            XCTAssertEqual(shown.statusKey, "turn.stale")
        }
    }

    func testPartnerCardSendsPartnerScopeDismissesImmediatelyOnDoneAndFallsBackAgainstOldHome() async throws {
        // 1. New App + New Home (home returns `partner: true` on GET /turn):
        let partnerTurn: [String: Any] = [
            "turn_id": "pturn-1", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005, "partner": true,
        ]
        var nextActivity: [String: Any] = [
            "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005, "status": "tracking", "partner": true,
        ]
        let owner = shippedCoordinator(available: true, response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": partnerTurn], redirected: false) }
            if method == "PUT" || method == "GET" { return .init(status: 200, json: ["activity": nextActivity], redirected: false) }
            return .init(status: 200, json: ["ok": true], redirected: false)
        })
        await owner.observe(.init(
            sessionID: "top_abc", agentName: "歪比", sessionTitle: "ignored topic title",
            running: true, target: target, partner: true, avatar: .mascot
        ))
        await owner.willDeactivate(registrationID: "registration-1")?.value
        let card = try XCTUnwrap(cards.first)
        XCTAssertTrue(card.attributes.isPartner)
        XCTAssertNil(card.attributes.sessionTitle)
        XCTAssertEqual(card.attributes.partnerAvatar, .mascot)
        let putBody = try XCTUnwrap(calls.first(where: { $0.0 == "PUT" })?.2)
        XCTAssertEqual(putBody["scope"] as? String, "partner")
        XCTAssertTrue(calls.contains { $0.0 == "GET" && $0.1.contains("scope=partner") })

        // Partner clean stop (`done`) dismisses immediately with no last card.
        nextActivity = [
            "phase": "done", "started_at": 1795000000, "ended_at": 1795000100, "confirmed_at": 1795000120, "status": "ended", "partner": true,
        ]
        await owner.reconcile(target: target)
        XCTAssertEqual(card.state, .dismissed)
        XCTAssertTrue(card.endedImmediately)

        // 1b. Partner stretch suppression: standing card blocks duplicate start;
        // replacement by Partner B does NOT consume Partner A's stretch;
        // user swipe (`dismissed`) DOES consume Partner A's stretch.
        cards.removeAll()
        calls.removeAll()
        var activeTurn: [String: Any] = [
            "turn_id": "partner:ses_a", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005, "partner": true,
        ]
        var activityStatusByID: [String: String] = [:]
        var failStatusGet = false
        var statusGetOverrideStatus: Int?
        let clock = SendableClock()
        let multi = shippedCoordinator(available: true, now: { clock.now }, response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": activeTurn], redirected: false) }
            if method == "PUT" { return .init(status: 200, json: ["activity": activeTurn.merging(["status": "tracking"]) { _, n in n }], redirected: false) }
            if method == "GET" {
                if failStatusGet { throw VoiceCaptureInstanceClient.Failure.offline }
                if let overrideStatus = statusGetOverrideStatus {
                    return .init(status: overrideStatus, json: nil, redirected: false)
                }
                let id = String(path.split(separator: "/").last ?? "")
                let status = activityStatusByID[id] ?? "tracking"
                return .init(status: 200, json: ["activity": activeTurn.merging(["status": status]) { _, n in n }], redirected: false)
            }
            return .init(status: 200, json: ["ok": true], redirected: false)
        })
        await multi.observe(.init(sessionID: "ses_a", agentName: "A", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)
        // Same partner card still standing -> next leave skips.
        XCTAssertNil(multi.willDeactivate(registrationID: "registration-1"))

        // Switch to Partner B and leave -> B replaces A.
        activeTurn["turn_id"] = "partner:ses_b"
        await multi.observe(.init(sessionID: "ses_b", agentName: "B", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 2)

        // Return to Partner A -> allowed again because A was replaced, not swiped!
        activeTurn["turn_id"] = "partner:ses_a"
        await multi.observe(.init(sessionID: "ses_a", agentName: "A", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 3)

        // 1b. Home ended the card while App was away (`GET` returns `ended`) -> NO suppression; leaving starts a new card!
        let homeEndedID = try XCTUnwrap(cards.last?.id)
        activityStatusByID[homeEndedID] = "ended"
        cards.removeAll()
        calls.removeAll()
        await multi.reconcile(target: target)
        XCTAssertTrue(calls.contains { $0.0 == "GET" && $0.1.hasSuffix("/" + homeEndedID) })
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" && $0.1.hasSuffix("/" + homeEndedID) })
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)

        // 1c. Offline / no-answer GET when card is missing (thrown error, WebKit status 0,
        //     sleeping-Mac 530, or expired-session 401) -> NO suppression AND keeps the row
        //     in the ledger so a later online reconcile retries the swipe check; starting
        //     another partner while that row is retained never sends `DELETE replaced` for it.
        let retryID = try XCTUnwrap(cards.last?.id)
        cards.removeAll()
        failStatusGet = true
        await multi.reconcile(target: target)
        failStatusGet = false
        for nonAnswerStatus in [0, 530, 401] {
            statusGetOverrideStatus = nonAnswerStatus
            calls.removeAll()
            await multi.reconcile(target: target)
            XCTAssertTrue(calls.contains { $0.0 == "GET" && $0.1.hasSuffix("/" + retryID) })
        }
        // Starting Partner B while Partner A's swipe-check row is retained must NOT send `DELETE replaced` for A.
        activeTurn["turn_id"] = "partner:ses_b"
        await multi.observe(.init(sessionID: "ses_b", agentName: "B", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        calls.removeAll()
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertFalse(calls.contains { $0.0 == "DELETE" && $0.1.hasSuffix("/" + retryID) })
        await multi.endAll(reason: "replaced")
        // Re-create Partner A and verify status 0 + 530 -> next online `tracking` suppresses!
        activeTurn["turn_id"] = "partner:ses_a"
        await multi.observe(.init(sessionID: "ses_a", agentName: "A", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        statusGetOverrideStatus = nil
        await multi.willDeactivate(registrationID: "registration-1")?.value
        let statusRetryID = try XCTUnwrap(cards.last?.id)
        cards.removeAll()
        for nonAnswerStatus in [0, 530] {
            statusGetOverrideStatus = nonAnswerStatus
            await multi.reconcile(target: target)
        }
        statusGetOverrideStatus = nil
        activityStatusByID[statusRetryID] = "tracking"
        calls.removeAll()
        await multi.reconcile(target: target)
        XCTAssertTrue(calls.contains { $0.0 == "GET" && $0.1.hasSuffix("/" + statusRetryID) })
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.1.hasSuffix("/" + statusRetryID) && $0.2?["reason"] as? String == "dismissed" })
        // Suppressed for 1 hour after the retried check answered `tracking`.
        XCTAssertNil(multi.willDeactivate(registrationID: "registration-1"))
        clock.advance(3601)
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)

        // 1d. User swipes Partner A's card while App was away (`GET` returns `tracking`) -> DELETE + suppressed for 1 hour across main chat and topics!
        let swipedID = try XCTUnwrap(cards.last?.id)
        activityStatusByID[swipedID] = "tracking"
        cards.removeAll()
        calls.removeAll()
        await multi.reconcile(target: target)
        XCTAssertTrue(calls.contains { $0.0 == "GET" && $0.1.hasSuffix("/" + swipedID) })
        XCTAssertTrue(calls.contains { $0.0 == "DELETE" && $0.1.hasSuffix("/" + swipedID) && $0.2?["reason"] as? String == "dismissed" })
        // Suppressed on main chat AND on a topic of Partner A for 1 hour.
        XCTAssertNil(multi.willDeactivate(registrationID: "registration-1"))
        await multi.observe(.init(sessionID: "top_a_1", agentName: "A", sessionTitle: "Topic", running: true, target: target, partner: true, avatar: .mascot))
        clock.advance(3599)
        XCTAssertNil(multi.willDeactivate(registrationID: "registration-1"))

        // 1e. Multi-instance isolation: swiping `partner:ses_a` on `one.example` does NOT suppress `partner:ses_a` on `two.example`.
        let otherTarget = TurnActivityCoordinator.Target(
            accountID: target.accountID,
            instanceOrigin: "https://two.example",
            storeID: UUID()
        )
        multi.selectTarget(otherTarget)
        await multi.observe(.init(sessionID: "ses_a", agentName: "A", sessionTitle: nil, running: true, target: otherTarget, partner: true, avatar: .mascot))
        await multi.willDeactivate(registrationID: "registration-1", target: otherTarget)?.value
        XCTAssertEqual(cards.count, 1)
        await multi.endAll(reason: "instance_switch")
        cards.removeAll()

        // 1f. After 1 hour (+2 s past 3599), Partner A on `one.example` is allowed again!
        multi.selectTarget(target)
        await multi.observe(.init(sessionID: "ses_a", agentName: "A", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        clock.advance(2)
        await multi.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)
        await multi.endAll(reason: "logout")

        // 1g. Unregistered swipe (PUT never reached home -> GET returns 404) -> suppressed for 1 hour;
        //     but if PUT DID reach home with a lost response (`registeredAt == nil`) and home ended
        //     the card via APNs (GET returns `ended`), do NOT suppress!
        cards.removeAll()
        calls.removeAll()
        var putBehavior: String = "offline"
        var earlyGetStatus = 404
        var earlyGetBody: [String: Any]? = ["error": "not_found"]
        let earlySwipeTurn: [String: Any] = [
            "turn_id": "partner:ses_early", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005, "partner": true,
        ]
        let earlySwipe = shippedCoordinator(available: true, now: { clock.now }, response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": earlySwipeTurn], redirected: false) }
            if method == "GET" { return .init(status: earlyGetStatus, json: earlyGetBody, redirected: false) }
            if method == "PUT" {
                if putBehavior == "offline" { throw VoiceCaptureInstanceClient.Failure.offline }
                if putBehavior == "bare409" { return .init(status: 409, json: ["error": "turn_not_active"], redirected: false) }
            }
            return .init(status: 200, json: ["ok": true], redirected: false)
        })
        await earlySwipe.observe(.init(sessionID: "ses_early", agentName: "Early", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        // First: lost PUT response, home actually ended card (`GET -> 200 ended`) -> NO suppression!
        await earlySwipe.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)
        earlyGetStatus = 200
        earlyGetBody = ["activity": earlySwipeTurn.merging(["status": "ended"]) { _, n in n }]
        cards.removeAll()
        calls.removeAll()
        await earlySwipe.reconcile(target: target)
        XCTAssertTrue(calls.contains { $0.0 == "GET" && !$0.1.contains("/turn?") })
        await earlySwipe.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)

        // Second: PUT never reached home (`GET -> 404`) -> user swiped -> suppressed for 1 hour!
        earlyGetStatus = 404
        earlyGetBody = ["error": "not_found"]
        cards.removeAll()
        calls.removeAll()
        await earlySwipe.reconcile(target: target)
        XCTAssertTrue(calls.contains { $0.0 == "GET" && !$0.1.contains("/turn?") })
        XCTAssertNil(earlySwipe.willDeactivate(registrationID: "registration-1"))

        // 1h. Unanswered PUT -> partner finishes -> App opens -> bare 409 turn_not_active (no `activity`) retires the card cleanly!
        cards.removeAll()
        calls.removeAll()
        let bare409Turn: [String: Any] = [
            "turn_id": "partner:ses_bare409", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005, "partner": true,
        ]
        putBehavior = "offline"
        let bare409Owner = shippedCoordinator(available: true, now: { clock.now }, response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": bare409Turn], redirected: false) }
            if method == "PUT" {
                if putBehavior == "offline" { throw VoiceCaptureInstanceClient.Failure.offline }
                return .init(status: 409, json: ["error": "turn_not_active"], redirected: false)
            }
            return .init(status: 200, json: ["ok": true], redirected: false)
        })
        await bare409Owner.observe(.init(sessionID: "ses_bare409", agentName: "Done", sessionTitle: nil, running: true, target: target, partner: true, avatar: .mascot))
        await bare409Owner.willDeactivate(registrationID: "registration-1")?.value
        let stuckCard = try XCTUnwrap(cards.first)
        XCTAssertEqual(stuckCard.state, .active)
        putBehavior = "bare409"
        await bare409Owner.reconcile(target: target)
        XCTAssertEqual(stuckCard.state, .dismissed)
        XCTAssertTrue(stuckCard.endedImmediately)
        await bare409Owner.endAll(reason: "logout")

        // 2. New App + Old Home (GET /turn omits `partner`): behaves as today's Turn card with 5-key PUT.
        cards.removeAll()
        calls.removeAll()
        let oldHomeTurn: [String: Any] = [
            "turn_id": "legacy-turn-1", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005,
        ]
        let oldHomeOwner = shippedCoordinator(available: true, response: { _, method, path, _ in
            if path.contains("/turn?") { return .init(status: 200, json: ["turn": oldHomeTurn], redirected: false) }
            if method == "PUT" { return .init(status: 200, json: ["activity": oldHomeTurn.merging(["status": "tracking"]) { _, n in n }], redirected: false) }
            return .init(status: 200, json: ["ok": true], redirected: false)
        })
        await oldHomeOwner.observe(.init(
            sessionID: "ses_main", agentName: "歪比", sessionTitle: nil,
            running: true, target: target, partner: true, avatar: .mascot
        ))
        await oldHomeOwner.willDeactivate(registrationID: "registration-1")?.value
        let legacyCard = try XCTUnwrap(cards.first)
        XCTAssertFalse(legacyCard.attributes.isPartner)
        let legacyPut = try XCTUnwrap(calls.first(where: { $0.0 == "PUT" })?.2)
        XCTAssertNil(legacyPut["scope"])
        await oldHomeOwner.endAll(reason: "logout")
    }

    func testLiveDepartureRecordsStartedCreateFailedAndSkipOutcomes() async throws {
        let clock = SendableClock()
        let use = DirectPathUse(seconds: { clock.seconds }, app: "103.1")
        let scope = DirectPathUse.Scope(store: target.storeID, host: "one.example")

        // Skip outcome (`no_push_registration`) recorded on live path while running.
        let owner = shippedCoordinator(available: true, now: { clock.now }, pathUse: use)
        await observe(owner, running: true)
        XCTAssertNil(owner.willDeactivate(registrationID: nil))
        var records = use.takePendingTurnCards(for: scope)
        XCTAssertEqual(records.count, 1)
        XCTAssertTrue(records[0].contains("\"outcome\":\"no_push_registration\""))

        // Successful start records `started`.
        await owner.willDeactivate(registrationID: "registration-1")?.value
        records = use.takePendingTurnCards(for: scope)
        XCTAssertEqual(records.count, 1)
        XCTAssertTrue(records[0].contains("\"outcome\":\"started\""))

        // Throwing `Activity.request` records `create_failed`.
        struct Boom: Error {}
        let failing = TurnActivityCoordinator(
            defaults: defaults, now: { clock.now }, enabled: { true }, activities: { [] },
            create: { _, _ in throw Boom() },
            request: { _, _, path, _ in
                if path.contains("/turn?") {
                    return .init(status: 200, json: ["turn": ["turn_id": "turn-boom", "phase": "working", "started_at": 1795000000, "confirmed_at": 1795000005]], redirected: false)
                }
                return .init(status: 200, json: [:], redirected: false)
            },
            mayRequest: { _ in true }, available: true, isActive: { true },
            beginBackgroundTask: { _ in {} }, pathUse: use
        )
        failing.selectTarget(target)
        await observe(failing, running: true)
        XCTAssertNil(failing.willDeactivate(registrationID: "registration-1"))
        records = use.takePendingTurnCards(for: scope)
        XCTAssertEqual(records.count, 1)
        XCTAssertTrue(records[0].contains("\"outcome\":\"create_failed\""))
        await owner.endAll(reason: "logout")
    }

    func testPartnerAvatarCompressionAndActivityBudgetGuard() throws {
        // Synthesize a 160x160 PNG and verify thumbnail compresses below 1,800 B and fits the 3,400 B budget.
        let renderer = UIGraphicsImageRenderer(size: CGSize(width: 160, height: 160))
        let png = renderer.pngData { ctx in
            UIColor.systemTeal.setFill()
            ctx.fill(CGRect(x: 0, y: 0, width: 160, height: 160))
            UIColor.systemOrange.setFill()
            ctx.fill(CGRect(x: 30, y: 30, width: 100, height: 100))
        }
        let thumb = try XCTUnwrap(TurnActivityCoordinator.encodeAvatarThumbnail(png))
        XCTAssertLessThanOrEqual(thumb.count, 1800)

        let state = TurnActivityAttributes.ContentState(phase: .working, startedAt: 1795000000, endedAt: nil, confirmedAt: 1795000005)
        let okAttrs = TurnActivityAttributes(
            agentName: "产品伙伴", sessionTitle: nil,
            accountID: "acct-1", instanceOrigin: "https://one.example", sessionID: "top_abc", turnID: "turn-1",
            isPartner: true, partnerAvatar: .image(thumb)
        )
        XCTAssertTrue(TurnActivityAttributes.fitsActivityBudget(attributes: okAttrs, state: state))

        // Oversized data fails the budget guard so coordinator falls back to nil (AvibeMark).
        let hugeAttrs = TurnActivityAttributes(
            agentName: "产品伙伴", sessionTitle: nil,
            accountID: "acct-1", instanceOrigin: "https://one.example", sessionID: "top_abc", turnID: "turn-1",
            isPartner: true, partnerAvatar: .image(Data(repeating: 0xAB, count: 3000))
        )
        XCTAssertFalse(TurnActivityAttributes.fitsActivityBudget(attributes: hugeAttrs, state: state))
    }

    func testNoActiveTurnPrefetchRetriesOnceWhileRunning() async throws {
        var turnAttempts = 0
        let owner = TurnActivityCoordinator(
            defaults: defaults,
            enabled: { true },
            activities: { self.cards },
            create: { attributes, state in
                let card = FakeTurnActivity(attributes: attributes, content: state)
                self.cards.append(card)
                return card
            },
            request: { _, _, path, _ in
                if path.contains("/turn?") {
                    turnAttempts += 1
                    if turnAttempts == 1 {
                        return .init(status: 409, json: ["error": "no_active_turn"], redirected: false)
                    }
                    return .init(status: 200, json: ["turn": self.initial], redirected: false)
                }
                return .init(status: 200, json: ["activity": self.initial.merging(["status": "tracking"]) { _, n in n }], redirected: false)
            },
            mayRequest: { _ in true },
            available: true,
            isActive: { true },
            beginBackgroundTask: { _ in {} },
            pathUse: DirectPathUse(seconds: { 0 }, app: "103.1"),
            prefetchRetryDelay: 0.02
        )
        owner.selectTarget(target)
        await observe(owner, running: true)
        XCTAssertEqual(turnAttempts, 1)
        try await Task.sleep(nanoseconds: 80_000_000)
        XCTAssertEqual(turnAttempts, 2)
        await owner.willDeactivate(registrationID: "registration-1")?.value
        XCTAssertEqual(cards.count, 1)
        await owner.endAll(reason: "logout")
    }

    func testVoiceTargetCarriesInstanceIDAndDefaultsEmptyWhenAbsent() throws {
        let storeID = UUID()
        let withID = TurnActivityCoordinator.Target(
            accountID: "account-a", instanceOrigin: "https://one.example", storeID: storeID, instanceID: "inst-42"
        )
        let voiceWithID = try XCTUnwrap(TurnActivityCoordinator.voiceTarget(for: withID))
        XCTAssertEqual(voiceWithID.accountID, "account-a")
        XCTAssertEqual(voiceWithID.instanceID, "inst-42")
        XCTAssertEqual(voiceWithID.origin.serialized, "https://one.example")
        XCTAssertEqual(voiceWithID.storeIdentifier, storeID)

        let legacy = TurnActivityCoordinator.Target(
            accountID: "account-a", instanceOrigin: "https://one.example", storeID: storeID
        )
        let voiceLegacy = try XCTUnwrap(TurnActivityCoordinator.voiceTarget(for: legacy))
        XCTAssertEqual(voiceLegacy.instanceID, "")
        XCTAssertTrue(withID.matches(legacy))
        XCTAssertTrue(legacy.matches(withID))
        let otherID = TurnActivityCoordinator.Target(
            accountID: "account-a", instanceOrigin: "https://one.example", storeID: storeID, instanceID: "inst-99"
        )
        XCTAssertFalse(withID.matches(otherID))
    }

    func testLegacyLedgerWithoutInstanceIDDecodesAndBackfillsOnReconcile() async throws {
        let storeID = UUID()
        let card = FakeTurnActivity(
            attributes: TurnActivityAttributes(
                agentName: "Agent", sessionTitle: nil,
                accountID: "account-a", instanceOrigin: "https://one.example",
                sessionID: "ses-1", turnID: "turn-1"
            ),
            content: TurnActivityAttributes.ContentState(
                phase: .working, startedAt: 1795000000, endedAt: nil, confirmedAt: 1795000900
            )
        )
        cards = [card]
        let tokenBase64 = Data([1, 2, 255]).base64EncodedString()
        let legacyLedgerJSON = """
        {
          "records": {
            "\(card.id)": {
              "id": "\(card.id)",
              "target": {
                "accountID": "account-a",
                "instanceOrigin": "https://one.example",
                "storeID": "\(storeID.uuidString)"
              },
              "sessionID": "ses-1",
              "turnID": "turn-1",
              "registrationID": "reg-1",
              "requestedAt": 1795000000,
              "registeredAt": 1795000005,
              "observedToken": "\(tokenBase64)",
              "isPartner": false
            }
          }
        }
        """
        defaults.set(Data(legacyLedgerJSON.utf8), forKey: "avibe.liveActivities.turns.v1")

        var seenTargets: [TurnActivityCoordinator.Target] = []
        let owner = TurnActivityCoordinator(
            defaults: defaults,
            now: { Date(timeIntervalSince1970: 1_795_000_010) },
            enabled: { true },
            activities: { self.cards },
            request: { target, _, _, _ in
                seenTargets.append(target)
                return .init(status: 200, json: ["activity": self.initial.merging(["status": "tracking"]) { _, n in n }], redirected: false)
            },
            mayRequest: { _ in true },
            available: true,
            isActive: { true },
            beginBackgroundTask: { _ in {} }
        )
        let liveTarget = TurnActivityCoordinator.Target(
            accountID: "account-a", instanceOrigin: "https://one.example", storeID: storeID, instanceID: "inst-42"
        )
        owner.selectTarget(liveTarget)
        await owner.reconcile(target: liveTarget)

        XCTAssertEqual(seenTargets.count, 1)
        XCTAssertEqual(seenTargets.first?.instanceID, "inst-42")
        // Persisted ledger now carries the backfilled instanceID for later runs.
        let reloaded = try XCTUnwrap(defaults.data(forKey: "avibe.liveActivities.turns.v1"))
        let text = String(decoding: reloaded, as: UTF8.self)
        XCTAssertTrue(text.contains("inst-42"))
    }
}

@MainActor
private final class FakeTurnActivity: TurnActivityHandle {
    let id = UUID().uuidString
    let attributes: TurnActivityAttributes
    var state = ActivityState.active
    var content: TurnActivityAttributes.ContentState
    var token: Data? = Data([1, 2, 255])
    var endedImmediately = false
    var beforeEnd: (@MainActor () async -> Void)?
    var tokenContinuation: AsyncStream<Data>.Continuation?
    var stateContinuation: AsyncStream<ActivityState>.Continuation?
    var tokens: AsyncStream<Data> { AsyncStream { tokenContinuation = $0 } }
    var states: AsyncStream<ActivityState> { AsyncStream { stateContinuation = $0 } }
    init(attributes: TurnActivityAttributes, content: TurnActivityAttributes.ContentState) {
        self.attributes = attributes; self.content = content
    }
    func update(_ content: TurnActivityAttributes.ContentState) async { self.content = content }
    func end(_ content: TurnActivityAttributes.ContentState?, immediately: Bool) async {
        await beforeEnd?()
        if let content { self.content = content }
        endedImmediately = immediately
        state = immediately ? .dismissed : .ended
        stateContinuation?.yield(state)
    }
}

@MainActor
private final class TurnActivityPageLoader: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?
    func loadHTML(_ html: String, baseURL: URL, in webView: WKWebView) async throws {
        try await withCheckedThrowingContinuation { continuation in
            self.continuation = continuation
            webView.loadHTMLString(html, baseURL: baseURL)
        }
    }
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation?) {
        continuation?.resume(); continuation = nil
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation?, withError error: Error) {
        continuation?.resume(throwing: error); continuation = nil
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation?, withError error: Error) {
        continuation?.resume(throwing: error); continuation = nil
    }
}
