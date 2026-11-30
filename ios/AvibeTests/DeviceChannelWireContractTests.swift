import XCTest

@testable import Avibe

/// The wire contract between the instance and this App: every reply and
/// envelope the phone consumes, as the instance writes it
/// (`tests/fixtures/device_channel_wire/`), read by the App's own parsers.
/// A file here with no expectation fails `testEveryFixtureHasAnExpectation`,
/// so a new one is never skipped silently. The files are bodies; the status
/// each is answered with is this test's.
///
/// While the instance side's generated files are not there yet, the
/// directory holds stand-ins (`STANDINS.md`) with the same names and shapes.
@MainActor
final class DeviceChannelWireContractTests: XCTestCase {
    private let origin = "https://instance-one.example"
    private let bearer = "bearer-one-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

    private var defaults: UserDefaults!
    private var store: MemoryDeviceLinkStore!
    private var channel: FakeDeviceChannel!
    private var results: DeviceResultMemoryStore!
    private var links: DeviceLinkCoordinator!
    private var clock = Date(timeIntervalSince1970: 1_000_000)

    /// The link the fixtures are about: the redeem reply's own.
    private var device = ""
    private var instance = ""
    private var epoch = ""

    override func setUp() async throws {
        let redeem = try Self.fixture("redeem_reply")
        device = try XCTUnwrap(redeem["device_id"] as? String)
        instance = try XCTUnwrap(redeem["instance_id"] as? String)
        epoch = try XCTUnwrap(redeem["link_epoch"] as? String)
        let suite = "DeviceChannelWireContractTests.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)
        addTeardownBlock { UserDefaults().removePersistentDomain(forName: suite) }
        store = MemoryDeviceLinkStore()
        store.records = [DeviceLinkRecord(
            accountID: "account-1", instanceID: instance, origin: origin, installationID: "installation",
            current: DeviceLinkCredential(bearer: bearer, deviceID: device, linkEpoch: epoch, shellVersion: "2.0 (100)"),
            candidate: nil
        )]
        channel = FakeDeviceChannel()
        results = DeviceResultMemoryStore()
        links = DeviceLinkCoordinator(
            store: store, defaults: defaults, client: channel, shellVersion: "2.0 (100)",
            route: { _ in .normal }, manifestBody: { [:] }, adoption: { _, _, _ in .none }
        )
        links.authenticated(accountID: "account-1", instanceIDs: [instance])
        if let link = links.confirmationUse(accountID: "account-1", instanceID: instance) {
            links.confirm(link, epoch: link.linkEpoch)
        }
    }

    // MARK: Fixtures

    private static var directory: URL {
        get throws {
            try XCTUnwrap(Bundle(for: DeviceChannelWireContractTests.self).url(forResource: "device_channel_wire", withExtension: nil))
        }
    }

    private static func fixture(_ name: String) throws -> [String: Any] {
        let data = try Data(contentsOf: directory.appendingPathComponent("\(name).json"))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any], name)
    }

    /// What this test parses; `deferred` ones are not parsed here (see there).
    private static let covered: Set<String> = [
        "redeem_reply", "manifest_ungranted", "manifest_granted",
        "claim_alarm_create", "claim_alarm_cancel", "claim_reminder_create", "claim_reminder_cancel",
        "claim_health_connect", "claim_health_refresh",
        "progress_reply", "result_reply_done", "result_reply_pending", "consent_reply",
        "error_unknown_credential", "error_link_revoked", "error_source_changed", "error_link_changed",
        "error_request_not_found", "error_receipt_conflict",
    ]

    /// Files this test does not parse, each named with why. No covering test
    /// in this PR for any of them: the upload ACK readers sit inline in
    /// Health's synchronizer (HealthSyncCoordinator's upload-completion
    /// methods, tied to its on-disk outbox) with no entry point, and the
    /// push payloads are read by the push extension's parser that #4628 adds.
    private static let deferred: [String: String] = [
        "health_days_ack": "Health upload ACK reader has no entry point",
        "health_days_history_ack": "Health upload ACK reader has no entry point",
        "error_409_grant_retired": "answered to Health's synchronizer, which has no entry point",
        "push_alarm_create": "push parser is added by #4628",
        "push_alarm_cancel": "push parser is added by #4628",
        "push_health_connect": "push parser is added by #4628",
    ]

    func testEveryFixtureHasAnExpectation() throws {
        let names = try FileManager.default.contentsOfDirectory(atPath: Self.directory.path)
            .filter { $0.hasSuffix(".json") }.map { String($0.dropLast(5)) }
        XCTAssertEqual(Set(names).subtracting(Self.covered).subtracting(Self.deferred.keys), [], "no expectation for these files")
        XCTAssertEqual(Self.covered.subtracting(names), [], "expected files that are not there")
        for name in names { _ = try Self.fixture(name) }
    }

    // MARK: Link and manifest

    func testTheRedeemReplyIsReadWithAnOpaqueStringEpoch() throws {
        let body = try Self.fixture("redeem_reply")
        let linked = try XCTUnwrap(DeviceLinkCoordinator.linkFields(body))
        XCTAssertEqual(linked.deviceID, device)
        XCTAssertEqual(linked.epoch, epoch)
        XCTAssertEqual(epoch.count, 32)
        // Anything but a string within the bound is no epoch.
        for bad in [3, 3.0, true, NSNull(), ["e": 1], [epoch], "", "a b", "é", "#", "a.b", "a#b", String(repeating: "a", count: 129)] as [Any] {
            var other = body
            other["link_epoch"] = bad
            XCTAssertNil(DeviceLinkCoordinator.linkFields(other), "\(bad)")
        }
        var absent = body
        absent["link_epoch"] = nil
        XCTAssertNil(DeviceLinkCoordinator.linkFields(absent))
    }

    private func makeLoop() -> DeviceRequestLoop {
        DeviceRequestLoop(
            links: links, client: channel, route: { _ in .normal }, results: results,
            accountID: { "account-1" }, openInstanceID: { [instance] in instance },
            isActive: { true }, presentable: { _ in true },
            manifestBody: { [:] }, now: { [weak self] in self?.clock ?? Date() },
            sleep: { _ in try await Task.sleep(for: .milliseconds(10)) }
        )
    }

    private func use() throws -> DeviceLinkUse {
        try XCTUnwrap(links.use(accountID: "account-1", instanceID: instance))
    }

    private func answer(_ path: DeviceChannelPath, _ name: String, status: Int = 200) throws {
        let body = try Self.fixture(name)
        channel.respond = { request in
            request.path == path ? DeviceChannelResponse(status: status, body: body, retryAfter: nil)
                : DeviceChannelResponse(status: 200, body: ["requests": []], retryAfter: nil)
        }
    }

    func testAnUngrantedManifestReplyConfirmsTheLinkWithNoGrant() async throws {
        try answer(.manifest, "manifest_ungranted")
        let reply = await makeLoop().refreshedHealth(accountID: "account-1", instanceID: instance)
        let projection = try XCTUnwrap(reply)
        XCTAssertEqual(projection.link.linkEpoch, epoch)
        XCTAssertNil(projection.grantID)
        XCTAssertNil(projection.history)
    }

    func testAGrantedManifestReplyCarriesItsGrantAndHistory() async throws {
        try answer(.manifest, "manifest_granted")
        let granted = try Self.fixture("manifest_granted")
        let reply = await makeLoop().refreshedHealth(accountID: "account-1", instanceID: instance)
        let projection = try XCTUnwrap(reply)
        XCTAssertEqual(projection.grantID, granted["grant_id"] as? String)
        XCTAssertEqual(projection.grantID?.count, 32)
        let history = try XCTUnwrap(projection.history)
        XCTAssertEqual(history["version"] as? Int, 1)
        XCTAssertEqual(history["accepted_seq"] as? Int, 7)
        XCTAssertEqual(history["from"] as? String, "2026-10-01")
        XCTAssertEqual(history["complete"] as? Bool, false)
    }

    func testAManifestReplyOfAnotherEpochOrOfNoStringIsNotThisLinks() async throws {
        let body = try Self.fixture("manifest_ungranted")
        for bad in [epoch.uppercased() + "0", String(epoch.reversed()), 3, NSNull(), ["e": epoch]] as [Any] {
            var other = body
            other["link_epoch"] = bad
            channel.respond = { _ in DeviceChannelResponse(status: 200, body: other, retryAfter: nil) }
            let projection = await makeLoop().refreshedHealth(accountID: "account-1", instanceID: instance)
            XCTAssertNil(projection, "\(bad)")
        }
    }

    // MARK: Claims

    private func claim(_ name: String, edit: ((inout [String: Any]) -> Void)? = nil) throws -> DeviceRequestClaim? {
        var body = try Self.fixture(name)
        edit?(&body)
        return DeviceRequestClaim.parse(body, link: try use())
    }

    func testEachClaimParsesThroughTheCommonEnvelopeAndItsOperationsOwnParser() throws {
        for (name, operation) in [
            ("claim_alarm_create", DeviceRequestOperation.alarmCreate), ("claim_alarm_cancel", .alarmCancel),
            ("claim_reminder_create", .reminderCreate), ("claim_reminder_cancel", .reminderCancel),
            ("claim_health_connect", .healthConnect), ("claim_health_refresh", .healthRefresh),
        ] {
            let parsed = try XCTUnwrap(try claim(name), name)
            XCTAssertEqual(parsed.operation, operation, name)
            XCTAssertEqual(parsed.link.linkEpoch, epoch, name)
            XCTAssertEqual(parsed.link.deviceID, device, name)
            switch operation {
            case .alarmCreate, .reminderCreate:
                let request = try XCTUnwrap(SystemScheduleClaim.request(from: parsed), name)
                XCTAssertEqual(request.operationID, parsed.id, name)
                XCTAssertNil(parsed.displayID)
            case .alarmCancel, .reminderCancel:
                let cancel = try XCTUnwrap(SystemScheduleClaim.cancel(from: parsed), name)
                XCTAssertNotEqual(cancel.requestID, cancel.operationID, name)
                XCTAssertNil(parsed.displayID)
            case .healthConnect:
                let request = try XCTUnwrap(HealthRequestClaim.request(from: parsed), name)
                XCTAssertEqual(request.displayID, "fedcba9876543210fedcba9876543210")
                XCTAssertEqual(request.metrics, ["steps", "sleep"])
                XCTAssertEqual(request.confirmedMetrics, ["steps"])
                XCTAssertEqual(request.replacesName, "Old iPhone")
                XCTAssertEqual(request.link, "\(device)#\(epoch)")
                XCTAssertNil(parsed.itemID)
            case .healthRefresh:
                let request = try XCTUnwrap(HealthRequestClaim.request(from: parsed), name)
                XCTAssertEqual(request.metrics, ["steps"])
                XCTAssertNil(request.displayID)
                XCTAssertNil(parsed.itemID)
                XCTAssertNil(parsed.sessionID)
            }
        }
    }

    func testAClaimOfAnotherLinkOrOutOfShapeIsRefused() throws {
        let names = [
            "claim_alarm_create", "claim_alarm_cancel", "claim_reminder_create", "claim_reminder_cancel",
            "claim_health_connect", "claim_health_refresh",
        ]
        for name in names {
            // The epoch: a number is no epoch, however it reads; another string is another link.
            for bad in [3, NSNull(), ["e": epoch], "", epoch + "0", String(epoch.reversed())] as [Any] {
                XCTAssertNil(try claim(name) { $0["link_epoch"] = bad }, "\(name) \(bad)")
            }
            // The envelope's keys are exact.
            XCTAssertNil(try claim(name) { $0["expires_at"] = "2026-11-30T14:00:00.000Z" }, name)
            XCTAssertNil(try claim(name) { $0["link_epoch"] = nil }, name)
        }
        // `display_id` is for `health.connect` alone, and required there.
        XCTAssertNil(try claim("claim_health_connect") { $0["display_id"] = nil })
        XCTAssertNil(try claim("claim_health_refresh") { $0["display_id"] = "fedcba9876543210fedcba9876543210" })
        XCTAssertNil(try claim("claim_alarm_create") { $0["display_id"] = "fedcba9876543210fedcba9876543210" })
    }

    // MARK: Progress, result, consent

    private func connect() throws -> DeviceRequestClaim {
        try XCTUnwrap(try claim("claim_health_connect"))
    }

    func testTheProgressReplyIsAnAnswerNotAFailure() async throws {
        try answer(.progress, "progress_reply")
        let loop = makeLoop()
        await loop.reporter.presented(try connect())
        let sent = try XCTUnwrap(channel.requests.first { $0.path == .progress })
        XCTAssertEqual(sent.body?["phase"] as? String, "waiting_for_user")
        XCTAssertEqual(loop.failureCount(of: instance), 0)
    }

    func testResultRepliesSettleOrKeepTheReceipt() async throws {
        let loop = makeLoop()
        let schedule = try XCTUnwrap(try claim("claim_alarm_create"))
        try answer(.result, "result_reply_pending")
        _ = await loop.reporter.settle(schedule, receipt: ["state": "scheduled"])
        XCTAssertEqual(try results.load().count, 1, "still at work: kept")
        let kept = try XCTUnwrap(try results.load().first)
        XCTAssertEqual(kept.linkEpoch, epoch)
        clock = clock.addingTimeInterval(120)
        try answer(.result, "result_reply_done")
        await loop.flushResults()
        XCTAssertTrue(try results.load().isEmpty, "settled: gone")
    }

    func testTheTypedRefusalsOfAResultSettleIt() async throws {
        for (status, name) in [(404, "error_request_not_found"), (409, "error_receipt_conflict")] {
            try results.save([])
            let loop = makeLoop()
            let schedule = try XCTUnwrap(try claim("claim_alarm_create"))
            try answer(.result, name, status: status)
            _ = await loop.reporter.settle(schedule, receipt: ["state": "scheduled"])
            await loop.flushResults()
            XCTAssertTrue(try results.load().isEmpty, name)
        }
    }

    func testTheInstancesWordThatTheCredentialIsGoneEndsTheLink() async throws {
        for (status, name) in [(401, "error_unknown_credential"), (403, "error_link_revoked")] {
            let body = try Self.fixture(name)
            XCTAssertTrue(DeviceChannelResponse(status: status, body: body, retryAfter: nil).retiresCredential, name)
            XCTAssertFalse(DeviceChannelResponse(status: 400, body: body, retryAfter: nil).retiresCredential, name)
        }
        let loop = makeLoop()
        let schedule = try XCTUnwrap(try claim("claim_alarm_create"))
        try answer(.result, "error_unknown_credential", status: 401)
        _ = await loop.reporter.settle(schedule, receipt: ["state": "scheduled"])
        await loop.flushResults()
        XCTAssertNil(links.use(accountID: "account-1", instanceID: instance), "the link is retired")
    }

    func testTheConsentReplyGrantsAndItsTypedRefusalsAreTold() async throws {
        let loop = makeLoop()
        let claim = try connect()
        let granted = try Self.fixture("consent_reply")
        try answer(.consent, "consent_reply")
        let outcome = await loop.reporter.consent(claim, metrics: ["steps", "sleep"], approval: "approval-1", notAfter: .distantFuture)
        XCTAssertEqual(outcome, .granted(grantID: try XCTUnwrap(granted["grant_id"] as? String)))
        try answer(.consent, "error_source_changed", status: 409)
        let changed = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(changed, .sourceChanged)
        try answer(.consent, "error_link_changed", status: 409)
        let moved = await loop.reporter.consent(claim, metrics: ["steps"], approval: "a", notAfter: .distantFuture)
        XCTAssertEqual(moved, .linkChanged)
    }

    // MARK: Stored state

    /// A record an older build wrote holds the epoch as a number: it still
    /// loads, as its decimal string.
    func testStoredRecordsOfAnOlderBuildStillLoad() throws {
        let decoder = JSONDecoder()
        func decode<T: Decodable>(_ type: T.Type, _ json: String) throws -> T {
            try decoder.decode(type, from: Data(json.utf8))
        }
        XCTAssertEqual(
            try decode(DeviceLinkCredential.self, #"{"bearer":"b","deviceID":"d","linkEpoch":7,"shellVersion":"1"}"#).linkEpoch, "7"
        )
        XCTAssertEqual(try decode(DeviceLinkIdentity.self, #"{"deviceID":"d","linkEpoch":8}"#).linkEpoch, "8")
        XCTAssertEqual(
            try decode(DeviceLinkEnded.self, #"{"accountID":"a","instanceID":"i","linkEpoch":9}"#).linkEpoch, "9"
        )
        let revoke = #"{"accountID":"a","instanceID":"i","origin":"o","installationID":"n","bearer":"b"#
        XCTAssertEqual(try decode(DeviceLinkRevoke.self, revoke + #"","linkEpoch":4}"#).linkEpoch, "4")
        XCTAssertNil(try decode(DeviceLinkRevoke.self, revoke + #""}"#).linkEpoch)
        XCTAssertEqual(
            try decode(
                DeviceResultEntry.self,
                #"{"accountID":"a","instanceID":"i","linkEpoch":2,"id":"x","operation":"o","generation":1,"leaseToken":"t","receipt":"AA=="}"#
            ).linkEpoch, "2"
        )
        // A stored epoch that is no epoch leaves the record unreadable, never a
        // different link's: receipts stay queued.
        for bad in ["#", "a.b", "", "a b", String(repeating: "a", count: 129)] {
            XCTAssertThrowsError(
                try decode(DeviceLinkCredential.self, #"{"bearer":"b","deviceID":"d","linkEpoch":"\#(bad)","shellVersion":"1"}"#), bad
            )
            XCTAssertThrowsError(
                try decode(DeviceLinkEnded.self, #"{"accountID":"a","instanceID":"i","linkEpoch":"\#(bad)"}"#), bad
            )
        }
        XCTAssertThrowsError(try decode(DeviceLinkIdentity.self, #"{"deviceID":"d","linkEpoch":-1}"#))
        // And the string this build writes reads back as itself.
        let credential = DeviceLinkCredential(bearer: "b", deviceID: "d", linkEpoch: epoch, shellVersion: "1")
        XCTAssertEqual(try decoder.decode(DeviceLinkCredential.self, from: JSONEncoder().encode(credential)), credential)
    }
}
