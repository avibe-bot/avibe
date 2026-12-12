import XCTest

@testable import Avibe

/// What a request notification leads to (#4510 PR 5): an exact claim of its
/// own request ID and nothing else. The notification is a way back to one
/// pending request, not a command; the instance decides whether it is still
/// there (docs/plans/device-channel.md, "Notification delivery" and the
/// claim row).
@MainActor
final class DeviceRequestExactClaimTests: XCTestCase {
    private let pending = "dreq_0123456789abcdef0123456789abcdef"
    private let other = "dreq_ffffffffffffffffffffffffffffffff"
    private let origin = "https://instance-one.example"
    private let origin2 = "https://instance-two.example"
    private let bearer = "bearer-one-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    private let bearer2 = "bearer-two-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

    private var store: MemoryDeviceLinkStore!
    private var channel: FakeDeviceChannel!
    private var results: DeviceResultMemoryStore!
    private var links: DeviceLinkCoordinator!
    private var open: String? = "instance-2"
    private var exactAllows = true
    private var currentAccountID: String? = "account-1"
    private var clock = Date(timeIntervalSince1970: 1_000_000)
    private var monotonicClock: TimeInterval = 1_000
    private var listedOriginOverride: ((_ accountID: String, _ instanceID: String) -> DeviceListedOrigin)?
    /// What the instance still holds, by request ID: the lease it would hand out.
    private var held: [String: (operation: String, lease: String)] = [:]

    override func setUp() async throws {
        let suite = "DeviceRequestExactClaimTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        addTeardownBlock { UserDefaults().removePersistentDomain(forName: suite) }
        store = MemoryDeviceLinkStore()
        store.records = [record("instance-1", origin, bearer), record("instance-2", origin2, bearer2)]
        channel = FakeDeviceChannel()
        channel.latency = .milliseconds(5)
        results = DeviceResultMemoryStore()
        links = DeviceLinkCoordinator(
            store: store, defaults: defaults, client: channel, shellVersion: "2.0 (100)",
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
            listedOrigin: { [weak self, origin, origin2] accountID, instanceID in
                guard let current = self?.currentAccountID, accountID == current else { return .confirmedAbsent }
                switch instanceID {
                case "instance-1": return .confirmed(origin)
                case "instance-2": return .confirmed(origin2)
                default: return .confirmedAbsent
                }
            }
        )
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        for instance in ["instance-1", "instance-2"] {
            if let link = links.confirmationUse(accountID: "account-1", instanceID: instance) {
                links.confirm(link, epoch: link.linkEpoch)
            }
        }
        open = "instance-2"
        exactAllows = true
        currentAccountID = "account-1"
        monotonicClock = 1_000
        listedOriginOverride = nil
        held = [pending: ("alarm.create", "lease-1")]
        // The instance: it answers a claim naming a request with that request
        // if it still holds it, honours `exclude` and `allow_create`, and
        // never answers with anything the claim did not name.
        channel.respond = { [weak self] request in
            guard let self else { return DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) }
            switch request.path {
            case .result: return DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil)
            case .claim:
                let body = request.body ?? [:]
                let exclude = body["exclude"] as? [String] ?? []
                let allowCreate = body["allow_create"] as? Bool ?? false
                guard let id = body["request_id"] as? String, let have = self.held[id],
                      !exclude.contains(have.lease), allowCreate || !have.operation.hasSuffix(".create")
                else {
                    return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
                }
                return DeviceChannelResponse(status: 200, body: [
                    "requests": [self.claimBody(id: id, operation: have.operation, lease: have.lease)],
                ], retryAfter: nil)
            default: return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
            }
        }
    }

    private func record(_ instance: String, _ origin: String, _ bearer: String) -> DeviceLinkRecord {
        DeviceLinkRecord(
            accountID: "account-1", instanceID: instance, origin: origin, installationID: "installation",
            current: DeviceLinkCredential(bearer: bearer, deviceID: "dev_1", linkEpoch: testEpoch(3), shellVersion: "2.0 (100)"),
            candidate: nil
        )
    }

    private func claimBody(id: String, operation: String, lease: String, instance: String = "instance-1") -> [String: Any] {
        [
            "id": id, "operation": operation, "instance_id": instance, "device_id": "dev_1", "link_epoch": testEpoch(3),
            "item_id": id, "session_id": "ses123", "generation": 1, "lease_token": lease,
            "deadline_at": "2026-11-30T10:00:00Z", "lease_expires_at": "2026-11-30T08:00:00Z",
            "args": operation.hasSuffix(".create")
                ? ["title": "Stretch", "fire_at": "2026-11-30T09:00:00Z", "time_zone": "Asia/Shanghai"]
                : ["purpose": "user"],
        ]
    }

    private func makeLoop(
        _ handler: DeviceRequestHandling,
        results overrideResults: DeviceResultStoring? = nil,
        presentationWaitTimeout: Duration = .seconds(5)
    ) -> DeviceRequestLoop {
        let loop = DeviceRequestLoop(
            links: links, client: channel, route: { _ in .normal }, results: overrideResults ?? results,
            accountID: { [weak self] in self?.currentAccountID },
            openInstanceID: { [weak self] in self?.open },
            isActive: { true },
            // Only the open instance's poll and catch-up may lease a create.
            presentable: { [weak self] id in self?.open == id },
            exactPresentable: { [weak self] _, _ in self?.exactAllows ?? false },
            manifestBody: { ["capabilities": ["alarm": "authorized"]] },
            listedOrigin: { [weak self, origin, origin2] accountID, instanceID in
                if let override = self?.listedOriginOverride { return override(accountID, instanceID) }
                guard let current = self?.currentAccountID, accountID == current else { return .confirmedAbsent }
                switch instanceID {
                case "instance-1": return .confirmed(origin)
                case "instance-2": return .confirmed(origin2)
                default: return .confirmedAbsent
                }
            },
            now: { [weak self] in self?.clock ?? Date() },
            monotonicNow: { [weak self] in self?.monotonicClock ?? 1_000 },
            presentationWaitTimeout: presentationWaitTimeout,
            sleep: { _ in try await Task.sleep(for: .milliseconds(10)) }
        )
        loop.register(handler)
        return loop
    }

    private func claims(_ origin: String? = nil) -> [FakeDeviceChannel.Request] {
        channel.requests.filter { $0.path == .claim && (origin == nil || $0.origin == origin) }
    }

    // MARK: The exact claim

    func testAnExactClaimHasZeroWaitNamesItsRequestAndIsNotAPoll() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        // Another instance than the open one.
        let taken = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertTrue(taken)
        let sent = try XCTUnwrap(claims().first)
        XCTAssertEqual(sent.body?["wait_seconds"] as? Int, 0, "a held poll would mark the link live")
        XCTAssertEqual(sent.body?["request_id"] as? String, pending)
        XCTAssertEqual(sent.origin, origin)
        XCTAssertEqual(claims().count, 1, "nothing else is asked for")
        XCTAssertFalse(loop.isPolling)
        XCTAssertNil(loop.polledInstanceID)
        try await eventually { !handler.claims.isEmpty }
        XCTAssertEqual(handler.claims.map(\.id), [pending])
    }

    func testACreateIsLeasedOnlyIfItsDecisionCanBeShown() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        exactAllows = false
        let refused = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertFalse(refused)
        XCTAssertEqual(claims().last?.body?["allow_create"] as? Bool, false)
        XCTAssertTrue(handler.claims.isEmpty, "not leased: nothing is held for a decision nobody can see")
        exactAllows = true
        let taken = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertTrue(taken)
        XCTAssertEqual(claims().last?.body?["allow_create"] as? Bool, true)
    }

    func testACancelIsAdmittedWithoutAllowCreate() async throws {
        held = [pending: ("alarm.cancel", "lease-9")]
        exactAllows = false
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        let taken = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCancel)
        XCTAssertTrue(taken)
        XCTAssertEqual(claims().last?.body?["allow_create"] as? Bool, false)
        try await eventually { handler.claims.map(\.operation) == [.alarmCancel] }
    }

    // MARK: The tap is a way back to one request, not a command

    func testATapWhoseRequestIsNotThePendingOneDoesNothing() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        // The instance holds another request (a different alarm's removal),
        // and the notification names one it does not hold.
        held = [other: ("alarm.cancel", "lease-2")]
        let taken = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertFalse(taken)
        XCTAssertTrue(handler.claims.isEmpty)
        XCTAssertEqual(claims().count, 1, "it asked for its own ID alone and never drained the other")
        XCTAssertEqual(claims().first?.body?["request_id"] as? String, pending)

        // An instance that answers with a different request than the one
        // named is not acted on either.
        channel.respond = { request in
            guard request.path == .claim else {
                return DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil)
            }
            return DeviceChannelResponse(status: 200, body: [
                "requests": [self.claimBody(id: self.other, operation: "alarm.cancel", lease: "lease-2")],
            ], retryAfter: nil)
        }
        let mismatched = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertFalse(mismatched)
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertTrue(handler.claims.isEmpty)
    }

    func testAnOldTapAfterTheRequestSettledDoesNothing() async throws {
        let handler = SettlingHandler()
        let loop = makeLoop(handler)
        held = [pending: ("alarm.cancel", "lease-9")]
        let first = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCancel)
        XCTAssertTrue(first)
        try await eventually { handler.finished == 1 }

        // The instance has the request settled (withdrawn or done): it holds
        // nothing for it any more.
        held = [:]
        let old = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCancel)
        XCTAssertFalse(old)
        XCTAssertEqual(handler.handled, 1, "an old tap does not act again")
        XCTAssertEqual(claims().filter { ($0.body?["request_id"] as? String) == pending }.count, 2)
    }

    func testAnOldTapWhileTheReceiptIsStillWaitingDoesNotActAgain() async throws {
        let handler = SettlingHandler()
        let loop = makeLoop(handler)
        held = [pending: ("alarm.cancel", "lease-9")]
        // The receipt cannot go out: it is kept, and its lease is excluded.
        let base = channel.respond
        channel.respond = { request in
            request.path == .result ? DeviceChannelResponse(status: 503, body: nil, retryAfter: 1) : try base(request)
        }
        let first = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCancel)
        XCTAssertTrue(first)
        try await eventually { handler.finished == 1 }
        try await Task.sleep(for: .milliseconds(20))
        let kept = try XCTUnwrap(try results.load().first)
        XCTAssertEqual(kept.leaseToken, "lease-9")

        clock = clock.addingTimeInterval(5)
        let again = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCancel)
        XCTAssertFalse(again, "the instance honours the exclusion of a lease already settled here")
        XCTAssertEqual(claims().last?.body?["exclude"] as? [String], ["lease-9"])
        XCTAssertEqual(handler.handled, 1)
    }

    func testADuplicateTapWhileTheDecisionIsUpDoesNotPresentItTwice() async throws {
        let handler = RecordingHandler()
        handler.holds = true
        let loop = makeLoop(handler)
        let first = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertTrue(first)
        try await eventually { handler.claims.count == 1 }
        let duplicate = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertFalse(duplicate)
        XCTAssertEqual(claims().last?.body?["exclude"] as? [String], ["lease-1"], "the lease being shown is excluded")
        XCTAssertEqual(handler.claims.count, 1)
        handler.release()
    }

    func testALeaseThatCameToNothingCanBeClaimedByTheTap() async throws {
        // The foreground claim leased it and the decision did not come up:
        // the handler hands it back unsettled.
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        let first = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertTrue(first)
        try await eventually { handler.finished == 1 }
        try await Task.sleep(for: .milliseconds(20))

        // A poll or catch-up does not take it again at once ...
        let before = claims().count
        await loop.activated()
        let catchUp = claims(origin).last(where: { $0.body?["request_id"] == nil })
        XCTAssertEqual(claims().count > before, true)
        XCTAssertEqual(catchUp?.body?["exclude"] as? [String], ["lease-1"])
        // ... but the tap, which names it, does, with the same token still valid.
        let tapped = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertTrue(tapped, "the banner's tap is not stranded by the hold-back")
        XCTAssertEqual(claims().last?.body?["exclude"] as? [String], [])
        try await eventually { handler.claims.count == 2 }
        XCTAssertEqual(handler.claims.map(\.leaseToken), ["lease-1", "lease-1"])
    }

    func testAClaimOfAnotherOperationThanTheNotificationNamedIsNotActedOn() async throws {
        // The notification said a create; the instance holds a removal for that ID.
        held = [pending: ("alarm.cancel", "lease-9")]
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        let taken = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .alarmCreate)
        XCTAssertFalse(taken)
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertTrue(handler.claims.isEmpty)
    }

    func testTheGateIsAskedAboutTheNotificationsOperation() async throws {
        var asked: [DeviceRequestOperation] = []
        let handler = RecordingHandler()
        let loop = DeviceRequestLoop(
            links: links, client: channel, route: { _ in .normal }, results: results,
            accountID: { "account-1" }, openInstanceID: { nil }, isActive: { true },
            presentable: { _ in false },
            exactPresentable: { _, operation in asked.append(operation); return operation == .reminderCreate },
            manifestBody: { [:] },
            listedOrigin: { [weak self, origin, origin2] accountID, instanceID in
                if let override = self?.listedOriginOverride { return override(accountID, instanceID) }
                guard let current = self?.currentAccountID, accountID == current else { return .confirmedAbsent }
                switch instanceID {
                case "instance-1": return .confirmed(origin)
                case "instance-2": return .confirmed(origin2)
                default: return .confirmedAbsent
                }
            },
            now: { Date(timeIntervalSince1970: 1_000_000) },
            sleep: { _ in try await Task.sleep(for: .milliseconds(10)) }
        )
        loop.register(handler)
        held = [pending: ("reminder.create", "lease-3")]
        let reminder = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .reminderCreate)
        XCTAssertTrue(reminder)
        held = [pending: ("health.connect", "lease-4")]
        let health = await loop.claimExact(requestID: pending, instanceID: "instance-1", operation: .healthConnect)
        XCTAssertFalse(health, "Health connect has its own gate: it needs its instance open")
        XCTAssertEqual(asked, [.reminderCreate, .healthConnect])
    }

    func testANotificationOfOneRegistrationNeverClaimsOnAnotherInstancesLink() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        // The notice came through the registration of instance two, but names
        // instance one's request: the link resolved is instance one's.
        let crossed = await loop.claimExact(
            requestID: pending, instanceID: "instance-1", operation: .alarmCreate, target: ("account-1", origin2)
        )
        XCTAssertFalse(crossed)
        // Another account's registration is not this link's either.
        let foreign = await loop.claimExact(
            requestID: pending, instanceID: "instance-1", operation: .alarmCreate, target: ("account-9", origin)
        )
        XCTAssertFalse(foreign)
        XCTAssertTrue(channel.requests.isEmpty, "nothing is sent before the binding holds")
        let port = await loop.claimExact(
            requestID: pending, instanceID: "instance-1", operation: .alarmCreate, target: ("account-1", origin + ":8443")
        )
        XCTAssertFalse(port, "a different port is a different origin")
        XCTAssertTrue(channel.requests.isEmpty)
        // The registration's own account and origin, written differently.
        let same = await loop.claimExact(
            requestID: pending, instanceID: "instance-1", operation: .alarmCreate,
            target: ("account-1", origin.uppercased() + ":443/")
        )
        XCTAssertTrue(same)
    }

    func testAClaimWhoseTapWasSupersededMeanwhileIsNotHandedOver() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        var wanted = true
        // The tap is superseded while its claim is in flight.
        let held = channel.pause { $0.path == .claim }
        async let taken = loop.claimExact(
            requestID: pending, instanceID: "instance-1", operation: .alarmCreate, stillWanted: { wanted }
        )
        try await eventually { !self.channel.requests.isEmpty }
        wanted = false
        await held.deliver()
        let result = await taken
        XCTAssertFalse(result)
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertTrue(handler.claims.isEmpty, "nothing is shown late")
        // Its lease stays claimable by its own tap.
        wanted = true
        let again = await loop.claimExact(
            requestID: pending, instanceID: "instance-1", operation: .alarmCreate, stillWanted: { wanted }
        )
        XCTAssertTrue(again)
    }

    func testNothingIsAskedForAnUnsafeIDOrAnUnlinkedInstance() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        for bad in ["", "../x", "req_1", "dreq_" + String(repeating: "a", count: 200), "dreq_ x"] {
            let taken = await loop.claimExact(requestID: bad, instanceID: "instance-1")
            XCTAssertFalse(taken, bad)
        }
        let unlinked = await loop.claimExact(requestID: pending, instanceID: "instance-9")
        XCTAssertFalse(unlinked)
        XCTAssertTrue(channel.requests.isEmpty, "no request leaves for any of them")
    }

    func testClaimExactAwaitingPresentationReturnsFalseAndPreservesDeferredHoldBackWhenNotPresented() async throws {
        let handler = PresentationScriptedHandler()
        let loop = makeLoop(handler)
        // Step 1: initial claim is deferred by user ("Later"), holding the lease until deadline.
        handler.mode = .deferLease
        let initial = await loop.claimExact(
            requestID: pending, instanceID: "instance-1", allowedOperations: [.alarmCreate, .reminderCreate]
        )
        XCTAssertTrue(initial)
        try await eventually { handler.finished == 1 }

        // Step 2: page invokes device.openRequest (awaitPresentation: true), but presentation fails
        // (e.g. confirmation_in_progress / expired / local_state_unavailable) without calling didPresent.
        handler.mode = .failWithoutPresenting
        let reopened = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true
        )
        XCTAssertFalse(reopened, "openRequest must not report opened:true when no sheet was presented")
        try await eventually { handler.finished == 2 }

        // Step 3: advance past the 30s ordinary hold-back (still before deadline). Background poll
        // must STILL exclude the deferred lease instead of popping it up again unexpectedly.
        clock = clock.addingTimeInterval(DeviceRequestLoop.heldBackSeconds + 30)
        await loop.activated()
        let catchUp = claims(origin).last(where: { $0.body?["request_id"] == nil })
        XCTAssertEqual(catchUp?.body?["exclude"] as? [String], ["lease-1"])

        // Step 4: explicit re-open that DOES present returns true right on presentation while still waiting.
        handler.mode = .presentAndHold
        let presented = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true
        )
        XCTAssertTrue(presented)
        XCTAssertEqual(handler.finished, 2, "must return true upon presentation without waiting for user decision")
        handler.release()
        try await eventually { handler.finished == 3 }
    }

    func testClaimExactThrottlesRepeatedMissesWithinCooldown() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler)
        let missing = "dreq_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

        let first = await loop.claimExact(
            requestID: missing, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(first)
        XCTAssertEqual(claims(origin).count, 1)

        // Repeated calls within cooldown return false immediately without sending POST /requests/claim.
        let second = await loop.claimExact(
            requestID: missing, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(second)
        XCTAssertEqual(claims(origin).count, 1)

        // Cooldown is isolated per account: another account is not blocked by account-1's miss.
        // Reset the link store cleanly before switching accounts so DeviceLinkCoordinator does not
        // park instance-1 in `.recovering` awaiting withdrawal of account-1's link.
        store.state = DeviceLinkState()
        store.records = [
            DeviceLinkRecord(
                accountID: "account-2", instanceID: "instance-1", origin: origin, installationID: "installation-2",
                current: DeviceLinkCredential(
                    bearer: "bearer-acct2-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    deviceID: "dev_2", linkEpoch: testEpoch(3), shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]
        currentAccountID = "account-2"
        links.authenticated(accountID: "account-2", instanceIDs: ["instance-1"])
        let link2 = try XCTUnwrap(links.confirmationUse(accountID: "account-2", instanceID: "instance-1"))
        links.confirm(link2, epoch: link2.linkEpoch)
        XCTAssertNotNil(links.use(accountID: "account-2", instanceID: "instance-1"))
        let otherAccountMiss = await loop.claimExact(
            requestID: missing, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(otherAccountMiss)
        XCTAssertEqual(claims(origin).count, 2, "account-2 must not be throttled by account-1's miss")

        // Switch back to account-1 and roll the wall clock backwards: monotonic cooldown is unaffected.
        store.state = DeviceLinkState()
        store.records = [record("instance-1", origin, bearer), record("instance-2", origin2, bearer2)]
        currentAccountID = "account-1"
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        let link1 = try XCTUnwrap(links.confirmationUse(accountID: "account-1", instanceID: "instance-1"))
        links.confirm(link1, epoch: link1.linkEpoch)
        XCTAssertNotNil(links.use(accountID: "account-1", instanceID: "instance-1"))
        clock = clock.addingTimeInterval(-300)
        let stillCooling = await loop.claimExact(
            requestID: missing, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(stillCooling)
        XCTAssertEqual(claims(origin).count, 2)

        // Once monotonic cooldown elapses (even with wall clock rolled back), a fresh claim is permitted.
        monotonicClock += DeviceRequestLoop.openRequestMissCooldownSeconds + 0.1
        let third = await loop.claimExact(
            requestID: missing, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(third)
        XCTAssertEqual(claims(origin).count, 3)
    }

    func testClaimExactDoesNotThrottleBusyTransientErrorSupersededOrInFlight() async throws {
        let handler = PresentationScriptedHandler()
        handler.mode = .presentAndHold
        let loop = makeLoop(handler)

        // 1. Busy confirmation sheet (`allowCreate == false`) must not throttle immediate retry once free.
        exactAllows = false
        let whileBusy = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(whileBusy)
        XCTAssertEqual(claims(origin).count, 1)
        exactAllows = true

        // 2. Transient 503 network error must not throttle immediate retry.
        let baseRespond = channel.respond
        var failOnce = true
        channel.respond = { request in
            if request.path == .claim, failOnce {
                failOnce = false
                return DeviceChannelResponse(status: 503, body: nil, retryAfter: nil)
            }
            return try baseRespond(request)
        }
        let transient = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(transient)
        XCTAssertEqual(claims(origin).count, 2)
        channel.respond = baseRespond
        // Advance only the wall clock past the server retry floor (`notBefore`);
        // leave `monotonicClock` unchanged so any erroneously armed miss cooldown still fires.
        clock = clock.addingTimeInterval(60)

        // 3. Superseded (`stillWanted == false`) must not throttle immediate retry.
        let superseded = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            stillWanted: { false },
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(superseded)
        XCTAssertEqual(claims(origin).count, 3)

        // 4. Legitimate open succeeds immediately with zero cooldown wait, and a duplicate tap
        // while in-flight also does not trigger cooldown once the first decision finishes.
        let opened = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertTrue(opened)
        XCTAssertEqual(claims(origin).count, 4)
        let doubleTap = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(doubleTap)
        XCTAssertEqual(claims(origin).count, 5)
        handler.release()
        try await eventually { handler.finished == 1 }

        let reopenedImmediately = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertTrue(reopenedImmediately, "none of busy, 503, superseded, or in-flight double-tap may arm miss cooldown")
        XCTAssertEqual(claims(origin).count, 6)
        handler.release()
        try await eventually { handler.finished == 2 }
    }

    func testClaimExactAwaitingPresentationTimesOutWhenHandlerNeverPresents() async throws {
        let handler = PresentationScriptedHandler()
        handler.mode = .hangWithoutPresenting
        let loop = makeLoop(handler, presentationWaitTimeout: .milliseconds(50))

        let opened = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true, throttled: true
        )
        XCTAssertFalse(opened, "awaitPresentation must fail closed on its bounded timeout rather than hang")
        XCTAssertEqual(handler.finished, 0)

        handler.release()
        try await eventually { handler.finished == 1 }
    }

    func testDispatchPreservesDeferredHoldBackWhenResultStoreReadFails() async throws {
        let faultingStore = FaultingDeviceResultStore(inner: results)
        let handler = PresentationScriptedHandler()
        let loop = makeLoop(handler, results: faultingStore)

        // Step 1: defer the lease until deadline.
        handler.mode = .deferLease
        let initial = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate]
        )
        XCTAssertTrue(initial)
        try await eventually { handler.finished == 1 }

        // Step 2: re-open fails without presenting AND results.load() fails on post-handle check.
        handler.mode = .failWithoutPresenting
        handler.onBeforeReturn = { faultingStore.failNextLoad = true }
        let reopened = await loop.claimExact(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            awaitPresentation: true
        )
        XCTAssertFalse(reopened)
        try await eventually { handler.finished == 2 }
        handler.onBeforeReturn = nil

        // Step 3: past 30s ordinary hold-back, the original deferral must still be intact.
        clock = clock.addingTimeInterval(DeviceRequestLoop.heldBackSeconds + 30)
        await loop.activated()
        let catchUp = claims(origin).last(where: { $0.body?["request_id"] == nil })
        XCTAssertEqual(catchUp?.body?["exclude"] as? [String], ["lease-1"])
    }

    /// Clean deferral-reopen guard (sets no backoff floor, so it passes without the floor-bypass fix;
    /// the floor-bypass regression proofs are `testExplicitOpenRequestAfterPollDetachedOrDisconnectStillSendsAndOpensCard`
    /// and `testExplicitOpenRequestFloorBypassSendsOnceKeepsGuardsAndHonoursRetryAfterForBackgroundPoll`).
    func testPollClaimDeferredThenExplicitOpenRequestReopensCard() async throws {
        open = "instance-1"
        held = [pending: ("reminder.create", "lease-1")]
        channel.respond = { [weak self] request in
            guard let self else { return DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) }
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: ["device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(3)],
                    retryAfter: nil
                )
            case .progress:
                return DeviceChannelResponse(status: 200, body: ["ok": true], retryAfter: nil)
            case .claim:
                let body = request.body ?? [:]
                let exclude = body["exclude"] as? [String] ?? []
                let allowCreate = body["allow_create"] as? Bool ?? false
                let requestedID = body["request_id"] as? String ?? self.pending
                guard let have = self.held[requestedID],
                      !exclude.contains(have.lease),
                      allowCreate || !have.operation.hasSuffix(".create")
                else {
                    return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
                }
                return DeviceChannelResponse(status: 200, body: [
                    "requests": [self.claimBody(id: requestedID, operation: have.operation, lease: have.lease)],
                ], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["ok": true], retryAfter: nil)
            }
        }
        let handler = PresentationScriptedHandler()
        handler.mode = .deferLease
        let loop = makeLoop(handler)
        defer { open = nil; loop.refresh() }

        let parkedPoll = channel.pause { request in
            request.path == .claim
                && request.body?["request_id"] == nil
                && (request.body?["exclude"] as? [String] ?? []).contains("lease-1")
        }
        loop.refresh()
        try await eventually { handler.finished == 1 }

        handler.mode = .presentAndHold
        let exactBefore = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        let reopened = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        let exactAfter = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        XCTAssertEqual(exactAfter - exactBefore, 1, "explicit Inbox openRequest must send an exact claim")
        XCTAssertEqual(reopened, .opened, "explicit Inbox openRequest after deferral must raise the confirmation card")

        handler.release()
        try await eventually { handler.finished == 2 }
        await parkedPoll.deliver()
    }

    func testExplicitOpenRequestAfterPollDetachedOrDisconnectStillSendsAndOpensCard() async throws {
        open = "instance-1"
        held = [pending: ("reminder.create", "lease-1")]
        var failNextParkedPoll: Result<DeviceChannelResponse, Error>?
        channel.respond = { [weak self] request in
            guard let self else { return DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) }
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: ["device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(3)],
                    retryAfter: nil
                )
            case .progress:
                return DeviceChannelResponse(status: 200, body: ["ok": true], retryAfter: nil)
            case .claim:
                let body = request.body ?? [:]
                let exclude = body["exclude"] as? [String] ?? []
                let allowCreate = body["allow_create"] as? Bool ?? false
                if body["request_id"] == nil, exclude.contains("lease-1"), let failure = failNextParkedPoll {
                    failNextParkedPoll = nil
                    return try failure.get()
                }
                let requestedID = body["request_id"] as? String ?? self.pending
                guard let have = self.held[requestedID],
                      !exclude.contains(have.lease),
                      allowCreate || !have.operation.hasSuffix(".create")
                else {
                    return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
                }
                return DeviceChannelResponse(status: 200, body: [
                    "requests": [self.claimBody(id: requestedID, operation: have.operation, lease: have.lease)],
                ], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["ok": true], retryAfter: nil)
            }
        }
        let handler = PresentationScriptedHandler()
        handler.mode = .deferLease
        let loop = makeLoop(handler)
        defer { open = nil; loop.refresh() }

        // 1. Cold-start poll claims the reminder; user defers it; the parked poll is then
        // detached with 409 poll_detached, raising the background backoff floor.
        let detachedPoll = channel.pause { request in
            request.path == .claim
                && request.body?["request_id"] == nil
                && (request.body?["exclude"] as? [String] ?? []).contains("lease-1")
        }
        loop.refresh()
        try await eventually { handler.finished == 1 }

        failNextParkedPoll = .success(DeviceChannelResponse(
            status: 409,
            body: ["ok": false, "code": "poll_detached", "device_channel": 1],
            retryAfter: nil
        ))
        await detachedPoll.deliver()
        try await eventually { loop.failureCount(of: "instance-1") >= 1 }

        // Non-user-initiated exact claims still honour the background floor.
        let nonUserBefore = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        let nonUserBlocked = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true
        )
        let nonUserAfter = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        XCTAssertEqual(nonUserAfter - nonUserBefore, 0, "non-user-initiated exact claim still respects notBefore")
        XCTAssertEqual(nonUserBlocked, .notOpened(.retryLater))

        // Explicit user-initiated Inbox tap bypasses the floor, sends once, and raises the card.
        handler.mode = .presentAndHold
        let exactBeforeDetached = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        let openedAfterDetached = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        let exactAfterDetached = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        XCTAssertEqual(exactAfterDetached - exactBeforeDetached, 1, "explicit Inbox tap must still send after parked poll 409 poll_detached")
        XCTAssertEqual(openedAfterDetached, .opened, "explicit Inbox tap must raise the card despite background backoff floor")
        handler.release()
        try await eventually { handler.finished == 2 }

        // Advance past the 1 s poll_detached floor (which the bypassed 2xx tap intentionally
        // left live for background polling) so the poll loop parks its next long poll.
        clock = clock.addingTimeInterval(2)

        // 2. A dropped long poll (transport disconnect) raises the background floor again;
        // the next explicit tap must still send and raise the card without waiting out the floor.
        let droppedPoll = channel.pause { request in
            request.path == .claim
                && request.body?["request_id"] == nil
                && (request.body?["exclude"] as? [String] ?? []).contains("lease-1")
        }
        failNextParkedPoll = .failure(URLError(.networkConnectionLost))
        await droppedPoll.deliver()
        try await eventually { loop.failureCount(of: "instance-1") >= 1 }

        let exactBeforeDrop = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        let openedAfterDrop = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        let exactAfterDrop = claims(origin).filter { ($0.body?["request_id"] as? String) == pending }.count
        XCTAssertEqual(exactAfterDrop - exactBeforeDrop, 1, "explicit Inbox tap must still send after a dropped long poll")
        XCTAssertEqual(openedAfterDrop, .opened, "explicit Inbox tap must raise the card despite disconnect backoff floor")
        handler.release()
        try await eventually { handler.finished == 3 }
    }

    func testExplicitOpenRequestReturnsNotPendingWhenExpiredOrAnsweredElsewhere() async throws {
        let handler = PresentationScriptedHandler()
        let loop = makeLoop(handler)

        // 1. Answered elsewhere or expired on the instance -> empty 200 -> not_pending.
        held = [:]
        let answeredOutcome = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(answeredOutcome, .notOpened(.notPending))
        XCTAssertEqual(claims(origin).count, 1)

        // Repeat tap within miss cooldown stays not_pending without sending another request.
        let cachedOutcome = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(cachedOutcome, .notOpened(.notPending))
        XCTAssertEqual(claims(origin).count, 1)

        // 2. Overdue leased request returned by the instance so the App settles it locally
        // as expired without presenting -> not_pending (not retry_later).
        held = [other: ("reminder.create", "lease-2")]
        handler.mode = .settleExpiredWithoutPresenting
        let expiredOutcome = await loop.claimExactDetailed(
            requestID: other, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(expiredOutcome, .notOpened(.notPending))
        try await eventually { handler.finished == 1 }
    }

    func testExplicitOpenRequestWithTwoPendingRequestsDefersReopensAndReportsBusy() async throws {
        held = [
            pending: ("reminder.create", "lease-1"),
            other: ("alarm.create", "lease-2"),
        ]
        let handler = PresentationScriptedHandler()
        let loop = makeLoop(handler)

        // 1. First request is presented and deferred ("Later").
        handler.mode = .deferLease
        let firstInitial = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(firstInitial, .opened)
        try await eventually { handler.finished == 1 }

        // 2. Tap on the second pending request while the first is deferred -> opens the second.
        handler.mode = .presentAndHold
        let secondOpened = await loop.claimExactDetailed(
            requestID: other, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(secondOpened, .opened)

        // 3. While the second card is actually showing (exactAllows == false), tapping the first
        // reports busy and does not arm miss cooldown.
        exactAllows = false
        let firstWhileSecondShown = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(firstWhileSecondShown, .notOpened(.busy))

        // 4. Dismiss/defer the second card -> both requests remain openable one at a time.
        handler.release()
        try await eventually { handler.finished == 2 }
        exactAllows = true

        handler.mode = .deferLease
        let firstReopened = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(firstReopened, .opened)
        try await eventually { handler.finished == 3 }

        handler.mode = .presentAndHold
        let secondReopened = await loop.claimExactDetailed(
            requestID: other, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(secondReopened, .opened)
        handler.release()
        try await eventually { handler.finished == 4 }
    }

    func testExplicitOpenRequestFloorBypassSendsOnceKeepsGuardsAndHonoursRetryAfterForBackgroundPoll() async throws {
        held = [pending: ("reminder.create", "lease-1")]
        let baseRespond = channel.respond
        var nextClaimStatus: DeviceChannelResponse?
        channel.respond = { request in
            if request.path == .claim, let forced = nextClaimStatus {
                nextClaimStatus = nil
                return forced
            }
            return try baseRespond(request)
        }
        let handler = PresentationScriptedHandler()
        handler.mode = .presentAndHold
        let loop = makeLoop(handler)

        // 1. Background catch-up receives 503 Retry-After: 30, setting a 30 s floor.
        nextClaimStatus = DeviceChannelResponse(status: 503, body: nil, retryAfter: 30)
        await loop.activated()
        let afterBackground503 = claims(origin).count

        // 2. Explicit tap under that floor sends exactly ONE exact claim. Its own 503
        // with Retry-After: 45 returns retry_later and keeps the floor active for background polls.
        nextClaimStatus = DeviceChannelResponse(status: 503, body: nil, retryAfter: 45)
        let tapFailed = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(tapFailed, .notOpened(.retryLater))
        XCTAssertEqual(claims(origin).count, afterBackground503 + 1, "explicit tap sends exactly one exact claim")

        // Background non-user-initiated exact claim still honours the 45 s Retry-After floor.
        let backgroundBlocked = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: false
        )
        XCTAssertEqual(backgroundBlocked, .notOpened(.retryLater))
        XCTAssertEqual(claims(origin).count, afterBackground503 + 1)

        // 3. Next explicit tap still sends through the live 45 s floor and succeeds with 200 -> opened,
        // but must NOT clear the still-future floor for background polling.
        let tapSucceededUnderLiveFloor = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(tapSucceededUnderLiveFloor, .opened)
        XCTAssertEqual(claims(origin).count, afterBackground503 + 2)
        handler.release()
        try await eventually { handler.finished == 1 }

        let stillBlockedAfterLiveTap = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: false
        )
        XCTAssertEqual(stillBlockedAfterLiveTap, .notOpened(.retryLater), "a bypassed 2xx tap must not clear a live Retry-After floor for background polls")
        XCTAssertEqual(claims(origin).count, afterBackground503 + 2)

        // Once the floor has expired, a 2xx clears the expired floor and failure count as before.
        clock = clock.addingTimeInterval(46)
        let tapAfterExpiry = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(tapAfterExpiry, .opened)
        XCTAssertEqual(claims(origin).count, afterBackground503 + 3)
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)
        handler.release()
        try await eventually { handler.finished == 2 }

        let backgroundAfterExpiry = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: false
        )
        XCTAssertEqual(backgroundAfterExpiry, .opened)
        XCTAssertEqual(claims(origin).count, afterBackground503 + 4)
        handler.release()
        try await eventually { handler.finished == 3 }

        // 4. Listed-origin guards (#5200) and 426 updateRequired stop still block userInitiated taps
        // with link_unavailable and send ZERO requests.
        let beforeGuards = claims(origin).count
        listedOriginOverride = { _, _ in .unconfirmed }
        let unconfirmed = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(unconfirmed, .notOpened(.linkUnavailable))
        XCTAssertEqual(claims(origin).count, beforeGuards)

        listedOriginOverride = { _, _ in .confirmedAbsent }
        let absent = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(absent, .notOpened(.linkUnavailable))
        XCTAssertEqual(claims(origin).count, beforeGuards)
        XCTAssertTrue(loop.isStopped("instance-1"))

        // Reconcile address-changed stop, then trigger 426 updateRequired stop.
        listedOriginOverride = nil
        nextClaimStatus = DeviceChannelResponse(status: 426, body: nil, retryAfter: nil)
        let updateReq = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(updateReq, .notOpened(.linkUnavailable))
        XCTAssertEqual(claims(origin).count, beforeGuards + 1)
        let after426 = await loop.claimExactDetailed(
            requestID: pending, instanceID: "instance-1",
            allowedOperations: [.alarmCreate, .reminderCreate],
            target: ("account-1", origin),
            awaitPresentation: true, throttled: true, userInitiated: true
        )
        XCTAssertEqual(after426, .notOpened(.linkUnavailable))
        XCTAssertEqual(claims(origin).count, beforeGuards + 1, "426 stop must block subsequent explicit taps")
    }

    // MARK: Helpers

    private func eventually(_ condition: @MainActor () -> Bool, file: StaticString = #filePath, line: UInt = #line) async throws {
        for _ in 0..<300 where !condition() { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertTrue(condition(), file: file, line: line)
    }
}

/// Settles every claim it is handed, as a finished removal does.
@MainActor
private final class SettlingHandler: DeviceRequestHandling {
    let operations: Set<DeviceRequestOperation> = Set(DeviceRequestOperation.allCases)
    private(set) var handled = 0
    private(set) var finished = 0

    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        handled += 1
        _ = await reporter.settle(claim, receipt: ["state": "cancelled"])
        finished += 1
    }
}

@MainActor
private final class PresentationScriptedHandler: DeviceRequestHandling {
    enum Mode {
        case deferLease
        case failWithoutPresenting
        case presentAndHold
        case hangWithoutPresenting
        case settleExpiredWithoutPresenting
    }

    let operations: Set<DeviceRequestOperation> = Set(DeviceRequestOperation.allCases)
    var mode: Mode = .failWithoutPresenting
    var onBeforeReturn: (@MainActor () -> Void)?
    private(set) var finished = 0
    private var continuation: CheckedContinuation<Void, Never>?

    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        switch mode {
        case .deferLease:
            reporter.didPresent(claim)
            reporter.deferLease(claim)
        case .failWithoutPresenting:
            break
        case .presentAndHold:
            reporter.didPresent(claim)
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                continuation = cont
            }
        case .hangWithoutPresenting:
            await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
                continuation = cont
            }
        case .settleExpiredWithoutPresenting:
            _ = await reporter.settle(claim, receipt: ["state": "expired"])
        }
        onBeforeReturn?()
        finished += 1
    }

    func release() {
        let cont = continuation
        continuation = nil
        cont?.resume()
    }
}

private final class FaultingDeviceResultStore: DeviceResultStoring {
    private let inner: DeviceResultStoring
    var failNextLoad = false

    init(inner: DeviceResultStoring) {
        self.inner = inner
    }

    func load() throws -> [DeviceResultEntry] {
        if failNextLoad {
            failNextLoad = false
            throw CocoaError(.fileReadUnknown)
        }
        return try inner.load()
    }

    func save(_ entries: [DeviceResultEntry]) throws {
        try inner.save(entries)
    }
}
