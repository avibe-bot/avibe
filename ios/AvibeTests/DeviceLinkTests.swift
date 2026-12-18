import CryptoKit
import WebKit
import XCTest

@testable import Avibe

/// A link epoch the way the instance makes it: 32 lowercase hex, opaque.
/// `n` only tells two apart.
func testEpoch(_ n: Int) -> String { String(format: "%032lx", n &* 0x9E37_79B9 &+ 0x1234_5678_9ABC) }

/// The device channel's link, App half (#4510): `device.linkChallenge` and
/// `device.linkRedeem`, the v1 mark, and what sign-out and the account's
/// instance list do to links.
@MainActor
final class DeviceLinkTests: XCTestCase {
    private let origin = "https://instance-one.example"
    // Synthetic values in the shapes the contract fixes.
    private let code = String(repeating: "C", count: 43)

    private var defaults: UserDefaults!
    private var store: MemoryDeviceLinkStore!
    private var channel: FakeDeviceChannel!
    private var server: FakeInstance!
    private var adoption: DeviceLinkAdoption = .none
    private var shellVersion = "2.0 (100)"
    private var randomCount = 0
    private var live = true
    private var clock = Date(timeIntervalSince1970: 1_000_000)
    private var active = true
    private var route: DeviceChannelRoute = .normal
    private var onRoute: (() -> Void)?
    private var listedOrigins: [String: [String: String]]? = nil
    private var loggedLines: [String] = []

    override func setUp() async throws {
        let suite = "DeviceLinkTests.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)
        addTeardownBlock { UserDefaults().removePersistentDomain(forName: suite) }
        store = MemoryDeviceLinkStore()
        channel = FakeDeviceChannel()
        server = FakeInstance()
        installServer()
        adoption = .none
        randomCount = 0
        live = true
        onRoute = nil
        listedOrigins = ["account-1": ["instance-1": origin, "instance-2": origin]]
        loggedLines = []
    }

    private func resolveListedOrigin(accountID: String, instanceID: String) -> DeviceListedOrigin {
        guard let listed = listedOrigins else { return .unconfirmed }
        guard let origin = listed[accountID]?[instanceID] else { return .confirmedAbsent }
        return .confirmed(origin)
    }

    /// The instance's side, as the contract has it, answers every request
    /// a test does not answer itself.
    private func installServer() {
        let server = server!
        channel.respond = { server.handle($0) }
    }

    /// A coordinator as after launch, once avibe.bot confirmed account-1
    /// (`confirmed: false`: before that answer).
    private func makeCoordinator(confirmed: Bool = true) -> DeviceLinkCoordinator {
        let coordinator = DeviceLinkCoordinator(
            store: store,
            defaults: defaults,
            client: channel,
            shellVersion: shellVersion,
            route: { [weak self] _ in
                self?.onRoute?()
                return self?.route ?? .unavailable
            },
            manifestBody: { ["contract": 1] },
            adoption: { [weak self] _, _, _ in self?.adoption ?? .blocked },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            },
            random: { [weak self] bytes in
                guard let self else { return nil }
                self.randomCount += 1
                // Deterministic and distinct, in the real lengths.
                let seed = Data(SHA256.hash(data: Data("r\(self.randomCount)".utf8)))
                return DeviceLinkEncoding.base64url(seed.prefix(bytes))
            },
            now: { [weak self] in self?.clock ?? Date() },
            isActive: { [weak self] in self?.active ?? false },
            log: { [weak self] line in self?.loggedLines.append(line) }
        )
        if confirmed {
            coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        }
        return coordinator
    }

    private func context(
        account: String = "account-1", instance: String = "instance-1",
        installation: String? = "5eeb24aca55730b9f93cc16472af8b16", epoch: Int = 1
    ) -> DeviceLinkContext {
        DeviceLinkContext(
            accountID: account, instanceID: instance, origin: origin, installationID: installation,
            document: DeviceLinkDocument(
                runtimeIdentity: 1,
                webViewIdentity: UUID(uuidString: "00000000-0000-0000-0000-000000000001")!,
                navigationEpoch: epoch
            )
        )
    }

    private var isLive: @MainActor () -> Bool { { [weak self] in self?.live ?? false } }

    private func answer(_ outcome: DeviceLinkOutcome) throws -> [String: Any] {
        guard case .answer(let answer) = outcome else {
            XCTFail("expected an answer, got \(outcome)")
            return [:]
        }
        return answer
    }

    private func linkedBody(instance: String = "instance-1", device: String = "dev_1", epoch: Int = 3) -> [String: Any] {
        ["device_id": device, "instance_id": instance, "link_epoch": testEpoch(epoch), "device_channel": 1]
    }

    /// One challenge, returning (attempt, challenge).
    private func challenge(_ coordinator: DeviceLinkCoordinator, _ context: DeviceLinkContext) async throws -> (String, String) {
        let body = try answer(await coordinator.challenge(context, isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "challenge")
        return (try XCTUnwrap(body["attempt"] as? String), try XCTUnwrap(body["challenge"] as? String))
    }

    // MARK: Challenge

    func testAChallengeIsTheHashOfAFreshBearerKeptOnlyOnThisIPhone() async throws {
        let coordinator = makeCoordinator()
        let (attempt, challenge) = try await challenge(coordinator, context())
        XCTAssertTrue(DeviceLinkEncoding.isBase64url(attempt, length: 22))
        XCTAssertTrue(DeviceLinkEncoding.isBase64url(challenge, length: 43))
        let record = try XCTUnwrap(store.records.first)
        let candidate = try XCTUnwrap(record.candidate)
        XCTAssertTrue(DeviceLinkEncoding.isBase64url(candidate.bearer, length: 43))
        XCTAssertEqual(challenge, DeviceLinkEncoding.base64url(Data(SHA256.hash(data: Data(candidate.bearer.utf8)))))
        XCTAssertEqual(candidate.attempt, attempt)
        XCTAssertFalse(candidate.sent)
        XCTAssertEqual(record.installationID, "5eeb24aca55730b9f93cc16472af8b16")
        // Nothing went to the instance, and the bearer never reaches the page.
        XCTAssertTrue(channel.requests.isEmpty)
        XCTAssertNotEqual(challenge, candidate.bearer)
    }

    func testTheChallengeIsPinnedV1BeforeAnythingElseEvenWhenItCannotGoOn() async throws {
        let coordinator = makeCoordinator()
        store.locked = true
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "unavailable")
        XCTAssertEqual(body["reason"] as? String, "keychain_locked")
        XCTAssertTrue(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-1"))
        XCTAssertFalse(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-2"))
        XCTAssertFalse(coordinator.isMarkedV1(accountID: "account-2", instanceID: "instance-1"))
    }

    func testAStaleCallerIsRefusedAndPinsNothing() async throws {
        let coordinator = makeCoordinator()
        live = false
        guard case .forbidden = await coordinator.challenge(context(), isCurrent: isLive) else {
            return XCTFail("a caller no longer current must be refused")
        }
        XCTAssertFalse(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-1"))
        XCTAssertTrue(store.records.isEmpty)
    }

    func testNoInstallationIDMeansNothingToLink() async throws {
        let coordinator = makeCoordinator()
        let body = try answer(await coordinator.challenge(context(installation: nil), isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "local_state_unavailable")
        XCTAssertTrue(store.records.isEmpty)
    }

    func testAnInstanceHealthIsPairedWithIsNotLinkedYet() async throws {
        let coordinator = makeCoordinator()
        adoption = .blocked
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "unavailable")
        XCTAssertEqual(body["reason"] as? String, "local_state_unavailable")
        XCTAssertTrue(store.records.isEmpty)
        // Still pinned: the page spoke v1.
        XCTAssertTrue(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-1"))
    }

    func testAConfirmedLinkAnswersLinkedWithoutAskingAgain() async throws {
        let coordinator = makeCoordinator()
        store.records = [linkedRecord(shellVersion: shellVersion)]
        server.active = [oldBearer]
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
        XCTAssertEqual(body["device_id"] as? String, "dev_old")
        XCTAssertNil(body["attempt"])
        // Kept from before this launch: its instance confirmed it once.
        XCTAssertEqual(channel.requests.map(\.method), ["PUT"])
        XCTAssertEqual(channel.requests.first?.bearer, oldBearer)
        _ = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(channel.requests.count, 1)
    }

    func testAnotherInstallationsLinkIsWithdrawnBeforeAnythingNew() async throws {
        let coordinator = makeCoordinator()
        let foreign = linkedRecord(shellVersion: shellVersion)
        store.records = [DeviceLinkRecord(
            accountID: foreign.accountID, instanceID: foreign.instanceID, origin: foreign.origin,
            installationID: "another-installation", current: foreign.current, candidate: nil
        )]
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "revoke_pending")
        XCTAssertTrue(store.records.isEmpty)
        XCTAssertEqual(store.revokes.map(\.bearer), [oldBearer])
        XCTAssertEqual(store.revokes.first?.installationID, "another-installation")
        XCTAssertEqual(store.revokes.first?.linkEpoch, testEpoch(2))
        try await channel.waitForRequests(1)
        XCTAssertEqual(channel.requests.first?.method, "DELETE")
        XCTAssertEqual(channel.requests.first?.path, .link)
        XCTAssertEqual(channel.requests.first?.bearer, oldBearer)
    }

    func testAConcurrentCallForTheSameBindingIsBusy() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord()]
        let gate = channel.hold()
        async let first = coordinator.challenge(context(), isCurrent: isLive)
        try await channel.waitForRequests(1)
        guard case .busy = await coordinator.challenge(context(), isCurrent: isLive) else {
            return XCTFail("a second call while one runs must be busy")
        }
        gate.release(DeviceChannelResponse(status: 401, body: nil, retryAfter: nil))
        _ = await first
    }

    // MARK: Redeem

    func testARedeemInstallsTheLinkAndCarriesOnlyTheCandidate() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let bearer = try XCTUnwrap(store.records.first?.candidate?.bearer)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(), retryAfter: nil) }
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
        XCTAssertEqual(body["device_id"] as? String, "dev_1")

        let request = try XCTUnwrap(channel.requests.first)
        XCTAssertEqual(request.method, "POST")
        XCTAssertEqual(request.path, .redeem)
        XCTAssertEqual(request.origin, origin)
        // A first link carries no Authorization.
        XCTAssertNil(request.bearer)
        XCTAssertEqual(request.body?["code"] as? String, code)
        XCTAssertEqual(request.body?["credential"] as? String, bearer)
        XCTAssertEqual(Set(request.body?.keys ?? [:].keys), ["code", "credential"])

        let record = try XCTUnwrap(store.records.first)
        XCTAssertEqual(record.current, DeviceLinkCredential(bearer: bearer, deviceID: "dev_1", linkEpoch: testEpoch(3), shellVersion: shellVersion))
        XCTAssertNil(record.candidate)
        // The page never gets the bearer.
        XCTAssertFalse(String(describing: body).contains(bearer))
    }

    func testARedeemMustComeFromTheDocumentItsChallengeWentTo() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context(epoch: 1))
        let body = try answer(await coordinator.redeem(context(epoch: 2), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "stale_attempt")
        XCTAssertTrue(channel.requests.isEmpty)
        // Another binding cannot use it either.
        let other = try answer(await coordinator.redeem(context(instance: "instance-2"), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(other["reason"] as? String, "stale_attempt")
        XCTAssertTrue(channel.requests.isEmpty)
    }

    func testAnAttemptIsRedeemedOnceAndANewerChallengeRetiresTheOlder() async throws {
        let coordinator = makeCoordinator()
        let (older, _) = try await challenge(coordinator, context())
        let (newer, _) = try await challenge(coordinator, context())
        XCTAssertNotEqual(older, newer)
        let stale = try answer(await coordinator.redeem(context(), attempt: older, code: code, isCurrent: isLive))
        XCTAssertEqual(stale["reason"] as? String, "stale_attempt")
        XCTAssertTrue(channel.requests.isEmpty)

        channel.respond = { _ in DeviceChannelResponse(status: 401, body: nil, retryAfter: nil) }
        let first = try answer(await coordinator.redeem(context(), attempt: newer, code: code, isCurrent: isLive))
        XCTAssertEqual(first["reason"] as? String, "code_invalid")
        let again = try answer(await coordinator.redeem(context(), attempt: newer, code: code, isCurrent: isLive))
        XCTAssertEqual(again["reason"] as? String, "stale_attempt")
        XCTAssertEqual(channel.requests.count, 1)
    }

    func testDefiniteRefusalsMapToReasonsAndDropTheCandidate() async throws {
        let cases: [(Int, TimeInterval?, String, Int?)] = [
            (401, nil, "code_invalid", nil), (403, nil, "ineligible", nil), (409, nil, "ineligible", nil),
            (404, nil, "unsupported", nil), (426, nil, "unsupported", nil), (422, nil, "unsupported", nil),
            (429, 7.2, "throttled", 8),
            // An absurd Retry-After is bounded, and a non-finite one left out.
            (429, 1e300, "throttled", 86_400), (429, .infinity, "throttled", nil),
        ]
        for (status, retryAfter, reason, expected) in cases {
            store.records = []
            let coordinator = makeCoordinator()
            let (attempt, _) = try await challenge(coordinator, context())
            channel.respond = { _ in DeviceChannelResponse(status: status, body: ["ok": false], retryAfter: retryAfter) }
            let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
            XCTAssertEqual(body["state"] as? String, "failed", "\(status)")
            XCTAssertEqual(body["reason"] as? String, reason, "\(status)")
            XCTAssertEqual(body["retry_after"] as? Int, expected, "\(status) \(String(describing: retryAfter))")
            XCTAssertNil(store.records.first?.candidate, "\(status) installs nothing")
            XCTAssertNil(store.records.first?.current, "\(status)")
        }
    }

    /// A 503 may come from something in front of the instance after it
    /// committed: the candidate stays, and its instance is asked about it.
    func testAnAmbiguousFailureAfterACommitKeepsTheCandidate() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let bearer = try XCTUnwrap(store.records.first?.candidate?.bearer)
        server.answerAfterCommit = 503
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "unavailable")
        XCTAssertEqual(server.active, [bearer])
        XCTAssertEqual(store.records.first?.candidate?.bearer, bearer)
        XCTAssertEqual(store.records.first?.candidate?.code, code, "the exact code is kept with it")
        server.answerAfterCommit = nil
        let recovered = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(recovered["state"] as? String, "linked")
        XCTAssertEqual(store.records.first?.current?.bearer, bearer)
    }

    func testTheV1MarksAreNeverEvicted() {
        let marks = DeviceChannelV1Marks(defaults: defaults)
        marks.insert(accountID: "account-1", instanceID: "first")
        for index in 0..<600 { marks.insert(accountID: "account-1", instanceID: "instance-\(index)") }
        XCTAssertTrue(marks.contains(accountID: "account-1", instanceID: "first"))
        // A relaunch reads the same marks.
        XCTAssertTrue(DeviceChannelV1Marks(defaults: defaults).contains(accountID: "account-1", instanceID: "first"))
    }

    func testNativeClientRejectsRoutesThatCanReachThePublicOrigin() async throws {
        let client = DeviceChannelClient(protocolClasses: [DeviceLinkStubProtocol.self])
        for route in [DeviceChannelRoute.normal, .listener(port: 4711, allowsFailover: false), .unavailable] {
            do {
                _ = try await client.send(origin: origin, route: route, bearer: oldBearer,
                    method: "PUT", path: .manifest, body: ["contract": 1], timeout: 1)
                XCTFail("The request must wait for the device-only listener")
            } catch let error as HealthSyncError {
                XCTAssertEqual(error.code, "secure_connection_required")
            }
        }
        let secure = DeviceChannelRoute.secureListener(DeviceSecureProxyRoute(port: 4711) { true })
        let config = try DeviceChannelClient.configuration(proxy: XCTUnwrap(secure.secureProxy), timeout: 1)
        XCTAssertEqual(config.proxyConfigurations.count, 1)
        XCTAssertFalse(try XCTUnwrap(config.proxyConfigurations.first).allowFailover)
    }

    func testCredentialWrittenBeforeSecureTransportRotatesOnTheSameShellVersion() async throws {
        var record = linkedRecord(shellVersion: shellVersion)
        let saved = try XCTUnwrap(record.current)
        let encoded = try JSONEncoder().encode(saved)
        var legacy = try XCTUnwrap(JSONSerialization.jsonObject(with: encoded) as? [String: Any])
        legacy.removeValue(forKey: "secureTransport")
        record.current = try JSONDecoder().decode(DeviceLinkCredential.self, from: JSONSerialization.data(withJSONObject: legacy))
        store.records = [record]
        server.active = [oldBearer]
        let secure = DeviceChannelRoute.secureListener(DeviceSecureProxyRoute(port: 4711) { true })
        route = secure
        let coordinator = makeCoordinator()
        let challenge = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(challenge["mode"] as? String, "rotate")
        let attempt = try XCTUnwrap(challenge["attempt"] as? String)
        _ = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        let current = try XCTUnwrap(store.records.first?.current)
        XCTAssertTrue(current.secureTransport)
        XCTAssertEqual(current.deviceID, saved.deviceID)
        XCTAssertEqual(current.linkEpoch, saved.linkEpoch)
        XCTAssertNotEqual(current.bearer, oldBearer)
        XCTAssertEqual(server.active, [current.bearer])
        XCTAssertTrue(channel.requests.allSatisfy { $0.route == secure })
    }

    func testAnOldAdmissionRecoveredAfterUpgradeStillRotates() async throws {
        var record = sentCandidateRecord()
        record.candidate?.secureTransport = nil
        store.records = [record]
        server.active = [sentBearer]
        let coordinator = makeCoordinator()
        route = .unavailable
        let waiting = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(waiting["reason"] as? String, "secure_connection_required")
        XCTAssertTrue(channel.requests.isEmpty)
        let secure = DeviceChannelRoute.secureListener(DeviceSecureProxyRoute(port: 4711) { true })
        route = secure
        let recovered = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(recovered["mode"] as? String, "rotate")
        XCTAssertFalse(try XCTUnwrap(store.records.first?.current).secureTransport)
        XCTAssertEqual(channel.requests.first?.bearer, sentBearer)
        XCTAssertTrue(channel.requests.allSatisfy { $0.route == secure })
    }

    func testAnOversizedAnswerIsNoAnswer() async throws {
        DeviceLinkStubProtocol.body = Data(repeating: 0x20, count: DeviceChannelClient.maxBodyBytes + 1)
        let client = DeviceChannelClient(protocolClasses: [DeviceLinkStubProtocol.self])
        let secure = DeviceChannelRoute.secureListener(DeviceSecureProxyRoute(port: 4711) { true })
        do {
            _ = try await client.send(
                origin: origin, route: secure, bearer: nil, method: "POST", path: .redeem,
                body: ["code": code], timeout: 5
            )
            XCTFail("an answer over the limit must not be read as one")
        } catch {}
        DeviceLinkStubProtocol.body = Data(#"{"ok":true}"#.utf8)
        let small = try await client.send(
            origin: origin, route: secure, bearer: nil, method: "POST", path: .redeem,
            body: ["code": code], timeout: 5
        )
        XCTAssertEqual(small.body?["ok"] as? Bool, true)
    }

    func testALostAnswerKeepsTheCandidateAndTheNextChallengeAsksAboutIt() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let bearer = try XCTUnwrap(store.records.first?.candidate?.bearer)
        channel.respond = { _ in throw URLError(.timedOut) }
        let lost = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(lost["reason"] as? String, "unavailable")
        XCTAssertEqual(store.records.first?.candidate?.sent, true)
        XCTAssertEqual(store.records.first?.candidate?.bearer, bearer)

        // The instance did install it: the manifest answers to it.
        channel.respond = { _ in
            DeviceChannelResponse(status: 200, body: ["device_channel": 1, "device_id": "dev_9", "link_epoch": testEpoch(4)], retryAfter: nil)
        }
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
        XCTAssertEqual(body["device_id"] as? String, "dev_9")
        let manifest = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(manifest.method, "PUT")
        XCTAssertEqual(manifest.path, .manifest)
        XCTAssertEqual(manifest.bearer, bearer)
        XCTAssertEqual(store.records.first?.current?.bearer, bearer)
        XCTAssertNil(store.records.first?.candidate)
    }

    func testALostCandidateTheInstanceDoesNotHoldIsClosedBeforeAFreshChallenge() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord()]
        let (attempt, _) = try await challenge(coordinator, context())
        XCTAssertEqual(channel.requests.map(\.method), ["PUT", "DELETE"])
        let close = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(close.bearer, sentBearer)
        XCTAssertEqual(close.body?["code"] as? String, sentCode)
        XCTAssertEqual(server.closed, [sentCode])
        XCTAssertEqual(store.records.first?.candidate?.attempt, attempt)
        XCTAssertNotEqual(store.records.first?.candidate?.bearer, sentBearer)
    }

    func testALostCandidateStaysUntilItsAdmissionIsAcknowledgedClosed() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord()]
        for close in [503, 401, 403] {
            channel.respond = { request in
                DeviceChannelResponse(status: request.method == "PUT" ? 401 : close, body: nil, retryAfter: nil)
            }
            let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
            XCTAssertEqual(body["state"] as? String, "unavailable", "close answered \(close)")
            XCTAssertEqual(store.records.first?.candidate?.bearer, sentBearer, "close answered \(close)")
        }
    }

    func testAnUnclearAnswerAboutALostCandidateNeverReplacesIt() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord()]
        for respond: (FakeDeviceChannel.Request) throws -> DeviceChannelResponse in [
            { _ in throw URLError(.notConnectedToInternet) },
            { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) },
            { _ in DeviceChannelResponse(status: 200, body: ["device_channel": 1], retryAfter: nil) },
        ] {
            channel.respond = respond
            let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
            XCTAssertEqual(body["state"] as? String, "unavailable")
            XCTAssertEqual(store.records.first?.candidate?.bearer, "sent-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
            XCTAssertEqual(store.records.first?.candidate?.sent, true)
        }
    }

    func testAnAnswerForAnotherInstanceIsNotTrusted() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(instance: "instance-2"), retryAfter: nil) }
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "unavailable")
        XCTAssertNil(store.records.first?.current)
        XCTAssertEqual(store.records.first?.candidate?.sent, true)
    }

    func testAnUpdateRotatesTheLinkWithTheCurrentBearer() async throws {
        store.records = [linkedRecord(shellVersion: "1.0 (50)")]
        server.active = [oldBearer]
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        // The old link stays until the new one is installed.
        XCTAssertEqual(store.records.first?.current?.bearer, oldBearer)
        _ = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        let redeem = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(redeem.path, .redeem)
        XCTAssertEqual(redeem.bearer, oldBearer)
        let installed = try XCTUnwrap(store.records.first?.current)
        XCTAssertNotEqual(installed.bearer, oldBearer)
        XCTAssertEqual(installed.shellVersion, shellVersion)
        XCTAssertEqual(server.active, [installed.bearer])
    }

    func testOnlyARotationAsksTheInstanceForAReplacementCode() async throws {
        let fresh = try answer(await makeCoordinator().challenge(context(), isCurrent: isLive))
        XCTAssertNil(fresh["mode"])
        store.state = DeviceLinkState(links: [linkedRecord(shellVersion: "1.0 (50)")])
        server.active = [oldBearer]
        let rotation = try answer(await makeCoordinator().challenge(context(), isCurrent: isLive))
        XCTAssertEqual(rotation["mode"] as? String, "rotate")
    }

    /// The instance's recorded redeem reply (tests/fixtures/device_channel_wire;
    /// its `instance_id` named as this test's instance) installs the link with
    /// its opaque string epoch; anything but a valid epoch string is no answer
    /// to trust, and nothing is installed.
    func testTheRecordedRedeemReplyInstallsTheLinkWithItsOpaqueEpoch() async throws {
        let recorded = try DeviceChannelWireFixture.load("redeem")
        XCTAssertEqual(recorded.status, 200)
        var reply = recorded.response
        reply["instance_id"] = "instance-1"
        let epoch = try XCTUnwrap(reply["link_epoch"] as? String)
        let device = try XCTUnwrap(reply["device_id"] as? String)

        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let sentReply = reply
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: sentReply, retryAfter: nil) }
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
        XCTAssertEqual(body["device_id"] as? String, device)
        let sent = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(sent.method, recorded.method)
        XCTAssertEqual(sent.path.rawValue, recorded.path)
        XCTAssertEqual(Set((sent.body ?? [:]).keys), Set(recorded.requestBody.keys))
        let current = try XCTUnwrap(store.records.first?.current)
        XCTAssertEqual(current.linkEpoch, epoch)
        XCTAssertEqual(current.deviceID, device)
        XCTAssertNil(store.records.first?.candidate)

        for bad in [3, 3.0, NSNull(), ["e": epoch], "", "a.b", "#", String(repeating: "a", count: 129)] as [Any] {
            store.state = DeviceLinkState()
            let other = makeCoordinator()
            let (again, _) = try await challenge(other, context())
            var wrong = reply
            wrong["link_epoch"] = bad
            let answered = wrong
            channel.respond = { _ in DeviceChannelResponse(status: 200, body: answered, retryAfter: nil) }
            let refused = try answer(await other.redeem(context(), attempt: again, code: code, isCurrent: isLive))
            XCTAssertEqual(refused["reason"] as? String, "unavailable", "\(bad)")
            XCTAssertNil(store.records.first?.current, "\(bad)")
        }
    }

    func testALinkTheInstanceStillHoldsIsNamed() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        // The instance's own recorded refusal (tests/fixtures/device_channel_wire).
        let refusal = try DeviceChannelWireFixture.load("error_409_link_exists")
        channel.respond = { _ in refusal.channelResponse }
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "link_exists")
        let sent = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(sent.method, refusal.method)
        XCTAssertEqual(sent.path.rawValue, refusal.path)
        XCTAssertEqual(Set((sent.body ?? [:]).keys), Set(refusal.requestBody.keys))
        XCTAssertNil(store.records.first?.candidate)
    }

    /// The link was rotated or replaced between the code and the redeem: its
    /// own reason (the page starts one fresh attempt), nothing installed. Any
    /// other 409 is still "ineligible".
    func testALinkChangedBetweenCodeAndRedeemIsNamed() async throws {
        // The recorded refusal and one the App has no word for.
        let recorded = try DeviceChannelWireFixture.load("error_409_link_changed")
        XCTAssertEqual(recorded.status, 409)
        XCTAssertEqual(recorded.path, try DeviceChannelWireFixture.load("redeem").path)
        for (answered, reason) in [
            (recorded.channelResponse, "link_changed"),
            (DeviceChannelResponse(status: 409, body: ["ok": false, "code": "something_else"], retryAfter: nil), "ineligible"),
            // The word alone, outside the fixed envelope, is not the instance's typed answer.
            (DeviceChannelResponse(status: 409, body: ["code": "link_changed"], retryAfter: nil), "ineligible"),
            (DeviceChannelResponse(status: 409, body: ["ok": true, "code": "link_changed"], retryAfter: nil), "ineligible"),
        ] {
            let word = answered.errorCode ?? ""
            store.state = DeviceLinkState()
            let coordinator = makeCoordinator()
            let (attempt, _) = try await challenge(coordinator, context())
            channel.respond = { _ in answered }
            let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: self.code, isCurrent: isLive))
            XCTAssertEqual(body["reason"] as? String, reason, word)
            XCTAssertNil(store.records.first?.candidate, word)
        }
    }

    func testAdoptionCarriesTheHealthBearer() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        adoption = .bearer("health-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(), retryAfter: nil) }
        _ = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(channel.requests.first?.bearer, "health-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    }

    func testAVerifiedRedeemPinsV1() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        // Cleared to show the redeem sets it itself.
        defaults.removeObject(forKey: DeviceChannelV1Marks.key)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(), retryAfter: nil) }
        _ = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertTrue(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-1"))
    }

    /// The candidate a redeem carries may commit before or after the
    /// sign-out's withdrawal reaches the instance, and the withdrawal's
    /// answer may be lost: in every order, against an instance that checks
    /// the code, nothing of the detached admission stays active, and its
    /// cleanup survives a relaunch until acknowledged.
    func testASignOutDuringARedeemLeavesNothingActiveInEitherOrder() async throws {
        for order in ["commit-first", "close-first", "close-ack-lost"] {
            store.state = DeviceLinkState()
            channel = FakeDeviceChannel()
            server = FakeInstance()
            installServer()
            let coordinator = makeCoordinator()
            let (attempt, _) = try await challenge(coordinator, context())
            let bearer = try XCTUnwrap(store.records.first?.candidate?.bearer)
            let redeemGate = channel.pause { $0.path == .redeem }
            async let redeemed = coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive)
            try await channel.waitForRequests(1)
            if order == "commit-first" { await redeemGate.arrive() }
            if order == "close-ack-lost" { channel.loseAnswers { $0.method == "DELETE" } }
            coordinator.signedOut()
            XCTAssertTrue(store.records.isEmpty, order)
            XCTAssertEqual(store.revokes.map(\.bearer), [bearer], order)
            XCTAssertEqual(store.revokes.first?.code, code, order)
            await coordinator.withdrawPending()
            // The withdrawal closed that exact admission: the redeem, when it
            // arrives, can no longer install anything.
            XCTAssertTrue(server.closed.contains(code), order)
            await redeemGate.deliver()
            guard case .forbidden = await redeemed else {
                XCTFail("\(order): a redeem that spans a sign-out answers nothing")
                continue
            }
            XCTAssertTrue(store.records.isEmpty, order)
            XCTAssertTrue(server.active.isEmpty, "\(order): nothing of it active")
            if order == "close-ack-lost" {
                XCTAssertEqual(store.revokes.map(\.bearer), [bearer], "\(order): kept until acknowledged")
                channel.loseAnswers { _ in false }
                // Relaunch: the same Keychain, a new coordinator.
                await makeCoordinator().withdrawPending()
            }
            XCTAssertTrue(store.revokes.isEmpty, "\(order): acknowledged at last")
            XCTAssertTrue(server.active.isEmpty, order)
            XCTAssertTrue(
                channel.requests.allSatisfy { $0.bearer != bearer || $0.method == "DELETE" || $0.path == .redeem }, order
            )
        }
    }

    func testARedeemNeverGoesAroundTheInstancesRoute() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        route = .unavailable
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "secure_connection_required")
        XCTAssertTrue(channel.requests.isEmpty)
        XCTAssertEqual(store.records.first?.candidate?.sent, false)

        route = .listener(port: 4711, allowsFailover: false)
        let (next, _) = try await challenge(coordinator, context())
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(), retryAfter: nil) }
        _ = try answer(await coordinator.redeem(context(), attempt: next, code: code, isCurrent: isLive))
        XCTAssertEqual(channel.requests.first?.route, .listener(port: 4711, allowsFailover: false))
    }

    // MARK: Account changes

    func testNothingIsUsedUntilTheAccountIsConfirmedAfterLaunch() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        server.active = [oldBearer]
        let coordinator = makeCoordinator(confirmed: false)
        guard case .forbidden = await coordinator.challenge(context(), isCurrent: isLive) else {
            return XCTFail("the account state is unknown until avibe.bot answers")
        }
        XCTAssertTrue(channel.requests.isEmpty)
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
    }

    func testAWithdrawalWaitsForTheFrontAndTheInstancesRoute() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        let coordinator = makeCoordinator()
        channel.respond = { _ in DeviceChannelResponse(status: 204, body: nil, retryAfter: nil) }
        active = false
        coordinator.signedOut()
        await coordinator.withdrawPending()
        XCTAssertTrue(channel.requests.isEmpty)
        active = true
        route = .unavailable
        await coordinator.withdrawPending()
        XCTAssertTrue(channel.requests.isEmpty)
        XCTAssertEqual(store.revokes.count, 1)
        route = .listener(port: 4711, allowsFailover: false)
        await coordinator.withdrawPending()
        XCTAssertEqual(channel.requests.last?.route, .listener(port: 4711, allowsFailover: false))
        XCTAssertTrue(store.revokes.isEmpty)
    }

    func testAnEarlierAddressLinkIsRetiredLocallyWithoutSendingDelete() async throws {
        let coordinator = makeCoordinator()
        let moved = linkedRecord(shellVersion: shellVersion)
        let oldOrigin = "https://old-address.example"
        store.records = [DeviceLinkRecord(
            accountID: moved.accountID, instanceID: moved.instanceID, origin: oldOrigin,
            installationID: moved.installationID, current: moved.current, candidate: nil
        )]
        // Even if the old address would fail or belong to someone else, nothing
        // is sent to it: the old link retires locally and the new open links anew.
        channel.respond = { _ in throw URLError(.cannotFindHost) }
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "challenge")
        XCTAssertTrue(channel.requests.isEmpty, "no DELETE credential may leave the phone to an unlisted origin")
        XCTAssertTrue(store.revokes.isEmpty)
        XCTAssertEqual(
            store.state.ended,
            [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(2))]
        )
        XCTAssertEqual(store.records.first?.origin, origin)
        XCTAssertNotNil(store.records.first?.candidate)
    }

    func testDeleteRetiresLocallyWithoutSendingWhenOriginDiffersAbsentOrUnconfirmed() async throws {
        enum CaseKind: String { case differing, absent, unconfirmed, raceBeforeSend, confirmedNormalized }
        let cases: [(CaseKind, [String: [String: String]]?, Bool)] = [
            (.differing, ["account-1": ["instance-1": "https://renamed-instance.example"]], false),
            (.absent, ["account-1": ["instance-2": origin]], false),
            (.unconfirmed, nil, false),
            (.raceBeforeSend, ["account-1": ["instance-1": origin]], false),
            (.confirmedNormalized, ["account-1": ["instance-1": "HTTPS://INSTANCE-ONE.EXAMPLE:443/"]], true),
        ]
        for (kind, listed, shouldSend) in cases {
            store = MemoryDeviceLinkStore()
            channel = FakeDeviceChannel()
            channel.respond = { _ in DeviceChannelResponse(status: 204, body: nil, retryAfter: nil) }
            loggedLines = []
            onRoute = nil
            listedOrigins = listed
            let coordinator = makeCoordinator()
            store.records = [linkedRecord(shellVersion: shellVersion)]
            coordinator.signedOut()
            XCTAssertEqual(store.revokes.count, 1, kind.rawValue)
            if kind == .raceBeforeSend {
                onRoute = { [weak self] in
                    self?.listedOrigins = ["account-1": ["instance-1": "https://flipped-mid-check.example"]]
                }
            }
            await coordinator.withdrawPending()
            XCTAssertFalse(coordinator.hasPendingWithdrawal, kind.rawValue)
            XCTAssertTrue(store.revokes.isEmpty, kind.rawValue)
            XCTAssertEqual(
                store.state.ended,
                [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(2))],
                kind.rawValue
            )
            if shouldSend {
                XCTAssertEqual(channel.requests.count, 1, kind.rawValue)
                XCTAssertEqual(channel.requests.first?.method, "DELETE", kind.rawValue)
                XCTAssertEqual(channel.requests.first?.path, .link, kind.rawValue)
                XCTAssertEqual(channel.requests.first?.bearer, oldBearer, kind.rawValue)
            } else {
                XCTAssertTrue(channel.requests.isEmpty, "\(kind.rawValue): no DELETE may be sent")
                XCTAssertFalse(loggedLines.isEmpty, "\(kind.rawValue): closed-alphabet guard event logged")
                for line in loggedLines {
                    XCTAssertNotNil(line.range(of: "^[a-z0-9_:]+$", options: .regularExpression), line)
                    XCTAssertFalse(line.contains(oldBearer), line)
                    XCTAssertFalse(line.contains("instance-one"), line)
                    XCTAssertFalse(line.contains("renamed-instance"), line)
                    XCTAssertFalse(line.contains("account-1"), line)
                    XCTAssertFalse(line.contains("instance-1"), line)
                }
            }
        }

        // Redeem must also send nothing when the listed origin differs, is absent, or is unconfirmed.
        onRoute = nil
        for listed in [
            ["account-1": ["instance-1": "https://other-address.example"]],
            ["account-1": [:]],
            nil,
        ] as [[String: [String: String]]?] {
            store = MemoryDeviceLinkStore()
            channel = FakeDeviceChannel()
            listedOrigins = ["account-1": ["instance-1": origin]]
            let coordinator = makeCoordinator()
            let (attempt, _) = try await challenge(coordinator, context())
            listedOrigins = listed
            let outcome = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
            XCTAssertEqual(outcome["reason"] as? String, "unavailable")
            XCTAssertTrue(channel.requests.isEmpty, "redeem must send no credential to an unlisted/unconfirmed origin")
            XCTAssertEqual(store.records.first?.candidate?.sent, false)
        }
    }

    func testSignOutEndsEveryLinkButKeepsTheV1Marks() async throws {
        let coordinator = makeCoordinator()
        _ = try await challenge(coordinator, context())
        store.records = [linkedRecord(shellVersion: shellVersion), linkedRecord(account: "account-2", shellVersion: shellVersion)]
        channel.respond = { _ in DeviceChannelResponse(status: 204, body: nil, retryAfter: nil) }
        coordinator.signedOut()
        XCTAssertTrue(store.records.isEmpty)
        XCTAssertEqual(store.revokes.count, 2)
        await coordinator.withdrawPending()
        XCTAssertTrue(store.revokes.isEmpty)
        XCTAssertTrue(channel.requests.allSatisfy { $0.method == "DELETE" })
        // Only the link whose origin is confirmed for its account sends DELETE;
        // the unconfirmed other account's link retires locally with no request.
        XCTAssertEqual(channel.requests.compactMap(\.bearer), [oldBearer])
        XCTAssertTrue(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-1"))
    }

    /// An ended link's bearer the instance no longer knows (a reset, the
    /// idle fence) or holds revoked is retired: it does not block the
    /// instance for good. A candidate's needs the acknowledged close.
    func testAnEndedLinkTheInstanceNoLongerKnowsIsRetired() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        let coordinator = makeCoordinator()
        // A bare refusal, or `ineligible`, says nothing about this bearer.
        for (refusal, code) in [(403, nil), (401, nil), (403, "ineligible")] as [(Int, String?)] {
            store.state = DeviceLinkState(links: [linkedRecord(shellVersion: shellVersion)])
            channel.respond = { _ in
                DeviceChannelResponse(status: refusal, body: code.map { ["ok": false, "code": $0] }, retryAfter: nil)
            }
            coordinator.signedOut()
            coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
            await coordinator.withdrawPending()
            XCTAssertEqual(store.revokes.map(\.bearer), [oldBearer], "\(refusal) \(code ?? "bare")")
        }
        for (refusal, code) in [(401, "unknown_credential"), (403, "link_revoked")] {
            store.state = DeviceLinkState(links: [linkedRecord(shellVersion: shellVersion)])
            channel.respond = { _ in DeviceChannelResponse(status: refusal, body: ["ok": false, "code": code], retryAfter: nil) }
            coordinator.signedOut()
            coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
            await coordinator.withdrawPending()
            XCTAssertTrue(store.revokes.isEmpty, code)
        }
        installServer()
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "challenge")

        store.state = DeviceLinkState(links: [sentCandidateRecord()])
        channel.respond = { _ in DeviceChannelResponse(status: 401, body: ["ok": false, "code": "unknown_credential"], retryAfter: nil) }
        coordinator.signedOut()
        await coordinator.withdrawPending()
        XCTAssertEqual(store.revokes.map(\.bearer), [sentBearer])
    }

    /// A candidate's admission is closed only by the one 204 the instance
    /// answers for its exact close; a 202, a stray 200 or a 503 keeps it.
    /// A typed retirement needs the exact envelope (`ok` false).
    func testOnlyTheExactAnswersEndAWithdrawal() async throws {
        let coordinator = makeCoordinator()
        store.state = DeviceLinkState(links: [sentCandidateRecord()])
        coordinator.signedOut()
        for status in [202, 200, 503] {
            channel.respond = { _ in DeviceChannelResponse(status: status, body: ["ok": true], retryAfter: nil) }
            await coordinator.withdrawPending()
            XCTAssertEqual(store.revokes.map(\.code), [sentCode], "\(status)")
        }
        channel.respond = { _ in DeviceChannelResponse(status: 204, body: nil, retryAfter: nil) }
        await coordinator.withdrawPending()
        XCTAssertTrue(store.revokes.isEmpty)

        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        store.state = DeviceLinkState(links: [linkedRecord(shellVersion: shellVersion)])
        coordinator.signedOut()
        for body in [["ok": true, "code": "link_revoked"], ["ok": "false", "code": "link_revoked"], ["code": "link_revoked"]] as [[String: Any]] {
            channel.respond = { _ in DeviceChannelResponse(status: 403, body: body, retryAfter: nil) }
            await coordinator.withdrawPending()
            XCTAssertEqual(store.revokes.map(\.bearer), [oldBearer], "\(body)")
        }
    }

    func testAnUnconfirmedWithdrawalSurvivesARelaunchAndBlocksANewLink() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        channel.respond = { _ in throw URLError(.notConnectedToInternet) }
        makeCoordinator().signedOut()
        // Relaunch: a new coordinator over the same Keychain.
        let relaunched = makeCoordinator()
        XCTAssertTrue(relaunched.hasPendingWithdrawal)
        let body = try answer(await relaunched.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "revoke_pending")
        XCTAssertNil(store.records.first?.candidate, "no new link while one may be live")
        // The ended bearer has had no use but its withdrawal.
        XCTAssertFalse(channel.requests.isEmpty)
        XCTAssertTrue(channel.requests.allSatisfy { $0.method == "DELETE" && $0.path == .link && $0.bearer == self.oldBearer })

        // The network is back: withdrawn, then the next open links anew.
        channel.respond = { _ in DeviceChannelResponse(status: 204, body: nil, retryAfter: nil) }
        let (attempt, _) = try await challenge(relaunched, context())
        XCTAssertTrue(store.revokes.isEmpty)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(epoch: 9), retryAfter: nil) }
        _ = try answer(await relaunched.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        // A new link carries no old bearer.
        XCTAssertNil(channel.requests.last?.bearer)
        XCTAssertEqual(store.records.first?.current?.linkEpoch, testEpoch(9))
    }

    func testASignOutTheLockedKeychainHoldsBackIsAppliedAtTheNextRead() async throws {
        let coordinator = makeCoordinator()
        store.records = [linkedRecord(shellVersion: shellVersion)]
        store.locked = true
        coordinator.signedOut()
        store.locked = false
        channel.respond = { _ in throw URLError(.notConnectedToInternet) }
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        // The old link is not used: it is withdrawn first.
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "revoke_pending")
        XCTAssertNil(store.records.first?.current)
        XCTAssertEqual(store.revokes.map(\.bearer), [oldBearer])
    }

    func testALapseStopsEveryUseButKeepsTheLinkForTheSameOwner() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        server.active = [oldBearer]
        let coordinator = makeCoordinator()
        coordinator.suspend()
        guard case .forbidden = await coordinator.challenge(context(), isCurrent: isLive) else {
            return XCTFail("no link use while the account session has lapsed")
        }
        guard case .forbidden = await coordinator.redeem(context(), attempt: String(repeating: "A", count: 22), code: code, isCurrent: isLive) else {
            return XCTFail("no redeem while the account session has lapsed")
        }
        XCTAssertEqual(store.records.first?.current?.bearer, oldBearer)
        XCTAssertTrue(store.revokes.isEmpty)
        XCTAssertTrue(channel.requests.isEmpty)
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
        XCTAssertEqual(body["device_id"] as? String, "dev_old")
        // Confirmed by its instance on resuming, not taken on trust.
        XCTAssertEqual(channel.requests.map(\.path), [.manifest])
    }

    func testALinkRevokedDuringALapseIsNotReportedAndANewOneFollows() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        let coordinator = makeCoordinator()
        coordinator.suspend()
        // Revoked on the instance meanwhile.
        server.active = []
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "challenge")
        XCTAssertNil(body["mode"], "nothing left to rotate")
        XCTAssertNil(store.records.first?.current)

        // A refusal that may lift (bare, ineligible) or a transient failure
        // keeps what is there and reports nothing; the same bearer is then
        // confirmed once the refusal lifts.
        store.records = [linkedRecord(shellVersion: shellVersion)]
        server.active = [oldBearer]
        for (status, code) in [(503, nil), (403, nil), (403, "ineligible"), (401, nil)] as [(Int, String?)] {
            coordinator.suspend()
            coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
            channel.respond = { _ in
                DeviceChannelResponse(status: status, body: code.map { ["ok": false, "code": $0] }, retryAfter: nil)
            }
            let unknown = try answer(await coordinator.challenge(context(), isCurrent: isLive))
            XCTAssertEqual(unknown["state"] as? String, "unavailable", "\(status) \(code ?? "bare")")
            XCTAssertEqual(store.records.first?.current?.bearer, oldBearer, "\(status) \(code ?? "bare")")
        }
        installServer()
        let lifted = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(lifted["state"] as? String, "linked")
        XCTAssertEqual(store.records.first?.current?.bearer, oldBearer)
    }

    /// avibe.bot drops the instance while a redeem waits for its answer:
    /// the answer writes nothing back, even with the links readable.
    func testADetachDuringARedeemResurrectsNothing() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let held = channel.pause { $0.path == .redeem }
        async let redeemed = coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive)
        try await channel.waitForRequests(1)
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-2"])
        await held.deliver()
        guard case .forbidden = await redeemed else { return XCTFail("fenced by the detach") }
        XCTAssertNil(store.records.first { $0.instanceID == "instance-1" }?.current)
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        XCTAssertNil(coordinator.use(accountID: "account-1", instanceID: "instance-1"))
    }

    /// A list seen at a cold start, before the links could be read, still
    /// removes what it excludes once they can be, whatever a later list says.
    func testAColdStartRemovalWaitsForTheLinksAndIsNotUndone() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        store.locked = true
        let coordinator = makeCoordinator(confirmed: false)
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-2"])
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        store.locked = false
        XCTAssertNil(coordinator.confirmationUse(accountID: "account-1", instanceID: "instance-1"))
        XCTAssertTrue(store.records.isEmpty, "retired at the first read")
        XCTAssertEqual(store.revokes.map(\.bearer), [oldBearer])
    }

    /// A rotation keeps its link's device and epoch: another identity in its
    /// outcome is not accepted, and its recovery state stays.
    func testARotationMustKeepItsIdentity() async throws {
        store.records = [linkedRecord(shellVersion: "1.0 (50)")]
        server.active = [oldBearer]
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        XCTAssertEqual(store.records.first?.candidate?.rotates, DeviceLinkIdentity(deviceID: "dev_old", linkEpoch: testEpoch(2)))
        channel.respond = { request in
            guard request.path == .redeem else { return DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) }
            return DeviceChannelResponse(status: 200, body: self.linkedBody(device: "dev_other", epoch: 9), retryAfter: nil)
        }
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "unavailable")
        XCTAssertEqual(store.records.first?.current?.bearer, oldBearer, "the old link stays")
        XCTAssertEqual(store.records.first?.candidate?.sent, true, "the candidate stays to be asked about")
        // Its recovery: a manifest naming another identity does not settle it.
        channel.respond = { request in
            DeviceChannelResponse(status: 200, body: ["device_channel": 1, "device_id": "dev_other", "link_epoch": testEpoch(9)], retryAfter: nil)
        }
        let again = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(again["state"] as? String, "unavailable")
        XCTAssertEqual(store.records.first?.candidate?.sent, true)
    }

    /// A kept link its instance retires in its own words leaves evidence its
    /// epoch is over, in the same write.
    func testATypedRetirementOnResumeRecordsTheEndedEpoch() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        let coordinator = makeCoordinator()
        _ = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(store.state.ended, [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(2))])
        XCTAssertEqual(coordinator.receiptDisposition(accountID: "account-1", instanceID: "instance-1", epoch: testEpoch(2)), .drop)
    }

    /// A rotation whose old bearer was refused, then a sign-out: the epoch the
    /// candidate was journaled to keep is recorded as over.
    func testASignOutDuringARotationsRecoveryEndsItsEpoch() async throws {
        let coordinator = makeCoordinator()
        store.records = [DeviceLinkRecord(
            accountID: "account-1", instanceID: "instance-1", origin: origin, installationID: "5eeb24aca55730b9f93cc16472af8b16",
            current: nil,
            candidate: DeviceLinkCandidate(
                bearer: sentBearer, attempt: "x", sent: true, issuedAt: clock, code: sentCode,
                rotates: DeviceLinkIdentity(deviceID: "dev_old", linkEpoch: testEpoch(2))
            )
        )]
        coordinator.signedOut()
        XCTAssertEqual(store.state.ended, [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(2))])
        XCTAssertEqual(store.revokes.map(\.code), [sentCode])
    }

    /// The same when the instance acknowledges closing that candidate.
    func testClosingARotationsLastCandidateEndsItsEpoch() async throws {
        let coordinator = makeCoordinator()
        store.records = [DeviceLinkRecord(
            accountID: "account-1", instanceID: "instance-1", origin: origin, installationID: "5eeb24aca55730b9f93cc16472af8b16",
            current: nil,
            candidate: DeviceLinkCandidate(
                bearer: sentBearer, attempt: "x", sent: true, issuedAt: clock, code: sentCode,
                rotates: DeviceLinkIdentity(deviceID: "dev_old", linkEpoch: testEpoch(2))
            )
        )]
        _ = try await challenge(coordinator, context())
        XCTAssertEqual(store.state.ended, [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(2))])
    }

    /// End evidence is forgotten only once nothing needs it, never by count.
    func testEndEvidenceStaysWhileAReceiptNeedsIt() async throws {
        let coordinator = makeCoordinator()
        for epoch in 1...70 {
            store.state.ended = (store.state.ended ?? []) + [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-\(epoch)", linkEpoch: testEpoch(epoch))]
        }
        coordinator.pruneEnded(keeping: [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(1))])
        XCTAssertEqual(store.state.ended, [DeviceLinkEnded(accountID: "account-1", instanceID: "instance-1", linkEpoch: testEpoch(1))])
        coordinator.pruneEnded(keeping: [])
        XCTAssertNil(store.state.ended)
    }

    /// A confirmation counts only for the exact device and epoch kept.
    func testAKeptLinkIsConfirmedOnlyByItsOwnDeviceAndEpoch() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
        let coordinator = makeCoordinator()
        channel.respond = { request in
            guard request.path == .manifest else { return DeviceChannelResponse(status: 404, body: nil, retryAfter: nil) }
            return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "device_id": "dev_x", "link_epoch": testEpoch(17)], retryAfter: nil)
        }
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "unavailable")
        XCTAssertNil(coordinator.use(accountID: "account-1", instanceID: "instance-1"))
        installServer()
        server.active = [oldBearer]
        let confirmed = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(confirmed["state"] as? String, "linked")
        XCTAssertEqual(coordinator.use(accountID: "account-1", instanceID: "instance-1")?.linkEpoch, testEpoch(2))
    }

    /// A recovery whose initiating document is replaced while it waits sends
    /// nothing more; its journal stays for the next authorized recovery.
    func testARecoveryStopsWhenItsAdmissionEndsMidway() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord()]
        let held = channel.pause { $0.path == .manifest }
        async let outcome = coordinator.challenge(context(), isCurrent: isLive)
        try await channel.waitForRequests(1)
        live = false
        await held.deliver()
        guard case .forbidden = await outcome else { return XCTFail("the admission ended") }
        XCTAssertEqual(channel.requests.count, 1, "no close and no rotation after the admission ended")
        XCTAssertEqual(store.records.first?.candidate?.bearer, sentBearer)
        XCTAssertEqual(store.records.first?.candidate?.code, sentCode)
    }

    func testALapseDuringARedeemInstallsNothingAndKeepsTheCandidateToAskAbout() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let gate = channel.hold()
        async let redeemed = coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive)
        try await channel.waitForRequests(1)
        coordinator.suspend()
        gate.release(DeviceChannelResponse(status: 200, body: linkedBody(), retryAfter: nil))
        guard case .forbidden = await redeemed else { return XCTFail("fenced by the lapse") }
        XCTAssertNil(store.records.first?.current)
        XCTAssertEqual(store.records.first?.candidate?.sent, true)
        XCTAssertTrue(store.revokes.isEmpty)
    }

    func testTheAccountsAnswerEndsOtherAccountsAndUnlistedInstances() async throws {
        let coordinator = makeCoordinator()
        store.records = [
            linkedRecord(shellVersion: shellVersion),
            linkedRecord(instance: "instance-2", shellVersion: shellVersion),
            linkedRecord(account: "account-2", shellVersion: shellVersion),
        ]
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        XCTAssertEqual(store.records.map(\.instanceID), ["instance-1"])
        XCTAssertEqual(Set(store.revokes.map(\.accountID)), ["account-1", "account-2"])
        // A confirmed list with no instance ends the rest.
        coordinator.authenticated(accountID: "account-1", instanceIDs: [])
        XCTAssertTrue(store.records.isEmpty)
        XCTAssertEqual(Set(store.revokes.map(\.instanceID)), ["instance-1", "instance-2"])
    }

    // MARK: Keychain store

    func testTheStoreIsOneThisDeviceOnlyItemThatSaysWhenItIsLocked() throws {
        let access = DeviceLinkMemoryKeychain()
        let keychain = DeviceLinkKeychainStore(itemAccess: access)
        XCTAssertEqual(try keychain.load(), DeviceLinkState())
        let state = DeviceLinkState(
            links: [linkedRecord(shellVersion: shellVersion)],
            revokes: [DeviceLinkRevoke(
                accountID: "a", instanceID: "i", origin: origin, installationID: "n", linkEpoch: testEpoch(1),
                bearer: "b", code: nil
            )]
        )
        try keychain.save(state)
        let item = try XCTUnwrap(access.items.values.first)
        XCTAssertEqual(item[kSecAttrAccessible as String] as? String, kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly as String)
        XCTAssertEqual(item[kSecAttrSynchronizable as String] as? Bool, false)
        XCTAssertEqual(item[kSecAttrService as String] as? String, "bot.avibe.ios.device.link")
        XCTAssertEqual(try keychain.load(), state)
        access.status = errSecInteractionNotAllowed
        XCTAssertThrowsError(try keychain.load()) { XCTAssertEqual($0 as? DeviceLinkStoreError, .locked) }
        access.status = nil
        try keychain.save(DeviceLinkState())
        XCTAssertTrue(access.items.isEmpty)
    }

    /// A stored epoch that is no epoch makes the item unreadable (never a
    /// link of another epoch), so a receipt waiting for it is kept, not
    /// dropped as "of another epoch".
    func testAMalformedStoredEpochLeavesPendingReceiptsQueued() async throws {
        for bad in ["#", "a.b"] {
            let access = DeviceLinkMemoryKeychain()
            let keychain = DeviceLinkKeychainStore(itemAccess: access)
            try keychain.save(DeviceLinkState(links: [DeviceLinkRecord(
                accountID: "account-1", instanceID: "instance-1", origin: origin, installationID: "n",
                current: DeviceLinkCredential(bearer: "b", deviceID: "dev_1", linkEpoch: testEpoch(3), shellVersion: shellVersion),
                candidate: nil
            )]))
            let key = "bot.avibe.ios.device.link/links"
            var item = try XCTUnwrap(access.items[key])
            let data = try XCTUnwrap(item[kSecValueData as String] as? Data)
            item[kSecValueData as String] = Data(
                String(decoding: data, as: UTF8.self).replacingOccurrences(of: testEpoch(3), with: bad).utf8
            )
            access.items[key] = item
            XCTAssertThrowsError(try keychain.load(), bad) { XCTAssertEqual($0 as? DeviceLinkStoreError, .corrupt) }
            let coordinator = DeviceLinkCoordinator(
                store: keychain, defaults: defaults, client: channel, shellVersion: shellVersion,
                route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
                listedOrigin: { [origin] accountID, instanceID in
                    accountID == "account-1" && instanceID == "instance-1" ? .confirmed(origin) : .confirmedAbsent
                }
            )
            coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
            XCTAssertEqual(
                coordinator.receiptDisposition(accountID: "account-1", instanceID: "instance-1", epoch: testEpoch(3)), .keep, bad
            )
        }
    }

    func testAnUnreadableItemIsDroppedRatherThanBlockingEveryLink() async throws {
        let access = DeviceLinkMemoryKeychain()
        access.items["bot.avibe.ios.device.link/links"] = [kSecValueData as String: Data("not json".utf8)]
        let keychain = DeviceLinkKeychainStore(itemAccess: access)
        XCTAssertThrowsError(try keychain.load()) { XCTAssertEqual($0 as? DeviceLinkStoreError, .corrupt) }
        let coordinator = DeviceLinkCoordinator(
            store: keychain, defaults: defaults, client: channel, shellVersion: shellVersion,
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
            listedOrigin: { [origin] accountID, instanceID in
                accountID == "account-1" && instanceID == "instance-1" ? .confirmed(origin) : .confirmedAbsent
            }
        )
        coordinator.authenticated(accountID: "account-1", instanceIDs: [])
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "challenge")
        XCTAssertEqual(try keychain.load().links.count, 1)
    }

    // MARK: Bridge

    // The guard of the shipped build's switch: an App built with it off
    // announces nothing and answers `unsupported`.
    func testTheBridgeOffersTheMethodsOnlyWhenTheBuildShipsThem() async throws {
        XCTAssertNil(NativeShellMetadata.capabilities["deviceLink"])
        XCTAssertNil(NativeShellMetadata.capabilities["deviceHealthApproval"])
        var off = NativeShellMetadata(shellVersion: "1", userAgentVersion: "1")
        off.deviceLink = false
        XCTAssertNil(off.capabilities["deviceLink"])
        XCTAssertNil(off.capabilities["deviceHealthApproval"])
        var admitted = 0
        let webView = try await bridgeWebView(enabled: false) { _, _ in
            admitted += 1
            return nil
        }
        let payload = try await run(
            """
            const info = await window.avibeNative.call("app.info");
            let code;
            try { await window.avibeNative.call("device.linkChallenge"); code = "ok"; }
            catch (error) { code = error.code; }
            return JSON.stringify({
              capability: info.capabilities.deviceLink ?? null, approval: info.capabilities.deviceHealthApproval ?? null, code
            });
            """,
            in: webView
        )
        XCTAssertTrue(payload["capability"] is NSNull)
        XCTAssertTrue(payload["approval"] is NSNull, "the page is not told to expose the approval function")
        XCTAssertEqual(payload["code"] as? String, "unsupported")
        XCTAssertEqual(admitted, 0)
    }

    // The shipped build, built without being told: the page is offered the
    // device channel and the Health approval function.
    func testTheShippedBuildAnnouncesTheDeviceChannel() async throws {
        XCTAssertTrue(DeviceChannelRelease.shipsV1)
        let metadata = NativeShellMetadata(shellVersion: "1", userAgentVersion: "1")
        XCTAssertEqual(metadata.capabilities["deviceLink"], 1)
        XCTAssertEqual(metadata.capabilities["deviceHealthApproval"], 1)
        let webView = try await bridgeWebView(enabled: nil) { _, _ in nil }
        let payload = try await run(
            """
            const info = await window.avibeNative.call("app.info");
            return JSON.stringify({
              capability: info.capabilities.deviceLink ?? null, approval: info.capabilities.deviceHealthApproval ?? null
            });
            """,
            in: webView
        )
        XCTAssertEqual(payload["capability"] as? Int, 1)
        XCTAssertEqual(payload["approval"] as? Int, 1)
    }

    func testTheBridgeChecksParamsThenAdmissionAndPassesOutcomesThrough() async throws {
        var admitted = 0
        var admit = true
        var redeemed: (String, String)?
        let attempt = String(repeating: "A", count: 22)
        let webView = try await bridgeWebView(enabled: true) { _, _ in
            admitted += 1
            guard admit else { return nil }
            return DeviceLinkAdmission(
                challenge: { .answer(["state": "challenge", "attempt": attempt, "challenge": String(repeating: "B", count: 43)]) },
                redeem: { attempt, code in
                    redeemed = (attempt, code)
                    return .busy
                }
            )
        }
        let payload = try await run(
            """
            const info = await window.avibeNative.call("app.info");
            const outcome = async (method, params) => {
              try { return await window.avibeNative.call(method, params); }
              catch (error) { return {error: error.code}; }
            };
            return JSON.stringify({
              capability: info.capabilities.deviceLink,
              approval: info.capabilities.deviceHealthApproval,
              challenge: await outcome("device.linkChallenge"),
              extra: await outcome("device.linkChallenge", {x: 1}),
              shortCode: await outcome("device.linkRedeem", {attempt: "\(attempt)", code: "abc"}),
              extraKey: await outcome("device.linkRedeem", {attempt: "\(attempt)", code: "\(code)", y: 1}),
              busy: await outcome("device.linkRedeem", {attempt: "\(attempt)", code: "\(code)"}),
            });
            """,
            in: webView
        )
        XCTAssertEqual(payload["capability"] as? Int, 1)
        XCTAssertEqual(payload["approval"] as? Int, 1)
        XCTAssertEqual((payload["challenge"] as? [String: Any])?["state"] as? String, "challenge")
        XCTAssertEqual((payload["extra"] as? [String: Any])?["error"] as? String, "invalid_argument")
        XCTAssertEqual((payload["shortCode"] as? [String: Any])?["error"] as? String, "invalid_argument")
        XCTAssertEqual((payload["extraKey"] as? [String: Any])?["error"] as? String, "invalid_argument")
        XCTAssertEqual((payload["busy"] as? [String: Any])?["error"] as? String, "busy")
        XCTAssertEqual(redeemed?.0, attempt)
        XCTAssertEqual(redeemed?.1, code)
        // Malformed calls never reach admission.
        XCTAssertEqual(admitted, 2)

        admit = false
        let refused = try await run(
            """
            try { await window.avibeNative.call("device.linkChallenge"); return JSON.stringify({code: "ok"}); }
            catch (error) { return JSON.stringify({code: error.code}); }
            """,
            in: webView
        )
        XCTAssertEqual(refused["code"] as? String, "forbidden")
    }

    func testDeviceOpenRequestValidatesAndForwardsToAdmission() async throws {
        var openedIDs: [String] = []
        let openedID = "dreq_0123456789abcdef0123456789abcdef"
        let notPendingID = "dreq_fedcba9876543210fedcba9876543210"
        let busyID = "dreq_11111111111111111111111111111111"
        let coveredID = "dreq_22222222222222222222222222222222"
        let linkUnavailableID = "dreq_33333333333333333333333333333333"
        let retryLaterID = "dreq_44444444444444444444444444444444"
        let webView = try await bridgeWebView(enabled: true) { _, _ in
            DeviceLinkAdmission(
                challenge: { .forbidden },
                redeem: { _, _ in .forbidden },
                openRequest: { id in
                    openedIDs.append(id)
                    switch id {
                    case openedID: return .opened
                    case notPendingID: return .notOpened(.notPending)
                    case busyID: return .notOpened(.busy)
                    case coveredID: return .notOpened(.covered)
                    case linkUnavailableID: return .notOpened(.linkUnavailable)
                    case retryLaterID: return .notOpened(.retryLater)
                    default: return .notOpened(.retryLater)
                    }
                }
            )
        }
        let payload = try await run(
            """
            const info = await window.avibeNative.call("app.info");
            const outcome = async (params) => {
              try { return await window.avibeNative.call("device.openRequest", params); }
              catch (error) { return {error: error.code}; }
            };
            const validOpened = await outcome({requestId: "\(openedID)"});
            return JSON.stringify({
              cap: info.capabilities.deviceOpenRequest,
              missing: await outcome({}),
              badPrefix: await outcome({requestId: "mreq_0123456789abcdef0123456789abcdef"}),
              extra: await outcome({requestId: "\(openedID)", x: 1}),
              validOpened: validOpened,
              validOpenedHasReason: Object.prototype.hasOwnProperty.call(validOpened, "reason"),
              validNotPending: await outcome({requestId: "\(notPendingID)"}),
              validBusy: await outcome({requestId: "\(busyID)"}),
              validCovered: await outcome({requestId: "\(coveredID)"}),
              validLinkUnavailable: await outcome({requestId: "\(linkUnavailableID)"}),
              validRetryLater: await outcome({requestId: "\(retryLaterID)"})
            });
            """,
            in: webView
        )
        XCTAssertEqual(payload["cap"] as? Int, 1)
        XCTAssertEqual((payload["missing"] as? [String: Any])?["error"] as? String, "invalid_argument")
        XCTAssertEqual((payload["badPrefix"] as? [String: Any])?["error"] as? String, "invalid_argument")
        XCTAssertEqual((payload["extra"] as? [String: Any])?["error"] as? String, "invalid_argument")
        XCTAssertEqual((payload["validOpened"] as? [String: Any])?["opened"] as? Bool, true)
        XCTAssertEqual(payload["validOpenedHasReason"] as? Bool, false)
        XCTAssertEqual((payload["validNotPending"] as? [String: Any])?["opened"] as? Bool, false)
        XCTAssertEqual((payload["validNotPending"] as? [String: Any])?["reason"] as? String, "not_pending")
        XCTAssertEqual((payload["validBusy"] as? [String: Any])?["opened"] as? Bool, false)
        XCTAssertEqual((payload["validBusy"] as? [String: Any])?["reason"] as? String, "busy")
        XCTAssertEqual((payload["validCovered"] as? [String: Any])?["opened"] as? Bool, false)
        XCTAssertEqual((payload["validCovered"] as? [String: Any])?["reason"] as? String, "covered")
        XCTAssertEqual((payload["validLinkUnavailable"] as? [String: Any])?["opened"] as? Bool, false)
        XCTAssertEqual((payload["validLinkUnavailable"] as? [String: Any])?["reason"] as? String, "link_unavailable")
        XCTAssertEqual((payload["validRetryLater"] as? [String: Any])?["opened"] as? Bool, false)
        XCTAssertEqual((payload["validRetryLater"] as? [String: Any])?["reason"] as? String, "retry_later")
        XCTAssertEqual(openedIDs, [
            openedID,
            notPendingID,
            busyID,
            coveredID,
            linkUnavailableID,
            retryLaterID,
        ])
    }

    // MARK: Helpers

    private func linkedRecord(
        account: String = "account-1", instance: String = "instance-1", shellVersion: String
    ) -> DeviceLinkRecord {
        // Each link its own bearer; the default binding's is `oldBearer`.
        let bearer = account == "account-1" && instance == "instance-1"
            ? oldBearer : "other-bearer-" + String((account + instance).suffix(30))
        return DeviceLinkRecord(
            accountID: account, instanceID: instance, origin: origin,
            installationID: "5eeb24aca55730b9f93cc16472af8b16",
            current: DeviceLinkCredential(
                bearer: bearer, deviceID: "dev_old", linkEpoch: testEpoch(2),
                shellVersion: shellVersion
            ),
            candidate: nil
        )
    }

    private var oldBearer: String { "old-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" }

    private var sentBearer: String { "sent-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" }
    private var sentCode: String { String(repeating: "S", count: 43) }

    private func sentCandidateRecord() -> DeviceLinkRecord {
        DeviceLinkRecord(
            accountID: "account-1", instanceID: "instance-1", origin: origin,
            installationID: "5eeb24aca55730b9f93cc16472af8b16", current: nil,
            candidate: DeviceLinkCandidate(
                bearer: sentBearer, attempt: "x", sent: true, issuedAt: Date(timeIntervalSince1970: 0), code: sentCode, secureTransport: true
            )
        )
    }

    /// `enabled: nil` builds the bridge as the shipped App does, with no
    /// `deviceLinkEnabled` argument.
    private func bridgeWebView(
        enabled: Bool?,
        admission: @escaping @MainActor (WKWebView, WebOrigin) -> DeviceLinkAdmission?
    ) async throws -> WKWebView {
        let instance = try XCTUnwrap(WebOrigin.parseConfigured(origin))
        let configuration = enabled.map {
            NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                deviceLinkAdmission: admission,
                deviceLinkEnabled: $0
            )
        } ?? NativeBridgeConfiguration.make(
            instanceOrigin: instance,
            setOuterScrollLocked: { _, _ in false },
            deviceLinkAdmission: admission
        )
        let webView = WKWebView(frame: .zero, configuration: configuration)
        let probe = FixtureDocumentLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML("<!doctype html><p>instance</p>", baseURL: try XCTUnwrap(URL(string: origin)), in: webView)
        return webView
    }

    private func run(_ script: String, in webView: WKWebView) async throws -> [String: Any] {
        let value = try await webView.callAsyncJavaScript(script, contentWorld: .page)
        let text = try XCTUnwrap(value as? String)
        return try XCTUnwrap(JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any])
    }
}

final class MemoryDeviceLinkStore: DeviceLinkStoring {
    var state = DeviceLinkState()
    var locked = false
    var records: [DeviceLinkRecord] {
        get { state.links }
        set { state.links = newValue }
    }
    var revokes: [DeviceLinkRevoke] { state.revokes }

    func load() throws -> DeviceLinkState {
        if locked { throw DeviceLinkStoreError.locked }
        return state
    }

    func save(_ state: DeviceLinkState) throws {
        if locked { throw DeviceLinkStoreError.locked }
        self.state = state
    }
}

/// Records every request; answers with `respond`, or holds one until
/// released.
final class FakeDeviceChannel: DeviceChannelRequesting, @unchecked Sendable {
    struct Request {
        let origin: String
        let route: DeviceChannelRoute
        let bearer: String?
        let method: String
        let path: DeviceChannelPath
        let body: [String: Any]?
    }

    final class Gate {
        fileprivate var continuation: CheckedContinuation<DeviceChannelResponse, Never>?
        fileprivate var pending: DeviceChannelResponse?
        func release(_ response: DeviceChannelResponse) {
            if let continuation {
                self.continuation = nil
                continuation.resume(returning: response)
            } else {
                pending = response
            }
        }
    }

    /// Every request, in arrival order.
    private(set) var requests: [Request] = []
    var respond: (Request) throws -> DeviceChannelResponse = { _ in
        DeviceChannelResponse(status: 503, body: nil, retryAfter: nil)
    }
    private var gate: Gate?

    /// The first request `match` takes is held before it reaches the
    /// instance; `deliver()` lets it arrive there (and be answered) now.
    final class Pause {
        fileprivate let match: (Request) -> Bool
        fileprivate var request: Request?
        fileprivate var continuation: CheckedContinuation<Result<DeviceChannelResponse, Error>, Never>?
        fileprivate weak var channel: FakeDeviceChannel?
        fileprivate init(match: @escaping (Request) -> Bool) { self.match = match }

        fileprivate var arrived: Result<DeviceChannelResponse, Error>?

        /// It reaches the instance now (which acts on it); its answer is
        /// held back from the App.
        @MainActor
        func arrive() async {
            for _ in 0..<200 where continuation == nil { try? await Task.sleep(for: .milliseconds(5)) }
            guard arrived == nil, let request, let channel else { return }
            arrived = channel.answer(request)
        }

        /// It reaches the instance if it has not, and the App gets the answer.
        @MainActor
        func deliver() async {
            await arrive()
            guard let arrived, let continuation else { return }
            self.continuation = nil
            continuation.resume(returning: arrived)
            try? await Task.sleep(for: .milliseconds(20))
        }
    }
    private var pauses: [Pause] = []
    /// How long each request takes to be answered (a held poll's wait).
    var latency: Duration?
    private var losing: (Request) -> Bool = { _ in false }

    func pause(_ match: @escaping (Request) -> Bool) -> Pause {
        let pause = Pause(match: match)
        pause.channel = self
        pauses.append(pause)
        return pause
    }

    /// Requests `match` takes reach the instance, but their answers are lost.
    func loseAnswers(_ match: @escaping (Request) -> Bool) { losing = match }

    fileprivate func answer(_ request: Request) -> Result<DeviceChannelResponse, Error> {
        do {
            let response = try respond(request)
            if losing(request) { return .failure(URLError(.networkConnectionLost)) }
            return .success(response)
        } catch {
            return .failure(error)
        }
    }

    func hold() -> Gate {
        let gate = Gate()
        self.gate = gate
        return gate
    }

    @MainActor
    func waitForRequests(_ count: Int) async throws {
        for _ in 0..<200 where requests.count < count {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertGreaterThanOrEqual(requests.count, count)
    }

    /// On the main actor: concurrent callers (a withdrawal, a challenge, a
    /// poll) take the log, the pauses, the gate and the instance model one
    /// at a time.
    @MainActor
    func send(
        origin: String, route: DeviceChannelRoute, bearer: String?, method: String,
        path: DeviceChannelPath, body: [String: Any]?, timeout: TimeInterval
    ) async throws -> DeviceChannelResponse {
        let request = Request(origin: origin, route: route, bearer: bearer, method: method, path: path, body: body)
        requests.append(request)
        if let latency { try await Task.sleep(for: latency) }
        if let index = pauses.firstIndex(where: { $0.request == nil && $0.match(request) }) {
            let pause = pauses.remove(at: index)
            pause.request = request
            let result = await withCheckedContinuation { pause.continuation = $0 }
            return try result.get()
        }
        if let gate {
            self.gate = nil
            if let pending = gate.pending { return pending }
            return await withCheckedContinuation { gate.continuation = $0 }
        }
        return try answer(request).get()
    }
}

/// The instance's side of the link, as the contract has it: a code admits
/// one redeem until it is used or closed; a DELETE with a code closes that
/// admission (and revokes the candidate if it committed); a DELETE of a
/// retired credential is acknowledged again.
private final class FakeInstance {
    var active: Set<String> = []
    private(set) var closed: Set<String> = []
    private var retired: Set<String> = []
    /// The identity each rotated credential took over.
    private var inherited: [String: (device: String, epoch: Int)] = [:]
    /// The answer a committed redeem gets instead of its reply.
    var answerAfterCommit: Int?

    private static let oldBearer = "old-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

    private var unknown: DeviceChannelResponse { status(401, ["ok": false, "code": "unknown_credential"]) }

    private func status(_ status: Int, _ body: [String: Any]? = nil) -> DeviceChannelResponse {
        DeviceChannelResponse(status: status, body: body, retryAfter: nil)
    }

    func handle(_ request: FakeDeviceChannel.Request) -> DeviceChannelResponse {
        switch (request.method, request.path) {
        case ("PUT", .manifest):
            guard let bearer = request.bearer, active.contains(bearer) else { return unknown }
            // The kept link of these tests is dev_old at epoch 2; new ones
            // are dev_1 at epoch 3.
            let identity = bearer == Self.oldBearer ? ("dev_old", 2) : inherited[bearer] ?? ("dev_1", 3)
            return status(200, ["device_channel": 1, "device_id": identity.0, "link_epoch": testEpoch(identity.1)])
        case ("POST", .redeem):
            guard let code = request.body?["code"] as? String,
                  let credential = request.body?["credential"] as? String,
                  !closed.contains(code)
            else {
                return status(401)
            }
            // A rotation keeps the link's device and management epoch.
            var identity = (device: "dev_1", epoch: 3)
            if let old = request.bearer {
                guard active.contains(old) else { return status(401) }
                active.remove(old)
                retired.insert(old)
                if old == Self.oldBearer { identity = ("dev_old", 2) }
                inherited[credential] = identity
            }
            closed.insert(code)
            active.insert(credential)
            if let answerAfterCommit { return status(answerAfterCommit) }
            return status(200, ["device_id": identity.device, "instance_id": "instance-1", "link_epoch": testEpoch(identity.epoch), "device_channel": 1])
        case ("DELETE", .link):
            guard let bearer = request.bearer else { return status(401) }
            if let code = request.body?["code"] as? String {
                closed.insert(code)
                active.remove(bearer)
                retired.insert(bearer)
                return status(204)
            }
            if active.remove(bearer) != nil || retired.contains(bearer) {
                retired.insert(bearer)
                return status(204)
            }
            return unknown
        default:
            return status(404)
        }
    }
}

/// Answers every request with `body`.
final class DeviceLinkStubProtocol: URLProtocol {
    nonisolated(unsafe) static var body = Data()
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Self.body)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

private final class DeviceLinkMemoryKeychain: PushKeychainItemAccessing {
    var items: [String: [String: Any]] = [:]
    var status: OSStatus?

    private func key(_ query: [String: Any]) -> String {
        (query[kSecAttrService as String] as? String ?? "") + "/" + (query[kSecAttrAccount as String] as? String ?? "")
    }

    func copyMatching(_ query: [String: Any]) -> (OSStatus, Any?) {
        if let status { return (status, nil) }
        guard let item = items[key(query)] else { return (errSecItemNotFound, nil) }
        return (errSecSuccess, item[kSecValueData as String])
    }

    func update(_ query: [String: Any], attributes: [String: Any]) -> OSStatus {
        if let status { return status }
        guard items[key(query)] != nil else { return errSecItemNotFound }
        items[key(query)]?.merge(attributes) { _, new in new }
        return errSecSuccess
    }

    func add(_ attributes: [String: Any]) -> OSStatus {
        if let status { return status }
        guard items[key(attributes)] == nil else { return errSecDuplicateItem }
        items[key(attributes)] = attributes
        return errSecSuccess
    }

    func delete(_ query: [String: Any]) -> OSStatus {
        if let status { return status }
        return items.removeValue(forKey: key(query)) == nil ? errSecItemNotFound : errSecSuccess
    }
}
