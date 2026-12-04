import UserNotifications
import XCTest

@testable import Avibe

/// What the App makes of a request notification the extension rendered
/// (#4510 PR 5): a tap and an in-front delivery only lead back to one
/// request. Nothing here acts; the exact claim does, over the link.
@MainActor
final class DeviceRequestNotificationTests: XCTestCase {
    private let requestID = "dreq_0123456789abcdef0123456789abcdef"

    private func info(
        operation: String = "alarm.create", requestID: String? = nil, instance: String? = "instance-1"
    ) -> [AnyHashable: Any] {
        var info: [AnyHashable: Any] = [
            "kind": "device.request", "operation": operation, "request_id": requestID ?? self.requestID,
            "account_id": "account-1", "instance_origin": "https://home.example.com", "kid": "kid-1",
        ]
        if let instance { info["instance_id"] = instance }
        return info
    }

    private func content(_ info: [AnyHashable: Any]) -> UNNotificationContent {
        let content = UNMutableNotificationContent()
        content.userInfo = info
        return content
    }

    // MARK: The notice

    func testANoticeNamesOneRequestOfItsInstance() throws {
        let notice = try XCTUnwrap(DeviceRequestNotice.parse(userInfo: info()))
        XCTAssertEqual(notice.operation, .alarmCreate)
        XCTAssertEqual(notice.requestID, requestID)
        XCTAssertEqual(notice.instanceID, "instance-1")
        XCTAssertEqual(notice.accountID, "account-1")
        XCTAssertTrue(notice.isCreate)
        XCTAssertFalse(try XCTUnwrap(DeviceRequestNotice.parse(userInfo: info(operation: "alarm.cancel"))).isCreate)
        // A migrated schedule request's and a Health request's own grammar.
        XCTAssertNotNil(DeviceRequestNotice.parse(userInfo: info(requestID: "ssr_" + String(repeating: "A", count: 24))))
        XCTAssertNotNil(DeviceRequestNotice.parse(
            userInfo: info(operation: "health.connect", requestID: "mreq_" + String(repeating: "a", count: 32))
        ))
    }

    func testANoticeThatIsNotWellFormedIsNothing() {
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: info(operation: "device.wipe")))
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: info(requestID: "../etc")))
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: info(requestID: "mreq_" + String(repeating: "a", count: 32))), "an alarm's ID has its own grammar")
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: info(instance: nil)))
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: info(instance: "a b")))
        var other = info()
        other["kind"] = "health.request"
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: other))
        var noAccount = info()
        noAccount["account_id"] = ""
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: noAccount))
        var noOrigin = info()
        noOrigin.removeValue(forKey: "instance_origin")
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: noOrigin))
        XCTAssertNil(DeviceRequestNotice.parse(userInfo: [:]))
    }

    // MARK: The tap

    private func coordinator(
        enabled: Bool, onDeviceRequestTap: NativePushCoordinator.DeviceRequestTapHandler?,
        onTap: @escaping NativePushCoordinator.TapHandler = { _ in },
        onTapRecovery: @escaping NativePushCoordinator.TapRecoveryHandler = {}
    ) -> NativePushCoordinator {
        NativePushCoordinator(
            keychain: InMemoryPushKeychainStore(), generationStore: InMemoryPushGenerationStore(),
            managementRequest: { _ in throw NativePushError.unavailable }, accountProvider: { nil },
            registerForRemoteNotifications: {}, requestNotificationAuthorization: { true },
            notificationAuthorizationStatus: { .authorized },
            installationMarker: InMemoryPushInstallationMarkerStore(),
            onTap: onTap, onTapRecovery: onTapRecovery,
            onDeviceRequestTap: onDeviceRequestTap, deviceRequestsEnabled: enabled
        )
    }

    func testATapLeadsToItsRequestAndNothingElse() throws {
        var noticed: [DeviceRequestNotice] = []
        var taps = 0, recoveries = 0
        let coordinator = coordinator(
            enabled: true, onDeviceRequestTap: { noticed.append($0) },
            onTap: { _ in taps += 1 }, onTapRecovery: { recoveries += 1 }
        )
        coordinator.handleNotificationTap(userInfo: info(operation: "alarm.cancel"))
        XCTAssertEqual(noticed.map(\.requestID), [requestID])
        XCTAssertEqual(noticed.map(\.operation), [.alarmCancel])
        // Not an instance push: no URL is opened and nothing is recovered.
        XCTAssertEqual(taps, 0)
        XCTAssertEqual(recoveries, 0)
    }

    func testATapThatCannotBeUnderstoodOrHandledFallsBackToTheInstancePicker() throws {
        var noticed = 0, taps = 0, recoveries = 0
        let handled = coordinator(
            enabled: true, onDeviceRequestTap: { _ in noticed += 1 },
            onTap: { _ in taps += 1 }, onTapRecovery: { recoveries += 1 }
        )
        // A URL the payload carries is never followed.
        var withURL = info(requestID: "../x")
        withURL["url"] = "/inbox"
        handled.handleNotificationTap(userInfo: withURL)
        handled.handleNotificationTap(userInfo: info(operation: "device.wipe"))
        XCTAssertEqual(noticed, 0)
        XCTAssertEqual(taps, 0)
        XCTAssertEqual(recoveries, 2)
        // No handler wired: the same.
        let unwired = coordinator(enabled: true, onDeviceRequestTap: nil, onTapRecovery: { recoveries += 1 })
        unwired.handleNotificationTap(userInfo: info())
        XCTAssertEqual(recoveries, 3)
    }

    func testWhileTheSwitchIsOffATapIsAsBefore() throws {
        var noticed = 0, taps: [PushNotificationTap] = [], recoveries = 0
        let off = coordinator(
            enabled: false, onDeviceRequestTap: { _ in noticed += 1 },
            onTap: { taps.append($0) }, onTapRecovery: { recoveries += 1 }
        )
        off.handleNotificationTap(userInfo: info())
        XCTAssertEqual(noticed, 0)
        XCTAssertEqual(recoveries, 1, "it has no URL, so it is not an instance push")
        // And the released tap on an instance push is untouched, on or off.
        for enabled in [false, true] {
            let coordinator = coordinator(enabled: enabled, onDeviceRequestTap: { _ in noticed += 1 }, onTap: { taps.append($0) })
            coordinator.handleNotificationTap(userInfo: [
                "kind": "health.request", "account_id": "account-1", "instance_origin": "https://home.example.com",
                "url": "/mobile/health/request-1",
            ])
        }
        XCTAssertEqual(taps.count, 2)
        XCTAssertEqual(taps.first?.url, "/mobile/health/request-1")
        XCTAssertEqual(noticed, 0)
    }

    func testTheSwitchOfTheAppAndTheDefaultOfTheCoordinatorAreOne() {
        XCTAssertEqual(PushNotificationProcessor.rendersDeviceRequests, DeviceChannelRelease.shipsV1)
        XCTAssertTrue(DeviceChannelRelease.shipsV1, "the extension's switch moves with it")
        // The shipped coordinator, built without being told: a tap leads to its request.
        var noticed: [DeviceRequestNotice] = []
        let shipped = NativePushCoordinator(
            keychain: InMemoryPushKeychainStore(), generationStore: InMemoryPushGenerationStore(),
            managementRequest: { _ in throw NativePushError.unavailable }, accountProvider: { nil },
            registerForRemoteNotifications: {}, requestNotificationAuthorization: { true },
            notificationAuthorizationStatus: { .authorized },
            installationMarker: InMemoryPushInstallationMarkerStore(),
            onDeviceRequestTap: { noticed.append($0) }
        )
        shipped.handleNotificationTap(userInfo: info())
        XCTAssertEqual(noticed.map(\.requestID), [requestID])
    }

    // MARK: In front

    private final class Gate: @unchecked Sendable {
        var continuation: CheckedContinuation<Bool, Never>?
        func wait() async -> Bool { await withCheckedContinuation { continuation = $0 } }
        func answer(_ shown: Bool) { continuation?.resume(returning: shown); continuation = nil }
    }

    private func foreground(patience: Bool = false) -> DeviceRequestForeground {
        // The wait for the decision ends at once, or never within a test.
        DeviceRequestForeground(sleep: { _ in
            if patience { return }
            try await Task.sleep(for: .seconds(60))
        })
    }

    func testAShownDecisionSuppressesTheBanner() async throws {
        let foreground = foreground()
        var asked: [String] = []
        foreground.present = { notice in asked.append(notice.requestID); return true }
        let options = await foreground.options(for: content(info()), enabled: true)
        XCTAssertEqual(options, [])
        XCTAssertEqual(asked, [requestID])
    }

    func testADecisionThatDidNotComeUpLeavesTheBanner() async throws {
        let foreground = foreground()
        foreground.present = { _ in false }
        let options = await foreground.options(for: content(info()), enabled: true)
        XCTAssertEqual(options, DeviceRequestForeground.bannerOptions)
        let unwired = self.foreground()
        let none = await unwired.options(for: content(info()), enabled: true)
        XCTAssertEqual(none, DeviceRequestForeground.bannerOptions, "nothing to claim with: the banner")
    }

    func testASlowClaimDoesNotHoldTheDeliveryAndAnswersOnce() async throws {
        let foreground = foreground(patience: true)
        let gate = Gate()
        foreground.present = { _ in await gate.wait() }
        let options = await foreground.options(for: content(info()), enabled: true)
        XCTAssertEqual(options, DeviceRequestForeground.bannerOptions)
        // The claim goes on; its late answer changes nothing already given.
        for _ in 0..<50 where gate.continuation == nil { try await Task.sleep(for: .milliseconds(10)) }
        gate.answer(true)
    }

    func testOnlyACreateIsTriedAndTheRestStayBanners() async throws {
        let foreground = foreground()
        var asked = 0
        foreground.present = { _ in asked += 1; return true }
        for operation in ["alarm.cancel", "reminder.cancel", "health.connect"] {
            let id = operation.hasPrefix("health") ? "mreq_" + String(repeating: "a", count: 32) : requestID
            let options = await foreground.options(for: content(info(operation: operation, requestID: id)), enabled: true)
            XCTAssertEqual(options, DeviceRequestForeground.bannerOptions, operation)
        }
        // A refresh has no alert at all: silent in front, as before this PR.
        let refresh = await foreground.options(
            for: content(info(operation: "health.refresh", requestID: "mreq_" + String(repeating: "a", count: 32))), enabled: true
        )
        XCTAssertEqual(refresh, [])
        XCTAssertEqual(asked, 0, "nothing is claimed for what a banner and a tap answer")
        let reminder = await foreground.options(for: content(info(operation: "reminder.create")), enabled: true)
        XCTAssertEqual(reminder, [])
        XCTAssertEqual(asked, 1)
    }

    func testWhileTheSwitchIsOffNothingIsTouched() async throws {
        let foreground = foreground()
        var asked = 0
        foreground.present = { _ in asked += 1; return true }
        let off = await foreground.options(for: content(info()), enabled: false)
        XCTAssertNil(off)
        let other = await foreground.options(for: content(["aps": 1]), enabled: true)
        XCTAssertNil(other, "not a request notification: the App's other rules apply")
        let malformed = await foreground.options(for: content(info(requestID: "../x")), enabled: true)
        XCTAssertNil(malformed)
        XCTAssertEqual(asked, 0)
        // The released rule for what the extension tagged is unchanged.
        XCTAssertEqual(AvibeAppDelegate.foregroundPresentationOptions(for: content(info())), [])
    }
}
