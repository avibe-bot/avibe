import Foundation

/// The device channel's requests, the App half (#4510,
/// docs/plans/device-channel.md, "Requests, claims and receipts"): native
/// claims what an Agent asked of this iPhone over its link, hands each
/// request to the handler for its operation, and settles it with a
/// receipt that survives a relaunch until the instance has it.
enum DeviceRequestOperation: String, CaseIterable {
    case alarmCreate = "alarm.create"
    case alarmCancel = "alarm.cancel"
    case reminderCreate = "reminder.create"
    case reminderCancel = "reminder.cancel"
    case healthConnect = "health.connect"
    case healthRefresh = "health.refresh"

    /// Health requests carry no item.
    var hasItem: Bool { self != .healthConnect && self != .healthRefresh }
    /// Operations gated behind `allow_create` on claim.
    var isCreate: Bool { self == .alarmCreate || self == .reminderCreate || self == .healthConnect }
}

/// One request leased to this iPhone.
struct DeviceRequestClaim {
    let id: String
    let operation: DeviceRequestOperation
    let itemID: String?
    let sessionID: String?
    let generation: Int
    let leaseToken: String
    /// The request's admission deadline: after it no effect starts, and the
    /// request is reported `expired`.
    let deadlineAt: Date
    /// When this iPhone's lease of it ends; that alone never ends the
    /// request.
    let leaseExpiresAt: Date
    let args: [String: Any]
    /// `health.connect` only: the opaque commitment (32 lowercase hex) to the
    /// decision this claim asks to show. The sheet that is shown freezes it,
    /// and the signed approval carries exactly it.
    let displayID: String?
    /// The link it was claimed over.
    let link: DeviceLinkUse

    /// The lease, scoped to the link that issued it (account, instance,
    /// management epoch): lease tokens are opaque per instance.
    var leaseKey: DeviceLeaseKey {
        DeviceLeaseKey(accountID: link.accountID, instanceID: link.instanceID, linkEpoch: link.linkEpoch, token: leaseToken)
    }

    static func validIdentifier(_ value: Any?) -> String? {
        guard let value = value as? String, (1...128).contains(value.utf8.count),
              value.utf8.allSatisfy({ byte in
                  (byte >= 0x30 && byte <= 0x39) || (byte >= 0x41 && byte <= 0x5A)
                      || (byte >= 0x61 && byte <= 0x7A) || byte == 0x2D || byte == 0x5F || byte == 0x2E
              })
        else {
            return nil
        }
        return value
    }

    /// An item ID: a new request's `dreq_` ID, or a migrated item's original
    /// Agent-supplied operation ID, in the predecessor's own grammar (1–200
    /// characters, no surrounding space, no control or format characters).
    static func validItemIdentifier(_ value: Any?) -> String? {
        guard let value = value as? String, !value.isEmpty, value.unicodeScalars.count <= 200,
              value == value.trimmingCharacters(in: .whitespacesAndNewlines),
              !value.unicodeScalars.contains(where: {
                  $0.properties.generalCategory == .control || $0.properties.generalCategory == .format
              })
        else {
            return nil
        }
        return value
    }

    /// A request ID: a new `dreq_` + 32 lowercase hex for any operation, or a
    /// migrated one in its predecessor's format: `ssr_` + 24 base64url for a
    /// schedule, `mreq_` + 32 lowercase hex for Health.
    static func validRequestIdentifier(_ value: Any?, for operation: DeviceRequestOperation) -> String? {
        guard let value = value as? String else { return nil }
        func hex(_ rest: Substring) -> Bool {
            rest.utf8.count == 32 && rest.utf8.allSatisfy { ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66) }
        }
        func base64url(_ rest: Substring) -> Bool {
            rest.utf8.count == 24 && rest.utf8.allSatisfy {
                ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x41 && $0 <= 0x5A) || ($0 >= 0x61 && $0 <= 0x7A) || $0 == 0x2D || $0 == 0x5F
            }
        }
        if value.hasPrefix("dreq_"), hex(value.dropFirst(5)) { return value }
        if operation.hasItem, value.hasPrefix("ssr_"), base64url(value.dropFirst(4)) { return value }
        if !operation.hasItem, value.hasPrefix("mreq_"), hex(value.dropFirst(5)) { return value }
        return nil
    }

    /// A non-negative JSON integer that fits an Int (no float, no bool).
    static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFNumberGetTypeID(),
              !CFNumberIsFloatType(number), number.int64Value >= 0,
              number.stringValue == String(number.int64Value)
        else {
            return nil
        }
        return Int(exactly: number.int64Value)
    }

    /// A claim the instance answered for `link`, or nil when any field is
    /// out of shape or names another instance, device or link epoch.
    /// The claim envelope's keys (#4517 L35 as amended); nothing else, and
    /// never the retired `expires_at`.
    static let keys: Set<String> = [
        "id", "operation", "item_id", "instance_id", "device_id", "link_epoch", "session_id",
        "generation", "lease_token", "deadline_at", "lease_expires_at", "args",
    ]

    /// The key set of one operation's envelope: the common keys, and for
    /// `health.connect` alone a top-level `display_id` (required there,
    /// refused on every other operation).
    static func keys(for operation: DeviceRequestOperation) -> Set<String> {
        operation == .healthConnect ? keys.union(["display_id"]) : keys
    }

    /// 128 bits in lowercase hex.
    static func validDisplayID(_ value: Any?) -> String? {
        guard let value = value as? String, DeviceRequestLoop.isGrantID(value) else { return nil }
        return value
    }

    static func parse(_ object: [String: Any], link: DeviceLinkUse) -> DeviceRequestClaim? {
        // Exactly these keys: a field the envelope has may be null, but is
        // never left out.
        guard let named = (object["operation"] as? String).flatMap(DeviceRequestOperation.init(rawValue:)),
              Set(object.keys) == keys(for: named)
        else {
            return nil
        }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let plain = ISO8601DateFormatter()
        guard
            let operation = (object["operation"] as? String).flatMap(DeviceRequestOperation.init(rawValue:)),
            let id = validRequestIdentifier(object["id"], for: operation),
            object["instance_id"] as? String == link.instanceID,
            object["device_id"] as? String == link.deviceID,
            LinkEpoch.valid(object["link_epoch"]) == link.linkEpoch,
            let generation = integer(object["generation"]),
            let leaseToken = object["lease_token"] as? String,
            (1...256).contains(leaseToken.utf8.count),
            let deadline = object["deadline_at"] as? String,
            let deadlineAt = formatter.date(from: deadline) ?? plain.date(from: deadline),
            let leaseExpiry = object["lease_expires_at"] as? String,
            let leaseExpiresAt = formatter.date(from: leaseExpiry) ?? plain.date(from: leaseExpiry),
            let args = object["args"] as? [String: Any]
        else {
            return nil
        }
        var displayID: String?
        if operation == .healthConnect {
            guard let valid = validDisplayID(object["display_id"]) else { return nil }
            displayID = valid
        }
        let itemID = validItemIdentifier(object["item_id"])
        guard operation.hasItem ? itemID != nil : object["item_id"] is NSNull
        else {
            return nil
        }
        // A newly allocated create's request ID is its item ID (contract
        // L29); a migrated one keeps its own attempt ID (L40, L74).
        if operation == .alarmCreate || operation == .reminderCreate, id.hasPrefix("dreq_"), itemID != id { return nil }
        let sessionID: String?
        if object["session_id"] is NSNull {
            sessionID = nil
        } else {
            guard let valid = validIdentifier(object["session_id"]) else { return nil }
            sessionID = valid
        }
        return DeviceRequestClaim(
            id: id, operation: operation, itemID: itemID, sessionID: sessionID, generation: generation,
            leaseToken: leaseToken, deadlineAt: deadlineAt, leaseExpiresAt: leaseExpiresAt, args: args,
            displayID: displayID, link: link
        )
    }
}

struct DeviceLeaseKey: Hashable {
    let accountID: String
    let instanceID: String
    let linkEpoch: String
    let token: String
}

/// What carries out one kind of request (schedules, Health).
@MainActor
protocol DeviceRequestHandling: AnyObject {
    var operations: Set<DeviceRequestOperation> { get }
    /// A request leased to this iPhone. The handler says when it presents
    /// the decision and settles it through `reporter`; a request it cannot
    /// carry out now it leaves to its lease.
    func handle(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async
}

// MARK: - Receipts

/// A receipt waiting for its instance.
struct DeviceResultEntry: Codable, Equatable {
    let accountID: String
    let instanceID: String
    let linkEpoch: String
    let id: String
    let operation: String
    let itemID: String?
    let generation: Int
    let leaseToken: String
    /// The receipt, as JSON.
    let receipt: Data

    private enum CodingKeys: String, CodingKey {
        case accountID, instanceID, linkEpoch, id, operation, itemID, generation, leaseToken, receipt
    }

    init(
        accountID: String, instanceID: String, linkEpoch: String, id: String, operation: String,
        itemID: String?, generation: Int, leaseToken: String, receipt: Data
    ) {
        self.accountID = accountID
        self.instanceID = instanceID
        self.linkEpoch = linkEpoch
        self.id = id
        self.operation = operation
        self.itemID = itemID
        self.generation = generation
        self.leaseToken = leaseToken
        self.receipt = receipt
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        accountID = try c.decode(String.self, forKey: .accountID)
        instanceID = try c.decode(String.self, forKey: .instanceID)
        linkEpoch = try LinkEpoch.decode(c, .linkEpoch)
        id = try c.decode(String.self, forKey: .id)
        operation = try c.decode(String.self, forKey: .operation)
        itemID = try c.decodeIfPresent(String.self, forKey: .itemID)
        generation = try c.decode(Int.self, forKey: .generation)
        leaseToken = try c.decode(String.self, forKey: .leaseToken)
        receipt = try c.decode(Data.self, forKey: .receipt)
    }

    var leaseKey: DeviceLeaseKey {
        DeviceLeaseKey(accountID: accountID, instanceID: instanceID, linkEpoch: linkEpoch, token: leaseToken)
    }
}

protocol DeviceResultStoring {
    func load() throws -> [DeviceResultEntry]
    func save(_ entries: [DeviceResultEntry]) throws
}

/// Receipts in Application Support, readable after the first unlock,
/// never backed up. They hold what a schedule receipt holds (no bearer).
struct DeviceResultFileStore: DeviceResultStoring {
    let url: URL

    static func standard() -> DeviceResultFileStore? {
        guard let base = try? FileManager.default.url(
            for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true
        ) else {
            return nil
        }
        return DeviceResultFileStore(url: base.appendingPathComponent("DeviceChannel/results.json"))
    }

    func load() throws -> [DeviceResultEntry] {
        guard FileManager.default.fileExists(atPath: url.path) else { return [] }
        return try JSONDecoder().decode([DeviceResultEntry].self, from: Data(contentsOf: url))
    }

    func save(_ entries: [DeviceResultEntry]) throws {
        let directory = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        var excluded = directory
        // Never in a backup: without the exclusion, nothing is written.
        try excluded.setResourceValues(values)
        try JSONEncoder().encode(entries).write(
            to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
        )
    }
}

/// Where receipts would be when Application Support cannot be had: nothing
/// can be kept, so nothing is reported kept, and nothing new is claimed.
struct DeviceResultUnavailableStore: DeviceResultStoring {
    struct Unavailable: Error {}
    func load() throws -> [DeviceResultEntry] { throw Unavailable() }
    func save(_ entries: [DeviceResultEntry]) throws { throw Unavailable() }
}

/// Receipts in memory, for tests.
final class DeviceResultMemoryStore: DeviceResultStoring {
    private var entries: [DeviceResultEntry] = []
    func load() throws -> [DeviceResultEntry] { entries }
    func save(_ entries: [DeviceResultEntry]) throws { self.entries = entries }
}

/// How a handler reports on the request it holds.
@MainActor
final class DeviceRequestReporter {
    private weak var loop: DeviceRequestLoop?

    fileprivate init(loop: DeviceRequestLoop) {
        self.loop = loop
    }

    /// The decision is on screen now (not merely alerted).
    func didPresent(_ claim: DeviceRequestClaim) {
        loop?.markPresented(claim)
    }

    func presented(_ claim: DeviceRequestClaim) async {
        loop?.markPresented(claim)
        await loop?.sendProgress(claim)
    }

    /// The decision this claim showed was overtaken (the instance's
    /// `source_changed`): the claim is handed back without a receipt and the
    /// exact request is claimed again once the handler returns, for a fresh
    /// decision. Never settles anything.
    func claimAgain(_ claim: DeviceRequestClaim) {
        loop?.markClaimAgain(claim)
    }

    /// The user deferred this confirmation ("Later"): hold this lease out of
    /// background/foreground polling until its request deadline so it does not
    /// pop up again uninvited, while still allowing an explicit exact claim
    /// from the Inbox card or push notification.
    func deferLease(_ claim: DeviceRequestClaim) {
        loop?.markDeferred(claim)
    }

    /// Health's signed approval for the request, consumed by its instance.
    func consent(
        _ claim: DeviceRequestClaim, metrics: [String], approval: String, notAfter: Date
    ) async -> DeviceConsentOutcome {
        await loop?.consent(claim, metrics: metrics, approval: approval, notAfter: notAfter) ?? .notSent
    }

    /// The claim's own link and account are still the current, usable ones.
    func isOpen(_ claim: DeviceRequestClaim) -> Bool {
        loop?.isOpen(claim) ?? false
    }

    /// The claim's instance retry floor, if one currently delays claims.
    func retryFloor(for claim: DeviceRequestClaim) -> Date? {
        loop?.retryFloor(for: claim)
    }

    /// The request's receipt: kept until its instance has it. False when
    /// it could not be kept (the handler then keeps its own record).
    @discardableResult
    func settle(_ claim: DeviceRequestClaim, receipt: [String: Any]) async -> Bool {
        await loop?.settle(claim, receipt: receipt) ?? false
    }
}

// MARK: - The loop

/// What the instance answered to a Health consent.
enum DeviceConsentOutcome: Equatable {
    /// Consumed: the grant incarnation it issued (first consent or an
    /// expansion, or an identical retry while that incarnation is current).
    case granted(grantID: String)
    /// `409 source_changed`: the source the shown decision named is no
    /// longer current. The decision and approval are dropped.
    case sourceChanged
    /// Another definite refusal (the request is over or invisible, the
    /// approval unusable): nothing was consumed for this attempt.
    case refused
    /// Definitely not applied, and not to be sent again: nothing was sent
    /// (the link or account not current, the proof or request ended), or the
    /// instance refused the link (401/403/426).
    case notSent
    /// Not applied for now, and may be sent again: nothing was sent under a
    /// retry floor or without a route, or the instance answered 429/503.
    case notSentYet
    /// Sent, and no answer to act on (a lost reply, a reply that is not a
    /// grant, a link or account that changed meanwhile): the instance may or
    /// may not have consumed the approval.
    case unavailable
}

/// Why claiming over a link stopped until something changes.
enum DeviceRequestStop: Equatable {
    /// The instance answered 426: this App is too old for it.
    case updateRequired
    /// The link's stored origin no longer matches avibe.bot's confirmed list
    /// (different origin or instance absent): nothing goes to the stored origin
    /// until the list agrees again or a new link is made at the listed address.
    case addressChanged
}

@MainActor
final class DeviceRequestLoop {
    static let heldWaitSeconds = 25
    static let claimTimeout: TimeInterval = 35
    static let shortTimeout: TimeInterval = 10
    /// A Health upload, as the Health client's own requests.
    static let healthTimeout: TimeInterval = 35
    static let maxExclude = 64
    /// The longest an instance's Retry-After holds this App back.
    static let maxWait: TimeInterval = 3_600
    /// How long a lease handed back (or unreadable) is left out of claims.
    static let heldBackSeconds: TimeInterval = 30
    /// Earliest deadline a Health connect request must outlive to return
    /// after its hold-back and any instance retry floor with room to ask the
    /// page for approval.
    static func healthReturnCutoff(now: Date, retryFloor: Date?) -> Date {
        let earliestClaim = max(now.addingTimeInterval(heldBackSeconds), retryFloor ?? .distantPast)
        return earliestClaim.addingTimeInterval(HealthRequestClaim.approvalHeadroomSeconds)
    }
    /// The terminal result states (contract L46): a receipt answered with
    /// one of them is settled.
    static let resultStates: Set<String> = ["done", "declined", "failed", "expired", "canceled"]
    /// Accepted, still being worked on (late receipt recovery, a Health
    /// upload's ACK): the receipt is kept and sent again later, without
    /// holding back the instance.
    static let pendingStates: Set<String> = ["waiting_for_device", "waiting_for_user"]
    /// The result endpoint's definitive refusals, by status: the request is
    /// invisible to this link, a different receipt already settled it, or it
    /// is already over with no receipt kept (410). None can ever be
    /// accepted. (A typed `409 claim_mismatch` is not here: it proves only
    /// that the lease the receipt was made under is not the request's now,
    /// not that the request is settled; see `sendResult`.)
    static let resultRefusals: [Int: Set<String>] = [
        404: ["request_not_found"], 409: ["receipt_conflict"], 410: ["request_terminal"],
    ]
    /// Progress refusals that say only that the request is not (or no longer)
    /// this lease's to report on: nothing is wrong with the link.
    static let progressRefusals: Set<Int> = [404, 409, 410]

    private let links: DeviceLinkCoordinator
    private let client: DeviceChannelRequesting
    private let route: @MainActor (String) -> DeviceChannelRoute
    private let results: DeviceResultStoring
    private let accountID: @MainActor () -> String?
    private let openInstanceID: @MainActor () -> String?
    private let isActive: @MainActor () -> Bool
    private let presentable: @MainActor (String) -> Bool
    /// Whether an exact claim of this operation may lease new work for this
    /// instance: a notification named it, so the instance need not be the
    /// open one for a schedule decision.
    private let exactPresentable: @MainActor (String, DeviceRequestOperation) -> Bool
    private let manifestBody: @MainActor () -> [String: Any]
    /// avibe.bot's confirmed origin for `(accountID, instanceID)`. Checked
    /// synchronously right before any credential leaves the phone.
    private let listedOrigin: @MainActor (_ accountID: String, _ instanceID: String) -> DeviceListedOrigin
    private let log: @MainActor (String) -> Void
    private let now: () -> Date
    private let sleep: (Duration) async throws -> Void

    private var handlers: [DeviceRequestOperation: DeviceRequestHandling] = [:]
    /// How handlers report; one for the loop's life.
    lazy var reporter = DeviceRequestReporter(loop: self)

    /// The held poll: the link it runs over and its fence. A poll whose
    /// fence is no longer `pollFence` acts on nothing it receives.
    private var poll: (link: DeviceLinkUse, fence: UUID, task: Task<Void, Never>)?
    private(set) var pollFence = UUID()
    private struct OpenRequestCooldownKey: Hashable {
        let accountID: String
        let instanceID: String
        let requestID: String
    }

    private struct PresentationWaiter {
        let id: UUID
        let continuation: CheckedContinuation<DeviceOpenRequestOutcome, Never>
    }

    /// Leases handed to a handler and not finished yet.
    private var inFlight: Set<DeviceLeaseKey> = []
    /// Active request IDs by lease key while in flight.
    private var inFlightRequests: [DeviceLeaseKey: String] = [:]
    /// In-flight leases settled during their current handler run (even if their
    /// receipt flushed and was removed from `results` before the handler returned).
    private var settledInRun: Set<DeviceLeaseKey> = []
    /// Continuations waiting for a handler to actually present a confirmation
    /// (`device.openRequest` with `awaitPresentation: true`).
    private var presentationWaiters: [DeviceLeaseKey: [PresentationWaiter]] = [:]
    /// Leases received and not settled (handed back, unreadable or with no
    /// handler): excluded from claims for a while, so an instance does not
    /// hand them straight back.
    private var heldBack: [DeviceLeaseKey: Date] = [:]
    /// Cooldown for server-confirmed missed page-triggered `device.openRequest`
    /// claims, keyed by `(accountID, instanceID, requestID)` against a
    /// monotonic clock so repeated taps on unknown or expired requests do not
    /// spam zero-wait `POST /requests/claim` calls.
    private var openRequestCooldown: [OpenRequestCooldownKey: TimeInterval] = [:]
    static let openRequestMissCooldownSeconds: TimeInterval = 3
    private static let maxOpenRequestCooldowns = 64
    private let monotonicNow: () -> TimeInterval
    private let presentationWaitTimeout: Duration
    /// Links that stopped claiming for this process (an App update
    /// relaunches it), by the exact credential refused: a new link of the
    /// same instance claims again.
    private var stopped: [String: (bearer: String, reason: DeviceRequestStop)] = [:]
    /// The credentials whose manifest went out since the last activation.
    private var manifestSent: Set<String> = []
    /// Per instance, the link (by device and epoch, never its bearer) whose
    /// last manifest did not get through: owed until one does, whatever
    /// confirmed the link meanwhile. A newer link replaces it.
    private var manifestOwed: [String: String] = [:]

    private static func debtKey(_ link: DeviceLinkUse) -> String { "\(link.deviceID)#\(link.linkEpoch)" }
    /// No request to an instance before then (Retry-After, backoff), with
    /// the version of that floor: a reply to a request sent before a newer
    /// floor was set never lifts it.
    private var notBefore: [String: (until: Date, version: Int)] = [:]
    private var floorVersion = 0
    private var failures: [String: Int] = [:]
    /// When each receipt answered with a pending state is sent again, and
    /// how many times it was.
    private var resultRetry: [DeviceLeaseKey: (at: Date, count: Int)] = [:]
    var pendingResultRetries: Int { resultRetry.count }
    /// Transient failures counted for an instance's backoff (tests).
    func failureCount(of instanceID: String) -> Int { failures[instanceID] ?? 0 }
    /// The order manifests were sent in, per instance: an older reply never
    /// overwrites a newer one.
    private var manifestOrder = 0
    private var manifestLatest: [String: Int] = [:]

    /// The Health side's view of one link, from its manifest reply.
    struct HealthProjection {
        let link: DeviceLinkUse
        let grantID: String?
        let history: [String: Any]?
    }

    private var healthProjections: [String: HealthProjection] = [:]
    var onManifest: (@MainActor (_ instanceID: String) -> Void)?

    init(
        links: DeviceLinkCoordinator,
        client: DeviceChannelRequesting,
        route: @escaping @MainActor (String) -> DeviceChannelRoute,
        results: DeviceResultStoring,
        accountID: @escaping @MainActor () -> String?,
        openInstanceID: @escaping @MainActor () -> String?,
        isActive: @escaping @MainActor () -> Bool,
        presentable: @escaping @MainActor (String) -> Bool,
        exactPresentable: (@MainActor (String, DeviceRequestOperation) -> Bool)? = nil,
        manifestBody: @escaping @MainActor () -> [String: Any],
        listedOrigin: @escaping @MainActor (_ accountID: String, _ instanceID: String) -> DeviceListedOrigin,
        log: @escaping @MainActor (String) -> Void = DeviceChannelLog.emit,
        now: @escaping () -> Date = Date.init,
        monotonicNow: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
        presentationWaitTimeout: Duration = .seconds(5),
        sleep: @escaping (Duration) async throws -> Void = { try await Task.sleep(for: $0) }
    ) {
        self.links = links
        self.client = client
        self.route = route
        self.results = results
        self.accountID = accountID
        self.openInstanceID = openInstanceID
        self.isActive = isActive
        self.presentable = presentable
        self.exactPresentable = exactPresentable ?? { instanceID, _ in presentable(instanceID) }
        self.manifestBody = manifestBody
        self.listedOrigin = listedOrigin
        self.log = log
        self.now = now
        self.monotonicNow = monotonicNow
        self.presentationWaitTimeout = presentationWaitTimeout
        self.sleep = sleep
    }

    func register(_ handler: DeviceRequestHandling) {
        for operation in handler.operations { handlers[operation] = handler }
    }

    var isPolling: Bool { poll != nil }
    var polledInstanceID: String? { poll?.link.instanceID }

    func isStopped(_ instanceID: String) -> Bool { stopped[instanceID] != nil }

    private enum ListedOriginCheck {
        case matches
        case unconfirmed
        case mismatch(absent: Bool)
    }

    private func verifyListedOrigin(for link: DeviceLinkUse) -> ListedOriginCheck {
        switch listedOrigin(link.accountID, link.instanceID) {
        case .confirmed(let listed):
            return Self.sameOrigin(link.origin, listed) ? .matches : .mismatch(absent: false)
        case .confirmedAbsent:
            return .mismatch(absent: true)
        case .unconfirmed:
            return .unconfirmed
        }
    }

    private func markAddressChanged(_ link: DeviceLinkUse, absent: Bool, fromReply: Bool = false) {
        // Never let a superseded/retired link install a stop over a replacement.
        guard links.isCurrentForConfirmation(link) else { return }
        if poll?.link == link { fencePoll() }
        // Preserve a 426 update-required stop for the same bearer so a later
        // list confirmation cannot clear it.
        if stopped[link.instanceID]?.bearer == link.bearer
            && stopped[link.instanceID]?.reason == .updateRequired
        {
            log(fromReply
                ? DeviceOriginGuardEvent.unlistedReplyStopped.logLine
                : (absent ? DeviceOriginGuardEvent.instanceAbsent : DeviceOriginGuardEvent.originMismatch).logLine)
            return
        }
        let alreadyMarked = stopped[link.instanceID]?.bearer == link.bearer
            && stopped[link.instanceID]?.reason == .addressChanged
        stopped[link.instanceID] = (link.bearer, .addressChanged)
        if fromReply {
            log(DeviceOriginGuardEvent.unlistedReplyStopped.logLine)
        } else if !alreadyMarked {
            log((absent ? DeviceOriginGuardEvent.instanceAbsent : DeviceOriginGuardEvent.originMismatch).logLine)
        }
    }

    /// Clears an `.addressChanged` stop when avibe.bot's confirmed list agrees
    /// with `link.origin` again. Never clears `.updateRequired`.
    private func reconcileAddressStop(for link: DeviceLinkUse) {
        guard stopped[link.instanceID]?.bearer == link.bearer,
              stopped[link.instanceID]?.reason == .addressChanged,
              case .matches = verifyListedOrigin(for: link)
        else {
            return
        }
        stopped[link.instanceID] = nil
    }

    /// The current grant and history frontier of the instance's current
    /// link, or nil when its last manifest reply was for another link.
    func health(accountID: String, instanceID: String) -> HealthProjection? {
        guard let projection = healthProjections[instanceID],
              projection.link.accountID == accountID,
              links.isCurrentForConfirmation(projection.link)
        else {
            return nil
        }
        return projection
    }

    // MARK: When things change

    /// The App came to the front (at launch too): every link's manifest
    /// goes out first (it also confirms a kept link), then the links of
    /// instances not open catch up once, receipts go out, and the open
    /// instance's poll starts.
    func activated() async {
        manifestSent.removeAll()
        guard isActive(), let accountID = accountID() else {
            refresh()
            return
        }
        for link in links.confirmationUses(accountID: accountID) {
            reconcileAddressStop(for: link)
            await refreshManifest(link)
            guard isActive() else { return }
        }
        refresh()
        let open = openInstanceID()
        for link in links.uses(accountID: accountID) where link.instanceID != open && !handlers.isEmpty {
            reconcileAddressStop(for: link)
            await catchUp(link)
            guard isActive() else { return }
        }
        await flushResults()
    }

    /// avibe.bot confirmed the account's instance list (for example after a
    /// cold start whose cached snapshot was unconfirmed, or after a refresh):
    /// reconciles address-changed stops and resumes pending sends without stall.
    func listConfirmed() async {
        if isActive() {
            await activated()
        } else {
            refresh()
            await flushResults()
        }
    }

    /// The open instance, the front, the account or a link changed: the
    /// held poll follows, fenced when it no longer applies.
    func refresh() {
        let wanted: DeviceLinkUse? = {
            guard !handlers.isEmpty, isActive(), let accountID = accountID(), let open = openInstanceID(),
                  let link = links.confirmationUse(accountID: accountID, instanceID: open)
            else {
                return nil
            }
            reconcileAddressStop(for: link)
            guard stopped[open]?.bearer != link.bearer else { return nil }
            switch verifyListedOrigin(for: link) {
            case .matches:
                return link
            case .unconfirmed:
                log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
                return nil
            case .mismatch(let absent):
                markAddressChanged(link, absent: absent)
                return nil
            }
        }()
        if let poll, poll.link == wanted, links.isCurrentForConfirmation(poll.link) { return }
        fencePoll()
        guard let wanted else { return }
        let fence = pollFence
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            await self.runPoll(wanted, fence: fence)
            // Ended by itself: a later refresh starts another. A fenced poll
            // never clears its replacement.
            if self.poll?.fence == fence { self.poll = nil }
        }
        poll = (wanted, fence, task)
    }

    private func fencePoll() {
        poll?.task.cancel()
        poll = nil
        pollFence = UUID()
    }

    /// What the manifest reports changed (the time zone, a permission):
    /// every link's manifest goes out again.
    func manifestChanged() async {
        guard let accountID = accountID() else { return }
        for link in links.confirmationUses(accountID: accountID) {
            reconcileAddressStop(for: link)
            await refreshManifest(link)
        }
    }

    /// A link was made, recovered or confirmed by a challenge: its manifest
    /// goes out unless this credential's already did since the last
    /// activation, and the poll follows. A stop stays with the credential it
    /// was for.
    func linked(instanceID: String) async {
        guard let accountID = accountID(),
              let link = links.confirmationUse(accountID: accountID, instanceID: instanceID)
        else {
            return
        }
        if stopped[instanceID]?.bearer != link.bearer { stopped[instanceID] = nil }
        reconcileAddressStop(for: link)
        if !manifestSent.contains(link.bearer) { await refreshManifest(link) }
        refresh()
    }

    // MARK: Claims

    /// The open instance's poll. A link not yet confirmed since this launch
    /// or the last lapse, or whose last manifest did not get through, sends
    /// its manifest first (under the same floors), then claims over it.
    private func runPoll(_ link: DeviceLinkUse, fence: UUID) async {
        while !Task.isCancelled, fence == pollFence, links.isCurrentForConfirmation(link),
              stopped[link.instanceID]?.bearer != link.bearer, isActive() {
            if let wait = notBefore[link.instanceID]?.until, wait > now() {
                // Bounded, so the poll's conditions are checked again.
                try? await sleep(.seconds(min(wait.timeIntervalSince(now()), 60)))
                continue
            }
            // A link not yet confirmed, or whose last manifest did not reach
            // its instance (a redeem confirms a link before its first
            // manifest goes out), sends the manifest first.
            if !links.isCurrent(link) || manifestOwed[link.instanceID] == Self.debtKey(link) {
                await refreshManifest(link)
                guard !Task.isCancelled, fence == pollFence,
                      stopped[link.instanceID]?.bearer != link.bearer
                else {
                    return
                }
                if !links.isCurrent(link) || manifestOwed[link.instanceID] == Self.debtKey(link),
                   notBefore[link.instanceID] == nil {
                    // Not answered as it should be: asked again after a while.
                    backOff(link)
                }
                // Other instances' due receipts do not wait on this one.
                if (try? results.load())?.isEmpty == false { await flushResults() }
                continue
            }
            let claims = await claim(
                link, wait: Self.heldWaitSeconds, allowCreate: presentable(link.instanceID), requestID: nil
            )
            // A poll fenced while it waited acts on nothing it got: what it
            // leased stays leased to this iPhone and is claimed again.
            guard fence == pollFence, !Task.isCancelled else { return }
            for claim in claims ?? [] {
                await dispatch(claim, still: { [weak self] in self?.pollFence == fence })
            }
            // A receipt that could not go out earlier goes now.
            if (try? results.load())?.isEmpty == false { await flushResults() }
        }
    }

    // MARK: Health over the link (#4510 D7)

    /// Claims to be claimed again once their handler returns.
    private var claimAgain: Set<DeviceLeaseKey> = []

    fileprivate func markClaimAgain(_ claim: DeviceRequestClaim) {
        claimAgain.insert(claim.leaseKey)
    }

    fileprivate func markPresented(_ claim: DeviceRequestClaim) {
        guard let waiters = presentationWaiters.removeValue(forKey: claim.leaseKey) else { return }
        for waiter in waiters {
            waiter.continuation.resume(returning: .opened)
        }
    }

    private func resolvePresentationWaiter(key: DeviceLeaseKey, id: UUID, result: DeviceOpenRequestOutcome) {
        guard var waiters = presentationWaiters[key],
              let index = waiters.firstIndex(where: { $0.id == id })
        else { return }
        let waiter = waiters.remove(at: index)
        if waiters.isEmpty {
            presentationWaiters.removeValue(forKey: key)
        } else {
            presentationWaiters[key] = waiters
        }
        waiter.continuation.resume(returning: result)
    }

    fileprivate func markDeferred(_ claim: DeviceRequestClaim) {
        heldBack[claim.leaseKey] = max(claim.deadlineAt, holdBackUntil(claim))
    }

    /// `POST /requests/consent {id, lease_token, metrics, approval}` over the
    /// claim's own link, under its floors and route. The approval never goes
    /// anywhere else and is never logged.
    fileprivate func isOpen(_ claim: DeviceRequestClaim) -> Bool {
        accountID() == claim.link.accountID && links.isCurrent(claim.link)
            && stopped[claim.link.instanceID]?.bearer != claim.link.bearer
    }

    fileprivate func retryFloor(for claim: DeviceRequestClaim) -> Date? {
        notBefore[claim.link.instanceID]?.until
    }

    fileprivate func consent(
        _ claim: DeviceRequestClaim, metrics: [String], approval: String, notAfter: Date
    ) async -> DeviceConsentOutcome {
        let link = claim.link
        // The last look before it goes out: the claim's own link and account,
        // the confirmed listed origin, no retry floor, a route, and the proof,
        // the lease and the request still open. Whatever fails here, nothing
        // was sent.
        reconcileAddressStop(for: link)
        guard claim.operation == .healthConnect, isOpen(claim), notAfter > now() else { return .notSent }
        switch verifyListedOrigin(for: link) {
        case .matches:
            break
        case .unconfirmed:
            log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
            return .notSentYet
        case .mismatch(let absent):
            markAddressChanged(link, absent: absent)
            return .notSent
        }
        if let wait = notBefore[link.instanceID]?.until, wait > now() { return .notSentYet }
        guard route(link.origin) != .unavailable else {
            backOff(link)
            return .notSentYet
        }
        let sent = await exchangeDetailed(
            link, method: "POST", path: .consent,
            body: ["id": claim.id, "lease_token": claim.leaseToken, "metrics": metrics, "approval": approval],
            timeout: min(Self.shortTimeout, notAfter.timeIntervalSince(now()))
        )
        guard let response = sent.response else {
            return sent.sent ? .unavailable : (sent.transient ? .notSentYet : .notSent)
        }
        // An answer about a link or account that is no longer this claim's is
        // not applied to anything.
        guard isOpen(claim) else { return .unavailable }
        if (200..<300).contains(response.status) {
            guard let grant = response.body?["grant_id"] as? String, Self.isGrantID(grant) else {
                // Not an answer to act on.
                backOff(link)
                return .unavailable
            }
            return .granted(grantID: grant)
        }
        let typed = (response.body?["ok"] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && !$0.boolValue } == true
        switch response.status {
        case 409 where typed && response.errorCode == "source_changed": return .sourceChanged
        case 404, 409, 410, 413, 422: return typed ? .refused : .unavailable
        case 429, 503:
            handleFailure(link, response)
            return .notSentYet
        case 401, 403, 426:
            handleFailure(link, response)
            return .notSent
        default:
            handleFailure(link, response)
            return .unavailable
        }
    }

    /// One upload of Health's days over this account's link to `instanceID`,
    /// under the link's floors and route. A link-level refusal (a retired
    /// credential, an update required, a retry floor) is handled here as for
    /// any request; Health's own answers (`409 grant_retired`, `stale_seq`,
    /// `history_conflict`, `422`) are only returned. Nil: nothing was sent,
    /// or no answer.
    func healthDays(link: DeviceLinkUse, body: [String: Any]) async -> DeviceChannelResponse? {
        reconcileAddressStop(for: link)
        guard accountID() == link.accountID, links.isCurrent(link),
              stopped[link.instanceID]?.bearer != link.bearer,
              let response = await exchange(
                  link, method: "PUT", path: .healthDays, body: body, timeout: Self.healthTimeout
              )
        else {
            return nil
        }
        if [401, 403, 426, 429, 503].contains(response.status) { handleFailure(link, response) }
        return response
    }

    /// One zero-wait claim for a link whose instance is not open: cancels
    /// and recovery, and new work only if it could be shown for it now.
    private func catchUp(_ link: DeviceLinkUse) async {
        guard stopped[link.instanceID]?.bearer != link.bearer,
              let claims = await claim(link, wait: 0, allowCreate: presentable(link.instanceID), requestID: nil)
        else {
            return
        }
        for claim in claims {
            await dispatch(claim, still: { [weak self] in self?.isActive() == true })
        }
    }

    /// The exact request a notification names, for its instance: zero wait,
    /// which never marks the link live, and nothing else drained (the
    /// instance answers only that ID). A create is leased only if its
    /// decision can be shown now (`exactPresentable`); a cancel is admitted
    /// regardless. A lease it takes and the handler hands back unsettled is
    /// not held back from the next exact claim of the same ID, so a banner
    /// that follows a decision that did not come up leaves it claimable by
    /// the tap. `operation` is the notification's: the gate depends on it
    /// and the claim must be of it. `target` is the account and origin of the
    /// push registration the notification came through: the link resolved for
    /// the instance must be that account's and at that origin, so a
    /// notification for one instance never starts a claim on another.
    /// `stillWanted` is asked again right before the handler gets the claim
    /// (a tap that was superseded while the claim was in flight shows
    /// nothing; the lease is left as it is). True only when it was handed to
    /// its handler.
    func claimExact(
        requestID: String, instanceID: String, operation: DeviceRequestOperation? = nil,
        allowedOperations: Set<DeviceRequestOperation>? = nil,
        target: (accountID: String, origin: String)? = nil,
        stillWanted: (@MainActor () -> Bool)? = nil,
        awaitPresentation: Bool = false,
        throttled: Bool = false,
        userInitiated: Bool = false
    ) async -> Bool {
        await claimExactDetailed(
            requestID: requestID,
            instanceID: instanceID,
            operation: operation,
            allowedOperations: allowedOperations,
            target: target,
            stillWanted: stillWanted,
            awaitPresentation: awaitPresentation,
            throttled: throttled,
            userInitiated: userInitiated
        ).opened
    }

    /// Exact claim returning the closed `device.openRequest` outcome. When
    /// `userInitiated` is true (an explicit Inbox tap), bypasses only the
    /// background per-instance `notBefore` retry floor while preserving every
    /// link, listed-origin, stop, receipt, and in-flight guard.
    func claimExactDetailed(
        requestID: String, instanceID: String, operation: DeviceRequestOperation? = nil,
        allowedOperations: Set<DeviceRequestOperation>? = nil,
        target: (accountID: String, origin: String)? = nil,
        stillWanted: (@MainActor () -> Bool)? = nil,
        awaitPresentation: Bool = false,
        throttled: Bool = false,
        userInitiated: Bool = false
    ) async -> DeviceOpenRequestOutcome {
        guard requestID.hasPrefix("dreq_") || requestID.hasPrefix("ssr_") || requestID.hasPrefix("mreq_"),
              DeviceRequestClaim.validIdentifier(requestID) != nil,
              let accountID = accountID()
        else {
            return .notOpened(.linkUnavailable)
        }
        let cooldownKey = OpenRequestCooldownKey(accountID: accountID, instanceID: instanceID, requestID: requestID)
        if throttled {
            let current = monotonicNow()
            openRequestCooldown = openRequestCooldown.filter { $0.value > current }
            if let until = openRequestCooldown[cooldownKey], until > current {
                return .notOpened(.notPending)
            }
        }
        func recordMiss() {
            guard throttled else { return }
            let current = monotonicNow()
            openRequestCooldown = openRequestCooldown.filter { $0.value > current }
            if openRequestCooldown.count >= Self.maxOpenRequestCooldowns,
               let oldest = openRequestCooldown.min(by: { $0.value < $1.value })?.key
            {
                openRequestCooldown.removeValue(forKey: oldest)
            }
            openRequestCooldown[cooldownKey] = current + Self.openRequestMissCooldownSeconds
        }
        let allowCreate: Bool
        if let operation {
            allowCreate = exactPresentable(instanceID, operation)
        } else if let allowedOperations {
            allowCreate = allowedOperations.contains { exactPresentable(instanceID, $0) }
        } else {
            allowCreate = presentable(instanceID)
        }
        guard let link = links.use(accountID: accountID, instanceID: instanceID) else {
            return .notOpened(.linkUnavailable)
        }
        reconcileAddressStop(for: link)
        guard target.map({ $0.accountID == link.accountID && Self.sameOrigin($0.origin, link.origin) }) ?? true,
              stopped[instanceID]?.bearer != link.bearer
        else {
            return .notOpened(.linkUnavailable)
        }
        let wasInFlight = inFlightRequests.contains {
            $0.key.accountID == link.accountID && $0.key.instanceID == link.instanceID && $0.value == requestID
        }
        let claims: [DeviceRequestClaim]
        switch await claimDetailed(
            link, wait: 0, allowCreate: allowCreate, requestID: requestID,
            bypassRetryFloor: userInitiated
        ) {
        case .claims(let leased):
            claims = leased
        case .failed(let reason):
            // Transient network, route, or local-receipt error: never throttle a legitimate retry.
            return .notOpened(reason)
        }
        // Exactly the request named, of the operation the caller
        // permitted: anything else the instance answers with is not acted on.
        guard let exact = claims.first(where: {
            $0.id == requestID
                && (operation == nil || $0.operation == operation)
                && (allowedOperations == nil || allowedOperations!.contains($0.operation))
        }) else {
            // Record a miss only when the instance affirmatively answered a
            // claim that was allowed to lease the requested operation and the
            // request was not simply excluded because it is already in flight.
            let mayHaveWithheldCreate = !allowCreate && (
                (operation?.isCreate == true)
                    || (allowedOperations?.contains(where: \.isCreate) == true)
                    || (operation == nil && allowedOperations == nil)
            )
            let isInFlightNow = inFlightRequests.contains {
                $0.key.accountID == link.accountID && $0.key.instanceID == link.instanceID && $0.value == requestID
            }
            if mayHaveWithheldCreate || wasInFlight || isInFlightNow {
                return .notOpened(.busy)
            }
            recordMiss()
            return .notOpened(.notPending)
        }
        let outcome = await dispatchDetailed(
            exact,
            still: { [weak self] in self?.isActive() == true && stillWanted?() != false },
            awaitPresentation: awaitPresentation
        )
        if outcome.opened, throttled {
            openRequestCooldown.removeValue(forKey: cooldownKey)
        } else if outcome == .notOpened(.notPending) {
            recordMiss()
        }
        return outcome
    }

    /// How long a lease handed back is left out of claims: not past its
    /// expiry, and a lease already past (the instance redelivers an unchanged
    /// offer under the same token and expiry) is still left out for a while, so
    /// it is never claimed again in a loop.
    private func holdBackUntil(_ claim: DeviceRequestClaim) -> Date {
        let now = now()
        let ceiling = now.addingTimeInterval(Self.heldBackSeconds)
        return claim.leaseExpiresAt > now ? min(claim.leaseExpiresAt, ceiling) : ceiling
    }

    /// Whether two origins are the same scheme, host and port.
    static func sameOrigin(_ a: String, _ b: String) -> Bool {
        DeviceChannelOrigin.sameOrigin(a, b)
    }

    /// The leases `link` issued that a claim to it excludes: running ones
    /// first, then those whose receipt waits to go out, then those held
    /// back. Never another link's.
    private func excluded(for link: DeviceLinkUse, kept: [DeviceResultEntry], exact: Bool = false) -> [String] {
        let now = now()
        heldBack = heldBack.filter { $0.value > now }
        func mine(_ key: DeviceLeaseKey) -> Bool {
            key.accountID == link.accountID && key.instanceID == link.instanceID && key.linkEpoch == link.linkEpoch
        }
        var list: [String] = []
        let ordered = inFlight.filter(mine).map(\.token).sorted()
            + kept.map(\.leaseKey).filter(mine).map(\.token).sorted()
            // A hold-back keeps a poll from taking a lease again at once; an
            // exact claim names its request, so it is the one thing it asks for.
            + (exact ? [] : heldBack.keys.filter(mine).map(\.token).sorted())
        for token in ordered where !list.contains(token) { list.append(token) }
        return Array(list.prefix(Self.maxExclude))
    }

    private enum ClaimOutcome {
        case claims([DeviceRequestClaim])
        case failed(DeviceOpenRequestReason)
    }

    /// One claim over `link`; nil on any failure (already handled). With
    /// the receipts unreadable nothing is claimed: what is already settled
    /// could not be told apart from new work.
    private func claim(
        _ link: DeviceLinkUse, wait: Int, allowCreate: Bool, requestID: String?
    ) async -> [DeviceRequestClaim]? {
        if case .claims(let claims) = await claimDetailed(
            link, wait: wait, allowCreate: allowCreate, requestID: requestID
        ) {
            return claims
        }
        return nil
    }

    private func claimDetailed(
        _ link: DeviceLinkUse, wait: Int, allowCreate: Bool, requestID: String?,
        bypassRetryFloor: Bool = false
    ) async -> ClaimOutcome {
        guard let kept = try? results.load() else {
            // Nothing new while settled work cannot be told apart from it;
            // waited out like any failure, never in a tight loop.
            backOff(link)
            return .failed(.retryLater)
        }
        var body: [String: Any] = [
            "wait_seconds": wait,
            "allow_create": allowCreate,
            "exclude": excluded(for: link, kept: kept, exact: requestID != nil),
        ]
        if let requestID { body["request_id"] = requestID }
        let exchanged = await exchangeDetailed(
            link, method: "POST", path: .claim, body: body,
            timeout: wait > 0 ? Self.claimTimeout : Self.shortTimeout,
            bypassRetryFloor: bypassRetryFloor
        )
        guard let rawResponse = exchanged.response else {
            return .failed(claimFailureReason(for: link))
        }
        guard (200..<300).contains(rawResponse.status) else {
            handleFailure(link, rawResponse)
            return .failed(claimFailureReason(for: link))
        }
        let response = rawResponse.body ?? [:]
        guard let requests = response["requests"] as? [[String: Any]], requests.count <= 1 else {
            // Zero or one claim per answer (contract L35); anything else is
            // not an answer to act on.
            backOff(link)
            return .failed(.retryLater)
        }
        var claims: [DeviceRequestClaim] = []
        for object in requests {
            let parsed = DeviceRequestClaim.parse(object, link: link)
            if let claim = parsed, handlers[claim.operation] != nil {
                claims.append(claim)
            } else if let claim = parsed {
                // Nothing here carries it out: left to its lease, not asked
                // for again before the lease or the hold-back ends.
                heldBack[claim.leaseKey] = holdBackUntil(claim)
            } else if let token = object["lease_token"] as? String, (1...256).contains(token.utf8.count) {
                // Leased to this iPhone but not something it can carry out:
                // left to its lease, and not asked for again meanwhile.
                let key = DeviceLeaseKey(
                    accountID: link.accountID, instanceID: link.instanceID, linkEpoch: link.linkEpoch, token: token
                )
                heldBack[key] = now().addingTimeInterval(Self.heldBackSeconds)
            }
        }
        return .claims(claims)
    }

    private func claimFailureReason(for link: DeviceLinkUse) -> DeviceOpenRequestReason {
        guard links.isCurrent(link), stopped[link.instanceID]?.bearer != link.bearer else {
            return .linkUnavailable
        }
        if case .matches = verifyListedOrigin(for: link) {
            return .retryLater
        }
        return .linkUnavailable
    }

    /// Hands `claim` to its handler. Its link, its account, `still` and the
    /// absence of a kept receipt are checked again inside the handler's own
    /// task, right before the handler runs; true once it actually runs.
    @discardableResult
    private func dispatch(
        _ claim: DeviceRequestClaim,
        still: @escaping @MainActor () -> Bool,
        awaitPresentation: Bool = false
    ) async -> Bool {
        await dispatchDetailed(claim, still: still, awaitPresentation: awaitPresentation).opened
    }

    private func dispatchDetailed(
        _ claim: DeviceRequestClaim,
        still: @escaping @MainActor () -> Bool,
        awaitPresentation: Bool = false
    ) async -> DeviceOpenRequestOutcome {
        let key = claim.leaseKey
        guard let handler = handlers[claim.operation] else { return .notOpened(.linkUnavailable) }
        guard !inFlight.contains(key) else { return .notOpened(.busy) }
        inFlight.insert(key)
        inFlightRequests[key] = claim.id
        settledInRun.remove(key)
        let priorHoldBack = heldBack[key]
        let reporter = reporter
        return await withCheckedContinuation { (handedOver: CheckedContinuation<DeviceOpenRequestOutcome, Never>) in
            Task { @MainActor [weak self] in
                guard let self else {
                    handedOver.resume(returning: .notOpened(.retryLater))
                    return
                }
                guard self.links.isCurrent(claim.link), self.accountID() == claim.link.accountID else {
                    self.inFlight.remove(key)
                    self.inFlightRequests.removeValue(forKey: key)
                    self.settledInRun.remove(key)
                    handedOver.resume(returning: .notOpened(.linkUnavailable))
                    return
                }
                guard still(), let kept = try? self.results.load() else {
                    self.inFlight.remove(key)
                    self.inFlightRequests.removeValue(forKey: key)
                    self.settledInRun.remove(key)
                    handedOver.resume(returning: .notOpened(.retryLater))
                    return
                }
                guard !kept.contains(where: { $0.leaseKey == key }) else {
                    self.inFlight.remove(key)
                    self.inFlightRequests.removeValue(forKey: key)
                    self.settledInRun.remove(key)
                    handedOver.resume(returning: .notOpened(.notPending))
                    return
                }
                var timeoutTask: Task<Void, Never>?
                if awaitPresentation {
                    let waiterID = UUID()
                    self.presentationWaiters[key, default: []].append(
                        PresentationWaiter(id: waiterID, continuation: handedOver)
                    )
                    let timeout = self.presentationWaitTimeout
                    timeoutTask = Task { @MainActor [weak self] in
                        try? await Task.sleep(for: timeout)
                        guard !Task.isCancelled, let self else { return }
                        self.resolvePresentationWaiter(key: key, id: waiterID, result: .notOpened(.retryLater))
                    }
                } else {
                    handedOver.resume(returning: .opened)
                }
                await handler.handle(claim, reporter: reporter)
                timeoutTask?.cancel()
                let didSettle = self.settledInRun.remove(key) != nil
                self.inFlight.remove(key)
                self.inFlightRequests.removeValue(forKey: key)
                let claimAgainRequested = self.claimAgain.remove(key) != nil
                // Handed back without a receipt: preserve any stronger hold-back
                // (such as an explicit "Later" deferral until deadline) so a failed
                // re-open or transient receipt-store read error never drops a deferral.
                let settled = didSettle || ((try? self.results.load())?.contains { $0.leaseKey == key } ?? false)
                if !claimAgainRequested {
                    if settled {
                        self.heldBack.removeValue(forKey: key)
                    } else {
                        let existing = self.heldBack[key]
                        let floor = self.holdBackUntil(claim)
                        self.heldBack[key] = [existing, priorHoldBack, floor].compactMap { $0 }.max() ?? floor
                    }
                }
                if let unpresented = self.presentationWaiters.removeValue(forKey: key) {
                    let reason: DeviceOpenRequestReason
                    if settled {
                        reason = .notPending
                    } else if !self.links.isCurrent(claim.link) || self.accountID() != claim.link.accountID {
                        reason = .linkUnavailable
                    } else if !self.exactPresentable(claim.link.instanceID, claim.operation) {
                        reason = .busy
                    } else {
                        reason = .retryLater
                    }
                    for waiter in unpresented {
                        waiter.continuation.resume(returning: .notOpened(reason))
                    }
                }
                if claimAgainRequested {
                    // Overtaken decision: asked for again as new, never held
                    // back; only over the link and account it was claimed on.
                    if self.links.isCurrent(claim.link), self.accountID() == claim.link.accountID {
                        _ = await self.claimExact(requestID: claim.id, instanceID: claim.link.instanceID)
                    }
                    return
                }
            }
        }
    }

    // MARK: Progress and receipts

    fileprivate func sendProgress(_ claim: DeviceRequestClaim) async {
        guard links.isCurrent(claim.link) else { return }
        guard let response = await exchange(
            claim.link, method: "POST", path: .progress,
            body: ["id": claim.id, "lease_token": claim.leaseToken, "phase": "waiting_for_user"],
            timeout: Self.shortTimeout
        ) else {
            return
        }
        if (200..<300).contains(response.status) { return }
        // A typed refusal of this request leaves the link alone; the request
        // is left to its claim.
        if response.typedErrorCode != nil, Self.progressRefusals.contains(response.status) { return }
        handleFailure(claim.link, response)
    }

    fileprivate func settle(_ claim: DeviceRequestClaim, receipt: [String: Any]) async -> Bool {
        guard JSONSerialization.isValidJSONObject(receipt),
              let data = try? JSONSerialization.data(withJSONObject: receipt, options: [.sortedKeys])
        else {
            return false
        }
        let entry = DeviceResultEntry(
            accountID: claim.link.accountID, instanceID: claim.link.instanceID,
            linkEpoch: claim.link.linkEpoch, id: claim.id, operation: claim.operation.rawValue,
            itemID: claim.itemID, generation: claim.generation, leaseToken: claim.leaseToken, receipt: data
        )
        do {
            var entries = try results.load()
            // A receipt of the same lease is replaced; a receipt of another lease of
            // the request stays: which lease is newer is never this App's guess,
            // and each ends on its own definitive answer (see `sendResult`).
            entries.removeAll { $0.leaseKey == entry.leaseKey && $0.id == entry.id }
            entries.append(entry)
            try results.save(entries)
            if inFlight.contains(claim.leaseKey) {
                settledInRun.insert(claim.leaseKey)
            }
        } catch {
            return false
        }
        await flushResults()
        return true
    }

    func flushResults() async {
        guard !flushing else {
            flushAgain = true
            return
        }
        flushing = true
        defer { flushing = false }
        repeat {
            flushAgain = false
            await flushOnce()
        } while flushAgain
    }

    private var flushing = false
    private var flushAgain = false

    /// Sends every kept receipt whose link is the confirmed one it was made
    /// over. A receipt is erased only on its instance's protocol answer, or
    /// on positive evidence that its link is over; anything uncertain keeps
    /// it.
    private func flushOnce() async {
        guard let entries = try? results.load() else { return }
        var finished: [DeviceResultEntry] = []
        for entry in entries {
            switch links.receiptDisposition(accountID: entry.accountID, instanceID: entry.instanceID, epoch: entry.linkEpoch) {
            case .drop:
                finished.append(entry)
            case .keep:
                continue
            case .deliver(let link):
                if let wait = notBefore[link.instanceID]?.until, wait > now() { continue }
                if let retry = resultRetry[entry.leaseKey], retry.at > now() { continue }
                reconcileAddressStop(for: link)
                guard stopped[link.instanceID]?.bearer != link.bearer || stopped[link.instanceID]?.reason != .addressChanged else {
                    continue
                }
                guard let receipt = try? JSONSerialization.jsonObject(with: entry.receipt) else {
                    finished.append(entry)
                    continue
                }
                var body: [String: Any] = [
                    "id": entry.id, "operation": entry.operation, "generation": entry.generation,
                    "lease_token": entry.leaseToken, "receipt": receipt,
                ]
                body["item_id"] = entry.itemID ?? NSNull()
                switch await sendResult(link, body: body) {
                case .settled:
                    finished.append(entry)
                    resultRetry[entry.leaseKey] = nil
                case .pending:
                    let count = (resultRetry[entry.leaseKey]?.count ?? 0) + 1
                    resultRetry[entry.leaseKey] = (now().addingTimeInterval(min(60, pow(2, Double(min(count - 1, 6))))), count)
                case .kept:
                    break
                }
            }
        }
        // Read again: a receipt settled meanwhile stays.
        guard var current = try? results.load() else { return }
        if !finished.isEmpty {
            current.removeAll { finished.contains($0) }
            guard (try? results.save(current)) != nil else { return }
        }
        // Retry timings only for receipts still kept.
        let keptKeys = Set(current.map(\.leaseKey))
        resultRetry = resultRetry.filter { keptKeys.contains($0.key) }
        // End evidence is kept while a receipt or a running request of that
        // epoch may still need it.
        var keeping = Set(current.map {
            DeviceLinkEnded(accountID: $0.accountID, instanceID: $0.instanceID, linkEpoch: $0.linkEpoch)
        })
        for key in inFlight {
            keeping.insert(DeviceLinkEnded(accountID: key.accountID, instanceID: key.instanceID, linkEpoch: key.linkEpoch))
        }
        links.pruneEnded(keeping: keeping)
    }

    private enum ResultAnswer { case settled, pending, kept }

    /// `.settled` when the instance settled it (a terminal `{state}`) or
    /// refused it for good in the protocol's own words (typed 404
    /// invisible, 409 conflict, 410 over); `.pending` when it accepted it and
    /// is still at work or answered a lease mismatch (kept, on its own floor);
    /// `.kept` for anything else.
    private func sendResult(_ link: DeviceLinkUse, body: [String: Any]) async -> ResultAnswer {
        guard let response = await exchange(link, method: "POST", path: .result, body: body, timeout: Self.shortTimeout)
        else {
            return .kept
        }
        if (200..<300).contains(response.status) {
            // Only the instance's `200` is its answer to a receipt.
            guard response.status == 200 else {
                backOff(link)
                return .kept
            }
            let state = response.body?["state"] as? String
            if let state, Self.resultStates.contains(state) { return .settled }
            if let state, Self.pendingStates.contains(state) { return .pending }
            backOff(link)
            return .kept
        }
        let typed = (response.body?["ok"] as? NSNumber).map { CFGetTypeID($0) == CFBooleanGetTypeID() && !$0.boolValue } == true
        if typed, let code = response.errorCode, Self.resultRefusals[response.status]?.contains(code) == true { return .settled }
        // A lease mismatch (a typed 409 claim_mismatch): it settles nothing. The
        // receipt is kept as it is (never re-keyed, the effect never repeated)
        // on its own per-receipt floor, with no hold on the link. Another
        // lease's receipt of the request changes nothing: a mismatch says the
        // lease is not current, not that the other one is, so each receipt
        // ends only on its own definitive answer.
        if typed, response.status == 409, response.errorCode == "claim_mismatch" { return .pending }
        handleFailure(link, response)
        return .kept
    }

    // MARK: Manifest

    /// The manifest, offering only what a registered handler carries out:
    /// an instance asks this iPhone for nothing it would leave unhandled.
    func currentManifest() -> [String: Any] {
        var body = manifestBody()
        let offered = (body["capabilities"] as? [String: Any] ?? [:]).filter { key, _ in
            switch key {
            case "alarm": return handlers[.alarmCreate] != nil
            case "reminder": return handlers[.reminderCreate] != nil
            case "health": return handlers[.healthConnect] != nil
            default: return false
            }
        }
        body["capabilities"] = offered
        return body
    }

    /// Sends the manifest over `link` (which may still need confirming).
    /// An answer for exactly this credential, device and epoch, the newest
    /// for its instance, confirms the link and gives Health its projection.
    @discardableResult
    private func refreshManifest(_ link: DeviceLinkUse) async -> Bool {
        // A link taken before an await may have been replaced meanwhile: it
        // touches neither the order nor the newer link's debt. A manifest goes
        // only with the App in front (its route is a foreground one), checked
        // as each one is sent.
        guard links.isCurrentForConfirmation(link), isActive() else { return false }
        manifestOrder += 1
        let order = manifestOrder
        manifestLatest[link.instanceID] = order
        manifestOwed[link.instanceID] = Self.debtKey(link)
        let failuresBefore = failures[link.instanceID]
        guard let response = await send(
            link, method: "PUT", path: .manifest, body: currentManifest(), timeout: Self.shortTimeout,
            confirming: true
        ) else {
            return false
        }
        guard manifestLatest[link.instanceID] == order,
              links.isCurrentForConfirmation(link),
              (response["device_channel"] as? NSNumber)?.intValue == 1,
              response["device_id"] as? String == link.deviceID,
              LinkEpoch.valid(response["link_epoch"]) == link.linkEpoch
        else {
            // A 2xx that is not this link's answer is no success: the backoff
            // keeps growing from where it was. A superseded reply leaves the
            // count to the newer attempt.
            if manifestLatest[link.instanceID] == order, let failuresBefore,
               (failures[link.instanceID] ?? 0) < failuresBefore {
                failures[link.instanceID] = failuresBefore
            }
            return false
        }
        links.confirm(link, epoch: link.linkEpoch)
        manifestSent.insert(link.bearer)
        if manifestOwed[link.instanceID] == Self.debtKey(link) { manifestOwed[link.instanceID] = nil }
        let grant = (response["grant_id"] as? String).flatMap { Self.isGrantID($0) ? $0 : nil }
        healthProjections[link.instanceID] = HealthProjection(
            link: link, grantID: grant, history: response["history"] as? [String: Any]
        )
        onManifest?(link.instanceID)
        return true
    }

    /// One manifest for this account's link to `instanceID` (in front only):
    /// its projection when this very reply was accepted, else nil.
    func refreshedHealth(accountID: String, instanceID: String) async -> HealthProjection? {
        guard self.accountID() == accountID,
              let link = links.confirmationUse(accountID: accountID, instanceID: instanceID),
              await refreshManifest(link)
        else {
            return nil
        }
        return health(accountID: accountID, instanceID: instanceID)
    }

    /// The instance answered a Health upload over `link` with 426: that
    /// credential stops, as for any of its requests.
    func updateRequired(_ link: DeviceLinkUse) {
        guard links.isCurrentForConfirmation(link) else { return }
        stopped[link.instanceID] = (link.bearer, .updateRequired)
        if poll?.link == link { fencePoll() }
    }

    /// 128 bits in lowercase hex.
    nonisolated static func isGrantID(_ value: String) -> Bool {
        value.utf8.count == 32 && value.utf8.allSatisfy {
            ($0 >= 0x30 && $0 <= 0x39) || ($0 >= 0x61 && $0 <= 0x66)
        }
    }

    // MARK: Transport

    /// One request over `link`; the body of a 2xx answer, or nil after the
    /// failure has been handled.
    private func send(
        _ link: DeviceLinkUse, method: String, path: DeviceChannelPath, body: [String: Any]?,
        timeout: TimeInterval, confirming: Bool = false
    ) async -> [String: Any]? {
        guard let response = await exchange(
            link, method: method, path: path, body: body, timeout: timeout, confirming: confirming
        ) else {
            return nil
        }
        guard (200..<300).contains(response.status) else {
            handleFailure(link, response)
            return nil
        }
        return response.body ?? [:]
    }

    /// The request itself: only for a link still current (or, for its own
    /// confirmation, still kept), after any retry floor, through the
    /// instance's route. A success lifts the floor only when no newer one
    /// was set while it was out.
    private func exchange(
        _ link: DeviceLinkUse, method: String, path: DeviceChannelPath, body: [String: Any]?,
        timeout: TimeInterval, confirming: Bool = false
    ) async -> DeviceChannelResponse? {
        await exchangeDetailed(link, method: method, path: path, body: body, timeout: timeout, confirming: confirming).response
    }

    /// `exchange`, also saying whether anything was handed to the network:
    /// false when it was refused before (no link, unconfirmed/mismatched
    /// origin, a floor, no route).
    private func exchangeDetailed(
        _ link: DeviceLinkUse, method: String, path: DeviceChannelPath, body: [String: Any]?,
        timeout: TimeInterval, confirming: Bool = false, bypassRetryFloor: Bool = false
    ) async -> (response: DeviceChannelResponse?, sent: Bool, transient: Bool) {
        // Single synchronous @MainActor section with no suspension point
        // between verifying the confirmed listed origin and calling
        // `client.send`.
        guard confirming ? links.isCurrentForConfirmation(link) : links.isCurrent(link) else { return (nil, false, false) }
        reconcileAddressStop(for: link)
        switch verifyListedOrigin(for: link) {
        case .matches:
            break
        case .unconfirmed:
            if poll?.link == link { fencePoll() }
            log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
            return (nil, false, true)
        case .mismatch(let absent):
            markAddressChanged(link, absent: absent)
            return (nil, false, false)
        }
        // Not sent for now (a floor, no route): it may be sent again later.
        // An explicit user-initiated Inbox tap bypasses only the background retry floor.
        if !bypassRetryFloor, let wait = notBefore[link.instanceID]?.until, wait > now() {
            return (nil, false, true)
        }
        let route = route(link.origin)
        guard route != .unavailable else {
            // A local path may still be preparing; no request reached the
            // instance. Wait without escalating the network failure count.
            raiseFloor(link.instanceID, to: now().addingTimeInterval(1))
            return (nil, false, true)
        }
        let floor = notBefore[link.instanceID]?.version
        // Final synchronous check as the very last statement before
        // `client.send`, guarding against any list change during `route`/`now`.
        switch verifyListedOrigin(for: link) {
        case .matches:
            break
        case .unconfirmed:
            if poll?.link == link { fencePoll() }
            log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
            return (nil, false, true)
        case .mismatch(let absent):
            markAddressChanged(link, absent: absent)
            return (nil, false, false)
        }
        do {
            let response = try await client.send(
                origin: link.origin, route: route, bearer: link.bearer, method: method,
                path: path, body: body, timeout: timeout
            )
            // Any answer (including untyped 401/410 or 200) after the address
            // stopped matching the confirmed list ends resending without backoff.
            // Ignore late origin failures for links superseded while in flight.
            guard links.isCurrentForConfirmation(link) else { return (nil, true, false) }
            switch verifyListedOrigin(for: link) {
            case .matches:
                break
            case .unconfirmed:
                if poll?.link == link { fencePoll() }
                log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
                return (nil, true, false)
            case .mismatch(let absent):
                markAddressChanged(link, absent: absent, fromReply: true)
                return (nil, true, false)
            }
            if (200..<300).contains(response.status), notBefore[link.instanceID]?.version == floor {
                failures[link.instanceID] = nil
                notBefore[link.instanceID] = nil
            }
            return (response, true, false)
        } catch {
            guard links.isCurrentForConfirmation(link) else { return (nil, true, false) }
            switch verifyListedOrigin(for: link) {
            case .matches:
                if !Task.isCancelled {
                    if (error as? HealthSyncError)?.code == "secure_connection_required" {
                        raiseFloor(link.instanceID, to: now().addingTimeInterval(1))
                    } else {
                        backOff(link)
                    }
                }
            case .unconfirmed:
                if poll?.link == link { fencePoll() }
                log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
            case .mismatch(let absent):
                markAddressChanged(link, absent: absent, fromReply: true)
            }
            return (nil, true, false)
        }
    }

    private func handleFailure(_ link: DeviceLinkUse, _ response: DeviceChannelResponse) {
        // A late answer about a link no longer kept changes nothing.
        guard links.isCurrentForConfirmation(link) else { return }
        switch verifyListedOrigin(for: link) {
        case .matches:
            break
        case .unconfirmed:
            if poll?.link == link { fencePoll() }
            log(DeviceOriginGuardEvent.listUnconfirmed.logLine)
            return
        case .mismatch(let absent):
            markAddressChanged(link, absent: absent, fromReply: true)
            return
        }
        switch response.status {
        case 401 where response.retiresCredential, 403 where response.retiresCredential:
            // The instance's own word that it does not know or keeps this
            // link revoked: dropped here, and the next first open of that
            // instance links anew.
            links.linkRefused(link)
            if poll?.link == link { fencePoll() }
        case 426:
            stopped[link.instanceID] = (link.bearer, .updateRequired)
            if poll?.link == link { fencePoll() }
        case 429:
            let delay = response.retryAfter.flatMap { $0.isFinite ? $0 : nil } ?? 30
            raiseFloor(link.instanceID, to: now().addingTimeInterval(min(max(1, delay), Self.maxWait)))
        case 503:
            if let delay = response.retryAfter, delay.isFinite {
                raiseFloor(link.instanceID, to: now().addingTimeInterval(min(max(1, delay), Self.maxWait)))
            } else {
                backOff(link)
            }
        default:
            // A refusal that may lift (bare, ineligible, not the instance's)
            // or any other failure: kept, unused for a while.
            backOff(link)
        }
    }

    /// 1, 2, 4 … 60 seconds between attempts after transient failures.
    private func backOff(_ link: DeviceLinkUse) {
        guard links.isCurrentForConfirmation(link), stopped[link.instanceID]?.bearer != link.bearer else { return }
        switch verifyListedOrigin(for: link) {
        case .matches:
            break
        case .unconfirmed:
            if poll?.link == link { fencePoll() }
            return
        case .mismatch(let absent):
            markAddressChanged(link, absent: absent)
            return
        }
        let count = (failures[link.instanceID] ?? 0) + 1
        failures[link.instanceID] = count
        raiseFloor(link.instanceID, to: now().addingTimeInterval(min(60, pow(2, Double(min(count - 1, 6))))))
    }

    /// A floor only ever moves later.
    private func raiseFloor(_ instanceID: String, to date: Date) {
        floorVersion += 1
        let until = max(date, notBefore[instanceID]?.until ?? date)
        notBefore[instanceID] = (until, floorVersion)
    }
}

// Here rather than beside the manifest: it reads the App's schedule
// capabilities, which the sheet fixture (built with DeviceLink.swift) lacks.
extension DeviceChannelManifest {
    /// What this iPhone can do, in the manifest's terms: each kind of
    /// schedule by its own authorization, Health by whether HealthKit
    /// exists here (not by any read authorization).
    static func capabilities(schedule: SystemScheduleCapabilities, healthAvailable: Bool) -> [String: Any] {
        var capabilities: [String: Any] = [:]
        let reportable: Set<SystemScheduleAuthorization> = [.authorized, .notDetermined, .denied, .restricted]
        if schedule.alarmKitAvailable, reportable.contains(schedule.alarmAuthorization) {
            capabilities["alarm"] = schedule.alarmAuthorization.rawValue
        }
        if schedule.remindersAvailable, reportable.contains(schedule.remindersAuthorization) {
            capabilities["reminder"] = schedule.remindersAuthorization.rawValue
        }
        if healthAvailable { capabilities["health"] = "available" }
        return capabilities
    }
}
