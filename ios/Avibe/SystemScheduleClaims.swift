import Foundation

/// Alarms and reminders an Agent asked for over the device channel (#4510,
/// docs/plans/device-channel.md, "Schedule"): each claim becomes the same
/// system schedule request the page's bridge used to hand over, carried out
/// through the same confirmation, ledger and receipts, bound to the link it
/// came over instead of a page.
enum SystemScheduleClaim {
    static func kind(_ operation: DeviceRequestOperation) -> SystemScheduleKind? {
        switch operation {
        case .alarmCreate, .alarmCancel: return .alarm
        case .reminderCreate, .reminderCancel: return .reminder
        case .healthConnect, .healthRefresh: return nil
        }
    }

    /// `alarm.create` / `reminder.create`: args `{title, fire_at, time_zone}`.
    /// The item ID is the native operation ID, the request ID the attempt.
    static func request(from claim: DeviceRequestClaim) -> SystemScheduleRequest? {
        guard claim.operation == .alarmCreate || claim.operation == .reminderCreate,
              let kind = kind(claim.operation),
              let itemID = claim.itemID,
              let sessionID = claim.sessionID,
              Set(claim.args.keys) == ["title", "fire_at", "time_zone"]
        else {
            return nil
        }
        // Validated as the page's request was; the deadline is then taken as
        // decoded, to the fraction of a second.
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let parsed = SystemScheduleRequest.parse([
            "requestId": claim.id,
            "operationId": itemID,
            "kind": kind.rawValue,
            "title": claim.args["title"] as Any,
            "fireAt": claim.args["fire_at"] as Any,
            "timeZone": claim.args["time_zone"] as Any,
            "recurrence": NSNull(),
            "instanceId": claim.link.instanceID,
            "sessionId": sessionID,
            "expiresAt": formatter.string(from: claim.deadlineAt),
        ]) else {
            return nil
        }
        // The request's admission deadline, not the lease's expiry: a
        // confirmation after the lease and before it is not `expired`.
        return SystemScheduleRequest(
            requestID: parsed.requestID, operationID: parsed.operationID, kind: parsed.kind, title: parsed.title,
            fireAt: parsed.fireAt, timeZoneIdentifier: parsed.timeZoneIdentifier, instanceID: parsed.instanceID,
            sessionID: parsed.sessionID, expiresAt: claim.deadlineAt
        )
    }

    /// `alarm.cancel` / `reminder.cancel`: args `{purpose: "user"}`, the
    /// original bound item, from an originating Session (any Session of the
    /// owner may manage the item).
    static func cancel(from claim: DeviceRequestClaim) -> SystemScheduleCancelRequest? {
        guard claim.operation == .alarmCancel || claim.operation == .reminderCancel,
              let kind = kind(claim.operation),
              let itemID = claim.itemID,
              claim.sessionID != nil,
              claim.args.count == 1, claim.args["purpose"] as? String == "user"
        else {
            return nil
        }
        return SystemScheduleCancelRequest.parse([
            "requestId": claim.id,
            "operationId": itemID,
            "kind": kind.rawValue,
            "purpose": "user",
        ])
    }

    /// Whether a receipt settles the claimed request. One that only says
    /// this iPhone could not take it up now (another confirmation is up, its
    /// link or account changed, the local ledger cannot be read or written)
    /// leaves it to its lease: there is no terminal receipt for
    /// `local_state_write_failed`, and a stale claim is not the Agent's
    /// failure.
    static func settles(_ receipt: [String: Any]) -> Bool {
        if receipt["state"] as? String == SystemScheduleState.staleContext.rawValue { return false }
        let code = (receipt["error"] as? [String: Any])?["code"] as? String
        return !["confirmation_in_progress", "local_state_unavailable", "local_state_write_failed", "stale_context"]
            .contains(code ?? "")
    }
}

@MainActor
final class SystemScheduleClaimHandler: DeviceRequestHandling {
    let operations: Set<DeviceRequestOperation> = [.alarmCreate, .alarmCancel, .reminderCreate, .reminderCancel]
    private let carryOut: @MainActor (DeviceRequestClaim, DeviceRequestReporter) async -> Void

    init(carryOut: @escaping @MainActor (DeviceRequestClaim, DeviceRequestReporter) async -> Void) {
        self.carryOut = carryOut
    }

    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        await carryOut(claim, reporter)
    }
}

/// The old page bridge once this App announces the device channel (#4510
/// D1): a binding marked v1 never acts on it; one never classified acts only
/// on fresh positive legacy evidence from the exact verified document the
/// call came from, read once per document and checked again after the read.
@MainActor
final class LegacyBridgeGate {
    private struct Document: Equatable {
        let accountID: String
        let instanceID: String
        let webView: UUID
        let epoch: Int
    }

    private let isMarked: @MainActor (_ accountID: String, _ instanceID: String) -> Bool
    private let isVerified: @MainActor (SystemScheduleContext) -> Bool
    private let readEvidence: @MainActor (SystemScheduleContext) async -> Bool?
    private let isCurrent: @MainActor (SystemScheduleContext) -> Bool
    private var known: (document: Document, legacy: Bool)?

    /// `isVerified`: the document is still the verified live document of its
    /// instance in its navigation generation. `readEvidence`: that
    /// document's own version answer (true legacy, false v1, nil none).
    /// `isCurrent`: account, binding and document unchanged.
    init(
        isMarked: @escaping @MainActor (String, String) -> Bool,
        isVerified: @escaping @MainActor (SystemScheduleContext) -> Bool,
        readEvidence: @escaping @MainActor (SystemScheduleContext) async -> Bool?,
        isCurrent: @escaping @MainActor (SystemScheduleContext) -> Bool
    ) {
        self.isMarked = isMarked
        self.isVerified = isVerified
        self.readEvidence = readEvidence
        self.isCurrent = isCurrent
    }

    func mayAct(_ context: SystemScheduleContext) async -> Bool {
        guard context.link == nil, let webView = context.webViewIdentity,
              !isMarked(context.accountID, context.instanceID),
              isVerified(context)
        else {
            return false
        }
        let document = Document(
            accountID: context.accountID, instanceID: context.instanceID, webView: webView,
            epoch: context.navigationEpoch
        )
        if let known, known.document == document { return known.legacy }
        let evidence = await readEvidence(context)
        // The same verified document, account and binding as before the read.
        guard let legacy = evidence, isCurrent(context), isVerified(context) else { return false }
        known = (document, legacy)
        return legacy
    }
}
