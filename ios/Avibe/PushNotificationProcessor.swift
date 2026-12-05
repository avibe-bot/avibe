import CryptoKit
import Foundation
import UserNotifications

struct NativePushPayload: Decodable {
    let title: String
    let body: String
    let url: String
    let tag: String?
    let badgeCount: Int?
    let category: String?

    enum CodingKeys: String, CodingKey {
        case title
        case body
        case url
        case tag
        case badgeCount = "badge_count"
        case category
    }
}

struct PushNotificationProcessor {
    private let keychain: PushKeychainStoring
    private let generationStore: PushGenerationStoring
    private let now: () -> Date

    init(
        keychain: PushKeychainStoring,
        generationStore: PushGenerationStoring,
        now: @escaping () -> Date = Date.init,
        rendersDeviceRequests: Bool = PushNotificationProcessor.rendersDeviceRequests,
        localize: @escaping (String) -> String = { NSLocalizedString($0, comment: "") },
        locale: Locale = .current
    ) {
        self.keychain = keychain
        self.generationStore = generationStore
        self.now = now
        self.rendersDeviceRequests = rendersDeviceRequests
        self.localize = localize
        self.locale = locale
    }

    /// Whether a `device.request` push (#4510) is rendered from its operation.
    /// On, since the device channel ships; a request that fits nothing still
    /// shows no request text. Off, the extension would treat such a payload as
    /// it always did (it is not an instance push, so the relay's fallback
    /// stays). `DeviceChannelRelease.shipsV1` is not in the extension's
    /// target, so a test holds the two together.
    static let rendersDeviceRequests = true

    /// The category a request notification carries. It has no actions in v1:
    /// a tap opens native confirmation, nothing more.
    static let deviceRequestCategory = "bot.avibe.device.request"

    private let rendersDeviceRequests: Bool
    private let localize: (String) -> String
    private let locale: Locale

    func process(
        _ content: UNMutableNotificationContent
    ) -> UNMutableNotificationContent {
        let currentTime = now()
        guard
            let envelope = content.userInfo["avibe"] as? [AnyHashable: Any],
            let kid = envelope["kid"] as? String,
            let ciphertext = envelope["ct"] as? String,
            let ciphertextData = PushBase64URL.decode(ciphertext),
            let record = try? keychain.loadRecord(kid: kid),
            record.state == .active
                || (
                    record.state == .retiring
                        && !record.pendingRevoke
                        && record.retirementDeadline.map {
                            $0 > currentTime
                        } == true
                ),
            record.accountGeneration == generationStore.generation,
            let privateKey = try? P256KeyAgreementPrivateKey(
                rawRepresentation: record.privateKey
            ),
            let plaintext = try? WebPushAES128GCM.decrypt(
                ciphertextData,
                privateKey: privateKey.privateKey,
                authSecret: record.authSecret
            )
        else {
            return content
        }

        if rendersDeviceRequests,
           let object = try? JSONSerialization.jsonObject(with: plaintext) as? [String: Any],
           object["kind"] as? String == DeviceRequestPush.kind
        {
            // A request that fits nothing shows no request text at all.
            guard let request = DeviceRequestPush.parse(object, now: currentTime),
                  let candidate = content.mutableCopy() as? UNMutableNotificationContent
            else {
                return content
            }
            let rendered = renderDeviceRequest(request, into: candidate, record: record, kid: kid)
            // Last, as the released path does: a sign-out during rendering
            // leaves the untouched generic content, never the old account's text.
            guard generationStore.generation == record.accountGeneration else { return content }
            return rendered
        }

        guard let payload = try? JSONDecoder().decode(
            NativePushPayload.self,
            from: plaintext
        ), generationStore.generation == record.accountGeneration else {
            return content
        }

        content.title = payload.title
        content.body = payload.body
        if let badgeCount = payload.badgeCount {
            content.badge = NSNumber(value: badgeCount)
        }
        content.threadIdentifier = payload.tag ?? ""
        if let category = payload.category {
            content.categoryIdentifier = category
        }

        var userInfo = content.userInfo
        userInfo["url"] = payload.url
        userInfo["instance_origin"] = record.instanceOrigin
        userInfo["account_id"] = record.accountID
        userInfo["kid"] = kid
        content.userInfo = userInfo
        return content
    }

    /// The text comes from the operation and, for a create, its well-formed
    /// intent; the instance's own `title`/`body` are never used. The
    /// extension has no bearer and no link: this only renders. The App
    /// authenticates an exact-ID claim before anything is shown or done.
    private func renderDeviceRequest(
        _ request: DeviceRequestPush,
        into content: UNMutableNotificationContent,
        record: PushKeyRecord,
        kid: String
    ) -> UNMutableNotificationContent {
        switch request.operation {
        case .alarmCreate, .reminderCreate:
            let alarm = request.operation == .alarmCreate
            content.title = localize(alarm ? "DEVICE_ALARM_CREATE_TITLE" : "DEVICE_REMINDER_CREATE_TITLE")
            // No usable details: a line that asks to open the App, never any
            // part of the intent.
            content.body = request.intent.map {
                String(
                    format: localize("DEVICE_CREATE_BODY"),
                    locale: locale,
                    $0.title,
                    Self.timeText($0.fireAt, timeZone: $0.timeZone, locale: locale)
                )
            } ?? localize("DEVICE_FALLBACK_BODY")
        case .alarmCancel, .reminderCancel:
            // Generic: the instance sends no title or time of a cancel, and
            // the extension cannot read the App's record of the item.
            content.title = localize(
                request.operation == .alarmCancel ? "DEVICE_ALARM_CANCEL_TITLE" : "DEVICE_REMINDER_CANCEL_TITLE"
            )
            content.body = localize("DEVICE_CANCEL_BODY")
        case .healthConnect:
            // Generic, naming the instance by its host only: never a metric or
            // a value. The host is shown as the origin has it (a punycode
            // label stays punycode: showing the Unicode form safely needs the
            // address bar's spoof check, which is not available here).
            content.title = localize("DEVICE_HEALTH_CONNECT_TITLE")
            content.body = DeviceRequestPush.displayHost(origin: record.instanceOrigin).map {
                String(format: localize("DEVICE_HEALTH_CONNECT_BODY"), locale: locale, $0)
            } ?? localize("DEVICE_FALLBACK_BODY")
        case .healthRefresh:
            // No approved text: the relay's fallback stays.
            break
        }
        content.threadIdentifier = "device:" + request.requestID
        content.categoryIdentifier = Self.deviceRequestCategory
        // Names, never a token or a secret.
        var userInfo = content.userInfo
        userInfo["kind"] = DeviceRequestPush.kind
        userInfo["operation"] = request.operation.rawValue
        userInfo["request_id"] = request.requestID
        userInfo["instance_id"] = request.instanceID
        userInfo["instance_origin"] = record.instanceOrigin
        userInfo["account_id"] = record.accountID
        userInfo["kid"] = kid
        content.userInfo = userInfo
        return content
    }

    private static func timeText(_ date: Date, timeZone: TimeZone, locale: Locale) -> String {
        let formatter = DateFormatter()
        formatter.locale = locale
        formatter.timeZone = timeZone
        formatter.dateStyle = .medium
        formatter.timeStyle = .short
        return formatter.string(from: date)
    }
}

/// An encrypted `kind: device.request` payload (docs/plans/device-channel.md,
/// "Notification delivery"), decoded strictly. Only the operations below
/// render request text. Compiled into the notification extension, so it
/// depends on nothing else of the App.
struct DeviceRequestPush: Equatable {
    static let kind = "device.request"

    enum Operation: String, CaseIterable {
        case alarmCreate = "alarm.create"
        case alarmCancel = "alarm.cancel"
        case reminderCreate = "reminder.create"
        case reminderCancel = "reminder.cancel"
        case healthConnect = "health.connect"
        case healthRefresh = "health.refresh"
    }

    struct Intent: Equatable {
        let title: String
        let fireAt: Date
        let timeZone: TimeZone
    }

    let operation: Operation
    let requestID: String
    let instanceID: String
    /// Only a create's, and only when every field is well formed and agrees
    /// with the payload; otherwise nil (generic text).
    let intent: Intent?

    private static let maximumTitleLength = 200
    static let maximumHostLength = 80

    /// The instance's host as plain text for a notification line: untrusted
    /// like any name, so no control or format character (which could hide or
    /// reorder text), trimmed, and bounded. nil when nothing is left.
    static func displayHost(origin: String) -> String? {
        URL(string: origin)?.host.flatMap { sanitizedHostText($0.lowercased()) }
    }

    static func sanitizedHostText(_ text: String) -> String? {
        let kept = String(String.UnicodeScalarView(text.unicodeScalars.filter {
            switch $0.properties.generalCategory {
            case .control, .format, .lineSeparator, .paragraphSeparator: return false
            default: return true
            }
        }))
        let trimmed = kept.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        return String(trimmed.prefix(maximumHostLength))
    }

    /// nil when the payload fits nothing: not an allowlisted operation, no
    /// valid request or instance ID, or a tag that is not the request's.
    static func parse(_ object: [String: Any], now: Date) -> DeviceRequestPush? {
        guard let operation = (object["operation"] as? String).flatMap(Operation.init(rawValue:)),
              let requestID = requestIdentifier(object["request_id"], for: operation),
              object["tag"] as? String == "device:" + requestID,
              let instanceID = identifier(object["instance_id"]),
              identifier(object["device_id"]) != nil,
              let linkEpoch = epoch(object["link_epoch"]),
              // An envelope past its own deadline shows nothing.
              let expiresAt = (object["expires_at"] as? String).flatMap(instant), expiresAt > now
        else {
            return nil
        }
        var intent: Intent?
        if operation == .alarmCreate || operation == .reminderCreate {
            intent = parseIntent(
                object["intent"], operation: operation, instanceID: instanceID, linkEpoch: linkEpoch
            )
        }
        return DeviceRequestPush(operation: operation, requestID: requestID, instanceID: instanceID, intent: intent)
    }

    private static func parseIntent(
        _ value: Any?, operation: Operation, instanceID: String, linkEpoch: String
    ) -> Intent? {
        guard let intent = value as? [String: Any],
              Set(intent.keys) == ["kind", "title", "fire_at", "time_zone", "session_id", "instance_id", "link_epoch"],
              intent["kind"] as? String == (operation == .alarmCreate ? "alarm" : "reminder"),
              intent["instance_id"] as? String == instanceID,
              epoch(intent["link_epoch"]) == linkEpoch,
              identifier(intent["session_id"]) != nil || intent["session_id"] is NSNull,
              let rawTitle = intent["title"] as? String,
              let fireAt = (intent["fire_at"] as? String).flatMap(instant),
              let zoneName = intent["time_zone"] as? String, (1...100).contains(zoneName.count),
              let timeZone = TimeZone(identifier: zoneName)
        else {
            return nil
        }
        let title = rawTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !title.isEmpty, title.count <= maximumTitleLength else { return nil }
        return Intent(title: title, fireAt: fireAt, timeZone: timeZone)
    }

    /// The App's grammar (`DeviceRequestClaim.validRequestIdentifier`): a
    /// `dreq_` + 32 lowercase hex for any operation, `ssr_` + 24 base64url for
    /// a schedule's, `mreq_` + 32 lowercase hex for Health's.
    static func requestIdentifier(_ value: Any?, for operation: Operation) -> String? {
        guard let value = value as? String else { return nil }
        func hex(_ rest: Substring) -> Bool {
            rest.utf8.count == 32 && rest.utf8.allSatisfy { ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66) }
        }
        func base64url(_ rest: Substring) -> Bool {
            rest.utf8.count == 24 && rest.utf8.allSatisfy {
                ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x41 && $0 <= 0x5A) || ($0 >= 0x61 && $0 <= 0x7A) || $0 == 0x2D || $0 == 0x5F
            }
        }
        let health = operation == .healthConnect || operation == .healthRefresh
        if value.hasPrefix("dreq_"), hex(value.dropFirst(5)) { return value }
        if !health, value.hasPrefix("ssr_"), base64url(value.dropFirst(4)) { return value }
        if health, value.hasPrefix("mreq_"), hex(value.dropFirst(5)) { return value }
        return nil
    }

    private static func identifier(_ value: Any?) -> String? {
        guard let value = value as? String, (1...128).contains(value.utf8.count),
              value.utf8.allSatisfy({
                  ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x41 && $0 <= 0x5A) || ($0 >= 0x61 && $0 <= 0x7A)
                      || $0 == 0x2D || $0 == 0x5F || $0 == 0x2E
              })
        else {
            return nil
        }
        return value
    }

    /// The link's management epoch: an opaque string (the instance issues a
    /// random 32-hex token), 1 to 128 characters of letters, digits, `-` and
    /// `_`, compared only for equality between the envelope and its intent.
    /// Never a JSON number (the App's own epoch is string-only).
    private static func epoch(_ value: Any?) -> String? {
        guard let value = value as? String, (1...128).contains(value.utf8.count),
              value.utf8.allSatisfy({
                  ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x41 && $0 <= 0x5A) || ($0 >= 0x61 && $0 <= 0x7A)
                      || $0 == 0x2D || $0 == 0x5F
              })
        else {
            return nil
        }
        return value
    }

    /// A full RFC 3339 instant: date, time with seconds, and a zone, with
    /// nothing before or after it.
    private static func instant(_ value: String) -> Date? {
        guard value.range(
            of: #"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})$"#, options: .regularExpression
        ) != nil else {
            return nil
        }
        // The formatter rolls an impossible date over (Feb 30 to Mar 3): the
        // calendar date and the clock must exist as written.
        let digits = value.prefix(19).split(whereSeparator: { !$0.isNumber }).compactMap { Int($0) }
        guard digits.count == 6 else { return nil }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        guard DateComponents(
            calendar: calendar, year: digits[0], month: digits[1], day: digits[2], hour: digits[3], minute: digits[4],
            second: digits[5]
        ).isValidDate, digits[3] < 24, digits[4] < 60, digits[5] < 60 else {
            return nil
        }
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if let date = fractional.date(from: value) { return date }
        let ordinary = ISO8601DateFormatter()
        ordinary.formatOptions = [.withInternetDateTime]
        return ordinary.date(from: value)
    }
}

private struct P256KeyAgreementPrivateKey {
    let privateKey: CryptoKit.P256.KeyAgreement.PrivateKey

    init(rawRepresentation: Data) throws {
        privateKey = try CryptoKit.P256.KeyAgreement.PrivateKey(
            rawRepresentation: rawRepresentation
        )
    }
}
