import CryptoKit
import WebKit
import XCTest

@testable import Avibe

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
    private var adoption: DeviceLinkAdoption = .none
    private var shellVersion = "2.0 (100)"
    private var randomCount = 0
    private var live = true
    private var clock = Date(timeIntervalSince1970: 1_000_000)
    private var active = true
    private var route: DeviceChannelRoute = .normal

    override func setUp() async throws {
        let suite = "DeviceLinkTests.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)
        addTeardownBlock { UserDefaults().removePersistentDomain(forName: suite) }
        store = MemoryDeviceLinkStore()
        channel = FakeDeviceChannel()
        adoption = .none
        randomCount = 0
        live = true
    }

    /// A coordinator as after launch, once avibe.bot confirmed account-1
    /// (`confirmed: false`: before that answer).
    private func makeCoordinator(confirmed: Bool = true) -> DeviceLinkCoordinator {
        let coordinator = DeviceLinkCoordinator(
            store: store,
            defaults: defaults,
            client: channel,
            shellVersion: shellVersion,
            route: { [weak self] _ in self?.route ?? .unavailable },
            manifestBody: { ["contract": 1] },
            adoption: { [weak self] _, _ in self?.adoption ?? .blocked },
            random: { [weak self] bytes in
                guard let self else { return nil }
                self.randomCount += 1
                // Deterministic and distinct, in the real lengths.
                let seed = Data(SHA256.hash(data: Data("r\(self.randomCount)".utf8)))
                return DeviceLinkEncoding.base64url(seed.prefix(bytes))
            },
            now: { [weak self] in self?.clock ?? Date() },
            isActive: { [weak self] in self?.active ?? false }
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
        ["device_id": device, "instance_id": instance, "link_epoch": epoch, "device_channel": 1]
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

    func testALinkOfThisAppVersionAnswersLinkedWithoutTheNetwork() async throws {
        let coordinator = makeCoordinator()
        store.records = [linkedRecord(shellVersion: shellVersion)]
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "linked")
        XCTAssertEqual(body["device_id"] as? String, "dev_old")
        XCTAssertNil(body["attempt"])
        XCTAssertTrue(channel.requests.isEmpty)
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
        XCTAssertEqual(store.revokes.first?.linkEpoch, 2)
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
        XCTAssertEqual(record.current, DeviceLinkCredential(bearer: bearer, deviceID: "dev_1", linkEpoch: 3, shellVersion: shellVersion))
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
        let cases: [(Int, TimeInterval?, String)] = [
            (401, nil, "code_invalid"), (403, nil, "ineligible"), (409, nil, "ineligible"),
            (404, nil, "unsupported"), (426, nil, "unsupported"), (422, nil, "unsupported"),
            (429, 7.2, "throttled"), (503, nil, "unavailable"),
        ]
        for (status, retryAfter, reason) in cases {
            store.records = []
            let coordinator = makeCoordinator()
            let (attempt, _) = try await challenge(coordinator, context())
            channel.respond = { _ in DeviceChannelResponse(status: status, body: ["ok": false], retryAfter: retryAfter) }
            let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
            XCTAssertEqual(body["state"] as? String, "failed", "\(status)")
            XCTAssertEqual(body["reason"] as? String, reason, "\(status)")
            XCTAssertEqual(body["retry_after"] as? Int, retryAfter == nil ? nil : 8, "\(status)")
            XCTAssertNil(store.records.first?.candidate, "\(status) installs nothing")
            XCTAssertNil(store.records.first?.current, "\(status)")
        }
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
            DeviceChannelResponse(status: 200, body: ["device_channel": 1, "device_id": "dev_9", "link_epoch": 4], retryAfter: nil)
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

    func testALostAnswerTheInstanceRefusesIsReplacedByAFreshChallenge() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord()]
        channel.respond = { _ in DeviceChannelResponse(status: 401, body: nil, retryAfter: nil) }
        let (attempt, _) = try await challenge(coordinator, context())
        XCTAssertEqual(channel.requests.count, 1)
        XCTAssertEqual(store.records.first?.candidate?.attempt, attempt)
        XCTAssertNotEqual(store.records.first?.candidate?.bearer, "sent-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
    }

    func testAnInstanceNotKnowingACandidateProvesNothingWhileItCouldStillRedeem() async throws {
        let coordinator = makeCoordinator()
        store.records = [sentCandidateRecord(issuedAt: clock.addingTimeInterval(-30))]
        channel.respond = { _ in DeviceChannelResponse(status: 401, body: nil, retryAfter: nil) }
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "unavailable")
        XCTAssertEqual(store.records.first?.candidate?.bearer, "sent-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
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
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        // The old link stays until the new one is installed.
        XCTAssertEqual(store.records.first?.current?.bearer, oldBearer)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(device: "dev_old", epoch: 3), retryAfter: nil) }
        _ = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(channel.requests.first?.bearer, "old-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
        XCTAssertNotEqual(store.records.first?.current?.bearer, "old-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
        XCTAssertEqual(store.records.first?.current?.shellVersion, shellVersion)
    }

    func testOnlyARotationAsksTheInstanceForAReplacementCode() async throws {
        let fresh = try answer(await makeCoordinator().challenge(context(), isCurrent: isLive))
        XCTAssertNil(fresh["mode"])
        store.state = DeviceLinkState(links: [linkedRecord(shellVersion: "1.0 (50)")])
        let rotation = try answer(await makeCoordinator().challenge(context(), isCurrent: isLive))
        XCTAssertEqual(rotation["mode"] as? String, "rotate")
    }

    func testALinkTheInstanceStillHoldsIsNamed() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        channel.respond = { _ in DeviceChannelResponse(status: 409, body: ["ok": false, "code": "link_exists"], retryAfter: nil) }
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "link_exists")
        XCTAssertNil(store.records.first?.candidate)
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
    /// sign-out's withdrawal reaches the instance, or its answer may be
    /// lost: in every order it ends withdrawn, and nothing of the detached
    /// admission is installed.
    func testASignOutDuringARedeemWithdrawsTheCandidateInEitherOrder() async throws {
        for order in ["commit-first", "delete-first", "lost"] {
            store.state = DeviceLinkState()
            channel = FakeDeviceChannel()
            let coordinator = makeCoordinator()
            let (attempt, _) = try await challenge(coordinator, context())
            let bearer = try XCTUnwrap(store.records.first?.candidate?.bearer)
            var committed = false
            let gate = channel.hold()
            async let redeemed = coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive)
            try await channel.waitForRequests(1)
            // The instance's view of the candidate, as each order has it.
            channel.respond = { request in
                XCTAssertEqual(request.method, "DELETE", order)
                return DeviceChannelResponse(status: committed ? 200 : 401, body: nil, retryAfter: nil)
            }
            if order == "commit-first" { committed = true }
            coordinator.signedOut()
            XCTAssertTrue(store.records.isEmpty, order)
            XCTAssertEqual(store.revokes.map(\.bearer), [bearer], order)
            await coordinator.withdrawPending()
            if order == "commit-first" {
                XCTAssertTrue(store.revokes.isEmpty, "\(order): confirmed withdrawn")
            } else {
                // Unknown to the instance, but a redeem may still install it.
                XCTAssertEqual(store.revokes.map(\.bearer), [bearer], order)
            }
            if order == "delete-first" { committed = true }
            gate.release(DeviceChannelResponse(
                status: order == "lost" ? 504 : 200, body: order == "lost" ? nil : linkedBody(), retryAfter: nil
            ))
            guard case .forbidden = await redeemed else {
                XCTFail("\(order): a redeem that spans a sign-out answers nothing")
                continue
            }
            XCTAssertTrue(store.records.isEmpty, order)
            await coordinator.withdrawPending()
            if order == "lost" {
                // Still not provably dead until its code can no longer redeem.
                XCTAssertEqual(store.revokes.map(\.bearer), [bearer], order)
                clock = clock.addingTimeInterval(DeviceLinkCandidate.codeLifetime + 1)
                await coordinator.withdrawPending()
                clock = Date(timeIntervalSince1970: 1_000_000)
            }
            XCTAssertTrue(store.revokes.isEmpty, "\(order): withdrawn at last")
            XCTAssertTrue(channel.requests.allSatisfy { $0.bearer != bearer || $0.method == "DELETE" || $0.path == .redeem }, order)
        }
    }

    func testARedeemNeverGoesAroundTheInstancesRoute() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        route = .unavailable
        let body = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "unavailable")
        XCTAssertTrue(channel.requests.isEmpty)
        XCTAssertEqual(store.records.first?.candidate?.sent, false)

        route = .listener(port: 4711, allowsFailover: false)
        let (next, _) = try await challenge(coordinator, context())
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: self.linkedBody(), retryAfter: nil) }
        _ = try answer(await coordinator.redeem(context(), attempt: next, code: code, isCurrent: isLive))
        XCTAssertEqual(channel.requests.first?.route, .listener(port: 4711, allowsFailover: false))
    }

    /// The window in which a carried candidate may still be installed runs
    /// from the redeem, not from the challenge: a page may take its time.
    func testALateRedeemsCandidateStaysWithdrawableUntilItsOwnCodeCannotRedeem() async throws {
        let coordinator = makeCoordinator()
        let (attempt, _) = try await challenge(coordinator, context())
        let bearer = try XCTUnwrap(store.records.first?.candidate?.bearer)
        clock = clock.addingTimeInterval(170)
        channel.respond = { _ in throw URLError(.timedOut) }
        _ = try answer(await coordinator.redeem(context(), attempt: attempt, code: code, isCurrent: isLive))
        clock = clock.addingTimeInterval(30)
        channel.respond = { _ in DeviceChannelResponse(status: 401, body: nil, retryAfter: nil) }
        coordinator.signedOut()
        await coordinator.withdrawPending()
        XCTAssertEqual(store.revokes.map(\.bearer), [bearer], "200 s after the challenge, 30 s after the redeem")
        clock = clock.addingTimeInterval(DeviceLinkCandidate.codeLifetime)
        await coordinator.withdrawPending()
        XCTAssertTrue(store.revokes.isEmpty)
    }

    // MARK: Account changes

    func testNothingIsUsedUntilTheAccountIsConfirmedAfterLaunch() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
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

    func testAWithdrawalUnderAnEarlierAddressStillBlocksANewLink() async throws {
        let coordinator = makeCoordinator()
        let moved = linkedRecord(shellVersion: shellVersion)
        store.records = [DeviceLinkRecord(
            accountID: moved.accountID, instanceID: moved.instanceID, origin: "https://old-address.example",
            installationID: moved.installationID, current: moved.current, candidate: nil
        )]
        for _ in 0..<2 {
            let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
            XCTAssertEqual(body["reason"] as? String, "revoke_pending")
        }
        XCTAssertTrue(channel.requests.allSatisfy { $0.method == "DELETE" && $0.origin == "https://old-address.example" })
        XCTAssertNil(store.records.first?.candidate)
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
        XCTAssertEqual(Set(channel.requests.compactMap(\.bearer)).count, 2)
        XCTAssertTrue(coordinator.isMarkedV1(accountID: "account-1", instanceID: "instance-1"))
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
        XCTAssertEqual(store.records.first?.current?.linkEpoch, 9)
    }

    func testASignOutTheLockedKeychainHoldsBackIsAppliedAtTheNextRead() async throws {
        let coordinator = makeCoordinator()
        store.records = [linkedRecord(shellVersion: shellVersion)]
        store.locked = true
        coordinator.signedOut()
        store.locked = false
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        // The old link is not used: it is withdrawn first.
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["reason"] as? String, "revoke_pending")
        XCTAssertNil(store.records.first?.current)
        XCTAssertEqual(store.revokes.map(\.bearer), [oldBearer])
    }

    func testALapseStopsEveryUseButKeepsTheLinkForTheSameOwner() async throws {
        store.records = [linkedRecord(shellVersion: shellVersion)]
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
        // An empty list says nothing about instances.
        coordinator.authenticated(accountID: "account-1", instanceIDs: [])
        XCTAssertEqual(store.records.count, 2)
        XCTAssertEqual(store.revokes.map(\.accountID), ["account-2"])
        coordinator.authenticated(accountID: "account-1", instanceIDs: ["instance-1"])
        XCTAssertEqual(store.records.map(\.instanceID), ["instance-1"])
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
                accountID: "a", instanceID: "i", origin: origin, installationID: "n", linkEpoch: 1,
                bearer: "b", unknownConclusiveAfter: nil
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

    func testAnUnreadableItemIsDroppedRatherThanBlockingEveryLink() async throws {
        let access = DeviceLinkMemoryKeychain()
        access.items["bot.avibe.ios.device.link/links"] = [kSecValueData as String: Data("not json".utf8)]
        let keychain = DeviceLinkKeychainStore(itemAccess: access)
        XCTAssertThrowsError(try keychain.load()) { XCTAssertEqual($0 as? DeviceLinkStoreError, .corrupt) }
        let coordinator = DeviceLinkCoordinator(
            store: keychain, defaults: defaults, client: channel, shellVersion: shellVersion,
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _ in .none }
        )
        coordinator.authenticated(accountID: "account-1", instanceIDs: [])
        let body = try answer(await coordinator.challenge(context(), isCurrent: isLive))
        XCTAssertEqual(body["state"] as? String, "challenge")
        XCTAssertEqual(try keychain.load().links.count, 1)
    }

    // MARK: Bridge

    func testTheBridgeOffersTheMethodsOnlyWhenTheBuildShipsThem() async throws {
        XCTAssertFalse(DeviceChannelRelease.shipsV1, "switched on only with the last #4510 App PR")
        XCTAssertNil(NativeShellMetadata.capabilities["deviceLink"])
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
            return JSON.stringify({capability: info.capabilities.deviceLink ?? null, code});
            """,
            in: webView
        )
        XCTAssertTrue(payload["capability"] is NSNull)
        XCTAssertEqual(payload["code"] as? String, "unsupported")
        XCTAssertEqual(admitted, 0)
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
                bearer: bearer, deviceID: "dev_old", linkEpoch: 2,
                shellVersion: shellVersion
            ),
            candidate: nil
        )
    }

    private var oldBearer: String { "old-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" }

    private func sentCandidateRecord(issuedAt: Date = Date(timeIntervalSince1970: 0)) -> DeviceLinkRecord {
        DeviceLinkRecord(
            accountID: "account-1", instanceID: "instance-1", origin: origin,
            installationID: "5eeb24aca55730b9f93cc16472af8b16", current: nil,
            candidate: DeviceLinkCandidate(
                bearer: "sent-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", attempt: "x", sent: true,
                issuedAt: issuedAt
            )
        )
    }

    private func bridgeWebView(
        enabled: Bool,
        admission: @escaping @MainActor (WKWebView, WebOrigin) -> DeviceLinkAdmission?
    ) async throws -> WKWebView {
        let instance = try XCTUnwrap(WebOrigin.parseConfigured(origin))
        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                setOuterScrollLocked: { _, _ in false },
                deviceLinkAdmission: admission,
                deviceLinkEnabled: enabled
            )
        )
        let probe = DeviceLinkLoadProbe()
        webView.navigationDelegate = probe
        try await probe.load("<!doctype html><p>instance</p>", baseURL: try XCTUnwrap(URL(string: origin)), in: webView)
        return webView
    }

    private func run(_ script: String, in webView: WKWebView) async throws -> [String: Any] {
        let value = try await webView.callAsyncJavaScript(script, contentWorld: .page)
        let text = try XCTUnwrap(value as? String)
        return try XCTUnwrap(JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any])
    }
}

private final class MemoryDeviceLinkStore: DeviceLinkStoring {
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
private final class FakeDeviceChannel: DeviceChannelRequesting, @unchecked Sendable {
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

    private(set) var requests: [Request] = []
    var respond: (Request) throws -> DeviceChannelResponse = { _ in
        DeviceChannelResponse(status: 503, body: nil, retryAfter: nil)
    }
    private var gate: Gate?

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

    func send(
        origin: String, route: DeviceChannelRoute, bearer: String?, method: String,
        path: DeviceChannelPath, body: [String: Any]?, timeout: TimeInterval
    ) async throws -> DeviceChannelResponse {
        let request = Request(origin: origin, route: route, bearer: bearer, method: method, path: path, body: body)
        requests.append(request)
        if let gate {
            self.gate = nil
            if let pending = gate.pending { return pending }
            return await withCheckedContinuation { gate.continuation = $0 }
        }
        return try respond(request)
    }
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

private final class DeviceLinkLoadProbe: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?

    @MainActor
    func load(_ html: String, baseURL: URL, in webView: WKWebView) async throws {
        try await withCheckedThrowingContinuation { continuation in
            self.continuation = continuation
            webView.loadHTMLString(html, baseURL: baseURL)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        continuation?.resume()
        continuation = nil
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        continuation?.resume(throwing: error)
        continuation = nil
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        continuation?.resume(throwing: error)
        continuation = nil
    }
}
