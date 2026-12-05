import CryptoKit
import Foundation
import UserNotifications
import XCTest
@testable import Avibe

/// What the notification extension makes of an encrypted `device.request`
/// push (#4510 PR 5, docs/plans/device-channel.md, "Notification delivery").
final class DeviceRequestPushTests: XCTestCase {
    private let requestID = "dreq_0123456789abcdef0123456789abcdef"
    /// As the instance issues it (`secrets.token_hex(16)`).
    private let epoch = "750ac853d220ba33ac1eb72f4280cc10"
    /// 2026-12-01T00:00:00Z: before the payloads' deadline.
    private static let clock = Date(timeIntervalSince1970: 1_796_083_200)
    private let instanceID = "inst-1"
    private let origin = "https://home.example.com"
    private let enLocale = Locale(identifier: "en_US")

    // MARK: - Rendering

    func testAnAlarmCreateIsRenderedFromItsIntentInItsOwnTimeZone() throws {
        let content = try process(payload(operation: "alarm.create", intent: intent(kind: "alarm")))
        XCTAssertEqual(content.title, "Create an Alarm?")
        // 22:30 UTC is 07:30 on the 2nd in Tokyo: the intent's own zone.
        XCTAssertTrue(content.body.hasPrefix("“Wake up” at "), content.body)
        XCTAssertTrue(content.body.contains("Dec 2, 2026"), content.body)
        XCTAssertTrue(content.body.contains("7:30"), content.body)
        XCTAssertFalse(content.body.contains("22:30"), content.body)
    }

    func testAReminderCreateHasItsOwnTitleAndTheSameBody() throws {
        let content = try process(payload(operation: "reminder.create", intent: intent(kind: "reminder")))
        XCTAssertEqual(content.title, "Add a Reminder?")
        XCTAssertTrue(content.body.hasPrefix("“Wake up” at "), content.body)
    }

    func testTheChineseCopyIsTheApprovedOne() throws {
        let zh = try strings("zh-Hans")
        let content = try process(
            payload(operation: "alarm.create", intent: intent(kind: "alarm")),
            localize: { zh[$0] ?? $0 }, locale: Locale(identifier: "zh-Hans")
        )
        XCTAssertEqual(content.title, "要创建闹钟吗？")
        XCTAssertTrue(content.body.hasPrefix("“Wake up”，"), content.body)
        let cancel = try process(payload(operation: "reminder.cancel"), localize: { zh[$0] ?? $0 })
        XCTAssertEqual(cancel.title, "移除这条提醒事项")
        XCTAssertEqual(cancel.body, "轻点移除。")
        XCTAssertEqual(try process(payload(operation: "alarm.cancel"), localize: { zh[$0] ?? $0 }).title, "移除这个闹钟")
        let health = try process(payload(operation: "health.connect"), localize: { zh[$0] ?? $0 })
        XCTAssertEqual(health.title, "要连接 Apple 健康吗？")
        XCTAssertEqual(health.body, "home.example.com 请求同步你的健康数据。")
        XCTAssertEqual(zh["DEVICE_FALLBACK_BODY"], "打开 Avibe 查看请求。")
        XCTAssertEqual(zh["DEVICE_REMINDER_CREATE_TITLE"], "要添加提醒事项吗？")
    }

    func testACancelIsGenericWhateverTheInstanceSends() throws {
        // Even a payload that carries a title, a time or an intent (it must
        // not) is not shown: a cancel is generic and bound to its request.
        var object = payload(operation: "alarm.cancel", title: "Original title", body: "Original body")
        object["intent"] = intent(kind: "alarm")
        object["fire_at"] = "2026-12-01T22:30:00Z"
        let content = try process(object)
        XCTAssertEqual(content.title, "Remove this alarm")
        XCTAssertEqual(content.body, "Tap to remove it.")
        let reminder = try process(payload(operation: "reminder.cancel"))
        XCTAssertEqual(reminder.title, "Remove this reminder")
        XCTAssertEqual(reminder.body, "Tap to remove it.")
        for text in [content.title, content.body, reminder.title, reminder.body] {
            XCTAssertFalse(text.contains("Original"))
            XCTAssertFalse(text.contains("Wake up"))
        }
    }

    func testHealthIsGenericAndNamesTheInstanceOnly() throws {
        var object = payload(operation: "health.connect", title: "steps, heart rate", body: "12,000 steps")
        object["metrics"] = ["steps", "heart_rate"]
        let content = try process(object)
        XCTAssertEqual(content.title, "Connect Apple Health?")
        XCTAssertEqual(content.body, "home.example.com would like to sync your Health data.")
    }

    func testTheHostIsUntrustedTextAndShownAsPlainText() throws {
        // Control and format characters (which can hide or reorder text) are
        // removed, the rest trimmed and bounded; a host is never a full URL.
        XCTAssertEqual(DeviceRequestPush.sanitizedHostText("  ex\u{202E}am\u{200B}ple\n.com\u{0007} "), "example.com")
        XCTAssertEqual(DeviceRequestPush.sanitizedHostText("a\u{2028}b"), "ab")
        XCTAssertNil(DeviceRequestPush.sanitizedHostText(" \u{200B}\n "))
        let long = String(repeating: "a", count: 300) + ".example.com"
        XCTAssertEqual(DeviceRequestPush.sanitizedHostText(long)?.count, DeviceRequestPush.maximumHostLength)
        XCTAssertEqual(DeviceRequestPush.displayHost(origin: "https://Home.Example.com:8443/path?q=1"), "home.example.com")
        // A punycode label is shown as it is (no unsafe Unicode decoding).
        XCTAssertEqual(DeviceRequestPush.displayHost(origin: "https://xn--80ak6aa92e.com"), "xn--80ak6aa92e.com")
        XCTAssertNil(DeviceRequestPush.displayHost(origin: "not a url"))
        // An origin with no usable host: the generic line, never the origin.
        let key = P256.KeyAgreement.PrivateKey()
        let base = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let record = PushKeyRecord(
            kid: base.kid, instanceOrigin: "not a url", accountID: base.accountID, accountGeneration: 1,
            bindGeneration: 1, privateKey: base.privateKey, authSecret: base.authSecret,
            vapidKeyHash: base.vapidKeyHash, state: .active, pendingRevoke: false, replacementRegistrationIDs: []
        )
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: payload(operation: "health.connect")),
            to: key.publicKey, authSecret: record.authSecret
        )
        let content = run(record: record, body: body)
        XCTAssertEqual(content.title, "Connect Apple Health?")
        XCTAssertEqual(content.body, "Open Avibe to review the request.")
    }

    /// The App renders no text for a Health refresh, and the instance must not
    /// push one (Product: no alert for a refresh). If one arrives anyway the
    /// extension cannot hide it: it keeps only the relay's own generic line,
    /// never the instance's title or body, and nothing of the request.
    func testTheAppRendersNoTextForARefresh() throws {
        let content = try process(payload(operation: "health.refresh", title: "Instance title", body: "Instance body"))
        XCTAssertEqual(content.title, "relay title", "the relay's generic line, not the instance's")
        XCTAssertEqual(content.body, "relay body")
        for text in [content.title, content.body] {
            XCTAssertFalse(text.contains("Instance"))
            XCTAssertFalse(text.contains("Health"))
        }
        XCTAssertEqual(content.threadIdentifier, "device:" + requestID)
    }

    func testTheInstancesOwnTitleAndBodyAreNeverShown() throws {
        let content = try process(
            payload(operation: "alarm.create", title: "EVIL title", body: "EVIL body", intent: intent(kind: "alarm"))
        )
        XCTAssertFalse(content.title.contains("EVIL"))
        XCTAssertFalse(content.body.contains("EVIL"))
        // Nor for a malformed intent.
        let bad = try process(payload(operation: "alarm.create", title: "EVIL title", body: "EVIL body", intent: nil))
        XCTAssertEqual(bad.title, "Create an Alarm?")
        XCTAssertEqual(bad.body, "Open Avibe to review the request.")
    }

    func testTheNotificationNamesItsRequestAndCarriesNoSecret() throws {
        let content = try process(payload(operation: "alarm.create", intent: intent(kind: "alarm")))
        XCTAssertEqual(content.threadIdentifier, "device:" + requestID)
        XCTAssertEqual(content.categoryIdentifier, PushNotificationProcessor.deviceRequestCategory)
        XCTAssertEqual(content.userInfo["request_id"] as? String, requestID)
        XCTAssertEqual(content.userInfo["instance_id"] as? String, instanceID)
        XCTAssertEqual(content.userInfo["operation"] as? String, "alarm.create")
        XCTAssertEqual(content.userInfo["account_id"] as? String, "acct-1")
        XCTAssertEqual(content.userInfo["instance_origin"] as? String, origin)
        // No URL to open and nothing that could authenticate anything.
        XCTAssertNil(content.userInfo["url"])
        for key in content.userInfo.keys.compactMap({ $0 as? String }) {
            for word in ["token", "bearer", "secret", "lease", "authorization", "intent"] {
                XCTAssertFalse(key.lowercased().contains(word), key)
            }
        }
    }

    // MARK: - What fits nothing

    func testAMalformedIntentGetsTheGenericTitleAndDeliveryContinues() throws {
        let good = intent(kind: "alarm")
        var variants: [String: [String: Any]?] = [:]
        variants["absent"] = .some(nil)
        variants["wrong kind"] = good.merging(["kind": "reminder"]) { $1 }
        variants["other instance"] = good.merging(["instance_id": "inst-2"]) { $1 }
        variants["other epoch"] = good.merging(["link_epoch": "ffffffffffffffffffffffffffffffff"]) { $1 }
        variants["integer epoch"] = good.merging(["link_epoch": 7]) { $1 }
        variants["bool epoch"] = good.merging(["link_epoch": true]) { $1 }
        variants["bad zone"] = good.merging(["time_zone": "Mars/Base"]) { $1 }
        variants["bad time"] = good.merging(["fire_at": "tomorrow"]) { $1 }
        variants["time with trailing text"] = good.merging(["fire_at": "2026-12-01T22:30:00Z and more"]) { $1 }
        variants["time without a zone"] = good.merging(["fire_at": "2026-12-01T22:30:00"]) { $1 }
        variants["impossible date"] = good.merging(["fire_at": "2026-02-30T22:30:00Z"]) { $1 }
        variants["empty title"] = good.merging(["title": "   "]) { $1 }
        variants["long title"] = good.merging(["title": String(repeating: "a", count: 201)]) { $1 }
        variants["numeric title"] = good.merging(["title": 5]) { $1 }
        variants["extra key"] = good.merging(["note": "x"]) { $1 }
        var missing = good
        missing.removeValue(forKey: "session_id")
        variants["missing key"] = missing
        for (name, value) in variants {
            let content = try process(payload(operation: "alarm.create", intent: value ?? nil))
            XCTAssertEqual(content.title, "Create an Alarm?", name)
            XCTAssertEqual(content.body, "Open Avibe to review the request.", name)
            XCTAssertFalse(content.body.contains("Wake up"), name)
            XCTAssertEqual(content.threadIdentifier, "device:" + requestID, name)
            XCTAssertEqual(content.userInfo["request_id"] as? String, requestID, name)
        }
    }

    /// The instance's epoch is a random 32-hex token, not a counter
    /// (`storage/device_channel_registry.py`): the envelope and its intent
    /// carry the same string, compared as a string. A number is not an epoch.
    func testTheEpochIsAnOpaqueStringComparedForEquality() throws {
        let content = try process(payload(operation: "alarm.create", intent: intent(kind: "alarm")))
        XCTAssertEqual(content.title, "Create an Alarm?")
        XCTAssertTrue(content.body.hasPrefix("“Wake up” at "), content.body)
        XCTAssertEqual(try process(payload(operation: "alarm.cancel")).title, "Remove this alarm")
        // An integer, whether 3 or "3" next to it, is not an epoch: the payload fits nothing.
        var number = payload(operation: "alarm.cancel")
        number["link_epoch"] = 3
        XCTAssertEqual(try process(number).title, "relay title")
        var mixed = payload(operation: "alarm.create", intent: intent(kind: "alarm").merging(["link_epoch": "3"]) { $1 })
        mixed["link_epoch"] = 3
        XCTAssertEqual(try process(mixed).title, "relay title")
        // Differing strings: the generic create line; a non-identifier: nothing.
        var differ = payload(operation: "alarm.create", intent: intent(kind: "alarm").merging(["link_epoch": "other"]) { $1 })
        XCTAssertEqual(try process(differ).body, "Open Avibe to review the request.")
        differ["link_epoch"] = "not an id!"
        XCTAssertEqual(try process(differ).title, "relay title")
        differ["link_epoch"] = String(repeating: "a", count: 129)
        XCTAssertEqual(try process(differ).title, "relay title")
    }

    /// The instance's own payloads: `tests/fixtures/device_channel_wire/push_*.json`
    /// (generated from the producer, #4631). Health connect has no title or body.
    func testTheProducersOwnPayloadsRender() throws {
        let create = try DeviceChannelWireFixture.json("push_alarm_create")["payload"] as? [String: Any] ?? [:]
        let cancel = try DeviceChannelWireFixture.json("push_alarm_cancel")["payload"] as? [String: Any] ?? [:]
        let health = try DeviceChannelWireFixture.json("push_health_connect")["payload"] as? [String: Any] ?? [:]
        XCTAssertNil(health["title"])
        XCTAssertNil(health["body"])
        let before = Date(timeIntervalSince1970: 1_796_040_000) // 2026-11-30T12:00:00Z
        let created = try process(create, now: before)
        XCTAssertEqual(created.title, "Create an Alarm?")
        XCTAssertTrue(created.body.hasPrefix("“Take medicine” at "), created.body)
        XCTAssertTrue(created.body.contains("5:00"), "13:00 UTC in Los Angeles is 5:00 AM: \(created.body)")
        XCTAssertEqual(created.userInfo["request_id"] as? String, create["request_id"] as? String)
        let removed = try process(cancel, now: before)
        XCTAssertEqual(removed.title, "Remove this alarm")
        XCTAssertEqual(removed.body, "Tap to remove it.")
        // No title and no body in the payload at all: the text is the extension's own.
        let connect = try process(health, now: before)
        XCTAssertEqual(connect.title, "Connect Apple Health?")
        XCTAssertEqual(connect.body, "home.example.com would like to sync your Health data.")
        XCTAssertEqual(connect.threadIdentifier, health["tag"] as? String)
        XCTAssertEqual(connect.userInfo["instance_id"] as? String, "inst_fixture_001")
        // Past its own deadline, the same payload shows nothing.
        XCTAssertEqual(try process(create, now: before.addingTimeInterval(86_400)).title, "relay title")
    }

    /// The extension compiles none of the App's `LinkEpoch`; its own check must
    /// agree with it on what an epoch is (a bounded string, never a number).
    func testTheExtensionsEpochCheckAgreesWithTheApps() throws {
        let values: [Any] = [
            "750ac853d220ba33ac1eb72f4280cc10", "a", "A-b_9", String(repeating: "a", count: 128), String(repeating: "a", count: 129),
            "", "a b", "é", "#", "a.b", 3, 3.0, true, NSNull(), ["e": 1],
        ]
        for value in values {
            var object = payload(operation: "alarm.cancel")
            object["link_epoch"] = value
            let rendered = try process(object).title == "Remove this alarm"
            XCTAssertEqual(rendered, LinkEpoch.valid(value) != nil, "\(value)")
        }
    }

    func testAnIntentOnAnotherKindOfRequestIsNotRendered() throws {
        let content = try process(payload(operation: "reminder.create", intent: intent(kind: "alarm")))
        XCTAssertEqual(content.title, "Add a Reminder?")
        XCTAssertEqual(content.body, "Open Avibe to review the request.")
    }

    func testAPayloadThatFitsNothingShowsNoRequestText() throws {
        let good = payload(operation: "alarm.create", intent: intent(kind: "alarm"))
        var cases: [String: [String: Any]] = [:]
        cases["unknown operation"] = good.merging(["operation": "device.wipe"]) { $1 }
        cases["a schedule's list"] = good.merging(["operation": "alarm.list"]) { $1 }
        cases["no operation"] = good.filter { $0.key != "operation" }
        cases["bad request id"] = good.merging(["request_id": "../x"]) { $1 }
        cases["unknown id prefix"] = good.merging(["request_id": "req_1", "tag": "device:req_1"]) { $1 }
        cases["tag of another request"] = good.merging(["tag": "device:dreq_ffffffffffffffffffffffffffffffff"]) { $1 }
        cases["no tag"] = good.filter { $0.key != "tag" }
        cases["no instance"] = good.filter { $0.key != "instance_id" }
        cases["no epoch"] = good.filter { $0.key != "link_epoch" }
        cases["no device"] = good.filter { $0.key != "device_id" }
        cases["no deadline"] = good.filter { $0.key != "expires_at" }
        cases["expired"] = good.merging(["expires_at": "2026-11-30T23:59:59Z"]) { $1 }
        cases["loose deadline"] = good.merging(["expires_at": "2026-12-01T23:00:00Z trailing"]) { $1 }
        let short = "dreq_0123"
        cases["prefix-only id"] = good.merging(["request_id": short, "tag": "device:" + short]) { $1 }
        let upper = "dreq_0123456789ABCDEF0123456789abcdef"
        cases["upper-case hex id"] = good.merging(["request_id": upper, "tag": "device:" + upper]) { $1 }
        let health = "mreq_0123456789abcdef0123456789abcdef"
        cases["a Health ID on an alarm"] = good.merging(["request_id": health, "tag": "device:" + health]) { $1 }
        let schedule = "ssr_" + String(repeating: "A", count: 24)
        cases["a schedule ID on Health"] = good.merging([
            "operation": "health.connect", "request_id": schedule, "tag": "device:" + schedule,
        ]) { $1 }
        cases["other kind"] = good.merging(["kind": "web.push"]) { $1 }
        for (name, object) in cases {
            let content = try process(object)
            XCTAssertEqual(content.title, "relay title", name)
            XCTAssertEqual(content.body, "relay body", name)
            XCTAssertEqual(content.threadIdentifier, "", name)
            XCTAssertEqual(content.categoryIdentifier, "", name)
            XCTAssertNil(content.userInfo["request_id"], name)
        }
    }

    func testUndecryptablePayloadsStayAsTheyAre() throws {
        let key = P256.KeyAgreement.PrivateKey()
        let other = P256.KeyAgreement.PrivateKey()
        let record = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: payload(operation: "alarm.cancel")),
            to: other.publicKey, authSecret: record.authSecret
        )
        let content = run(record: record, body: body)
        XCTAssertEqual(content.title, "relay title")
        XCTAssertEqual(content.threadIdentifier, "")
    }

    func testASignOutWhileRenderingLeavesTheGenericContent() throws {
        let key = P256.KeyAgreement.PrivateKey()
        let record = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: payload(operation: "alarm.create", intent: intent(kind: "alarm"))),
            to: key.publicKey, authSecret: record.authSecret
        )
        let keychain = InMemoryPushKeychainStore()
        try keychain.saveRecord(record)
        let generation = InMemoryPushGenerationStore()
        generation.generation = record.accountGeneration
        let content = UNMutableNotificationContent()
        content.title = "relay title"
        content.body = "relay body"
        content.userInfo = ["avibe": ["kid": record.kid, "ct": PushBase64URL.encode(body)]]
        // The account signs out (the shared generation moves) while the text is made.
        let result = PushNotificationProcessor(
            keychain: keychain, generationStore: generation, now: { Self.clock }, rendersDeviceRequests: true,
            localize: { generation.generation += 1; return DeviceRequestPushTests.english[$0] ?? $0 }, locale: enLocale
        ).process(content)
        XCTAssertEqual(result.title, "relay title")
        XCTAssertEqual(result.body, "relay body")
        XCTAssertEqual(result.threadIdentifier, "")
        XCTAssertNil(result.userInfo["request_id"])
        XCTAssertFalse(content.body.contains("Wake up"), "the content it was given is untouched too")
        XCTAssertEqual(content.title, "relay title")
    }

    // MARK: - The switch

    // A processor built with the switch off (the seam) leaves a device
    // request as it always was; the shipped default renders it.
    func testWhileTheSwitchIsOffADeviceRequestIsAsBefore() throws {
        let key = P256.KeyAgreement.PrivateKey()
        let record = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: payload(operation: "alarm.cancel")),
            to: key.publicKey, authSecret: record.authSecret
        )
        // The switch off: the relay's text stays; no thread, category or ID.
        let content = run(record: record, body: body, rendersDeviceRequests: false)
        XCTAssertEqual(content.title, "relay title")
        XCTAssertEqual(content.body, "relay body")
        XCTAssertEqual(content.threadIdentifier, "")
        XCTAssertEqual(content.categoryIdentifier, "")
        XCTAssertNil(content.userInfo["request_id"])
    }

    func testTheShippedProcessorRendersADeviceRequestWithoutBeingTold() throws {
        XCTAssertTrue(PushNotificationProcessor.rendersDeviceRequests)
        let key = P256.KeyAgreement.PrivateKey()
        let record = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: payload(operation: "alarm.cancel")),
            to: key.publicKey, authSecret: record.authSecret
        )
        // No `rendersDeviceRequests` argument: the extension's own default.
        let content = run(record: record, body: body, rendersDeviceRequests: nil)
        XCTAssertEqual(content.title, "Remove this alarm")
        XCTAssertEqual(content.categoryIdentifier, PushNotificationProcessor.deviceRequestCategory)
        XCTAssertEqual(content.userInfo["request_id"] as? String, requestID)
    }

    func testAnInstancePushRendersTheSameWithTheSwitchOnOrOff() throws {
        let key = P256.KeyAgreement.PrivateKey()
        let record = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let legacy: [String: Any] = [
            "title": "New message", "body": "Hello", "url": "/inbox", "tag": "session-1", "badge_count": 3,
        ]
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: legacy), to: key.publicKey, authSecret: record.authSecret
        )
        let off = run(record: record, body: body, rendersDeviceRequests: false)
        let on = run(record: record, body: body, rendersDeviceRequests: true)
        for content in [off, on] {
            XCTAssertEqual(content.title, "New message")
            XCTAssertEqual(content.body, "Hello")
            XCTAssertEqual(content.threadIdentifier, "session-1")
            XCTAssertEqual(content.categoryIdentifier, "")
            XCTAssertEqual(content.userInfo["url"] as? String, "/inbox")
        }
        XCTAssertEqual(off.userInfo as NSDictionary, on.userInfo as NSDictionary)
    }

    func testTheExtensionsSwitchIsTheReleaseSwitch() {
        // The extension does not compile `DeviceChannelRelease`; this fails if
        // only one of the two switches moves.
        XCTAssertEqual(PushNotificationProcessor.rendersDeviceRequests, DeviceChannelRelease.shipsV1)
    }

    // MARK: - The strings

    func testBothLanguagesHaveTheSameKeysAndArguments() throws {
        let en = try strings("en"), zh = try strings("zh-Hans")
        XCTAssertEqual(Set(en.keys), Set(zh.keys))
        for key in en.keys {
            XCTAssertEqual(placeholders(en[key] ?? ""), placeholders(zh[key] ?? ""), key)
        }
        XCTAssertEqual(en["AVIBE_PUSH_FALLBACK"], "New Avibe notification")
    }

    // MARK: - Helpers

    private func intent(kind: String) -> [String: Any] {
        [
            "kind": kind, "title": "Wake up", "fire_at": "2026-12-01T22:30:00Z", "time_zone": "Asia/Tokyo",
            "session_id": "ses_1", "instance_id": instanceID, "link_epoch": epoch,
        ]
    }

    private func payload(
        operation: String, title: String = "Avibe", body: String = "Open Avibe",
        intent: [String: Any]? = nil
    ) -> [String: Any] {
        var object: [String: Any] = [
            "kind": "device.request", "operation": operation, "request_id": requestID, "device_id": "dev-1",
            "link_epoch": epoch, "instance_id": instanceID, "expires_at": "2026-12-01T23:00:00Z",
            "title": title, "body": body, "tag": "device:" + requestID,
        ]
        if let intent { object["intent"] = intent }
        return object
    }

    private func makeRecord(key: P256.KeyAgreement.PrivateKey, authSecret: Data) -> PushKeyRecord {
        PushKeyRecord(
            kid: "kid-1", instanceOrigin: origin, accountID: "acct-1", accountGeneration: 1, bindGeneration: 1,
            privateKey: key.rawRepresentation, authSecret: authSecret, vapidKeyHash: String(repeating: "a", count: 64),
            state: .active, pendingRevoke: false, replacementRegistrationIDs: []
        )
    }

    private func process(
        _ object: [String: Any],
        now: Date? = nil,
        localize: @escaping (String) -> String = { DeviceRequestPushTests.english[$0] ?? $0 },
        locale: Locale? = nil
    ) throws -> UNNotificationContent {
        let key = P256.KeyAgreement.PrivateKey()
        let record = makeRecord(key: key, authSecret: Data(repeating: 7, count: 16))
        let body = try encrypt(
            JSONSerialization.data(withJSONObject: object), to: key.publicKey, authSecret: record.authSecret
        )
        return run(record: record, body: body, rendersDeviceRequests: true, now: now, localize: localize, locale: locale ?? enLocale)
    }

    private func run(
        record: PushKeyRecord, body: Data, rendersDeviceRequests: Bool? = true, now: Date? = nil,
        localize: @escaping (String) -> String = { DeviceRequestPushTests.english[$0] ?? $0 },
        locale: Locale? = nil
    ) -> UNNotificationContent {
        let keychain = InMemoryPushKeychainStore()
        try? keychain.saveRecord(record)
        let generation = InMemoryPushGenerationStore()
        generation.generation = record.accountGeneration
        let content = UNMutableNotificationContent()
        content.title = "relay title"
        content.body = "relay body"
        content.userInfo = ["avibe": ["kid": record.kid, "ct": PushBase64URL.encode(body)]]
        let processor = rendersDeviceRequests.map {
            PushNotificationProcessor(
                keychain: keychain, generationStore: generation, now: { now ?? Self.clock },
                rendersDeviceRequests: $0, localize: localize, locale: locale ?? enLocale
            )
        } ?? PushNotificationProcessor(
            keychain: keychain, generationStore: generation, now: { now ?? Self.clock },
            localize: localize, locale: locale ?? enLocale
        )
        return processor.process(content)
    }

    /// RFC 8291 aes128gcm, the sender's half, so a payload of any shape can
    /// go through the extension's real decryption.
    private func encrypt(_ plaintext: Data, to receiver: P256.KeyAgreement.PublicKey, authSecret: Data) throws -> Data {
        let sender = P256.KeyAgreement.PrivateKey()
        let salt = Data((0..<16).map { _ in UInt8.random(in: 0...255) })
        let shared = try sender.sharedSecretFromKeyAgreement(with: receiver)
        var keyInfo = Data("WebPush: info\u{0}".utf8)
        keyInfo.append(receiver.x963Representation)
        keyInfo.append(sender.publicKey.x963Representation)
        let ikm = shared.hkdfDerivedSymmetricKey(
            using: SHA256.self, salt: authSecret, sharedInfo: keyInfo, outputByteCount: 32
        )
        let cek = HKDF<SHA256>.deriveKey(
            inputKeyMaterial: ikm, salt: salt, info: Data("Content-Encoding: aes128gcm\u{0}".utf8), outputByteCount: 16
        )
        let nonce = HKDF<SHA256>.deriveKey(
            inputKeyMaterial: ikm, salt: salt, info: Data("Content-Encoding: nonce\u{0}".utf8), outputByteCount: 12
        ).withUnsafeBytes { Data($0) }
        var record = plaintext
        record.append(2)
        let sealed = try AES.GCM.seal(record, using: cek, nonce: AES.GCM.Nonce(data: nonce))
        var out = salt
        out.append(contentsOf: [0, 0, 16, 0, 65])
        out.append(sender.publicKey.x963Representation)
        out.append(sealed.ciphertext)
        out.append(sealed.tag)
        return out
    }

    private static let english: [String: String] = (try? stringsFile("en")) ?? [:]

    private func strings(_ language: String) throws -> [String: String] {
        try Self.stringsFile(language)
    }

    private static func stringsFile(_ language: String) throws -> [String: String] {
        // The extension's own files, read from the source tree.
        var url = URL(fileURLWithPath: #filePath)
        url.deleteLastPathComponent()
        url.deleteLastPathComponent()
        url.appendPathComponent("NotificationService/\(language).lproj/Localizable.strings")
        let table = try XCTUnwrap(NSDictionary(contentsOf: url) as? [String: String])
        return table
    }

    private func placeholders(_ text: String) -> [String] {
        text.components(separatedBy: "%").dropFirst().map { String($0.prefix(while: { $0 != "@" }) + "@") }
    }
}
