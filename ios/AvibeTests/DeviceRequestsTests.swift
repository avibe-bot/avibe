import XCTest

@testable import Avibe

/// The device channel's request loop (#4510): who claims, how, and what a
/// claim, a refusal or a receipt does.
@MainActor
final class DeviceRequestsTests: XCTestCase {
    private let one = "https://instance-one.example"
    private let two = "https://instance-two.example"
    private let bearerOne = "bearer-one-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    private let bearerTwo = "bearer-two-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

    private var defaults: UserDefaults!
    private var store: MemoryDeviceLinkStore!
    private var channel: FakeDeviceChannel!
    private var results: DeviceResultMemoryStore!
    private var links: DeviceLinkCoordinator!
    private var active = true
    private var open: String? = "instance-1"
    private var presentable = true
    private var account: String? = "account-1"
    private var clock = Date(timeIntervalSince1970: 1_000_000)
    private var listedOrigins: [String: [String: String]]? = nil
    private var onRoute: (() -> Void)?
    private var loggedLines: [String] = []

    override func setUp() async throws {
        let suite = "DeviceRequestsTests.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)
        addTeardownBlock { UserDefaults().removePersistentDomain(forName: suite) }
        store = MemoryDeviceLinkStore()
        store.records = [record("instance-1", one, bearerOne), record("instance-2", two, bearerTwo)]
        channel = FakeDeviceChannel()
        channel.latency = .milliseconds(5)
        channel.respond = { request in Self.ordinary(request) }
        results = DeviceResultMemoryStore()
        listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
        onRoute = nil
        loggedLines = []
        links = DeviceLinkCoordinator(
            store: store, defaults: defaults, client: channel, shellVersion: "2.0 (100)",
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            },
            log: { [weak self] line in self?.loggedLines.append(line) }
        )
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        confirmLinks()
        active = true
        open = "instance-1"
        presentable = true
        account = "account-1"
    }

    private func resolveListedOrigin(accountID: String, instanceID: String) -> DeviceListedOrigin {
        guard let listed = listedOrigins else { return .unconfirmed }
        guard let origin = listed[accountID]?[instanceID] else { return .confirmedAbsent }
        return .confirmed(origin)
    }

    /// As after each link's manifest was answered since this launch.
    private func confirmLinks() {
        for instance in ["instance-1", "instance-2"] {
            if let link = links.confirmationUse(accountID: "account-1", instanceID: instance) {
                links.confirm(link, epoch: link.linkEpoch)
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

    /// The instance's ordinary answers: no work, a settled result, the
    /// manifest of the link asked over.
    nonisolated static func ordinary(_ request: FakeDeviceChannel.Request) -> DeviceChannelResponse {
        switch request.path {
        case .result: return DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil)
        case .manifest:
            return DeviceChannelResponse(status: 200, body: [
                "device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(3), "accepted_at": "2026-11-29T10:00:00Z",
            ], retryAfter: nil)
        default: return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
        }
    }

    private var route: DeviceChannelRoute = .normal
    /// When set, the route answers `.normal` this many times, then `.unavailable`.
    private var routeAnswersLeft: Int?
    private func currentRoute() -> DeviceChannelRoute {
        onRoute?()
        guard let left = routeAnswersLeft else { return route }
        routeAnswersLeft = left - 1
        return left > 0 ? route : .unavailable
    }
    private static let displayID = "fedcba9876543210fedcba9876543210"

    private func makeLoop(handler: RecordingHandler?? = nil) -> DeviceRequestLoop {
        let handler: RecordingHandler? = handler ?? RecordingHandler()
        let loop = DeviceRequestLoop(
            links: links, client: channel, route: { [weak self] _ in self?.currentRoute() ?? .unavailable }, results: results,
            accountID: { [weak self] in self?.account },
            openInstanceID: { [weak self] in self?.open },
            isActive: { [weak self] in self?.active ?? false },
            presentable: { [weak self] id in (self?.presentable ?? false) && self?.open == id },
            manifestBody: {
                DeviceChannelManifest.body(
                    appVersion: "2.0 (100)", osVersion: "iOS 26.1", timeZone: "Asia/Shanghai",
                    capabilities: ["alarm": "authorized", "reminder": "denied", "health": "available"]
                )
            },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            },
            log: { [weak self] line in self?.loggedLines.append(line) },
            now: { [weak self] in self?.clock ?? Date() },
            // Waits are checked against the test's clock in short steps.
            sleep: { _ in try await Task.sleep(for: .milliseconds(10)) }
        )
        if let handler { loop.register(handler) }
        return loop
    }

    private func claimBody(
        id: String = "dreq_0123456789abcdef0123456789abcdef", operation: String = "alarm.create",
        instance: String = "instance-1", lease: String = "lease-1", item: String?? = .none
    ) -> [String: Any] {
        var body: [String: Any] = [
            "id": id, "operation": operation, "instance_id": instance, "device_id": "dev_1",
            "link_epoch": testEpoch(3), "session_id": "ses123", "generation": 1, "lease_token": lease,
            "deadline_at": "2026-11-30T10:00:00Z", "lease_expires_at": "2026-11-30T08:00:00Z",
            "args": ["title": "Stretch", "fire_at": "2026-11-30T09:00:00Z", "time_zone": "Asia/Shanghai"],
        ]
        // Health's connect names the decision it asks to show.
        if operation == "health.connect" { body["display_id"] = Self.displayID }
        // By default a create's item is its request ID; Health has none.
        switch item {
        case .none: body["item_id"] = operation.hasPrefix("health.") ? NSNull() : id
        case .some(nil): body["item_id"] = NSNull()
        case .some(.some(let value)): body["item_id"] = value
        }
        return body
    }

    private func use(_ instance: String = "instance-1") throws -> DeviceLinkUse {
        try XCTUnwrap(links.use(accountID: "account-1", instanceID: instance))
    }

    private func eventually(_ condition: @MainActor () -> Bool, file: StaticString = #filePath, line: UInt = #line) async throws {
        for _ in 0..<300 where !condition() { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertTrue(condition(), file: file, line: line)
    }

    /// Fences the poll and starts a fresh one (it may be in a backoff wait).
    private func restartPoll(_ loop: DeviceRequestLoop) {
        active = false
        loop.refresh()
        active = true
        loop.refresh()
    }

    // MARK: Claims

    func testAClaimIsTakenOnlyForTheLinkItCameOver() throws {
        let link = try use()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: link))
        XCTAssertEqual(claim.operation, .alarmCreate)
        XCTAssertEqual(claim.itemID, claim.id)
        XCTAssertEqual(claim.args["title"] as? String, "Stretch")
        XCTAssertEqual(claim.deadlineAt, ISO8601DateFormatter().date(from: "2026-11-30T10:00:00Z"))
        XCTAssertEqual(claim.leaseExpiresAt, ISO8601DateFormatter().date(from: "2026-11-30T08:00:00Z"))
        // No bare `expires_at`: both named fields are required.
        var bare = claimBody()
        bare["deadline_at"] = nil
        bare["expires_at"] = "2026-11-30T10:00:00Z"
        XCTAssertNil(DeviceRequestClaim.parse(bare, link: link))
        // Nor beside them, nor any other extra key.
        var mixed = claimBody()
        mixed["expires_at"] = "2026-11-30T10:00:00Z"
        XCTAssertNil(DeviceRequestClaim.parse(mixed, link: link))
        var extra = claimBody()
        extra["title"] = "Stretch"
        XCTAssertNil(DeviceRequestClaim.parse(extra, link: link))
        // A field left out is not a null one.
        var noSession = claimBody()
        noSession["session_id"] = nil
        XCTAssertNil(DeviceRequestClaim.parse(noSession, link: link))
        var nullSession = claimBody()
        nullSession["session_id"] = NSNull()
        XCTAssertNotNil(DeviceRequestClaim.parse(nullSession, link: link))
        var healthNoItem = claimBody(operation: "health.refresh")
        healthNoItem["item_id"] = nil
        XCTAssertNil(DeviceRequestClaim.parse(healthNoItem, link: link))
        for (key, value) in [
            ("instance_id", "instance-2" as Any), ("device_id", "dev_2"), ("link_epoch", testEpoch(4)),
            // A number is no epoch, however it matches.
            ("link_epoch", 3), ("link_epoch", NSNull()), ("link_epoch", ["e": 3]),
            ("operation", "alarm.snooze"), ("lease_token", ""), ("deadline_at", "tomorrow"), ("lease_expires_at", "soon"), ("id", "../x"),
            ("generation", -1), ("args", "x"), ("generation", 1.5), ("link_epoch", 3.0), ("generation", true),
            // A new create's request ID is its item ID.
            ("item_id", "op-other"),
        ] {
            var body = claimBody()
            body[key] = value
            XCTAssertNil(DeviceRequestClaim.parse(body, link: link), key)
        }
        // A schedule names its item; Health names none.
        XCTAssertNil(DeviceRequestClaim.parse(claimBody(item: .some(nil)), link: link))
        // A migrated create keeps its attempt ID and the Agent's operation
        // ID, in the predecessor's grammar (a colon, a space inside).
        let migrated = try XCTUnwrap(DeviceRequestClaim.parse(
            claimBody(id: "ssr_AbCdEfGhIjKlMnOpQrStUv-_", item: "wake: up"), link: link
        ))
        XCTAssertEqual(migrated.itemID, "wake: up")
        // Only the known request formats: not an arbitrary attempt name, not
        // a Health ID for a schedule.
        XCTAssertNil(DeviceRequestClaim.parse(claimBody(id: "other_attempt", item: "wake"), link: link))
        XCTAssertNil(DeviceRequestClaim.parse(claimBody(id: "mreq_0123456789abcdef0123456789abcdef", item: "wake"), link: link))
        XCTAssertNotNil(DeviceRequestClaim.parse(
            claimBody(id: "mreq_0123456789abcdef0123456789abcdef", operation: "health.refresh"), link: link
        ))
        // 200 code points, counted as the predecessor counts them.
        XCTAssertNotNil(DeviceRequestClaim.parse(claimBody(operation: "alarm.cancel", item: String(repeating: "e\u{301}", count: 100)), link: link))
        XCTAssertNil(DeviceRequestClaim.parse(claimBody(id: "ssr_AbCdEfGhIjKlMnOpQrStUv-_", item: " padded"), link: link))
        XCTAssertNil(DeviceRequestClaim.parse(claimBody(id: "ssr_AbCdEfGhIjKlMnOpQrStUv-_", item: "tab\u{0009}in"), link: link))
        // A removal has its own request ID and the item's original one.
        XCTAssertNotNil(DeviceRequestClaim.parse(claimBody(operation: "alarm.cancel", item: "op-1"), link: link))
        XCTAssertNotNil(DeviceRequestClaim.parse(claimBody(operation: "health.refresh"), link: link))
        XCTAssertNil(DeviceRequestClaim.parse(claimBody(operation: "health.refresh", item: "op-1"), link: link))
    }

    func testOnlyTheOpenInstanceHoldsAPollAndOnlyWithAHandler() async throws {
        let none = makeLoop(handler: .some(nil))
        none.refresh()
        XCTAssertFalse(none.isPolling)

        let loop = makeLoop()
        loop.refresh()
        try await eventually { !self.channel.requests.isEmpty }
        let request = try XCTUnwrap(channel.requests.first)
        XCTAssertEqual(request.path, .claim)
        XCTAssertEqual(request.origin, one)
        XCTAssertEqual(request.bearer, bearerOne)
        XCTAssertEqual(request.body?["wait_seconds"] as? Int, 25)
        XCTAssertEqual(request.body?["allow_create"] as? Bool, true)
        XCTAssertNil(request.body?["request_id"])
        XCTAssertTrue(channel.requests.allSatisfy { $0.origin == one })
        loop.refresh()
        XCTAssertEqual(loop.polledInstanceID, "instance-1")
    }

    func testAPollIsFencedOnSwitchAndBackgroundAndItsLateClaimsAreNotActedOn() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        let held = channel.pause { $0.path == .claim && $0.origin == self.one }
        loop.refresh()
        try await eventually { self.channel.requests.contains { $0.origin == self.one } }
        // Switched to instance-2 while instance-1's poll waits.
        open = "instance-2"
        loop.refresh()
        XCTAssertEqual(loop.polledInstanceID, "instance-2")
        channel.respond = { request in
            request.origin == self.one
                ? DeviceChannelResponse(status: 200, body: ["requests": [self.claimBody()]], retryAfter: nil)
                : DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
        }
        await held.deliver()
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertTrue(handler.claims.isEmpty, "a fenced poll acts on nothing it got")
        XCTAssertEqual(loop.polledInstanceID, "instance-2", "its end does not clear the replacement")

        active = false
        loop.refresh()
        XCTAssertFalse(loop.isPolling)
    }

    func testAClaimGoesToItsHandlerOnceWhileItRuns() async throws {
        let handler = RecordingHandler()
        handler.holds = true
        let loop = makeLoop(handler: handler)
        channel.respond = { request in
            DeviceChannelResponse(status: 200, body: ["requests": [self.claimBody()]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { handler.claims.count == 1 }
        try await eventually { self.channel.requests.count >= 3 }
        XCTAssertEqual(handler.claims.count, 1, "the same lease is not handed out twice")
        // While it runs, its lease is excluded from the next claims.
        XCTAssertEqual(channel.requests.last?.body?["exclude"] as? [String], ["lease-1"])
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil) }
        handler.release()
        try await eventually { handler.finished == 1 }
        // Handed back without a receipt: held back a while, then offered.
        try await eventually { self.channel.requests.last?.body?["exclude"] as? [String] == ["lease-1"] }
        clock = clock.addingTimeInterval(DeviceRequestLoop.heldBackSeconds + 1)
        try await eventually { self.channel.requests.last?.body?["exclude"] as? [String] == [] }
    }

    func testOnlyAHealthConnectCarriesItsDisplayID() throws {
        let link = try use()
        let connect = try XCTUnwrap(DeviceRequestClaim.parse(
            claimBody(id: "dreq_0123456789abcdef0123456789abcdef", operation: "health.connect"), link: link
        ))
        XCTAssertEqual(connect.displayID, Self.displayID)
        // Required there, exactly 32 lowercase hex.
        var missing = claimBody(operation: "health.connect")
        missing["display_id"] = nil
        XCTAssertNil(DeviceRequestClaim.parse(missing, link: link))
        for bad in ["", "FEDCBA9876543210FEDCBA9876543210", "fedcba98765432", String(repeating: "f", count: 33), "g" + String(repeating: "f", count: 31)] {
            var body = claimBody(operation: "health.connect")
            body["display_id"] = bad
            XCTAssertNil(DeviceRequestClaim.parse(body, link: link), bad)
        }
        var number = claimBody(operation: "health.connect")
        number["display_id"] = 7
        XCTAssertNil(DeviceRequestClaim.parse(number, link: link))
        var null = claimBody(operation: "health.connect")
        null["display_id"] = NSNull()
        XCTAssertNil(DeviceRequestClaim.parse(null, link: link))
        // Refused on every other operation.
        for operation in ["health.refresh", "alarm.create", "alarm.cancel", "reminder.create", "reminder.cancel"] {
            var body = claimBody(operation: operation)
            body["display_id"] = Self.displayID
            XCTAssertNil(DeviceRequestClaim.parse(body, link: link), operation)
            XCTAssertNil(try XCTUnwrap(DeviceRequestClaim.parse(claimBody(operation: operation), link: link)).displayID)
        }
    }

    func testALeaseHandedBackIsNotAskedForAgainAtOnce() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        var served = 0
        channel.respond = { request in
            served += 1
            // The first claim gets the request; later ones get it back
            // unless it is excluded; one malformed request rides along.
            let excluded = request.body?["exclude"] as? [String] ?? []
            var bad = self.claimBody(lease: "lease-bad")
            bad["operation"] = "alarm.snooze"
            let next: [[String: Any]] = !excluded.contains("lease-1") ? [self.claimBody()]
                : !excluded.contains("lease-bad") ? [bad] : []
            return DeviceChannelResponse(status: 200, body: ["requests": next], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { self.channel.requests.count >= 4 }
        XCTAssertEqual(handler.claims.count, 1, "handed back once, not again at once")
        let exclude = channel.requests.last?.body?["exclude"] as? [String] ?? []
        XCTAssertEqual(Set(exclude), ["lease-1", "lease-bad"])
        // Offered again once the hold-back passes.
        clock = clock.addingTimeInterval(DeviceRequestLoop.heldBackSeconds + 1)
        try await eventually { handler.claims.count == 2 }
        _ = served
    }

    func testAnAbsurdRetryAfterIsBounded() async throws {
        let loop = makeLoop()
        channel.respond = { _ in DeviceChannelResponse(status: 429, body: nil, retryAfter: 1e300) }
        loop.refresh()
        try await eventually { !self.channel.requests.isEmpty }
        try await Task.sleep(for: .milliseconds(50))
        // No trap; and the hold ends within the bound.
        let before = channel.requests.count
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil) }
        clock = clock.addingTimeInterval(DeviceRequestLoop.maxWait + 1)
        try await eventually { self.channel.requests.count > before }
    }

    /// A lapse while receipts are going out keeps every one: an answer that
    /// comes after it is not acted on, and nothing more goes out. Both go out
    /// once the link is usable again (the instance takes a repeated receipt).
    func testALapseDuringAFlushKeepsTheRest() async throws {
        let loop = makeLoop()
        let first = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(lease: "lease-a"), link: try use()))
        let second = try XCTUnwrap(DeviceRequestClaim.parse(
            claimBody(id: "dreq_ffffffffffffffffffffffffffffffff", lease: "lease-b"), link: try use()
        ))
        channel.respond = { _ in throw URLError(.notConnectedToInternet) }
        _ = await DeviceRequestReporterProbe.settle(loop, first, ["state": "scheduled"])
        _ = await DeviceRequestReporterProbe.settle(loop, second, ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 2)
        clock = clock.addingTimeInterval(120)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil) }
        let sentBefore = channel.requests.filter { $0.path == .result }.count
        let held = channel.pause { $0.path == .result }
        async let flushed: Void = loop.flushResults()
        // The first receipt is on its way when the lapse comes.
        try await eventually { self.channel.requests.filter { $0.path == .result }.count == sentBefore + 1 }
        links.suspend()
        await held.deliver()
        await flushed
        XCTAssertEqual(try results.load().count, 2, "neither is settled")
        XCTAssertEqual(channel.requests.filter { $0.path == .result }.count, sentBefore + 1, "nothing more goes out")
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        confirmLinks()
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty)
        XCTAssertEqual(channel.requests.filter { $0.path == .result }.count, sentBefore + 3)
    }

    /// A typed refusal of the request itself on progress says nothing is
    /// wrong with the link: no backoff, so the next claim is not delayed.
    func testATypedProgressRefusalDoesNotBackTheLinkOff() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        for (status, body) in [
            (404, ["ok": false, "code": "request_not_found"]), (409, ["ok": false, "code": "claim_mismatch"]),
            (410, ["ok": false, "code": "request_terminal"]),
        ] as [(Int, [String: Any])] {
            let sent = channel.requests.filter { $0.path == .progress }.count
            channel.respond = { _ in DeviceChannelResponse(status: status, body: body, retryAfter: nil) }
            await loop.reporter.presented(claim)
            XCTAssertEqual(channel.requests.filter { $0.path == .progress }.count, sent + 1, "\(status): sent")
            XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, "\(status)")
        }
        // Anything that is not that typed answer (the fixed envelope: `ok` false and a code) still backs the link off.
        for (status, body) in [
            (500, nil), (409, ["ok": false]), (409, ["code": "claim_mismatch"]), (409, ["ok": true, "code": "claim_mismatch"]),
            (410, ["ok": "false", "code": "request_terminal"]),
        ] as [(Int, [String: Any]?)] {
            // A fresh loop each: a backoff floor would hold the next send back.
            let fresh = makeLoop()
            let sent = channel.requests.filter { $0.path == .progress }.count
            channel.respond = { _ in DeviceChannelResponse(status: status, body: body, retryAfter: nil) }
            await fresh.reporter.presented(claim)
            XCTAssertEqual(channel.requests.filter { $0.path == .progress }.count, sent + 1, "\(status) \(String(describing: body)): sent")
            XCTAssertEqual(fresh.failureCount(of: "instance-1"), 1, "\(status) \(String(describing: body))")
        }
    }

    /// A lease mismatch proves only that, not that the request is settled: the
    /// receipt is kept as it is, retried on its own floor without holding the
    /// link, and settled by a later answer. (Receipts of another lease of the
    /// same request are the next tests'.)
    func testAClaimMismatchKeepsTheReceiptWithoutHoldingTheLink() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in DeviceChannelResponse(status: 409, body: ["ok": false, "code": "claim_mismatch"], retryAfter: nil) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 1)
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, "no link-wide backoff")
        XCTAssertEqual(loop.pendingResultRetries, 1, "its own floor")
        let sent = channel.requests.filter { $0.path == .result }.count
        // Within its floor it is not sent again, however often the loop flushes.
        for _ in 0..<5 { await loop.flushResults() }
        XCTAssertEqual(channel.requests.filter { $0.path == .result }.count, sent)
        // Later it is sent again, as it was (same lease, same receipt), and a final answer settles it.
        clock = clock.addingTimeInterval(120)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil) }
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty)
        XCTAssertEqual(loop.pendingResultRetries, 0)
        let resent = try XCTUnwrap(channel.requests.last { $0.path == .result })
        XCTAssertEqual(resent.body?["lease_token"] as? String, "lease-1")
        XCTAssertEqual((resent.body?["receipt"] as? [String: Any])?["state"] as? String, "scheduled")
    }

    /// A reply applies to the very receipt and lease that was sent: one that
    /// arrives after another lease's receipt of the request was kept settles
    /// or retries nothing of that one.
    func testALateReplyNeverSettlesAReplacementUnderANewerLease() async throws {
        for (status, body) in [
            (200, ["state": "done"]), (410, ["ok": false, "code": "request_terminal"]),
        ] as [(Int, [String: Any])] {
            try results.save([])
            let loop = makeLoop()
            let first = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(lease: "lease-1"), link: try use()))
            let second = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(lease: "lease-2"), link: try use()))
            // The first receipt is kept by a lease mismatch.
            channel.respond = { _ in DeviceChannelResponse(status: 409, body: ["ok": false, "code": "claim_mismatch"], retryAfter: nil) }
            _ = await DeviceRequestReporterProbe.settle(loop, first, ["state": "scheduled"])
            XCTAssertEqual(try results.load().map(\.leaseToken), ["lease-1"])
            clock = clock.addingTimeInterval(120)
            // Its send is in flight; the answer for lease 1 is final, any other lease still mismatches.
            channel.respond = { request in
                request.body?["lease_token"] as? String == "lease-1"
                    ? DeviceChannelResponse(status: status, body: body, retryAfter: nil)
                    : DeviceChannelResponse(status: 409, body: ["ok": false, "code": "claim_mismatch"], retryAfter: nil)
            }
            let sentBefore = channel.requests.filter { $0.path == .result }.count
            let held = channel.pause { $0.path == .result }
            async let flushed: Void = loop.flushResults()
            try await eventually { self.channel.requests.filter { $0.path == .result }.count == sentBefore + 1 }
            // The same request is claimed again under lease 2 and its receipt is kept beside it.
            _ = await DeviceRequestReporterProbe.settle(loop, second, ["state": "scheduled"])
            XCTAssertEqual(try results.load().map(\.leaseToken), ["lease-1", "lease-2"])
            await held.deliver()
            await flushed
            XCTAssertEqual(try results.load().map(\.leaseToken), ["lease-2"], "\(status)")
            // It was not sent as lease 1 again, and it is still its own to settle.
            clock = clock.addingTimeInterval(120)
            channel.respond = { _ in DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil) }
            await loop.flushResults()
            XCTAssertTrue(try results.load().isEmpty, "\(status)")
        }
    }

    /// Receipts of two leases of one request are both kept, in either order:
    /// a lease mismatch says that lease is not current, not that the other
    /// one is (a request can rotate on to a third lease), so neither ends on
    /// the other's account. Each ends on its own definitive answer.
    func testReceiptsOfTwoLeasesEachEndOnTheirOwnAnswer() async throws {
        for newerFirst in [true, false] {
            try results.save([])
            let loop = makeLoop()
            let first = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(lease: "lease-1"), link: try use()))
            let second = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(lease: "lease-2"), link: try use()))
            channel.respond = { _ in DeviceChannelResponse(status: 409, body: ["ok": false, "code": "claim_mismatch"], retryAfter: nil) }
            let (earlier, later) = newerFirst ? (second, first) : (first, second)
            _ = await DeviceRequestReporterProbe.settle(loop, earlier, ["state": "scheduled", "n": newerFirst ? 2 : 1])
            _ = await DeviceRequestReporterProbe.settle(loop, later, ["state": "scheduled", "n": newerFirst ? 1 : 2])
            // Both mismatch (a third lease is the current one): both are kept with their own payloads, no link backoff.
            for _ in 0..<3 {
                clock = clock.addingTimeInterval(120)
                await loop.flushResults()
            }
            let kept = try results.load()
            XCTAssertEqual(Set(kept.map(\.leaseToken)), ["lease-1", "lease-2"], "newerFirst \(newerFirst)")
            for entry in kept {
                let receipt = try XCTUnwrap(JSONSerialization.jsonObject(with: entry.receipt) as? [String: Any])
                XCTAssertEqual(receipt["n"] as? Int, entry.leaseToken == "lease-2" ? 2 : 1)
            }
            XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)
            XCTAssertEqual(loop.pendingResultRetries, 2, "each on its own floor")
            // Each ends on its own definitive answer: lease 2 accepted, lease 1 over.
            channel.respond = { request in
                request.body?["lease_token"] as? String == "lease-2"
                    ? DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil)
                    : DeviceChannelResponse(status: 410, body: ["ok": false, "code": "request_terminal"], retryAfter: nil)
            }
            clock = clock.addingTimeInterval(120)
            await loop.flushResults()
            XCTAssertTrue(try results.load().isEmpty, "newerFirst \(newerFirst)")
        }
    }

    func testAKeptReceiptsLeaseIsNotClaimedAgain() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: 600) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        channel.respond = { request in
            // The receipt keeps failing; instance-1 hands its lease back
            // unless it is excluded.
            if request.path == .result { return DeviceChannelResponse(status: 500, body: nil, retryAfter: nil) }
            let excluded = request.body?["exclude"] as? [String] ?? []
            let mine = request.origin == self.one && !excluded.contains("lease-1")
            return DeviceChannelResponse(status: 200, body: ["requests": mine ? [self.claimBody()] : []], retryAfter: nil)
        }
        open = "instance-2"
        loop.refresh()
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
        // Instance-1's receipt waits: instance-2 is never told its lease.
        XCTAssertTrue(channel.requests.filter { $0.path == .claim }.allSatisfy {
            ($0.body?["exclude"] as? [String])?.contains("lease-1") == false
        })
        // Instance-1's own claims exclude it (once its Retry-After passed).
        let before = channel.requests.count
        clock = clock.addingTimeInterval(601)
        open = "instance-1"
        loop.refresh()
        try await eventually { self.channel.requests.dropFirst(before).contains { $0.path == .claim && $0.origin == self.one } }
        XCTAssertTrue(channel.requests.dropFirst(before).filter { $0.path == .claim && $0.origin == one }.allSatisfy {
            ($0.body?["exclude"] as? [String])?.contains("lease-1") == true
        })
        XCTAssertTrue(handler.claims.isEmpty)
    }

    func testAReceiptThatFailedGoesOutWithTheNextClaim() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: 2) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 1)
        channel.respond = { request in
            DeviceChannelResponse(status: 200, body: request.path == .claim ? ["requests": []] : ["state": "done"], retryAfter: nil)
        }
        clock = clock.addingTimeInterval(3)
        loop.refresh()
        try await eventually { (try? self.results.load())?.isEmpty == true }
    }

    /// A claim nothing here carries out is held back no longer than its lease.
    func testAnUnhandledClaimIsHeldBackNoLongerThanItsLease() async throws {
        let loop = makeLoop(handler: RecordingHandler(operations: [.healthConnect]))
        var served: [String: Any] = claimBody()
        served["lease_expires_at"] = ISO8601DateFormatter().string(from: clock.addingTimeInterval(5))
        channel.respond = { request in
            guard request.path == .claim else { return Self.ordinary(request) }
            return DeviceChannelResponse(status: 200, body: ["requests": [served]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { self.channel.requests.filter { $0.path == .claim }.count >= 2 }
        XCTAssertEqual(channel.requests.last?.body?["exclude"] as? [String], ["lease-1"])
        // Past the lease, though the hold-back's 30 s have not run.
        served = [:]
        clock = clock.addingTimeInterval(6)
        let count = channel.requests.count
        try await eventually { self.channel.requests.count > count + 1 }
        XCTAssertEqual(channel.requests.last?.body?["exclude"] as? [String], [])
    }

    func testOtherLinksCatchUpOnceWithoutLeasingNewWork() async throws {
        let loop = makeLoop()
        await loop.activated()
        let catchUp = try XCTUnwrap(channel.requests.first { $0.path == .claim && $0.origin == two })
        XCTAssertEqual(catchUp.body?["wait_seconds"] as? Int, 0)
        XCTAssertEqual(catchUp.body?["allow_create"] as? Bool, false)
        XCTAssertEqual(channel.requests.filter { $0.path == .claim && $0.origin == two }.count, 1)
        XCTAssertEqual(Set(channel.requests.filter { $0.path == .manifest }.map(\.origin)), [one, two])
    }

    func testAnExactClaimTakesOnlyTheRequestItNames() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        open = "instance-2"
        channel.respond = { request in
            // The instance answers exactly the request named.
            let named = request.body?["request_id"] as? String ?? ""
            return DeviceChannelResponse(status: 200, body: ["requests": [
                self.claimBody(id: named, instance: "instance-2", lease: "a"),
            ]], retryAfter: nil)
        }
        let taken = await loop.claimExact(requestID: "dreq_0123456789abcdef0123456789abcdef", instanceID: "instance-2")
        XCTAssertTrue(taken)
        let request = try XCTUnwrap(channel.requests.first)
        XCTAssertEqual(request.body?["request_id"] as? String, "dreq_0123456789abcdef0123456789abcdef")
        XCTAssertEqual(request.body?["wait_seconds"] as? Int, 0)
        try await eventually { !handler.claims.isEmpty }
        XCTAssertEqual(handler.claims.map(\.id), ["dreq_0123456789abcdef0123456789abcdef"])
    }

    // MARK: Refusals

    func testARefusedLinkIsDroppedAndAnOutdatedAppStops() async throws {
        let loop = makeLoop()
        // A bare refusal, or ineligible, keeps the link, unused for a while.
        for (status, body) in [(403, nil), (401, nil), (401, ["ok": false, "code": "ineligible"])] as [(Int, [String: Any]?)] {
            let before = channel.requests.count
            channel.respond = { _ in DeviceChannelResponse(status: status, body: body, retryAfter: nil) }
            clock = clock.addingTimeInterval(120)
            restartPoll(loop)
            try await eventually { self.channel.requests.count > before }
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertNotNil(links.use(accountID: "account-1", instanceID: "instance-1"), "\(status) \(String(describing: body))")
        }
        channel.respond = { _ in
            DeviceChannelResponse(status: 401, body: ["ok": false, "code": "unknown_credential"], retryAfter: nil)
        }
        clock = clock.addingTimeInterval(120)
        restartPoll(loop)
        try await eventually { self.links.use(accountID: "account-1", instanceID: "instance-1") == nil }
        XCTAssertFalse(loop.isPolling)
        XCTAssertNil(store.records.first { $0.instanceID == "instance-1" }?.current)
        XCTAssertTrue(store.revokes.isEmpty, "nothing left to withdraw")

        open = "instance-2"
        channel.respond = { _ in DeviceChannelResponse(status: 426, body: nil, retryAfter: nil) }
        loop.refresh()
        try await eventually { loop.isStopped("instance-2") }
        XCTAssertFalse(loop.isPolling)
        let count = channel.requests.count
        loop.refresh()
        XCTAssertEqual(channel.requests.count, count, "no claim until the App changes")
        await loop.activated()
        XCTAssertFalse(
            channel.requests.dropFirst(count).contains { $0.path == .claim && $0.origin == two },
            "a return to the front does not retry it either"
        )
        XCTAssertNotNil(store.records.first { $0.instanceID == "instance-2" }?.current, "426 keeps the link")
    }

    func testTransientFailuresWaitBeforeTheNextClaim() async throws {
        let loop = makeLoop()
        channel.respond = { _ in DeviceChannelResponse(status: 429, body: nil, retryAfter: 120) }
        loop.refresh()
        try await eventually { !self.channel.requests.isEmpty }
        // Past a first backoff step, far short of Retry-After.
        clock = clock.addingTimeInterval(5)
        try await Task.sleep(for: .milliseconds(1_500))
        XCTAssertEqual(channel.requests.count, 1, "Retry-After is honored")
    }

    func testABare503UsesGrowingBackoffWhileRetryAfterAnd429KeepTheirFloors() async throws {
        let loop = makeLoop(handler: .some(nil))
        let claim = try connectClaim(loop)
        let requestID = "dreq_0123456789abcdef0123456789abcdef"

        // Consecutive bare 503s grow the floor: 1, 2, 4 s.
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) }
        for (index, expected) in [1.0, 2.0, 4.0].enumerated() {
            let before = channel.requests.count
            _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
            XCTAssertEqual(channel.requests.count, before + 1)
            XCTAssertEqual(loop.failureCount(of: "instance-1"), index + 1)
            XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(expected))
            clock = clock.addingTimeInterval(expected - 0.5)
            _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
            XCTAssertEqual(channel.requests.count, before + 1, "held before \(expected) s floor")
            clock = clock.addingTimeInterval(0.5)
        }

        // A success clears the failure count and floor, so the next bare 503 starts at 1 s again.
        channel.respond = { Self.ordinary($0) }
        let beforeSuccess = channel.requests.count
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(channel.requests.count, beforeSuccess + 1)
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)
        XCTAssertNil(loop.reporter.retryFloor(for: claim))

        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: nil) }
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 1)
        XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(1))
        clock = clock.addingTimeInterval(1)

        // A non-finite Retry-After on 503 is treated as absent and continues growing backoff.
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: .infinity) }
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 2)
        XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(2))
        clock = clock.addingTimeInterval(2)

        // A 503 with Retry-After still waits for that header (30 s).
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: 30) }
        let beforeHeader503 = channel.requests.count
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(channel.requests.count, beforeHeader503 + 1)
        XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(30))
        clock = clock.addingTimeInterval(29)
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(channel.requests.count, beforeHeader503 + 1, "503 Retry-After 30 is honored")
        clock = clock.addingTimeInterval(1)

        // A bare 429 keeps its 30 s default floor.
        channel.respond = { _ in DeviceChannelResponse(status: 429, body: nil, retryAfter: nil) }
        let beforeBare429 = channel.requests.count
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(channel.requests.count, beforeBare429 + 1)
        XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(30))
        clock = clock.addingTimeInterval(29)
        _ = await loop.claimExact(requestID: requestID, instanceID: "instance-1")
        XCTAssertEqual(channel.requests.count, beforeBare429 + 1, "bare 429 waits 30 s")

        // Consent bare 503 returns .notSentYet under a 1 s floor, and a later grant resets failures.
        clock = clock.addingTimeInterval(1)
        let grant = "0123456789abcdef0123456789abcdef"
        channel.respond = { request in
            request.path == .consent
                ? DeviceChannelResponse(status: 200, body: ["grant_id": grant], retryAfter: nil)
                : Self.ordinary(request)
        }
        let grantedFirst = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(grantedFirst, .granted(grantID: grant))
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)

        channel.respond = { request in
            request.path == .consent
                ? DeviceChannelResponse(status: 503, body: nil, retryAfter: nil)
                : Self.ordinary(request)
        }
        let beforeConsent503 = channel.requests.count
        let busyConsent = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(busyConsent, .notSentYet)
        XCTAssertEqual(channel.requests.count, beforeConsent503 + 1)
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 1)
        XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(1))
        let heldConsent = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(heldConsent, .notSentYet)
        XCTAssertEqual(channel.requests.count, beforeConsent503 + 1, "consent does not tight-loop under 1 s floor")
        clock = clock.addingTimeInterval(1)
        channel.respond = { request in
            request.path == .consent
                ? DeviceChannelResponse(status: 200, body: ["grant_id": grant], retryAfter: nil)
                : Self.ordinary(request)
        }
        let grantedAfter = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(grantedAfter, .granted(grantID: grant))
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)
        XCTAssertNil(loop.reporter.retryFloor(for: claim))
    }

    // MARK: Receipts

    func testAReceiptIsKeptUntilItsInstanceHasIt() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: 1) }
        let kept = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        XCTAssertTrue(kept)
        XCTAssertEqual(try results.load().count, 1)
        let sent = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(sent.path, .result)
        XCTAssertEqual(sent.body?["id"] as? String, claim.id)
        XCTAssertEqual(sent.body?["operation"] as? String, "alarm.create")
        XCTAssertEqual(sent.body?["item_id"] as? String, claim.id)
        XCTAssertEqual(sent.body?["generation"] as? Int, 1)
        XCTAssertEqual(sent.body?["lease_token"] as? String, "lease-1")
        XCTAssertEqual((sent.body?["receipt"] as? [String: Any])?["state"] as? String, "scheduled")

        clock = clock.addingTimeInterval(5)
        channel.respond = { _ in DeviceChannelResponse(status: 200, body: ["state": "done"], retryAfter: nil) }
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty)
    }

    func testAReceiptThatCanNeverBeTakenOrWhoseLinkEndedIsDropped() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        // Uncertain answers keep it: a bodyless 202, a 200 that is no
        // result, an untyped 404/409 (not necessarily the instance's).
        for (status, body) in [
            (202, nil), (200, ["html": true]), (404, nil), (409, nil), (200, ["state": "waiting_for_device"]),
            // Only the instance's `200` is its answer: a terminal state in any other 2xx is not.
            (202, ["state": "done"]), (201, ["state": "canceled"]), (204, ["state": "done"]),
            (409, ["ok": false, "code": "temporary"]), (404, ["ok": false, "code": "receipt_conflict"]),
            // Only the typed pairs settle: not a bare 410, nor a code at another status.
            (410, nil), (410, ["ok": false, "code": "receipt_conflict"]), (409, ["ok": false, "code": "request_terminal"]),
            (410, ["code": "request_terminal"]),
        ] as [(Int, [String: Any]?)] {
            channel.respond = { _ in DeviceChannelResponse(status: status, body: body, retryAfter: nil) }
            _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
            XCTAssertEqual(try results.load().count, 1, "\(status)")
            clock = clock.addingTimeInterval(120)
        }
        // The instance's own word: settled, or refused for good.
        for (status, body) in [
            (200, ["state": "done"]), (404, ["ok": false, "code": "request_not_found"]),
            (409, ["ok": false, "code": "receipt_conflict"]),
            // Over with no receipt kept: never acceptable.
            (410, ["ok": false, "code": "request_terminal"]),
            // A late receipt for a create canceled meanwhile is taken as evidence: an ordinary accepted result.
            (200, ["state": "canceled"]),
        ] as [(Int, [String: Any])] {
            channel.respond = { _ in DeviceChannelResponse(status: status, body: body, retryAfter: nil) }
            _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
            XCTAssertTrue(try results.load().isEmpty, "\(status)")
            clock = clock.addingTimeInterval(120)
        }
        // Kept while the link waits through a lapse...
        channel.respond = { _ in throw URLError(.notConnectedToInternet) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        links.suspend()
        await loop.flushResults()
        XCTAssertEqual(try results.load().count, 1)
        // ...kept while the links cannot be read at all...
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        confirmLinks()
        store.locked = true
        await loop.flushResults()
        store.locked = false
        XCTAssertEqual(try results.load().count, 1, "an unreadable store ends no link")
        // ...dropped when the binding was enrolled anew (another epoch)...
        let reenrolled = store.records.map { record -> DeviceLinkRecord in
            var record = record
            if record.instanceID == "instance-1", let current = record.current {
                record.current = DeviceLinkCredential(
                    bearer: current.bearer, deviceID: current.deviceID, linkEpoch: testEpoch(4), shellVersion: current.shellVersion
                )
            }
            return record
        }
        let previous = store.records
        store.records = reenrolled
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        confirmLinks()
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty, "a receipt of epoch 3 never goes over epoch 4")
        store.records = previous
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 1)
        // ...and dropped once the link is ended: nothing old resumes.
        links.signedOut()
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty)
    }

    // MARK: Authority (security review of PR 2)

    func testNoClaimOrReceiptUsesALinkItsInstanceHasNotConfirmed() async throws {
        let fresh = DeviceLinkCoordinator(
            store: store, defaults: defaults, client: channel, shellVersion: "2.0 (100)",
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            }
        )
        links = fresh
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        XCTAssertNil(links.use(accountID: "account-1", instanceID: "instance-1"), "kept, not yet confirmed")
        XCTAssertNotNil(links.confirmationUse(accountID: "account-1", instanceID: "instance-1"))
        let loop = makeLoop()
        await loop.activated()
        // The manifest goes first and confirms; claims follow.
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
        let paths = channel.requests.map(\.path)
        XCTAssertEqual(paths.first, .manifest)
        XCTAssertLessThan(
            try XCTUnwrap(paths.firstIndex(of: .manifest)), try XCTUnwrap(paths.firstIndex(of: .claim))
        )
        XCTAssertNotNil(links.use(accountID: "account-1", instanceID: "instance-1"))
    }

    func testAConfirmedListHoldsEvenWhenTheKeychainCouldNotBeRead() async throws {
        store.locked = true
        links.authenticated(accountID: "account-1", instanceIDs: [])
        store.locked = false
        XCTAssertNil(links.use(accountID: "account-1", instanceID: "instance-1"), "a removed instance's bearer is not handed out")
        XCTAssertNil(links.confirmationUse(accountID: "account-1", instanceID: "instance-1"))
    }

    func testAClaimIsHandedOverOnlyIfItsAuthorityStillHolds() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        let held = channel.pause { $0.path == .claim }
        channel.respond = { request in
            let named = request.body?["request_id"] as? String ?? ""
            return DeviceChannelResponse(status: 200, body: ["requests": [self.claimBody(id: named)]], retryAfter: nil)
        }
        async let taken = loop.claimExact(requestID: "dreq_0123456789abcdef0123456789abcdef", instanceID: "instance-1")
        try await eventually { !self.channel.requests.isEmpty }
        links.suspend()
        await held.deliver()
        let result = await taken
        XCTAssertFalse(result)
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertTrue(handler.claims.isEmpty)
    }

    func testOnlyOneClaimPerAnswerIsActedOn() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        channel.respond = { request in
            guard request.path == .claim else { return Self.ordinary(request) }
            return DeviceChannelResponse(status: 200, body: ["requests": [
                self.claimBody(lease: "a"), self.claimBody(id: "dreq_ffffffffffffffffffffffffffffffff", lease: "b"),
            ]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { !self.channel.requests.isEmpty }
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertTrue(handler.claims.isEmpty)
    }

    func testALeaseWithAKeptReceiptIsNeverHandedOverAgain() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in DeviceChannelResponse(status: 503, body: nil, retryAfter: 1) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        // An instance that hands it back anyway (beyond the exclude cap, say).
        clock = clock.addingTimeInterval(5)
        channel.respond = { request in
            guard request.path == .claim else { return DeviceChannelResponse(status: 503, body: nil, retryAfter: 600) }
            return DeviceChannelResponse(status: 200, body: ["requests": [self.claimBody()]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertTrue(handler.claims.isEmpty)
    }

    func testAReceiptIsKeptWhileItsLinkIsBeingRecovered() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in throw URLError(.notConnectedToInternet) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        // An update's rotation lost its answer, and the old bearer is then
        // refused: the candidate may still be this epoch's link.
        let old = try use()
        store.records = store.records.map { record in
            var record = record
            if record.instanceID == "instance-1" {
                record.candidate = DeviceLinkCandidate(
                    bearer: "candidate", attempt: "x", sent: true, issuedAt: clock, code: String(repeating: "C", count: 43)
                )
            }
            return record
        }
        links.linkRefused(old)
        await loop.flushResults()
        XCTAssertEqual(try results.load().count, 1)
    }

    /// An accepted receipt still being worked on is sent again later, its
    /// own timing, without holding back the instance's poll.
    func testAPendingResultIsRetriedWithoutHoldingBackThePoll() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { request in
            request.path == .result
                ? DeviceChannelResponse(status: 200, body: ["state": "waiting_for_device"], retryAfter: nil)
                : Self.ordinary(request)
        }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 1, "kept until a terminal answer")
        let results = channel.requests.filter { $0.path == .result }.count
        await loop.flushResults()
        XCTAssertEqual(channel.requests.filter { $0.path == .result }.count, results, "not resent before its time")
        // The poll is not held back by it.
        loop.refresh()
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
        clock = clock.addingTimeInterval(2)
        channel.respond = { request in Self.ordinary(request) }
        await loop.flushResults()
        XCTAssertTrue(try self.results.load().isEmpty)
        XCTAssertEqual(loop.pendingResultRetries, 0)

        // A pending receipt whose link then ends leaves no retry behind.
        channel.respond = { request in
            request.path == .result
                ? DeviceChannelResponse(status: 200, body: ["state": "waiting_for_device"], retryAfter: nil)
                : Self.ordinary(request)
        }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        XCTAssertEqual(loop.pendingResultRetries, 1)
        links.signedOut()
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        await loop.flushResults()
        XCTAssertTrue(try self.results.load().isEmpty)
        XCTAssertEqual(loop.pendingResultRetries, 0)
    }

    func testAnUnreadableReceiptStoreNeitherClaimsNorSpins() async throws {
        let loop = DeviceRequestLoop(
            links: links, client: channel, route: { _ in .normal }, results: DeviceResultUnavailableStore(),
            accountID: { "account-1" }, openInstanceID: { "instance-1" }, isActive: { true },
            presentable: { _ in true }, manifestBody: { [:] },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            },
            now: { [weak self] in self?.clock ?? Date() },
            sleep: { _ in try await Task.sleep(for: .milliseconds(10)) }
        )
        loop.register(RecordingHandler())
        loop.refresh()
        // The main actor stays free: this test's own waits keep running.
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertFalse(channel.requests.contains { $0.path == .claim })
        XCTAssertTrue(loop.isPolling)
    }

    func testAColdLaunchConfirmsTheLinkOnceTheAccountIsConfirmed() async throws {
        let fresh = DeviceLinkCoordinator(
            store: store, defaults: defaults, client: channel, shellVersion: "2.0 (100)",
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            }
        )
        links = fresh
        let loop = makeLoop()
        // Activated before avibe.bot answered: nothing can go out.
        await loop.activated()
        XCTAssertTrue(channel.requests.isEmpty)
        // The answer arrives: the open instance's poll confirms, then claims.
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        loop.refresh()
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
        XCTAssertEqual(channel.requests.first?.path, .manifest)
    }

    func testAConfirmationThatFailsOnceIsTriedAgainByThePoll() async throws {
        let fresh = DeviceLinkCoordinator(
            store: store, defaults: defaults, client: channel, shellVersion: "2.0 (100)",
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            }
        )
        links = fresh
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        var failOnce = true
        channel.respond = { request in
            if request.path == .manifest, failOnce {
                failOnce = false
                return DeviceChannelResponse(status: 503, body: nil, retryAfter: 1)
            }
            return Self.ordinary(request)
        }
        let loop = makeLoop()
        loop.refresh()
        try await eventually { self.channel.requests.contains { $0.path == .manifest } }
        clock = clock.addingTimeInterval(2)
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
    }

    /// A link a redeem already confirmed whose first manifest failed: the
    /// poll sends the manifest again, after a while, before it claims.
    func testAManifestThatFailedIsSentAgainThoughTheLinkIsConfirmed() async throws {
        XCTAssertTrue(links.isCurrent(try use()), "confirmed already, as after a redeem")
        var failOnce = true
        channel.respond = { request in
            if request.path == .manifest, failOnce {
                failOnce = false
                return DeviceChannelResponse(status: 503, body: nil, retryAfter: 1)
            }
            return Self.ordinary(request)
        }
        let loop = makeLoop()
        await loop.linked(instanceID: "instance-1")
        XCTAssertEqual(channel.requests.map(\.path), [.manifest])
        clock = clock.addingTimeInterval(2)
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
        let paths = channel.requests.map(\.path)
        XCTAssertEqual(Array(paths.prefix(2)), [.manifest, .manifest], "\(paths)")
    }

    /// A 2xx manifest answer about another device is no success: the poll
    /// asks again ever more slowly, not every second.
    func testAManifestAnswerThatIsNotThisLinksBacksOffAsAFailure() async throws {
        channel.respond = { request in
            guard request.path == .manifest else { return Self.ordinary(request) }
            return DeviceChannelResponse(
                status: 200, body: ["device_channel": 1, "device_id": "dev_other", "link_epoch": testEpoch(3)], retryAfter: nil
            )
        }
        let loop = makeLoop()
        await loop.linked(instanceID: "instance-1")
        var gaps: [TimeInterval] = []
        var last = clock
        for _ in 0..<4 {
            let count = channel.requests.filter { $0.path == .manifest }.count
            // Step a second at a time until the next manifest goes out.
            var waited: TimeInterval = 0
            while channel.requests.filter({ $0.path == .manifest }).count == count, waited < 120 {
                clock = clock.addingTimeInterval(1)
                waited += 1
                try await Task.sleep(for: .milliseconds(20))
            }
            guard channel.requests.filter({ $0.path == .manifest }).count > count else {
                return XCTFail("no further manifest after \(waited) s: \(gaps)")
            }
            gaps.append(clock.timeIntervalSince(last))
            last = clock
        }
        XCTAssertFalse(channel.requests.contains { $0.path == .claim })
        XCTAssertTrue(zip(gaps, gaps.dropFirst()).allSatisfy { $0.0 <= $0.1 }, "\(gaps)")
        XCTAssertGreaterThanOrEqual(gaps.last ?? 0, 4, "\(gaps)")
    }

    /// An older manifest reply that arrives after a newer one was accepted
    /// leaves the newer one's cleared failure count alone.
    func testASupersededManifestReplyLeavesTheFailureCountAlone() async throws {
        let one = try use().bearer
        channel.respond = { request in
            request.path == .manifest && request.bearer == one
                ? DeviceChannelResponse(status: 500, body: nil, retryAfter: nil)
                : Self.ordinary(request)
        }
        let loop = makeLoop(handler: .some(nil))
        for _ in 0..<3 {
            await loop.manifestChanged()
            clock = clock.addingTimeInterval(120)
        }
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 3)
        channel.respond = { Self.ordinary($0) }
        let held = channel.pause { $0.path == .manifest && $0.bearer == one }
        let older = Task { @MainActor in await loop.manifestChanged() }
        try await eventually { self.channel.requests.filter { $0.path == .manifest && $0.bearer == one }.count == 4 }
        await loop.manifestChanged()
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, "the newer reply was accepted")
        await held.deliver()
        await older.value
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, "the older reply restores nothing")
    }

    /// A manifest sweep that took its links before a re-link does not
    /// overwrite the new link's debt: its failed manifest is sent again
    /// before it claims.
    func testAStaleSweepLeavesANewLinksManifestDebt() async throws {
        let one = try use().bearer
        let newBearer = "bearer-new-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
        var failNew = true
        channel.respond = { request in
            guard request.path == .manifest, request.bearer == newBearer else { return Self.ordinary(request) }
            if failNew {
                failNew = false
                return DeviceChannelResponse(status: 503, body: nil, retryAfter: 1)
            }
            return DeviceChannelResponse(status: 200, body: [
                "device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(5),
            ], retryAfter: nil)
        }
        let loop = makeLoop()
        let held = channel.pause { $0.path == .manifest && $0.bearer == one }
        let sweep = Task { @MainActor in await loop.manifestChanged() }
        try await eventually { self.channel.requests.contains { $0.path == .manifest && $0.bearer == one } }

        // instance-2 is linked anew meanwhile (a redeem confirms it) and its
        // first manifest fails.
        var relinked = record("instance-2", two, newBearer)
        relinked.current = DeviceLinkCredential(bearer: newBearer, deviceID: "dev_1", linkEpoch: testEpoch(5), shellVersion: "2.0 (100)")
        store.records = [store.records[0], relinked]
        let fresh = try XCTUnwrap(links.confirmationUse(accountID: "account-1", instanceID: "instance-2"))
        XCTAssertEqual(fresh.linkEpoch, testEpoch(5))
        links.confirm(fresh, epoch: testEpoch(5))
        open = "instance-2"
        await loop.linked(instanceID: "instance-2")

        await held.deliver()
        await sweep.value
        clock = clock.addingTimeInterval(2)
        try await eventually { self.channel.requests.contains { $0.path == .claim && $0.bearer == newBearer } }
        let newPaths = channel.requests.filter { $0.bearer == newBearer }.map(\.path)
        XCTAssertEqual(Array(newPaths.prefix(2)), [.manifest, .manifest], "\(newPaths)")
    }

    /// While the open instance's manifest keeps failing, another instance's
    /// receipt still goes out when it is due.
    func testAnotherInstancesReceiptIsNotHeldBackByAFailingManifest() async throws {
        var resultFails = true
        channel.respond = { request in
            if request.path == .manifest, request.bearer == (try? self.use("instance-1"))?.bearer {
                return DeviceChannelResponse(status: 503, body: nil, retryAfter: 1)
            }
            if request.path == .result, resultFails {
                return DeviceChannelResponse(status: 200, body: ["state": "waiting_for_device"], retryAfter: nil)
            }
            return Self.ordinary(request)
        }
        let loop = makeLoop()
        let other = try XCTUnwrap(DeviceRequestClaim.parse(
            claimBody(instance: "instance-2", lease: "lease-2"), link: try use("instance-2")
        ))
        _ = await DeviceRequestReporterProbe.settle(loop, other, ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 1, "kept, retried later")
        resultFails = false
        await loop.linked(instanceID: "instance-1")
        for _ in 0..<10 where !(try results.load().isEmpty) {
            clock = clock.addingTimeInterval(2)
            try await Task.sleep(for: .milliseconds(50))
        }
        XCTAssertTrue(try results.load().isEmpty, "instance-2's receipt went out: \(channel.requests.map { "\($0.path)" })")
        XCTAssertFalse(channel.requests.contains { $0.path == .claim && $0.bearer == (try? self.use())?.bearer })
    }

    /// Health's days go over the account's link with its bearer. Health's
    /// own refusal (`409 grant_retired`) comes back untouched and holds
    /// nothing back; the link's floor (503) holds the next upload until it
    /// passes; a signed-out account sends nothing.
    /// With the tunnel forbidden and no direct path (the route unavailable),
    /// nothing is sent: the poll and a Health upload wait without escalating
    /// a network failure backoff, and
    /// nothing goes out another way.
    func testAnUnavailableRouteSendsNothingAndWaits() async throws {
        route = .unavailable
        var routeChecks = 0
        onRoute = { routeChecks += 1 }
        let loop = makeLoop()
        loop.refresh()
        let body: [String: Any] = ["device_seq": 1]
        let upload = await loop.healthDays(link: try use(), body: body)
        XCTAssertNil(upload)
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertTrue(channel.requests.isEmpty, "\(channel.requests.map(\.path))")
        XCTAssertTrue(loop.isPolling, "it waits")
        // Several waits for local route preparation must not accumulate the
        // exponential delay reserved for failed network exchanges.
        for _ in 0..<4 {
            let previousChecks = routeChecks
            clock = clock.addingTimeInterval(1)
            try await eventually { routeChecks > previousChecks }
        }
        route = .normal
        clock = clock.addingTimeInterval(1)
        try await eventually { self.channel.requests.contains { $0.path == .claim } }
    }

    /// A manifest goes only with the App in front, checked as it is sent;
    /// `refreshedHealth` answers only for its own accepted reply.
    func testManifestsGoOnlyInFrontAndAnswerForThemselves() async throws {
        let loop = makeLoop(handler: .some(nil))
        active = false
        await loop.manifestChanged()
        let none = await loop.refreshedHealth(accountID: "account-1", instanceID: "instance-1")
        XCTAssertNil(none)
        XCTAssertTrue(channel.requests.isEmpty)
        active = true
        let fresh = await loop.refreshedHealth(accountID: "account-1", instanceID: "instance-1")
        XCTAssertEqual(fresh?.link.bearer, try use().bearer)
        // A reply about another device is no answer, whatever was cached.
        channel.respond = { request in
            request.path == .manifest
                ? DeviceChannelResponse(status: 200, body: ["device_channel": 1, "device_id": "dev_other", "link_epoch": testEpoch(3)], retryAfter: nil)
                : Self.ordinary(request)
        }
        let stale = await loop.refreshedHealth(accountID: "account-1", instanceID: "instance-1")
        XCTAssertNil(stale)
    }

    func testHealthDaysGoOverTheLinkUnderItsFloors() async throws {
        let loop = makeLoop(handler: .some(nil))
        var next = DeviceChannelResponse(status: 409, body: ["ok": false, "code": "grant_retired"], retryAfter: nil)
        channel.respond = { request in request.path == .healthDays ? next : Self.ordinary(request) }
        let body: [String: Any] = ["device_seq": 3, "grant_id": String(repeating: "a", count: 32)]
        let refused = await loop.healthDays(link: try use(), body: body)
        XCTAssertEqual(refused?.status, 409)
        let sent = try XCTUnwrap(channel.requests.last)
        XCTAssertEqual(sent.path, .healthDays)
        XCTAssertEqual(sent.method, "PUT")
        XCTAssertEqual(sent.bearer, try use().bearer)
        XCTAssertEqual(sent.body?["device_seq"] as? Int, 3)

        next = DeviceChannelResponse(status: 503, body: nil, retryAfter: 30)
        let busy = await loop.healthDays(link: try use(), body: body)
        XCTAssertEqual(busy?.status, 503, "a 409 raised no floor")
        let count = channel.requests.count
        next = DeviceChannelResponse(status: 200, body: ["accepted_seq": 3], retryAfter: nil)
        let held = await loop.healthDays(link: try use(), body: body)
        XCTAssertNil(held)
        XCTAssertEqual(channel.requests.count, count, "held by the floor")
        clock = clock.addingTimeInterval(31)
        let accepted = await loop.healthDays(link: try use(), body: body)
        XCTAssertEqual(accepted?.body?["accepted_seq"] as? Int, 3)

        // Only the exact link it was given: once replaced, nothing goes.
        let captured = try use()
        store.records = [record("instance-1", one, "bearer-new-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"), store.records[1]]
        let count2 = channel.requests.count
        let replaced = await loop.healthDays(link: captured, body: body)
        XCTAssertNil(replaced)
        XCTAssertEqual(channel.requests.count, count2)

        account = nil
        let signedOut = await loop.healthDays(link: captured, body: body)
        XCTAssertNil(signedOut)
    }

    func testAReceiptOfASignedOutLinkIsRetiredAfterItsWithdrawal() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in throw URLError(.notConnectedToInternet) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        channel.respond = { _ in DeviceChannelResponse(status: 204, body: nil, retryAfter: nil) }
        links.signedOut()
        await links.withdrawPending()
        XCTAssertFalse(links.hasPendingWithdrawal)
        // The same account back before any new link.
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty, "its epoch is known to be over")
    }

    func testADroppedInstanceStaysDetachedThroughALockedKeychainAndARelisting() async throws {
        store.locked = true
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-2"])
        store.locked = false
        // Listed again before the links could be read: still detached.
        links.authenticated(accountID: "account-1", instanceIDs: ["instance-1", "instance-2"])
        XCTAssertNil(links.use(accountID: "account-1", instanceID: "instance-1"))
        XCTAssertNil(links.confirmationUse(accountID: "account-1", instanceID: "instance-1"))
        XCTAssertNil(store.records.first { $0.instanceID == "instance-1" }, "retired at the first read")
    }

    func testANoStoreSettlesNothing() async throws {
        results = nil
        let loop = DeviceRequestLoop(
            links: links, client: channel, route: { _ in .normal }, results: DeviceResultUnavailableStore(),
            accountID: { "account-1" }, openInstanceID: { "instance-1" }, isActive: { true },
            presentable: { _ in true }, manifestBody: { [:] },
            listedOrigin: { [weak self] accountID, instanceID in
                self?.resolveListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
            }
        )
        loop.register(RecordingHandler())
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        let kept = await loop.reporter.settle(claim, receipt: ["state": "scheduled"])
        XCTAssertFalse(kept, "a receipt that is not on disk is not reported kept")
        results = DeviceResultMemoryStore()
    }

    func testAnExactClaimWaitsForTheRetryFloorAndAnOlderSuccessKeepsANewerFloor() async throws {
        let loop = makeLoop()
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: try use()))
        channel.respond = { _ in DeviceChannelResponse(status: 429, body: nil, retryAfter: 600) }
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        let count = channel.requests.count
        let taken = await loop.claimExact(requestID: "dreq_0123456789abcdef0123456789abcdef", instanceID: "instance-1")
        XCTAssertFalse(taken)
        XCTAssertEqual(channel.requests.count, count, "nothing goes out before the floor")

        // An older poll's success arrives after a newer 429: the floor stays.
        clock = clock.addingTimeInterval(601)
        let held = channel.pause { $0.path == .claim }
        channel.respond = { request in Self.ordinary(request) }
        loop.refresh()
        try await eventually { self.channel.requests.count > count }
        channel.respond = { _ in DeviceChannelResponse(status: 429, body: nil, retryAfter: 900) }
        await loop.flushResults()
        channel.respond = { request in Self.ordinary(request) }
        await held.deliver()
        let before = channel.requests.count
        _ = await loop.claimExact(requestID: "dreq_0123456789abcdef0123456789abcdef", instanceID: "instance-1")
        XCTAssertEqual(channel.requests.count, before, "the newer floor holds")
    }

    func testAStopStaysWithItsCredential() async throws {
        let loop = makeLoop()
        channel.respond = { _ in DeviceChannelResponse(status: 426, body: nil, retryAfter: nil) }
        loop.refresh()
        try await eventually { loop.isStopped("instance-1") }
        // An ordinary reopen confirms the same link: still stopped.
        channel.respond = { request in Self.ordinary(request) }
        await loop.linked(instanceID: "instance-1")
        XCTAssertTrue(loop.isStopped("instance-1"))
        // A new link (another credential) claims again.
        store.records = store.records.map { record in
            var record = record
            if record.instanceID == "instance-1" {
                record.current = DeviceLinkCredential(bearer: "renewed-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", deviceID: "dev_1", linkEpoch: testEpoch(3), shellVersion: "2.0 (100)")
            }
            return record
        }
        await loop.linked(instanceID: "instance-1")
        XCTAssertFalse(loop.isStopped("instance-1"))
    }

    func testAManifestReplyCountsOnlyForItsOwnLinkAndOrder() async throws {
        let loop = makeLoop()
        // Another epoch's answer is not this link's.
        channel.respond = { request in
            guard request.path == .manifest else { return Self.ordinary(request) }
            return DeviceChannelResponse(status: 200, body: [
                "device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(23), "grant_id": "0123456789abcdef0123456789abcdef",
            ], retryAfter: nil)
        }
        await loop.manifestChanged()
        XCTAssertNil(loop.health(accountID: "account-1", instanceID: "instance-1"))
        // Two manifests out of order: the older reply does not overwrite.
        var grant = "22222222222222222222222222222222"
        let held = channel.pause { $0.path == .manifest && $0.origin == self.one }
        channel.respond = { request in
            guard request.path == .manifest else { return Self.ordinary(request) }
            return DeviceChannelResponse(status: 200, body: [
                "device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(3), "grant_id": grant,
            ], retryAfter: nil)
        }
        let before = channel.requests.count
        async let first: Void = loop.manifestChanged()
        try await eventually { self.channel.requests.count > before }
        // A newer manifest for instance-1 goes out and is answered first.
        await loop.manifestChanged()
        XCTAssertEqual(loop.health(accountID: "account-1", instanceID: "instance-1")?.grantID, grant)
        grant = "11111111111111111111111111111111"
        await held.deliver()
        await first
        XCTAssertEqual(
            loop.health(accountID: "account-1", instanceID: "instance-1")?.grantID, "22222222222222222222222222222222",
            "the older answer arrives late and changes nothing"
        )
        // The projection goes with its link: none once the link ends.
        links.signedOut()
        XCTAssertNil(loop.health(accountID: "account-1", instanceID: "instance-1"))
    }

    // MARK: Manifest

    func testTheManifestOffersOnlyWhatAHandlerCarriesOut() async throws {
        let loop = makeLoop(handler: RecordingHandler(operations: [.healthConnect, .healthRefresh]))
        XCTAssertEqual(loop.currentManifest()["capabilities"] as? [String: String], ["health": "available"])
        loop.register(RecordingHandler(operations: [.alarmCreate, .alarmCancel]))
        XCTAssertEqual(
            loop.currentManifest()["capabilities"] as? [String: String], ["alarm": "authorized", "health": "available"]
        )
        loop.register(RecordingHandler(operations: [.reminderCreate, .reminderCancel]))
        XCTAssertEqual(
            loop.currentManifest()["capabilities"] as? [String: String],
            ["alarm": "authorized", "reminder": "denied", "health": "available"]
        )
    }

    func testTheManifestReplyGivesHealthItsGrantAndFrontier() async throws {
        let loop = makeLoop()
        var told: [String] = []
        loop.onManifest = { told.append($0) }
        channel.respond = { request in
            guard request.path == .manifest else {
                return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
            }
            let grant = request.origin == self.one ? "0123456789abcdef0123456789abcdef" : "NOT-HEX"
            return DeviceChannelResponse(status: 200, body: [
                "device_channel": 1, "device_id": "dev_1", "link_epoch": testEpoch(3), "accepted_at": "2026-11-29T10:00:00Z",
                "grant_id": grant, "history": ["oldest": "2025-01-01"],
            ], retryAfter: nil)
        }
        await loop.activated()
        XCTAssertEqual(loop.health(accountID: "account-1", instanceID: "instance-1")?.grantID, "0123456789abcdef0123456789abcdef")
        XCTAssertNil(loop.health(accountID: "account-1", instanceID: "instance-2")?.grantID, "only a 128-bit lowercase hex id")
        XCTAssertEqual(loop.health(accountID: "account-1", instanceID: "instance-1")?.history?["oldest"] as? String, "2025-01-01")
        XCTAssertEqual(Set(told), ["instance-1", "instance-2"])
    }

    // MARK: Health consent

    private func connectClaim(_ loop: DeviceRequestLoop, lease: String = "lease-c") throws -> DeviceRequestClaim {
        try XCTUnwrap(DeviceRequestClaim.parse(
            claimBody(id: "dreq_0123456789abcdef0123456789abcdef", operation: "health.connect", lease: lease),
            link: try use()
        ))
    }

    func testAConsentGoesOverTheClaimsLinkWithExactlyItsFourFields() async throws {
        let loop = makeLoop()
        let grant = "0123456789abcdef0123456789abcdef"
        channel.respond = { request in
            request.path == .consent
                ? DeviceChannelResponse(status: 200, body: ["grant_id": grant], retryAfter: nil) : Self.ordinary(request)
        }
        let claim = try connectClaim(loop)
        let outcome = await loop.reporter.consent(claim, metrics: ["steps", "sleep"], approval: "approval-1", notAfter: .distantFuture)
        XCTAssertEqual(outcome, .granted(grantID: grant))
        let sent = try XCTUnwrap(channel.requests.first { $0.path == .consent })
        XCTAssertEqual(sent.origin, one)
        XCTAssertEqual(sent.bearer, bearerOne)
        XCTAssertEqual(sent.method, "POST")
        XCTAssertEqual(Set((sent.body ?? [:]).keys), ["id", "lease_token", "metrics", "approval"])
        XCTAssertEqual(sent.body?["id"] as? String, claim.id)
        XCTAssertEqual(sent.body?["lease_token"] as? String, "lease-c")
        XCTAssertEqual(sent.body?["metrics"] as? [String], ["steps", "sleep"])
        XCTAssertEqual(sent.body?["approval"] as? String, "approval-1")
    }

    func testAConsentIsOnlyForAHealthConnectOnItsOwnCurrentLink() async throws {
        let loop = makeLoop()
        let refresh = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(operation: "health.refresh"), link: try use()))
        let none = await loop.reporter.consent(refresh, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(none, .notSent)
        // Another account, or a link replaced meanwhile: nothing is sent.
        let claim = try connectClaim(loop)
        account = "account-2"
        let other = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(other, .notSent)
        account = "account-1"
        links.signedOut()
        let ended = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(ended, .notSent)
        XCTAssertTrue(channel.requests.filter { $0.path == .consent }.isEmpty)
    }

    func testAConsentAnswerIsToldApart() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        func answer(_ status: Int, _ body: [String: Any]?) async -> DeviceConsentOutcome {
            channel.respond = { request in
                request.path == .consent ? DeviceChannelResponse(status: status, body: body, retryAfter: nil) : Self.ordinary(request)
            }
            clock = clock.addingTimeInterval(7_200)
            return await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        }
        let typed: (String) -> [String: Any] = { ["ok": false, "code": $0] }
        let changed = await answer(409, typed("source_changed"))
        XCTAssertEqual(changed, .sourceChanged)
        // `link_changed` is a redeem answer; at consent it is any other refusal.
        let linkChanged = await answer(409, typed("link_changed"))
        XCTAssertEqual(linkChanged, .refused)
        let other = await answer(409, typed("request_terminal"))
        XCTAssertEqual(other, .refused)
        let gone = await answer(404, typed("request_not_found"))
        XCTAssertEqual(gone, .refused)
        // A bare 409 (not the instance's typed word) decides nothing.
        let bare = await answer(409, nil)
        XCTAssertEqual(bare, .unavailable)
        // Nor is a code outside the typed envelope.
        let untyped = await answer(409, ["code": "source_changed"])
        XCTAssertEqual(untyped, .unavailable)
        // A grant that is not 128-bit hex is no answer.
        let bad = await answer(200, ["grant_id": "NOT-HEX"])
        XCTAssertEqual(bad, .unavailable)
        let none = await answer(200, [:])
        XCTAssertEqual(none, .unavailable)
        // A retry floor consumed nothing, and the same consent may be sent again.
        let busy = await answer(503, typed("proof_unavailable"))
        XCTAssertEqual(busy, .notSentYet)
        let throttled = await answer(429, typed("throttled"))
        XCTAssertEqual(throttled, .notSentYet)
        // A link-level refusal consumed nothing either, and is final.
        for status in [401, 403] {
            let refused = await answer(status, nil)
            XCTAssertEqual(refused, .notSent, "\(status)")
        }
        // Any other failure after a send may have consumed it.
        let broken = await answer(500, nil)
        XCTAssertEqual(broken, .unavailable)
    }

    /// A consent sent again after a lost reply, or after a retry floor, is the
    /// same request byte for byte: the same id, lease token, metrics and
    /// approval, and nothing else.
    func testAConsentSentAgainIsIdenticalAndBothAnswersAreTold() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        let grant = "0123456789abcdef0123456789abcdef"
        var lost = true
        channel.respond = { request in
            guard request.path == .consent else { return Self.ordinary(request) }
            if lost { throw URLError(.timedOut) }
            return DeviceChannelResponse(status: 200, body: ["grant_id": grant], retryAfter: nil)
        }
        let first = await loop.reporter.consent(claim, metrics: ["steps", "sleep"], approval: "approval-1", notAfter: .distantFuture)
        XCTAssertEqual(first, .unavailable)
        // The loop's own back-off floor is waited out by the caller.
        let floor = try XCTUnwrap(loop.reporter.retryFloor(for: claim))
        let held = await loop.reporter.consent(claim, metrics: ["steps", "sleep"], approval: "approval-1", notAfter: .distantFuture)
        XCTAssertEqual(held, .notSentYet)
        clock = floor.addingTimeInterval(1)
        lost = false
        let second = await loop.reporter.consent(claim, metrics: ["steps", "sleep"], approval: "approval-1", notAfter: .distantFuture)
        XCTAssertEqual(second, .granted(grantID: grant))
        let sent = channel.requests.filter { $0.path == .consent }
        XCTAssertEqual(sent.count, 2, "the held attempt sent nothing")
        XCTAssertEqual(sent[0].origin, sent[1].origin)
        XCTAssertEqual(sent[0].bearer, sent[1].bearer)
        XCTAssertTrue(NSDictionary(dictionary: try XCTUnwrap(sent[0].body)).isEqual(to: try XCTUnwrap(sent[1].body)))
    }

    /// The route is looked at once before sending and once more by the
    /// exchange: a route that goes away between the two is still "not sent
    /// for now", not a final refusal.
    func testARouteLostAtTheFinalAdmissionIsNotSentYet() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        let before = channel.requests.count
        routeAnswersLeft = 1
        let outcome = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(outcome, .notSentYet)
        XCTAssertEqual(channel.requests.count, before, "nothing went out")
    }

    /// Equal content is the same bytes on the wire, whatever the order the
    /// dictionary was built in: a consent sent again is identical, not only equal.
    func testTheSameBodyIsTheSameBytes() throws {
        var seen: Set<Data> = []
        for round in 0..<64 {
            var body: [String: Any] = [:]
            let pairs: [(String, Any)] = [
                ("id", "dreq_0123456789abcdef0123456789abcdef"), ("lease_token", "lease-c"),
                ("metrics", ["steps", "sleep"]), ("approval", "approval-1"),
            ]
            for (key, value) in (round % 2 == 0 ? pairs : pairs.reversed()) { body[key] = value }
            seen.insert(try DeviceChannelClient.encode(body))
        }
        XCTAssertEqual(seen.count, 1)
    }

    func testAConsentAnswerThatRefusesTheLinkIsTheLoopsToHandle() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        channel.respond = { request in
            request.path == .consent
                ? DeviceChannelResponse(status: 426, body: ["ok": false, "code": "contract_unsupported"], retryAfter: nil)
                : Self.ordinary(request)
        }
        let outcome = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(outcome, .notSent)
        XCTAssertTrue(loop.isStopped("instance-1"))
    }

    func testAConsentUnderAFloorIsNotSentAndALostReplyIsUncertain() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        channel.respond = { request in
            request.path == .consent
                ? DeviceChannelResponse(status: 429, body: ["ok": false, "code": "throttled"], retryAfter: 600)
                : Self.ordinary(request)
        }
        let first = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(first, .notSentYet)
        XCTAssertEqual(loop.reporter.retryFloor(for: claim), clock.addingTimeInterval(600))
        let before = channel.requests.filter { $0.path == .consent }.count
        let held = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(held, .notSentYet, "under the instance's floor nothing goes out")
        XCTAssertEqual(channel.requests.filter { $0.path == .consent }.count, before)
        // A reply that never came back after a send: the instance may have it.
        clock = clock.addingTimeInterval(7_200)
        channel.respond = { request in
            if request.path == .consent { throw URLError(.timedOut) }
            return Self.ordinary(request)
        }
        let lost = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(lost, .unavailable)
    }

    /// The claim's lease (60 s on the instance) is no bound for a consent: past
    /// it and before the request's deadline, it is sent.
    func testAConsentPastTheLeaseButBeforeTheDeadlineIsSent() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        let grant = "0123456789abcdef0123456789abcdef"
        channel.respond = { request in
            request.path == .consent ? DeviceChannelResponse(status: 200, body: ["grant_id": grant], retryAfter: nil) : Self.ordinary(request)
        }
        // The lease ended at 08:00, the request ends at 10:00 (claimBody).
        clock = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-11-30T09:00:00Z"))
        XCTAssertTrue(claim.leaseExpiresAt < clock && clock < claim.deadlineAt)
        // What the handler passes: the proof's 120 s (before the deadline), not the lease.
        let notAfter = clock.addingTimeInterval(120)
        let outcome = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: notAfter)
        XCTAssertEqual(outcome, .granted(grantID: grant))
        // The deadline still ends it.
        clock = claim.deadlineAt.addingTimeInterval(1)
        let late = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: claim.deadlineAt)
        XCTAssertEqual(late, .notSent)
    }

    /// The instance redelivers an unchanged offer under the same lease token
    /// and display_id, its `lease_expires_at` possibly already past: that
    /// neither prevents the decision from being shown nor opens a second one
    /// while it is on screen.
    func testARedeliveredClaimWithAPastLeaseIsShownOnceAndNotAgainWhileOnScreen() async throws {
        let handler = RecordingHandler()
        handler.holds = true
        let loop = makeLoop(handler: handler)
        // After the lease (08:00), before the request's deadline (10:00).
        clock = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-11-30T09:00:00Z"))
        channel.respond = { request in
            guard request.path == .claim else { return Self.ordinary(request) }
            // Always the same decision, whatever is excluded: a redelivery.
            return DeviceChannelResponse(status: 200, body: ["requests": [
                self.claimBody(id: "dreq_0123456789abcdef0123456789abcdef", operation: "health.connect", lease: "lease-same"),
            ]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { handler.claims.count == 1 }
        XCTAssertEqual(handler.claims[0].displayID, Self.displayID)
        XCTAssertLessThan(handler.claims[0].leaseExpiresAt, clock, "the lease is already past")
        // More claims come (the poll goes on) and bring the same decision: not shown again.
        let before = channel.requests.filter { $0.path == .claim }.count
        try await eventually { self.channel.requests.filter { $0.path == .claim }.count >= before + 2 }
        XCTAssertEqual(handler.claims.count, 1, "one sheet for one decision")
        let exclude = channel.requests.last { $0.path == .claim }?.body?["exclude"] as? [String] ?? []
        XCTAssertTrue(exclude.contains("lease-same"), "it is excluded while it is on screen")
        handler.release()
    }

    /// A decision handed back without an answer is left out for a while even
    /// when its lease is already past, so a redelivery cannot bring it back at once.
    func testAHandedBackLeaseThatIsAlreadyPastIsStillLeftOutForAWhile() async throws {
        let handler = RecordingHandler()
        let loop = makeLoop(handler: handler)
        clock = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-11-30T09:00:00Z"))
        channel.respond = { request in
            guard request.path == .claim else { return Self.ordinary(request) }
            // The instance honors the exclusion; the same token and expiry otherwise.
            let excluded = request.body?["exclude"] as? [String] ?? []
            return DeviceChannelResponse(status: 200, body: ["requests": excluded.contains("lease-same") ? [] : [
                self.claimBody(id: "dreq_0123456789abcdef0123456789abcdef", operation: "health.connect", lease: "lease-same"),
            ]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { handler.finished == 1 }
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(handler.claims.count, 1, "not claimed again at once")
        clock = clock.addingTimeInterval(DeviceRequestLoop.heldBackSeconds + 1)
        try await eventually { handler.claims.count == 2 }
    }

    func testAConsentIsNotSentWithoutARouteOrAfterItsDeadline() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        let before = channel.requests.count
        let late = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: clock.addingTimeInterval(-1))
        XCTAssertEqual(late, .notSent, "the proof, the lease or the request already ended")
        route = .unavailable
        let none = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(none, .notSentYet, "no route: nothing went out, and it may be sent again")
        XCTAssertEqual(channel.requests.count, before)
        route = .normal
        XCTAssertTrue(loop.reporter.isOpen(claim))
        account = "account-2"
        XCTAssertFalse(loop.reporter.isOpen(claim))
    }

    func testAReplyAboutALinkThatChangedMeanwhileIsNotApplied() async throws {
        let loop = makeLoop()
        let claim = try connectClaim(loop)
        let grant = "0123456789abcdef0123456789abcdef"
        channel.respond = { request in
            if request.path == .consent {
                self.links.signedOut()
                return DeviceChannelResponse(status: 200, body: ["grant_id": grant], retryAfter: nil)
            }
            return Self.ordinary(request)
        }
        let outcome = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(outcome, .unavailable)
    }

    func testAnOvertakenDecisionIsClaimedAgainAsNewNeverHeldBack() async throws {
        var handled: [String] = []
        var displays: [String?] = []
        let handler = ClosureHandler(operations: [.healthConnect]) { claim, reporter in
            handled.append(claim.leaseToken)
            displays.append(claim.displayID)
            if handled.count == 1 { reporter.claimAgain(claim) }
        }
        let loop = makeLoop(handler: nil)
        loop.register(handler)
        var served = 0
        channel.respond = { request in
            guard request.path == .claim else { return Self.ordinary(request) }
            // The held poll gets the request once; the exact claim gets it
            // again with a fresh lease and display; nothing else.
            let exact = request.body?["request_id"] != nil
            guard (served == 0 && !exact) || (served == 1 && exact) else {
                return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
            }
            served += 1
            var body = self.claimBody(
                id: "dreq_0123456789abcdef0123456789abcdef", operation: "health.connect", lease: "lease-\(served)"
            )
            body["display_id"] = served == 1 ? Self.displayID : "00000000000000000000000000000001"
            return DeviceChannelResponse(status: 200, body: ["requests": [body]], retryAfter: nil)
        }
        loop.refresh()
        try await eventually { handled.count == 2 }
        XCTAssertEqual(handled, ["lease-1", "lease-2"])
        XCTAssertEqual(displays, [Self.displayID, "00000000000000000000000000000001"], "the second handling saw the new decision")
        let exact = try XCTUnwrap(channel.requests.first { $0.path == .claim && $0.body?["request_id"] != nil })
        XCTAssertEqual(exact.body?["request_id"] as? String, "dreq_0123456789abcdef0123456789abcdef")
        XCTAssertEqual(exact.body?["wait_seconds"] as? Int, 0)
        XCTAssertFalse((exact.body?["exclude"] as? [String] ?? []).contains("lease-1"), "the handed-back lease is not excluded")
        XCTAssertTrue((try? results.load())?.isEmpty ?? false, "nothing was settled")
    }

    // MARK: Listed-origin credential guard

    func testSameOriginEnforcesSchemeHostPortTrailingSlashUserinfoAndIDN() {
        let cases: [(String, String, Bool, String)] = [
            ("https://example.com", "HTTPS://EXAMPLE.COM", true, "scheme and host case"),
            ("https://example.com:443", "https://example.com", true, "default https port"),
            ("http://127.0.0.1:80", "http://127.0.0.1", true, "default http port"),
            ("https://example.com:8443", "https://example.com", false, "non-default port"),
            ("https://example.com:0", "https://example.com", false, "zero port rejected"),
            ("https://example.com:65536", "https://example.com:65536", false, "port > 65535 rejected"),
            ("https://example.com/", "https://example.com", true, "trailing slash"),
            ("https://example.com/path", "https://example.com", false, "non-root path rejected"),
            ("https://user@example.com", "https://example.com", false, "user rejected"),
            ("https://user:pass@example.com", "https://example.com", false, "user:pass rejected"),
            ("https://@example.com", "https://example.com", false, "empty userinfo rejected"),
            ("https://example.com?q=1", "https://example.com", false, "query rejected"),
            ("https://example.com#frag", "https://example.com", false, "fragment rejected"),
            ("https://bücher.example", "https://xn--bcher-kva.example", true, "IDN punycode equivalence"),
            ("https://BÜCHER.example:443/", "https://XN--BCHER-KVA.EXAMPLE", true, "IDN + case + default port + slash"),
            ("https://bücher.example", "https://other.example", false, "different IDN host"),
            ("http://example.com", "https://example.com", false, "scheme mismatch"),
            ("ftp://example.com", "ftp://example.com", false, "non-http(s) scheme rejected"),
        ]
        for (lhs, rhs, expected, label) in cases {
            XCTAssertEqual(DeviceRequestLoop.sameOrigin(lhs, rhs), expected, label)
            XCTAssertEqual(DeviceRequestLoop.sameOrigin(rhs, lhs), expected, "\(label) (symmetric)")
        }
    }

    func testCredentialsGoOnlyToConfirmedListedOriginAndWaitWhileUnconfirmed() async throws {
        // 1. Table-driven: matching (including normalized), differing, absent, unconfirmed.
        enum Mode: String { case matchingNormalized, differing, absent, unconfirmed }
        let matrix: [(Mode, [String: [String: String]]?, Bool, Bool)] = [
            (.matchingNormalized, ["account-1": ["instance-1": "HTTPS://INSTANCE-ONE.EXAMPLE:443/", "instance-2": two]], true, false),
            (.differing, ["account-1": ["instance-1": "https://renamed-one.example", "instance-2": two]], false, true),
            (.absent, ["account-1": ["instance-2": two]], false, true),
            (.unconfirmed, nil, false, false),
        ]
        for (mode, listed, shouldSend, expectAddressChanged) in matrix {
            channel = FakeDeviceChannel()
            channel.latency = .milliseconds(5)
            channel.respond = { request in
                if request.path == .consent {
                    return DeviceChannelResponse(status: 200, body: ["grant_id": Self.displayID], retryAfter: nil)
                }
                return Self.ordinary(request)
            }
            results = DeviceResultMemoryStore()
            listedOrigins = listed
            let loop = makeLoop()
            let link = try use("instance-1")
            let healthClaim = try XCTUnwrap(DeviceRequestClaim.parse(
                claimBody(operation: "health.connect"), link: link
            ))

            await loop.activated()
            let consentOutcome = await loop.reporter.consent(
                healthClaim, metrics: ["steps"], approval: "signed", notAfter: .distantFuture
            )
            let healthResponse = await loop.healthDays(link: link, body: ["grant_id": Self.displayID])

            let requestsToOne = channel.requests.filter { $0.origin == one }
            if shouldSend {
                XCTAssertFalse(requestsToOne.isEmpty, mode.rawValue)
                XCTAssertTrue(requestsToOne.contains { $0.path == .manifest }, mode.rawValue)
                XCTAssertEqual(consentOutcome, .granted(grantID: Self.displayID), mode.rawValue)
                XCTAssertNotNil(healthResponse, mode.rawValue)
                XCTAssertFalse(loop.isStopped("instance-1"), mode.rawValue)
            } else {
                XCTAssertTrue(requestsToOne.isEmpty, "\(mode.rawValue): no credential may leave the phone")
                XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, "\(mode.rawValue): must not back off")
                XCTAssertFalse(loop.isPolling, "\(mode.rawValue): must not poll")
                XCTAssertEqual(loop.isStopped("instance-1"), expectAddressChanged, mode.rawValue)
                XCTAssertNil(healthResponse, mode.rawValue)
                XCTAssertEqual(consentOutcome, expectAddressChanged ? .notSent : .notSentYet, mode.rawValue)
            }
            active = false
            loop.refresh()
            active = true
        }

        // 2. Cold-start unconfirmed waits, then sends manifests, poll, and pending
        // receipts once avibe.bot confirms the list (no stall).
        channel = FakeDeviceChannel()
        channel.latency = .milliseconds(5)
        channel.respond = { request in Self.ordinary(request) }
        results = DeviceResultMemoryStore()
        listedOrigins = nil
        let loop = makeLoop()
        let link = try use("instance-1")
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(claimBody(), link: link))
        _ = await DeviceRequestReporterProbe.settle(loop, claim, ["state": "scheduled"])
        await loop.activated()
        XCTAssertTrue(channel.requests.isEmpty, "cached/unconfirmed list sends nothing")
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)
        let queuedReceipts = try results.load()
        XCTAssertEqual(queuedReceipts.count, 1, "pending receipt stays queued")

        // avibe.bot confirms the list: pending manifest, poll, and receipt go out.
        listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
        await loop.listConfirmed()
        try await eventually {
            self.channel.requests.contains { $0.path == .manifest && $0.origin == self.one }
                && self.channel.requests.contains { $0.path == .claim && $0.origin == self.one }
                && self.channel.requests.contains { $0.path == .result && $0.origin == self.one }
                && ((try? self.results.load())?.isEmpty == true)
        }
        let flushedReceipts = try results.load()
        XCTAssertTrue(flushedReceipts.isEmpty, "queued receipt flushed once confirmed")

        // 3. Address-changed link stays unused until the confirmed list agrees again.
        listedOrigins = ["account-1": ["instance-1": "https://moved-elsewhere.example", "instance-2": two]]
        let beforeMismatch = channel.requests.filter { $0.origin == one }.count
        await loop.activated()
        XCTAssertTrue(loop.isStopped("instance-1"))
        XCTAssertEqual(channel.requests.filter { $0.origin == one }.count, beforeMismatch)
        XCTAssertEqual(loop.failureCount(of: "instance-1"), 0)

        listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
        await loop.listConfirmed()
        XCTAssertFalse(loop.isStopped("instance-1"))
        XCTAssertGreaterThan(channel.requests.filter { $0.origin == one }.count, beforeMismatch)
        active = false
        loop.refresh()
    }

    func testUntypedRefusalOrAnswerFromUnlistedAddressEndsResendingWithoutBackoff() async throws {
        enum ReplyKind: String { case untyped401, untyped410, bare403, server503, stale200, networkError }
        let cases: [(ReplyKind, [String: [String: String]])] = [
            (.untyped401, ["account-1": ["instance-1": "https://renamed-one.example"]]),
            (.untyped410, ["account-1": ["instance-1": "https://renamed-one.example"]]),
            (.bare403, ["account-1": ["instance-2": two]]),
            (.server503, ["account-1": ["instance-2": two]]),
            (.stale200, ["account-1": ["instance-1": "https://renamed-one.example"]]),
            (.networkError, ["account-1": ["instance-1": "https://renamed-one.example"]]),
        ]
        for (kind, flippedList) in cases {
            channel = FakeDeviceChannel()
            channel.latency = .milliseconds(5)
            listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
            let loop = makeLoop()
            let held = channel.pause { $0.path == .claim && $0.origin == self.one }
            channel.respond = { _ in
                switch kind {
                case .untyped401: return DeviceChannelResponse(status: 401, body: nil, retryAfter: nil)
                case .untyped410: return DeviceChannelResponse(status: 410, body: nil, retryAfter: nil)
                case .bare403: return DeviceChannelResponse(status: 403, body: ["error": "denied"], retryAfter: nil)
                case .server503: return DeviceChannelResponse(status: 503, body: nil, retryAfter: 1)
                case .stale200: return DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
                case .networkError: throw URLError(.networkConnectionLost)
                }
            }
            loop.refresh()
            try await eventually { self.channel.requests.count == 1 }
            // List changes while the request is in flight.
            listedOrigins = flippedList
            await held.deliver()
            try await eventually { loop.isStopped("instance-1") && !loop.isPolling }
            clock = clock.addingTimeInterval(120)
            try await Task.sleep(for: .milliseconds(50))
            XCTAssertEqual(channel.requests.count, 1, "\(kind.rawValue): no retry to unlisted address")
            XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, "\(kind.rawValue): no backOff loop")
        }

        // Control: for the STILL-LISTED address, 426 update-required is preserved
        // even across a temporary address mismatch and subsequent re-confirmation.
        channel = FakeDeviceChannel()
        channel.latency = .milliseconds(5)
        listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
        let loop426 = makeLoop()
        channel.respond = { _ in DeviceChannelResponse(status: 426, body: nil, retryAfter: nil) }
        loop426.refresh()
        try await eventually { loop426.isStopped("instance-1") && !loop426.isPolling }
        // Temporary address change must not downgrade `.updateRequired` to `.addressChanged`.
        listedOrigins = ["account-1": ["instance-1": "https://temporarily-moved.example", "instance-2": two]]
        await loop426.activated()
        XCTAssertTrue(loop426.isStopped("instance-1"))
        // Even once the confirmed list agrees again, the 426 credential stays stopped.
        channel.respond = { request in Self.ordinary(request) }
        listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
        await loop426.listConfirmed()
        XCTAssertTrue(loop426.isStopped("instance-1"))
        XCTAssertFalse(loop426.isPolling)
        let link426 = try use("instance-1")
        let response426 = await loop426.healthDays(link: link426, body: ["grant_id": Self.displayID])
        XCTAssertNil(response426)

        // Late unlisted-origin reply/error for a superseded link must never stop its replacement.
        for replyThrows in [false, true] {
            store.records = [record("instance-1", one, bearerOne), record("instance-2", two, bearerTwo)]
            confirmLinks()
            channel = FakeDeviceChannel()
            channel.latency = .milliseconds(5)
            listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
            open = nil
            let loop = makeLoop()
            let oldLink = try use("instance-1")
            let held = channel.pause { $0.path == .healthDays && $0.origin == self.one }
            channel.respond = { request in
                if request.origin == self.one, request.path == .healthDays {
                    if replyThrows { throw URLError(.networkConnectionLost) }
                    return DeviceChannelResponse(status: 410, body: nil, retryAfter: nil)
                }
                return Self.ordinary(request)
            }
            async let oldUpload = loop.healthDays(link: oldLink, body: ["grant_id": Self.displayID])
            try await eventually { self.channel.requests.contains { $0.origin == self.one } }
            // Instance moves and links anew with a replacement bearer at the new listed origin.
            let movedOrigin = "https://moved-one.example"
            let newBearer = "renewed-bearer-AAAAAAAAAAAAAAAAAAAAAAAAAAAA"
            listedOrigins = ["account-1": ["instance-1": movedOrigin, "instance-2": two]]
            store.records = [record("instance-1", movedOrigin, newBearer), record("instance-2", two, bearerTwo)]
            confirmLinks()
            await loop.linked(instanceID: "instance-1")
            // Now the old-origin request finishes with 410 / network error.
            await held.deliver()
            _ = await oldUpload
            XCTAssertFalse(loop.isStopped("instance-1"), "superseded link must not stop replacement")
            let replacement = try use("instance-1")
            XCTAssertEqual(replacement.origin, movedOrigin)
            let replacementResponse = await loop.healthDays(link: replacement, body: ["grant_id": Self.displayID])
            XCTAssertNotNil(replacementResponse)
        }
        open = "instance-1"
        store.records = [record("instance-1", one, bearerOne), record("instance-2", two, bearerTwo)]
        confirmLinks()

        // Control: typed 401 on the STILL-LISTED address still retires the link.
        channel = FakeDeviceChannel()
        channel.latency = .milliseconds(5)
        listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
        let loop401 = makeLoop()
        channel.respond = { _ in
            DeviceChannelResponse(status: 401, body: ["ok": false, "code": "unknown_credential"], retryAfter: nil)
        }
        loop401.refresh()
        try await eventually { self.links.use(accountID: "account-1", instanceID: "instance-1") == nil }
    }

    func testListChangeBetweenCheckAndSendSendsNothing() async throws {
        let flips: [(String, [String: [String: String]]?, Bool)] = [
            ("differing", ["account-1": ["instance-1": "https://flipped.example"]], true),
            ("absent", ["account-1": ["instance-2": two]], true),
            ("unconfirmed", nil, false),
        ]
        for (label, nextList, expectStopped) in flips {
            channel = FakeDeviceChannel()
            channel.latency = .milliseconds(5)
            channel.respond = { request in Self.ordinary(request) }
            listedOrigins = ["account-1": ["instance-1": one, "instance-2": two]]
            // Flip the list inside `route(origin)` — after initial admission,
            // right before the final synchronous check preceding `client.send`.
            onRoute = { [weak self] in
                self?.listedOrigins = nextList
            }
            let loop = makeLoop()
            let link = try use("instance-1")
            let response = await loop.healthDays(link: link, body: ["grant_id": Self.displayID])
            XCTAssertNil(response, label)
            XCTAssertTrue(channel.requests.isEmpty, "\(label): final synchronous check must stop send")
            XCTAssertEqual(loop.failureCount(of: "instance-1"), 0, label)
            XCTAssertEqual(loop.isStopped("instance-1"), expectStopped, label)
        }
        onRoute = nil
    }

    func testListedOriginGuardLogsClosedAlphabetWithNoTokenOrOrigin() async throws {
        loggedLines = []
        open = nil
        let loop = makeLoop()
        let link = try use("instance-1")

        // 1. Unconfirmed
        listedOrigins = nil
        _ = await loop.healthDays(link: link, body: ["grant_id": Self.displayID])

        // 2. Different origin
        listedOrigins = ["account-1": ["instance-1": "https://renamed-sentinel.example"]]
        _ = await loop.healthDays(link: link, body: ["grant_id": Self.displayID])

        // 3. Absent
        listedOrigins = ["account-1": ["instance-1": one]]
        await loop.listConfirmed()
        listedOrigins = ["account-1": [:]]
        _ = await loop.healthDays(link: link, body: ["grant_id": Self.displayID])

        // 4. Reply after list change
        listedOrigins = ["account-1": ["instance-1": one]]
        await loop.listConfirmed()
        let held = channel.pause { $0.path == .healthDays }
        channel.respond = { _ in DeviceChannelResponse(status: 410, body: nil, retryAfter: nil) }
        async let pending = loop.healthDays(link: link, body: ["grant_id": Self.displayID])
        try await eventually { self.channel.requests.contains { $0.path == .healthDays } }
        listedOrigins = ["account-1": ["instance-1": "https://renamed-sentinel.example"]]
        await held.deliver()
        _ = await pending

        XCTAssertTrue(loggedLines.contains(DeviceOriginGuardEvent.listUnconfirmed.logLine))
        XCTAssertTrue(loggedLines.contains(DeviceOriginGuardEvent.originMismatch.logLine))
        XCTAssertTrue(loggedLines.contains(DeviceOriginGuardEvent.instanceAbsent.logLine))
        XCTAssertTrue(loggedLines.contains(DeviceOriginGuardEvent.unlistedReplyStopped.logLine))
        let forbidden = [bearerOne, bearerTwo, one, two, "instance-one", "renamed-sentinel", "account-1", "instance-1"]
        for line in loggedLines {
            XCTAssertNotNil(line.range(of: "^[a-z0-9_:]+$", options: .regularExpression), line)
            for secret in forbidden {
                XCTAssertFalse(line.contains(secret), "log leaked \(secret): \(line)")
            }
        }
    }
}

/// A handler that is a closure.
@MainActor
final class ClosureHandler: DeviceRequestHandling {
    let operations: Set<DeviceRequestOperation>
    private let body: @MainActor (DeviceRequestClaim, DeviceRequestReporter) async -> Void
    init(operations: Set<DeviceRequestOperation>, body: @escaping @MainActor (DeviceRequestClaim, DeviceRequestReporter) async -> Void) {
        self.operations = operations
        self.body = body
    }
    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async { await body(claim, reporter) }
}

/// Settles through the loop's reporter, as a handler does.
@MainActor
enum DeviceRequestReporterProbe {
    static func settle(_ loop: DeviceRequestLoop, _ claim: DeviceRequestClaim, _ receipt: [String: Any]) async -> Bool {
        await loop.reporter.settle(claim, receipt: receipt)
    }
}

@MainActor
final class RecordingHandler: DeviceRequestHandling {
    let operations: Set<DeviceRequestOperation>
    private(set) var claims: [DeviceRequestClaim] = []
    var holds = false
    private var waiting: [CheckedContinuation<Void, Never>] = []

    init(operations: Set<DeviceRequestOperation> = Set(DeviceRequestOperation.allCases)) {
        self.operations = operations
    }

    private(set) var finished = 0

    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        claims.append(claim)
        if holds { await withCheckedContinuation { waiting.append($0) } }
        finished += 1
    }

    func release() {
        holds = false
        waiting.forEach { $0.resume() }
        waiting.removeAll()
    }
}
