import Foundation
import UserNotifications

/// A `device.request` notification as the notification extension made it
/// (#4510, docs/plans/device-channel.md, "Notification delivery"): the names
/// of one request, never a token, and nothing that authorizes anything. A
/// tap or a foreground delivery only leads back to that one pending request:
/// the App then claims exactly its ID over the link of its instance, and the
/// instance decides whether it is still there.
struct DeviceRequestNotice: Equatable {
    let operation: DeviceRequestOperation
    let requestID: String
    let instanceID: String
    let accountID: String
    let instanceOrigin: String

    /// Whether it asks for a decision to be put in front of the person.
    var isCreate: Bool { operation == .alarmCreate || operation == .reminderCreate }

    /// nil unless every name is well formed and the request ID matches the
    /// operation's grammar. Not decided by the category or the text.
    static func parse(userInfo: [AnyHashable: Any]) -> DeviceRequestNotice? {
        guard userInfo["kind"] as? String == DeviceRequestPush.kind,
              let operation = (userInfo["operation"] as? String).flatMap(DeviceRequestOperation.init(rawValue:)),
              let requestID = DeviceRequestClaim.validRequestIdentifier(userInfo["request_id"], for: operation),
              let instanceID = DeviceRequestClaim.validIdentifier(userInfo["instance_id"]),
              let accountID = userInfo["account_id"] as? String, !accountID.isEmpty, accountID.utf8.count <= 256,
              let origin = userInfo["instance_origin"] as? String, !origin.isEmpty, origin.utf8.count <= 2048
        else {
            return nil
        }
        return DeviceRequestNotice(
            operation: operation, requestID: requestID, instanceID: instanceID, accountID: accountID,
            instanceOrigin: origin
        )
    }
}

/// What the App does with a request notification that arrives while it is in
/// front: try the exact claim and show the decision at once, and let the
/// banner through unless it was shown in time. The banner is the fallback, so
/// whatever the claim leased and could not show stays the lease of this
/// iPhone, claimable by its tap.
@MainActor
final class DeviceRequestForeground {
    static let shared = DeviceRequestForeground()

    /// How long the delivery waits for the decision to be on screen.
    static let patience: Duration = .seconds(3)
    static let bannerOptions: UNNotificationPresentationOptions = [.banner, .list, .sound]

    /// Claims exactly the notice's request and says whether its decision is
    /// now in front. Set by the App while it can.
    var present: (@MainActor (DeviceRequestNotice) async -> Bool)?

    private let sleep: (Duration) async throws -> Void

    init(sleep: @escaping (Duration) async throws -> Void = { try await Task.sleep(for: $0) }) {
        self.sleep = sleep
    }

    /// The presentation of `content` in front, or nil when it is not a
    /// request notification (the App's other rules apply). Only a create is
    /// tried: a removal or Health connect stays a banner, which a tap answers;
    /// a Health refresh stays silent.
    func options(for content: UNNotificationContent, enabled: Bool) async -> UNNotificationPresentationOptions? {
        guard enabled, let notice = DeviceRequestNotice.parse(userInfo: content.userInfo) else { return nil }
        // A refresh has no alert at all (Product): in front it stays silent, as
        // every request notification did before this PR.
        if notice.operation == .healthRefresh { return [] }
        guard notice.isCreate, let present else { return Self.bannerOptions }
        let sleep = sleep
        let patience = Self.patience
        return await withCheckedContinuation { (answer: CheckedContinuation<UNNotificationPresentationOptions, Never>) in
            var answered = false
            func resolve(_ options: UNNotificationPresentationOptions) {
                guard !answered else { return }
                answered = true
                answer.resume(returning: options)
            }
            // Not tied to the wait: a claim that is slower than the patience
            // goes on, and its decision may still come up under the banner.
            Task { @MainActor in resolve(await present(notice) ? [] : Self.bannerOptions) }
            Task { @MainActor in
                try? await sleep(patience)
                resolve(Self.bannerOptions)
            }
        }
    }
}
