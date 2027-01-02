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

    /// The decision stays open until the request's own deadline, like a
    /// schedule confirmation: the claim's lease (60 s on the instance) is no
    /// bound for it, nor for the page's approval or the consent. The proof's
    /// own 120 s is the real bound from approval to consent.
    static func consentNotAfter(proofExpiresAt: Date, claim: DeviceRequestClaim) -> Date {
        min(proofExpiresAt, claim.deadlineAt)
    }

    /// Seconds before the request's deadline reserved after a page approval
    /// finishes, and the shortest usable page-approval budget.
    static let approvalTailSeconds: TimeInterval = 5
    static let minimumApprovalBudgetSeconds: TimeInterval = 1
    /// Shortest remaining lifetime for which `approvalBudget` can still ask
    /// the page (`approvalTailSeconds + minimumApprovalBudgetSeconds`).
    static let approvalHeadroomSeconds: TimeInterval = approvalTailSeconds + minimumApprovalBudgetSeconds

    /// How long the page is given for its approval: at most `limit`, and
    /// `approvalTailSeconds` before the request ends; nil when there is no time for it.
    static func approvalBudget(now: Date, claim: DeviceRequestClaim, limit: TimeInterval) -> TimeInterval? {
        let budget = min(limit, claim.deadlineAt.timeIntervalSince(now) - approvalTailSeconds)
        return budget >= minimumApprovalBudgetSeconds ? budget : nil
    }

    /// `health.connect`: args exactly `metrics`, `confirmed_metrics` and an
    /// optional `replaces_device_name` (the instance's text: only its being
    /// text is checked here, and it is made safe where it is shown, so it
    /// never fails an approval). `health.refresh`: args exactly `metrics`.
    static func request(from claim: DeviceRequestClaim) -> HealthLinkRequest? {
        let replaces: String?
        let requested: [String]
        var confirmed: [String] = []
        switch claim.operation {
        case .healthConnect:
            let keys = Set(claim.args.keys)
            guard keys == ["metrics", "confirmed_metrics"] || keys == ["metrics", "confirmed_metrics", "replaces_device_name"],
                  let list = metrics(claim.args["metrics"]), let already = metrics(claim.args["confirmed_metrics"], allowEmpty: true),
                  claim.displayID != nil
            else {
                return nil
            }
            requested = list
            confirmed = already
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
            displayID: claim.displayID, replacesName: replaces, expiresAt: claim.deadlineAt,
            accountID: claim.link.accountID,
            instanceID: claim.link.instanceID, origin: claim.link.origin, deviceID: claim.link.deviceID,
            link: "\(claim.link.deviceID)#\(claim.link.linkEpoch)", confirmedMetrics: confirmed
        )
    }
}

extension HealthPageApproval {
    /// The longest proof this App accepts from the page.
    static let maxApprovalBytes = 512

    /// A complete RFC 3339 time (`T`, a zone, a calendar-valid date and a
    /// time of day), nothing before or after it.
    static func rfc3339(_ text: String) -> Date? {
        let pattern = #"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,9})?(Z|[+-](\d{2}):(\d{2}))$"#
        guard text.utf8.count <= 64, let match = text.range(of: pattern, options: .regularExpression),
              match == text.startIndex..<text.endIndex
        else {
            return nil
        }
        let numbers = text.split(whereSeparator: { !$0.isNumber }).prefix(6).compactMap { Int($0) }
        guard numbers.count == 6 else { return nil }
        var parts = DateComponents()
        parts.year = numbers[0]; parts.month = numbers[1]; parts.day = numbers[2]
        parts.hour = numbers[3]; parts.minute = numbers[4]; parts.second = numbers[5]
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        guard numbers[3] <= 23, numbers[4] <= 59, numbers[5] <= 59, calendar.date(from: parts) != nil,
              calendar.dateComponents([.year, .month, .day], from: calendar.date(from: parts)!)
                  == DateComponents(year: numbers[0], month: numbers[1], day: numbers[2])
        else {
            return nil
        }
        if text.last != "Z" {
            let offset = text.suffix(5).split(separator: ":").compactMap { Int($0) }
            guard offset.count == 2, offset[0] <= 23, offset[1] <= 59 else { return nil }
        }
        // Any number of fractional digits (up to nine), read apart from the
        // whole-second time the formatter parses.
        var whole = text
        var fraction = 0.0
        if let dot = text.firstIndex(of: ".") {
            let digits = text[text.index(after: dot)...].prefix(while: { $0.isASCII && $0.isNumber })
            whole = String(text[..<dot]) + String(text[text.index(dot, offsetBy: 1 + digits.count)...])
            fraction = Double("0." + digits) ?? 0
        }
        return ISO8601DateFormatter().date(from: whole).map { $0.addingTimeInterval(fraction) }
    }

    /// The page's answer, exactly `{approval, expires_at}`: a printable-ASCII
    /// token without spaces and a complete RFC 3339 time not already past.
    /// Anything else is no approval. The page is not trusted, and the token is
    /// never logged or kept: it goes only to the consent over the link.
    static func parse(_ answer: Any?, now: Date) -> HealthPageApproval? {
        guard let object = answer as? [String: Any], Set(object.keys) == ["approval", "expires_at"],
              let approval = object["approval"] as? String,
              (1...maxApprovalBytes).contains(approval.utf8.count),
              approval.utf8.allSatisfy({ (0x21...0x7E).contains($0) }),
              let text = object["expires_at"] as? String, let expiresAt = rfc3339(text), expiresAt > now
        else {
            return nil
        }
        return HealthPageApproval(approval: approval, expiresAt: expiresAt)
    }
}

extension HealthPageAnswer {
    /// What the page's wrapper returned across the bridge: one bounded string
    /// (the approval as JSON, or `source_changed`). Anything else is nothing.
    static func parse(wire: Any?, now: Date) -> HealthPageAnswer? {
        guard let text = wire as? String, text.utf8.count <= 1024 else { return nil }
        if text == "source_changed" { return .sourceChanged }
        guard let data = text.data(using: .utf8), let object = try? JSONSerialization.jsonObject(with: data) else { return nil }
        return parse(object, now: now)
    }

    /// The page's answer: the approval, or exactly `{error: "source_changed"}`
    /// (the signed approval endpoint's typed 409). Anything else is nothing.
    static func parse(_ answer: Any?, now: Date) -> HealthPageAnswer? {
        if let object = answer as? [String: Any], Set(object.keys) == ["error"], object["error"] as? String == "source_changed" {
            return .sourceChanged
        }
        return HealthPageApproval.parse(answer, now: now).map { .approval($0) }
    }
}

@MainActor
final class HealthRequestClaimHandler: DeviceRequestHandling {
    let operations: Set<DeviceRequestOperation> = [.healthConnect, .healthRefresh]
    private let health: @MainActor () -> HealthSyncCoordinator?
    private let approval: @MainActor (_ claim: DeviceRequestClaim, _ displayID: String) async -> HealthPageAnswer?
    private let canPresent: @MainActor (_ instanceID: String) -> Bool
    private let isInFront: @MainActor () -> Bool
    private let onFinished: (@MainActor (_ requestID: String) -> Void)?
    private let onClaimAgain: (@MainActor (_ requestID: String, _ deadlineAt: Date) -> Void)?

    /// `approval` asks the claim's instance page for the signed approval of
    /// exactly the decision (`display_id`) the sheet showed.
    init(
        health: @escaping @MainActor () -> HealthSyncCoordinator?,
        canPresent: @escaping @MainActor (String) -> Bool,
        isInFront: @escaping @MainActor () -> Bool,
        approval: @escaping @MainActor (DeviceRequestClaim, String) async -> HealthPageAnswer?,
        onFinished: (@MainActor (_ requestID: String) -> Void)? = nil,
        onClaimAgain: (@MainActor (_ requestID: String, _ deadlineAt: Date) -> Void)? = nil
    ) {
        self.health = health
        self.canPresent = canPresent
        self.isInFront = isInFront
        self.approval = approval
        self.onFinished = onFinished
        self.onClaimAgain = onClaimAgain
    }

    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        // Not a claim Health can read, or no Health here: left to its lease.
        guard let health = health(), let request = HealthRequestClaim.request(from: claim) else {
            if claim.operation == .healthConnect {
                onFinished?(claim.id)
            }
            return
        }
        let outcome: HealthLinkOutcome
        switch claim.operation {
        case .healthConnect:
            // The claim may have waited (a held poll): a decision is put in
            // front of the person only if it can be now.
            guard canPresent(claim.link.instanceID) else {
                onFinished?(claim.id)
                return
            }
            outcome = await health.connectOnLink(request, hooks: HealthLinkHooks(
                presented: { Task { await reporter.presented(claim) } },
                approval: { [approval] displayID in await approval(claim, displayID) },
                consent: { page in
                    // Sent only while the proof and the request are both still
                    // open (the loop checks again as it sends).
                    await reporter.consent(
                        claim, metrics: request.metrics, approval: page.approval,
                        notAfter: HealthRequestClaim.consentNotAfter(proofExpiresAt: page.expiresAt, claim: claim)
                    )
                },
                isOpen: { reporter.isOpen(claim) },
                retryFloor: { reporter.retryFloor(for: claim) },
                isInFront: isInFront
            ))
        case .healthRefresh:
            outcome = await health.refreshOnLink(request)
        default:
            return
        }
        switch outcome {
        case .receipt(let receipt):
            if await reporter.settle(claim, receipt: receipt) { health.receiptKept(requestID: claim.id) }
            if claim.operation == .healthConnect {
                onFinished?(claim.id)
            }
        case .leave:
            if claim.operation == .healthConnect {
                onFinished?(claim.id)
            }
            return
        case .claimAgain:
            // The decision changed (`source_changed`): drop Account pre-approval so the
            // refreshed claim presents the updated sheet, keep the Account connection
            // context alive until the second claim settles or the request's deadline elapses.
            health.setAccountPreApprovedRequestID(nil)
            if claim.operation == .healthConnect {
                onClaimAgain?(claim.id, claim.deadlineAt)
            }
            reporter.claimAgain(claim)
        }
    }
}
