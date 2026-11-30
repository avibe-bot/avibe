import Foundation

/// Health requests an Agent made over the device channel (#4510,
/// docs/plans/device-channel.md, "Health requests"): each claim is taken
/// from the common request loop and carried out by Health on the claim's own
/// link, never on the legacy paths.
enum HealthRequestClaim {
    /// A metric list: unique names Health knows, in the order given.
    private static func metrics(_ value: Any?, allowEmpty: Bool = false) -> [String]? {
        guard let list = value as? [Any], list.count <= HealthQueryWindow.metrics.count else { return nil }
        let names = list.compactMap { $0 as? String }
        guard names.count == list.count, Set(names).count == names.count,
              Set(names).isSubset(of: Set(HealthQueryWindow.metrics)), allowEmpty || !names.isEmpty
        else {
            return nil
        }
        return names
    }

    /// `health.connect`: args exactly `metrics`, `confirmed_metrics` and an
    /// optional `replaces_device_name` (the instance's text: only its being
    /// text is checked here, and it is made safe where it is shown, so it
    /// never fails an approval). `health.refresh`: args exactly `metrics`.
    static func request(from claim: DeviceRequestClaim) -> HealthLinkRequest? {
        let replaces: String?
        let requested: [String]
        switch claim.operation {
        case .healthConnect:
            let keys = Set(claim.args.keys)
            guard keys == ["metrics", "confirmed_metrics"] || keys == ["metrics", "confirmed_metrics", "replaces_device_name"],
                  let list = metrics(claim.args["metrics"]), metrics(claim.args["confirmed_metrics"], allowEmpty: true) != nil,
                  claim.displayID != nil
            else {
                return nil
            }
            requested = list
            replaces = claim.args["replaces_device_name"] as? String
        case .healthRefresh:
            guard Set(claim.args.keys) == ["metrics"], let list = metrics(claim.args["metrics"]), claim.displayID == nil
            else {
                return nil
            }
            requested = list
            replaces = nil
        default:
            return nil
        }
        return HealthLinkRequest(
            id: claim.id, operation: claim.operation, leaseToken: claim.leaseToken, metrics: requested,
            displayID: claim.displayID, replacesName: replaces, accountID: claim.link.accountID,
            instanceID: claim.link.instanceID, origin: claim.link.origin, deviceID: claim.link.deviceID,
            link: "\(claim.link.deviceID)#\(claim.link.linkEpoch)"
        )
    }
}

extension HealthPageApproval {
    /// The longest proof this App accepts from the page.
    static let maxApprovalBytes = 512

    /// The page's answer, exactly `{approval, expires_at}`: a printable-ASCII
    /// token without spaces and an RFC 3339 time not already past. Anything
    /// else is no approval. The page is not trusted, and the token is never
    /// logged or kept: it goes only to the consent over the link.
    static func parse(_ answer: Any?, now: Date) -> HealthPageApproval? {
        guard let object = answer as? [String: Any], Set(object.keys) == ["approval", "expires_at"],
              let approval = object["approval"] as? String,
              (1...maxApprovalBytes).contains(approval.utf8.count),
              approval.utf8.allSatisfy({ (0x21...0x7E).contains($0) }),
              let text = object["expires_at"] as? String, text.utf8.count <= 64
        else {
            return nil
        }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let expiresAt = formatter.date(from: text) ?? ISO8601DateFormatter().date(from: text), expiresAt > now
        else {
            return nil
        }
        return HealthPageApproval(approval: approval, expiresAt: expiresAt)
    }
}

@MainActor
final class HealthRequestClaimHandler: DeviceRequestHandling {
    let operations: Set<DeviceRequestOperation> = [.healthConnect, .healthRefresh]
    private let health: @MainActor () -> HealthSyncCoordinator?
    private let approval: @MainActor (_ claim: DeviceRequestClaim, _ displayID: String) async -> HealthPageApproval?

    /// `approval` asks the claim's instance page for the signed approval of
    /// exactly the decision (`display_id`) the sheet showed.
    init(
        health: @escaping @MainActor () -> HealthSyncCoordinator?,
        approval: @escaping @MainActor (DeviceRequestClaim, String) async -> HealthPageApproval?
    ) {
        self.health = health
        self.approval = approval
    }

    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        // Not a claim Health can read, or no Health here: left to its lease.
        guard let health = health(), let request = HealthRequestClaim.request(from: claim) else { return }
        let outcome: HealthLinkOutcome
        switch claim.operation {
        case .healthConnect:
            outcome = await health.connectOnLink(request, hooks: HealthLinkHooks(
                presented: { Task { await reporter.presented(claim) } },
                approval: { [approval] displayID in await approval(claim, displayID) },
                consent: { approval in
                    await reporter.consent(claim, metrics: request.metrics, approval: approval)
                }
            ))
        case .healthRefresh:
            outcome = await health.refreshOnLink(request)
        default:
            return
        }
        switch outcome {
        case .receipt(let receipt):
            if await reporter.settle(claim, receipt: receipt) { health.receiptKept(requestID: claim.id) }
        case .leave:
            return
        case .claimAgain:
            reporter.claimAgain(claim)
        }
    }
}
