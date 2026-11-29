import XCTest

@testable import Avibe

/// A claimed alarm or reminder becomes the same system schedule request the
/// page's bridge handed over (#4510, contract "Schedule").
final class SystemScheduleClaimsTests: XCTestCase {
    private let link = DeviceLinkUse(
        accountID: "account-1", instanceID: "instance-1", origin: "https://instance-one.example",
        bearer: "bearer", deviceID: "dev_1", linkEpoch: 3, generation: 0
    )

    private func claim(
        _ operation: String, id: String = "dreq_0123456789abcdef0123456789abcdef", item: String? = nil,
        session: Any = "session-1", deadline: String = "2026-11-30T10:00:00Z", args: [String: Any]
    ) throws -> DeviceRequestClaim {
        try XCTUnwrap(DeviceRequestClaim.parse([
            "id": id, "operation": operation, "item_id": item ?? id, "instance_id": "instance-1",
            "device_id": "dev_1", "link_epoch": 3, "session_id": session, "generation": 1,
            "lease_token": "lease", "deadline_at": deadline,
            "lease_expires_at": "2026-11-30T02:00:00Z", "args": args,
        ], link: link))
    }

    private let createArgs: [String: Any] = [
        "title": "Take medicine", "fire_at": "2026-11-30T09:00:00+08:00", "time_zone": "Asia/Shanghai",
    ]

    func testACreateBecomesTheSameRequestThePageHandedOver() throws {
        let alarm = try XCTUnwrap(SystemScheduleClaim.request(from: try claim("alarm.create", args: createArgs)))
        XCTAssertEqual(alarm.kind, .alarm)
        XCTAssertEqual(alarm.requestID, "dreq_0123456789abcdef0123456789abcdef")
        XCTAssertEqual(alarm.operationID, alarm.requestID, "a new create's item is its request")
        XCTAssertEqual(alarm.title, "Take medicine")
        XCTAssertEqual(alarm.timeZoneIdentifier, "Asia/Shanghai")
        XCTAssertEqual(alarm.instanceID, "instance-1")
        XCTAssertEqual(alarm.sessionID, "session-1")
        XCTAssertEqual(alarm.fireAt, ISO8601DateFormatter().date(from: "2026-11-30T01:00:00Z"))
        // The confirmation deadline is the request's, not the lease's.
        XCTAssertEqual(alarm.expiresAt, ISO8601DateFormatter().date(from: "2026-11-30T10:00:00Z"))
        // To the fraction of a second.
        let fractional = try XCTUnwrap(SystemScheduleClaim.request(from: try claim(
            "alarm.create", deadline: "2026-11-30T10:00:00.750Z", args: createArgs
        )))
        XCTAssertEqual(fractional.expiresAt.timeIntervalSince1970,
                       alarm.expiresAt.timeIntervalSince1970 + 0.75, accuracy: 0.0005)
        let reminder = try XCTUnwrap(SystemScheduleClaim.request(from: try claim("reminder.create", args: createArgs)))
        XCTAssertEqual(reminder.kind, .reminder)

        // A migrated create keeps its attempt and the Agent's operation ID.
        let migrated = try XCTUnwrap(SystemScheduleClaim.request(from: try claim(
            "alarm.create", id: "ssr_AbCdEfGhIjKlMnOpQrStUv-_", item: "wake: up", args: createArgs
        )))
        XCTAssertEqual(migrated.requestID, "ssr_AbCdEfGhIjKlMnOpQrStUv-_")
        XCTAssertEqual(migrated.operationID, "wake: up")
    }

    func testACreateNeedsExactlyItsArgsAndASession() throws {
        var extra = createArgs
        extra["recurrence"] = "daily"
        XCTAssertNil(SystemScheduleClaim.request(from: try claim("alarm.create", args: extra)))
        var missing = createArgs
        missing["time_zone"] = nil
        XCTAssertNil(SystemScheduleClaim.request(from: try claim("alarm.create", args: missing)))
        var badZone = createArgs
        badZone["time_zone"] = "Mars/Olympus"
        XCTAssertNil(SystemScheduleClaim.request(from: try claim("alarm.create", args: badZone)))
        var blank = createArgs
        blank["title"] = "   "
        XCTAssertNil(SystemScheduleClaim.request(from: try claim("alarm.create", args: blank)))
        XCTAssertNil(SystemScheduleClaim.request(from: try claim("alarm.create", session: NSNull(), args: createArgs)))
        // Not a create.
        XCTAssertNil(SystemScheduleClaim.request(from: try claim("alarm.cancel", item: "op-1", args: ["purpose": "user"])))
    }

    func testACancelUsesTheOriginalBoundItem() throws {
        let cancel = try XCTUnwrap(SystemScheduleClaim.cancel(from: try claim(
            "reminder.cancel", item: "wake: up", args: ["purpose": "user"]
        )))
        XCTAssertEqual(cancel.operationID, "wake: up")
        XCTAssertEqual(cancel.requestID, "dreq_0123456789abcdef0123456789abcdef")
        XCTAssertEqual(cancel.kind, .reminder)
        XCTAssertNil(SystemScheduleClaim.cancel(from: try claim("alarm.cancel", item: "op", args: ["purpose": "cleanup"])))
        XCTAssertNil(SystemScheduleClaim.cancel(from: try claim("alarm.cancel", item: "op", args: [:])))
        XCTAssertNil(SystemScheduleClaim.cancel(from: try claim("alarm.create", args: createArgs)))
        // From some Session of the owner, not necessarily the one that set it.
        XCTAssertNil(SystemScheduleClaim.cancel(from: try claim(
            "alarm.cancel", item: "op", session: NSNull(), args: ["purpose": "user"]
        )))
        XCTAssertNotNil(SystemScheduleClaim.cancel(from: try claim(
            "alarm.cancel", item: "op", session: "session-other", args: ["purpose": "user"]
        )))
    }

    func testOnlyAReceiptThatSaysWhatHappenedSettlesTheRequest() {
        XCTAssertTrue(SystemScheduleClaim.settles(["state": "scheduled", "error": NSNull()]))
        XCTAssertTrue(SystemScheduleClaim.settles(["state": "user_denied", "error": NSNull()]))
        XCTAssertTrue(SystemScheduleClaim.settles(["state": "expired", "error": ["code": "expired"]]))
        // This iPhone could not take it up now: left to its lease.
        XCTAssertFalse(SystemScheduleClaim.settles(["state": "stale_context"]))
        for code in ["confirmation_in_progress", "local_state_unavailable", "local_state_write_failed", "stale_context"] {
            XCTAssertFalse(SystemScheduleClaim.settles(["state": "failed", "error": ["code": code]]), code)
        }
    }
}
