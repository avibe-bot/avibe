import ActivityKit
import Foundation
import ImageIO
import UIKit
import UniformTypeIdentifiers

@MainActor
protocol TurnActivityHandle: AnyObject {
    var id: String { get }
    var attributes: TurnActivityAttributes { get }
    var state: ActivityState { get }
    var content: TurnActivityAttributes.ContentState { get }
    var token: Data? { get }
    var tokens: AsyncStream<Data> { get }
    var states: AsyncStream<ActivityState> { get }
    func update(_ content: TurnActivityAttributes.ContentState) async
    func end(_ content: TurnActivityAttributes.ContentState?, immediately: Bool) async
}

@MainActor
final class SystemTurnActivity: TurnActivityHandle {
    let activity: Activity<TurnActivityAttributes>
    init(_ activity: Activity<TurnActivityAttributes>) { self.activity = activity }
    var id: String { activity.id }
    var attributes: TurnActivityAttributes { activity.attributes }
    var state: ActivityState { activity.activityState }
    var content: TurnActivityAttributes.ContentState { activity.content.state }
    var token: Data? { activity.pushToken }
    var tokens: AsyncStream<Data> {
        AsyncStream { continuation in
            let task = Task {
                for await token in activity.pushTokenUpdates { continuation.yield(token) }
                continuation.finish()
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }
    var states: AsyncStream<ActivityState> {
        AsyncStream { continuation in
            let task = Task {
                for await state in activity.activityStateUpdates { continuation.yield(state) }
                continuation.finish()
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }
    func update(_ content: TurnActivityAttributes.ContentState) async {
        await activity.update(ActivityContent(state: content, staleDate: content.staleDate))
    }
    func end(_ content: TurnActivityAttributes.ContentState?, immediately: Bool) async {
        let final = content ?? self.content
        await activity.end(ActivityContent(state: final, staleDate: nil),
                           dismissalPolicy: immediately ? .immediate : .after(final.dismissalDate))
    }
}

/// One owner for requests, token rotation, dismissal and account boundaries.
/// The ledger detects a card removed while the process was away; it never
/// recreates an Activity. Only an admitted scene departure can create one.
@MainActor
final class TurnActivityCoordinator {
    struct Target: Codable, Equatable {
        let accountID: String
        let instanceOrigin: String
        let storeID: UUID
        let instanceID: String?

        init(accountID: String, instanceOrigin: String, storeID: UUID, instanceID: String? = nil) {
            self.accountID = accountID
            self.instanceOrigin = instanceOrigin
            self.storeID = storeID
            self.instanceID = instanceID
        }

        /// Same account, origin, and store, and matching instanceID when both know it.
        func matches(_ other: Target) -> Bool {
            accountID == other.accountID
                && instanceOrigin == other.instanceOrigin
                && storeID == other.storeID
                && (instanceID == nil || other.instanceID == nil || instanceID == other.instanceID)
        }
    }
    struct Record: Codable {
        let id: String
        var target: Target
        let sessionID: String
        let turnID: String
        let registrationID: String
        let requestedAt: Int
        var registeredAt: Date?
        var observedToken: Data?
        var isPartner: Bool

        init(
            id: String,
            target: Target,
            sessionID: String,
            turnID: String,
            registrationID: String,
            requestedAt: Int,
            registeredAt: Date? = nil,
            observedToken: Data? = nil,
            isPartner: Bool = false
        ) {
            self.id = id
            self.target = target
            self.sessionID = sessionID
            self.turnID = turnID
            self.registrationID = registrationID
            self.requestedAt = requestedAt
            self.registeredAt = registeredAt
            self.observedToken = observedToken
            self.isPartner = isPartner
        }

        enum CodingKeys: CodingKey {
            case id, target, sessionID, turnID, registrationID, requestedAt, registeredAt, observedToken, isPartner
        }

        init(from decoder: Decoder) throws {
            let values = try decoder.container(keyedBy: CodingKeys.self)
            id = try values.decode(String.self, forKey: .id)
            target = try values.decode(Target.self, forKey: .target)
            sessionID = try values.decode(String.self, forKey: .sessionID)
            turnID = try values.decode(String.self, forKey: .turnID)
            registrationID = try values.decode(String.self, forKey: .registrationID)
            requestedAt = try values.decode(Int.self, forKey: .requestedAt)
            registeredAt = try values.decodeIfPresent(Date.self, forKey: .registeredAt)
            observedToken = try values.decodeIfPresent(Data.self, forKey: .observedToken)
            isPartner = try values.decodeIfPresent(Bool.self, forKey: .isPartner) ?? false
        }
    }
    private struct Ledger: Codable {
        var records: [String: Record] = [:]
        var shownTurns: [String: Int] = [:]
        var dismissedPartners: [String: Int] = [:]
        enum CodingKeys: CodingKey { case records, shownTurns, dismissedPartners }
        init() {}
        init(from decoder: Decoder) throws {
            let values = try decoder.container(keyedBy: CodingKeys.self)
            records = try values.decode([String: Record].self, forKey: .records)
            shownTurns = try values.decodeIfPresent([String: Int].self, forKey: .shownTurns) ?? [:]
            dismissedPartners = try values.decodeIfPresent([String: Int].self, forKey: .dismissedPartners) ?? [:]
            // An older build's surviving temporary-Agent cards count as already shown, too.
            for record in records.values where !record.isPartner { shownTurns[record.turnID] = record.requestedAt }
        }
    }
    enum ObservationAvatar: Equatable {
        case mascot
        case emoji(String, hue: Int)
        case imageURL(String)
    }
    struct Observation: Equatable {
        let sessionID: String
        let agentName: String
        let sessionTitle: String?
        let running: Bool
        let target: Target
        let partner: Bool
        let avatar: ObservationAvatar?

        init(
            sessionID: String,
            agentName: String,
            sessionTitle: String?,
            running: Bool,
            target: Target,
            partner: Bool = false,
            avatar: ObservationAvatar? = nil
        ) {
            self.sessionID = sessionID
            self.agentName = agentName
            self.sessionTitle = sessionTitle
            self.running = running
            self.target = target
            self.partner = partner
            self.avatar = avatar
        }
    }
    private struct PrefetchedTurn {
        let id: String
        let content: TurnActivityAttributes.ContentState
        let serverPartner: Bool
    }
    private struct CachedAvatar {
        let target: Target
        let url: String
        let thumbnailData: Data
    }
    private enum LookupState: Equatable {
        case none
        case pending(Date)
        case finished(TurnCardRecord.Lookup, Int)
    }
    private enum StartDecision {
        case start(PrefetchedTurn, String)
        case skip(TurnCardRecord.Outcome)
    }
    typealias BackgroundTask = @MainActor (@escaping @MainActor () -> Void) -> (@MainActor () -> Void)
    typealias FetchImage = @MainActor (Target, String) async throws -> Data?
    private var observation: Observation?
    private var prefetched: PrefetchedTurn?
    private var cachedAvatar: CachedAvatar?
    private var runningSince: Date?
    private var lookupState: LookupState = .none
    private var dryRunShownTurns: [String: Int] = [:]
    private var pendingPartnerDismissalChecks: Set<String> = []
    private var dismissalCheckingIDs: Set<String> = []
    private static let dryRunShownLimit = 128
    private static let partnerDismissalTTL: TimeInterval = 3600
    private var observationRevision = 0
    private var prefetchRetryTask: Task<Void, Never>?
    private var avatarFetchTask: Task<Void, Never>?
    private var departureTask: Task<Void, Never>?
    private let beginBackgroundTask: BackgroundTask
    private let isActive: @MainActor () -> Bool
    private let pathUse: DirectPathUse
    private let prefetchRetryDelay: TimeInterval
    private static let settingKey = "avibe.liveActivities.enabled"
    /// One-time migration marker restoring devices forced off by builds 55.1
    /// and 56.1 (when the settings row was hidden) and setting the initial
    /// default; after this runs once, the user's own toggle is law.
    private static let settingMigratedKey = "avibe.liveActivities.enabled.v2"
    /// One-line default for Lock Screen and Dynamic Island progress.
    static let defaultLockScreenProgressEnabled = true
    /// Lock Screen and Dynamic Island progress ships switched on (12-31,
    /// partner conversation card + temporary Agent card). Off, the setting
    /// reads off (the user's stored choice is kept for a later switched-on
    /// build), nothing starts a card, and a card an earlier build left ends
    /// at launch and whenever the App comes to the front.
    static let shipsLockScreenProgress = true
    private let available: Bool
    private var storedEnabled: Bool { defaults.bool(forKey: Self.settingKey) }
    var deviceEnabled: Bool { available && storedEnabled }

    typealias Request = @MainActor (Target, String, String, [String: Any]?) async throws -> VoiceCaptureInstanceClient.Response
    typealias Create = @MainActor (TurnActivityAttributes, TurnActivityAttributes.ContentState) throws -> any TurnActivityHandle

    private let defaults: UserDefaults
    private let now: @MainActor () -> Date
    private let enabled: @MainActor () -> Bool
    private let activities: @MainActor () -> [any TurnActivityHandle]
    private let create: Create
    private let requestOverride: Request?
    private let fetchImageOverride: FetchImage?
    /// Whether a request may go to a record's instance now: the session
    /// lists that address for that account, and avibe.bot confirmed the
    /// session within its lifetime (`MobileSessionConfirmation`). A row
    /// kept from an earlier launch names an address that may since have
    /// left the account; nothing is loaded from it or sent to it then.
    private let mayRequest: @MainActor (Target) -> Bool
    private var clients: [UUID: VoiceCaptureInstanceClient] = [:]
    private var ledger: Ledger
    private var tokenTasks: [String: Task<Void, Never>] = [:]
    private var stateTasks: [String: Task<Void, Never>] = [:]
    private var locallyEnding: Set<String> = []
    private var epoch = 0
    private var starting = false
    private var selectedTarget: Target?
    private var authorizationTask: Task<Void, Never>?
    private var mutations: [String: Task<Bool, Error>] = [:]
    private enum Failure: Error { case unavailable, rejected(String) }
    private static let ledgerKey = "avibe.liveActivities.turns.v1"

    init(defaults: UserDefaults = .standard, now: @escaping @MainActor () -> Date = { Date() },
         enabled: @escaping @MainActor () -> Bool = { ActivityAuthorizationInfo().areActivitiesEnabled },
         activities: @escaping @MainActor () -> [any TurnActivityHandle] = { Activity<TurnActivityAttributes>.activities.map { SystemTurnActivity($0) } },
         create: @escaping Create = { attributes, state in
             SystemTurnActivity(try Activity.request(attributes: attributes,
                 content: ActivityContent(state: state, staleDate: state.staleDate), pushType: .token))
         }, request: Request? = nil,
         fetchImage: FetchImage? = nil,
         mayRequest: @escaping @MainActor (Target) -> Bool,
         available: Bool = TurnActivityCoordinator.shipsLockScreenProgress,
         isActive: @escaping @MainActor () -> Bool = { UIApplication.shared.applicationState == .active },
         beginBackgroundTask: @escaping BackgroundTask = { expiration in
             let lease = TurnActivityBackgroundLease(expiration: expiration)
             return { lease.end() }
         },
         pathUse: DirectPathUse = .shared,
         prefetchRetryDelay: TimeInterval = 1.5) {
        self.isActive = isActive
        self.beginBackgroundTask = beginBackgroundTask
        self.pathUse = pathUse
        self.prefetchRetryDelay = prefetchRetryDelay
        self.defaults = defaults
        self.available = available
        if available, !defaults.bool(forKey: Self.settingMigratedKey) {
            defaults.set(Self.defaultLockScreenProgressEnabled, forKey: Self.settingKey)
            defaults.set(true, forKey: Self.settingMigratedKey)
        }
        self.mayRequest = mayRequest
        self.now = now
        self.enabled = enabled
        self.activities = activities
        self.create = create
        requestOverride = request
        fetchImageOverride = fetchImage
        ledger = defaults.data(forKey: Self.ledgerKey).flatMap {
            try? JSONDecoder().decode(Ledger.self, from: $0)
        } ?? Ledger()
    }

    func observeAuthorization() {
        guard authorizationTask == nil else { return }
        authorizationTask = Task { [weak self] in
            for await enabled in ActivityAuthorizationInfo().activityEnablementUpdates {
                guard !Task.isCancelled else { return }
                if !enabled { await self?.endAll(reason: "disabled") }
            }
        }
    }

    deinit {
        authorizationTask?.cancel()
        prefetchRetryTask?.cancel()
        avatarFetchTask?.cancel()
        tokenTasks.values.forEach { $0.cancel() }
        stateTasks.values.forEach { $0.cancel() }
    }

    func setting() -> [String: Any] {
        ["enabled": deviceEnabled, "systemEnabled": enabled()]
    }

    func setSetting(_ value: Bool) async {
        // Switched off: no page shows the row; store nothing, start nothing.
        guard available else { await endAll(reason: "disabled"); return }
        defaults.set(true, forKey: Self.settingMigratedKey)
        defaults.set(value, forKey: Self.settingKey)
        if !value { await endAll(reason: "disabled") }
    }

    func observe(_ value: Observation?) async {
        guard value?.target == selectedTarget || value == nil else { return }
        guard observation != value else { return }
        let previous = observation
        observation = value
        if let value, value.running {
            if previous?.running != true
                || previous?.sessionID != value.sessionID
                || previous?.target != value.target {
                runningSince = now()
            }
        } else {
            runningSince = nil
        }
        // Switched off with the stored setting off/unset: keep the observation
        // only so a departure can record `setting_off`, and make no request.
        guard available || storedEnabled else {
            observationRevision += 1
            prefetchRetryTask?.cancel()
            avatarFetchTask?.cancel()
            prefetched = nil
            lookupState = .none
            return
        }
        // If switched on and device setting is explicitly off, avoid prefetching.
        guard !available || deviceEnabled else {
            observationRevision += 1
            prefetchRetryTask?.cancel()
            avatarFetchTask?.cancel()
            prefetched = nil
            lookupState = .none
            return
        }
        if let value, value.running, value.partner, case .imageURL(let path) = value.avatar {
            prefetchAvatar(target: value.target, path: path)
        }
        await refreshObservation()
    }

    private func clearObservation() {
        observation = nil
        prefetched = nil
        runningSince = nil
        lookupState = .none
        prefetchRetryTask?.cancel()
        prefetchRetryTask = nil
        avatarFetchTask?.cancel()
        avatarFetchTask = nil
        observationRevision += 1
    }

    private func elapsedMs(from start: Date, to end: Date) -> Int {
        let delta = end.timeIntervalSince(start)
        guard delta.isFinite, delta > 0 else { return 0 }
        let maxSeconds = Double(TurnCardRecord.maxMilliseconds) / 1000.0
        if delta >= maxSeconds { return TurnCardRecord.maxMilliseconds }
        return TurnCardRecord.clampMs(Int((delta * 1000.0).rounded()))
    }

    private func refreshObservation(allowRetry: Bool = true) async {
        prefetchRetryTask?.cancel()
        prefetchRetryTask = nil
        observationRevision += 1
        let revision = observationRevision
        prefetched = nil
        lookupState = .none
        guard let observation, observation.running, observation.target == selectedTarget else { return }
        let startedAt = now()
        lookupState = .pending(startedAt)
        var query = URLComponents()
        var items = [URLQueryItem(name: "session_id", value: observation.sessionID)]
        if observation.partner {
            items.append(URLQueryItem(name: "scope", value: "partner"))
        }
        query.queryItems = items
        do {
            let response = try await request(observation.target, "GET", Self.base + "/turn?" + (query.percentEncodedQuery ?? ""), nil)
            guard revision == observationRevision else { return }
            let durationMs = elapsedMs(from: startedAt, to: now())
            if response.redirected {
                lookupState = .finished(.refused, durationMs)
                return
            }
            if response.status == 200 {
                if let turn = response.json?["turn"] as? [String: Any],
                   let id = turn["turn_id"] as? String, !id.isEmpty,
                   let content = Self.content(turn), content.phase.isRunning {
                    let serverPartner = turn["partner"] as? Bool ?? false
                    prefetched = PrefetchedTurn(id: id, content: content, serverPartner: serverPartner)
                    lookupState = .finished(.ok, durationMs)
                } else {
                    lookupState = .finished(.badAnswer, durationMs)
                }
                return
            }
            if response.status == 409, response.errorCode == "no_active_turn" {
                lookupState = .finished(.noActiveTurn, durationMs)
                if allowRetry { schedulePrefetchRetry(revision: revision) }
                return
            }
            if response.status == 0
                || response.status == 502
                || response.status == 503
                || response.status == 504
                || (520...599).contains(response.status) {
                lookupState = .finished(.noAnswer, durationMs)
                if allowRetry { schedulePrefetchRetry(revision: revision) }
                return
            }
            if (400..<500).contains(response.status) {
                lookupState = .finished(.refused, durationMs)
                return
            }
            lookupState = .finished(.badAnswer, durationMs)
        } catch {
            // A failed prefetch cannot authorize a departure start.
            guard revision == observationRevision else { return }
            if case NativePushError.unavailable = error {
                // Thrown locally before any request goes out; report as not asked.
                lookupState = .none
                return
            }
            let durationMs = elapsedMs(from: startedAt, to: now())
            let result: TurnCardRecord.Lookup
            if case VoiceCaptureInstanceClient.Failure.signIn = error {
                result = .refused
            } else if case VoiceCaptureInstanceClient.Failure.forbidden = error {
                result = .refused
            } else {
                result = .noAnswer
            }
            lookupState = .finished(result, durationMs)
            if allowRetry && result == .noAnswer { schedulePrefetchRetry(revision: revision) }
        }
    }

    /// One bounded retry when a Turn was still entering `starting` or the first
    /// lookup transiently missed while the conversation remained running.
    private func schedulePrefetchRetry(revision: Int) {
        guard available, prefetchRetryDelay > 0 else { return }
        prefetchRetryTask = Task { [weak self] in
            let nanos = UInt64((self?.prefetchRetryDelay ?? 1.5) * 1_000_000_000)
            try? await Task.sleep(nanoseconds: nanos)
            guard let self, !Task.isCancelled, self.observationRevision == revision,
                  self.prefetched == nil, self.observation?.running == true else { return }
            await self.refreshObservation(allowRetry: false)
        }
    }

    private func prefetchAvatar(target: Target, path: String) {
        if let cached = cachedAvatar, cached.target == target, cached.url == path { return }
        avatarFetchTask?.cancel()
        avatarFetchTask = Task { [weak self] in
            guard let self else { return }
            guard let raw = try? await self.fetchImageData(target, path),
                  !Task.isCancelled,
                  let thumb = Self.encodeAvatarThumbnail(raw) else { return }
            self.cachedAvatar = CachedAvatar(target: target, url: path, thumbnailData: thumb)
        }
    }

    static func voiceTarget(for target: Target) -> VoiceCaptureTarget? {
        guard let url = URL(string: target.instanceOrigin), let origin = WebOrigin(url: url) else { return nil }
        return VoiceCaptureTarget(
            accountID: target.accountID,
            instanceID: target.instanceID ?? "",
            origin: origin,
            storeIdentifier: target.storeID
        )
    }

    private func fetchImageData(_ target: Target, _ path: String) async throws -> Data? {
        guard mayRequest(target) else { return nil }
        if let fetchImageOverride { return try await fetchImageOverride(target, path) }
        guard let voiceTarget = Self.voiceTarget(for: target) else { return nil }
        let id = UUID()
        let client = VoiceCaptureInstanceClient(target: voiceTarget)
        clients[id] = client
        defer { client.close(); clients.removeValue(forKey: id) }
        return try await client.fetchBinary(path)
    }

    /// Compresses a fetched partner photo to a small square HEIC (falling back
    /// to JPEG) thumbnail strictly within `maxRawBytes` so base64-encoded
    /// ActivityAttributes + ContentState stay comfortably under Apple's 4 KB ceiling.
    /// Uses `CGImageSourceCreateThumbnailAtIndex` capped at 84 px so arbitrarily
    /// large uploads never decode full-resolution bitmaps into memory.
    static func encodeAvatarThumbnail(_ raw: Data, maxRawBytes: Int = 1800) -> Data? {
        guard let source = CGImageSourceCreateWithData(raw as CFData, nil) else { return nil }
        let thumbOptions: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: 84,
            kCGImageSourceShouldCacheImmediately: true,
        ]
        guard let cgImage = CGImageSourceCreateThumbnailAtIndex(source, 0, thumbOptions as CFDictionary) else {
            return nil
        }
        let attempts: [(Int, CGFloat)] = [(84, 0.60), (84, 0.45), (84, 0.30), (64, 0.45), (64, 0.30)]
        let utis: [CFString] = [UTType.heic.identifier as CFString, UTType.jpeg.identifier as CFString]
        for (px, quality) in attempts {
            guard let cropped = squareThumb(cgImage, size: px) else { continue }
            for uti in utis {
                let out = NSMutableData()
                guard let dest = CGImageDestinationCreateWithData(out, uti, 1, nil) else { continue }
                let options: [CFString: Any] = [kCGImageDestinationLossyCompressionQuality: quality]
                CGImageDestinationAddImage(dest, cropped, options as CFDictionary)
                if CGImageDestinationFinalize(dest), out.length > 0, out.length <= maxRawBytes {
                    return out as Data
                }
            }
        }
        return nil
    }

    private static func squareThumb(_ image: CGImage, size: Int) -> CGImage? {
        let side = min(image.width, image.height)
        guard side > 0 else { return nil }
        let cropRect = CGRect(
            x: (image.width - side) / 2,
            y: (image.height - side) / 2,
            width: side,
            height: side
        )
        let square = image.cropping(to: cropRect) ?? image
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: size,
            height: size,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue
        ) else { return nil }
        ctx.interpolationQuality = .high
        // Fill an opaque neutral ground first so transparent PNG logos never
        // composite onto an uninitialized black canvas.
        ctx.setFillColor(UIColor(red: 0.96, green: 0.96, blue: 0.97, alpha: 1).cgColor)
        ctx.fill(CGRect(x: 0, y: 0, width: size, height: size))
        ctx.draw(square, in: CGRect(x: 0, y: 0, width: size, height: size))
        return ctx.makeImage()
    }

    private func resolvedPartnerAvatar(for observation: Observation) -> TurnActivityAttributes.PartnerAvatar? {
        switch observation.avatar {
        case .mascot:
            return .mascot
        case .emoji(let emoji, let hue):
            return .emoji(emoji, hue: hue)
        case .imageURL(let path):
            if let cached = cachedAvatar, cached.target == observation.target, cached.url == path {
                return .image(cached.thumbnailData)
            }
            // Picture missing or still loading: AvibeMark stands in its place.
            return nil
        case nil:
            return .initial(hue: TurnActivityAttributes.nameHue(observation.agentName))
        }
    }

    func foreground(target: Target?) async {
        // Switched off: a card still showing (an earlier build's) ends here.
        guard available else {
            await endAll(reason: "disabled")
            guard storedEnabled, target == selectedTarget else { return }
            await refreshObservation()
            return
        }
        guard target == selectedTarget else { return }
        if deviceEnabled {
            if let observation, observation.running, observation.partner,
               case .imageURL(let path) = observation.avatar {
                prefetchAvatar(target: observation.target, path: path)
            }
            await refreshObservation()
        }
        await reconcile(target: target)
    }

    private static func partnerSuppressionKey(accountID: String, instanceOrigin: String, turnID: String) -> String {
        "\(accountID)\u{1F}\(instanceOrigin)\u{1F}\(turnID)"
    }

    /// Shared start-condition check for both the real start and the switched-off
    /// dry run so their conditions cannot drift apart. Synchronous, no I/O.
    private func evaluateStart(
        observation: Observation,
        registrationID: String?,
        target: Target?,
        confirmed: Bool
    ) -> StartDecision {
        let settingOn = available ? deviceEnabled : storedEnabled
        guard settingOn else { return .skip(.settingOff) }
        guard enabled() else { return .skip(.systemOff) }
        guard isActive() else { return .skip(.notActive) }
        guard observation.running else { return .skip(.notRunning) }
        guard observation.target == selectedTarget,
              target == nil || observation.target == target else {
            return .skip(.otherInstance)
        }
        guard confirmed, mayRequest(observation.target) else { return .skip(.notConfirmed) }
        let timestamp = now().timeIntervalSince1970
        if available {
            ledger.shownTurns = ledger.shownTurns.filter { timestamp - Double($0.value) < 30 * 86400 }
            ledger.dismissedPartners = ledger.dismissedPartners.filter { timestamp - Double($0.value) < Self.partnerDismissalTTL }
        } else {
            dryRunShownTurns = dryRunShownTurns.filter { timestamp - Double($0.value) < 30 * 86400 }
        }
        guard let turn = prefetched else { return .skip(.noTurn) }
        let alreadyShown: Bool
        if turn.serverPartner {
            let key = Self.partnerSuppressionKey(
                accountID: observation.target.accountID,
                instanceOrigin: observation.target.instanceOrigin,
                turnID: turn.id
            )
            let dismissedRecently = ledger.dismissedPartners[key].map { timestamp - Double($0) < Self.partnerDismissalTTL } == true
            let checkingDismissal = pendingPartnerDismissalChecks.contains(key)
            let standingSamePartner = activities().contains {
                $0.attributes.accountID == observation.target.accountID
                    && $0.attributes.instanceOrigin == observation.target.instanceOrigin
                    && $0.attributes.turnID == turn.id
                    && ($0.state == .active || $0.state == .stale)
            }
            alreadyShown = available
                ? (dismissedRecently || checkingDismissal || standingSamePartner)
                : (dismissedRecently || dryRunShownTurns[key] != nil)
        } else {
            let shownInLedger = ledger.shownTurns[turn.id].map { timestamp - Double($0) < 30 * 86400 } == true
            alreadyShown = available
                ? shownInLedger
                : (shownInLedger || dryRunShownTurns[turn.id] != nil)
        }
        guard !alreadyShown else { return .skip(.alreadyShown) }
        guard let registrationID else { return .skip(.noPushRegistration) }
        return .start(turn, registrationID)
    }

    private func recordDryRunShownTurn(_ turnID: String) {
        dryRunShownTurns[turnID] = Int(now().timeIntervalSince1970)
        if dryRunShownTurns.count > Self.dryRunShownLimit,
           let oldest = dryRunShownTurns.min(by: { $0.value < $1.value })?.key {
            dryRunShownTurns.removeValue(forKey: oldest)
        }
    }

    private func recordDeparture(outcome: TurnCardRecord.Outcome, observation: Observation, target: Target?) {
        let timestamp = now()
        let lookup: TurnCardRecord.Lookup
        let lookupMs: Int
        switch lookupState {
        case .none:
            lookup = .none
            lookupMs = -1
        case .pending(let startedAt):
            lookup = .pending
            lookupMs = elapsedMs(from: startedAt, to: timestamp)
        case .finished(let result, let durationMs):
            lookup = result
            lookupMs = durationMs
        }
        let runningMs: Int
        if observation.running, let runningSince {
            runningMs = elapsedMs(from: runningSince, to: timestamp)
        } else {
            runningMs = -1
        }
        let scopeTarget: Target
        if let target, target.accountID == observation.target.accountID {
            scopeTarget = target
        } else if let selectedTarget, selectedTarget.accountID == observation.target.accountID {
            scopeTarget = selectedTarget
        } else {
            scopeTarget = observation.target
        }
        guard let url = URL(string: scopeTarget.instanceOrigin),
              let authority = DirectAuthority(instanceURL: url) else { return }
        let scope = DirectPathUse.Scope(store: scopeTarget.storeID, host: authority.host)
        pathUse.recordTurnCard(
            TurnCardRecord(outcome: outcome, lookup: lookup, lookupMs: lookupMs, runningMs: runningMs),
            scope: scope
        )
    }

    /// Called synchronously by UIScene.willDeactivateNotification. There is no
    /// suspension before Activity.request: UIKit may leave active on return.
    @discardableResult
    func willDeactivate(
        registrationID: String?,
        target: Target? = nil,
        confirmed: Bool = true
    ) -> Task<Void, Never>? {
        guard let observation else { return nil }
        if starting {
            if observation.running {
                recordDeparture(outcome: .alreadyStarting, observation: observation, target: target)
            }
            return nil
        }
        let decision = evaluateStart(
            observation: observation,
            registrationID: registrationID,
            target: target,
            confirmed: confirmed
        )
        guard available else {
            let outcome: TurnCardRecord.Outcome
            switch decision {
            case .start(let turn, _):
                outcome = .wouldStart
                let dryRunKey = turn.serverPartner
                    ? Self.partnerSuppressionKey(
                        accountID: observation.target.accountID,
                        instanceOrigin: observation.target.instanceOrigin,
                        turnID: turn.id
                    )
                    : turn.id
                recordDryRunShownTurn(dryRunKey)
            case .skip(let reason):
                outcome = reason
            }
            recordDeparture(outcome: outcome, observation: observation, target: target)
            return nil
        }
        guard case .start(let turn, let registrationID) = decision else {
            if case .skip(let reason) = decision, observation.running {
                recordDeparture(outcome: reason, observation: observation, target: target)
            }
            return nil
        }
        starting = true
        let generation = epoch
        let displaced = activities()
        let displacedIDs = Set(displaced.map(\.id))
        // Leave already-missing partner rows (whether mid-GET or waiting to retry
        // an offline/5xx swipe check) untouched so starting another partner never
        // overwrites a pending swipe check with `DELETE replaced`.
        let oldRecords = ledger.records.values.filter {
            !($0.isPartner && (dismissalCheckingIDs.contains($0.id) || !displacedIDs.contains($0.id)))
        }
        let activity: any TurnActivityHandle
        let requestedAt = Int(now().timeIntervalSince1970)
        // Authoritative partner mode requires the home to confirm `partner: true`
        // so a new App against an older home keeps today's Turn card cleanly.
        let isPartner = turn.serverPartner
        let avatar = isPartner ? resolvedPartnerAvatar(for: observation) : nil
        var attributes = TurnActivityAttributes(
            agentName: TurnActivityAttributes.displayName(observation.agentName, limit: 40),
            sessionTitle: nil,
            accountID: observation.target.accountID, instanceOrigin: observation.target.instanceOrigin,
            sessionID: observation.sessionID, turnID: turn.id,
            isPartner: isPartner, partnerAvatar: avatar
        )
        if attributes.partnerAvatar != nil,
           !TurnActivityAttributes.fitsActivityBudget(attributes: attributes, state: turn.content) {
            attributes.partnerAvatar = nil
        }
        do {
            activity = try create(attributes, turn.content)
        } catch {
            starting = false
            recordDeparture(outcome: .createFailed, observation: observation, target: target)
            return nil // The previous card and its observers remain untouched.
        }
        recordDeparture(outcome: .started, observation: observation, target: target)
        for old in displaced {
            locallyEnding.insert(old.id)
            tokenTasks.removeValue(forKey: old.id)?.cancel()
            stateTasks.removeValue(forKey: old.id)?.cancel()
        }
        // Persist retirement together with the replacement. Even if the process
        // exits before end(), an old card cannot register or accept a suspended
        // GET; its captured row is only used for best-effort DELETE. Retained
        // partner swipe-check rows stay in the ledger for their next retry.
        for old in oldRecords {
            ledger.records.removeValue(forKey: old.id)
        }
        let record = Record(id: activity.id, target: observation.target, sessionID: observation.sessionID,
                            turnID: turn.id, registrationID: registrationID, requestedAt: requestedAt,
                            isPartner: isPartner)
        ledger.records[record.id] = record
        // Temporary Agents keep "one Turn, one card". For partners, only a
        // confirmed user swipe suppresses that partner (per account+instance)
        // for one hour; replacement, token timeout, refused PUT, setting toggle,
        // and home/system ends leave the way free unless a card stands.
        if !isPartner {
            ledger.shownTurns[turn.id] = requestedAt
        }
        save()
        let endBackgroundTask = beginBackgroundTask { [weak self] in self?.departureTask?.cancel() }
        let task = Task { @MainActor in
            defer { endBackgroundTask(); self.starting = false; self.departureTask = nil }
            for old in displaced { await old.end(nil, immediately: true) }
            for old in oldRecords { await self.remove(old, reason: "replaced") }
            guard generation == self.epoch, !Task.isCancelled else {
                await activity.end(nil, immediately: true)
                return
            }
            self.observeState(activity, record: record)
            let token = await self.firstToken(activity)
            guard generation == self.epoch, !Task.isCancelled, let token,
                  !self.locallyEnding.contains(record.id),
                  activity.state == .active || activity.state == .stale else {
                await self.finish(activity, record: record, reason: "system_ended")
                return
            }
            do {
                if try await self.register(token, activity: activity, record: record, generation: generation) {
                    self.observeTokens(activity, record: record)
                }
            } catch {
                if case Failure.unavailable = error {
                    self.observeTokens(activity, record: record)
                } else {
                    await self.finish(activity, record: record, reason: "system_ended")
                }
            }
        }
        departureTask = task
        return task
    }

    func endAll(reason: String, invalidate: Bool = true) async {
        if invalidate { epoch += 1; departureTask?.cancel() }
        let current = activities()
        let missing = ledger.records.values.filter { record in !current.contains { $0.id == record.id } }
        for activity in current {
            await finish(activity, record: ledger.records[activity.id], reason: reason)
        }
        // Use the captured set: a cleanup must never consume a newer start's row.
        for record in missing { await remove(record, reason: reason) }
    }

    /// Startup with the device setting off retires old cards locally before
    /// account reconciliation. Keep the shown-Turn history, never its tokens.
    func endAllLocally() async {
        epoch += 1
        tokenTasks.values.forEach { $0.cancel() }
        tokenTasks.removeAll()
        stateTasks.values.forEach { $0.cancel() }
        stateTasks.removeAll()
        for activity in activities() where !activity.attributes.isPartner {
            ledger.shownTurns[activity.attributes.turnID] = ledger.shownTurns[activity.attributes.turnID] ?? Int(now().timeIntervalSince1970)
        }
        ledger.records.removeAll()
        save()
        for activity in activities() where activity.state != .dismissed {
            await activity.end(nil, immediately: true)
        }
    }

    func removeInstances(outside origins: Set<String>, accountID: String) async {
        let removed = activities().filter {
            $0.attributes.accountID == accountID && !origins.contains($0.attributes.instanceOrigin)
        }
        if let target = selectedTarget, target.accountID == accountID, !origins.contains(target.instanceOrigin) {
            selectTarget(nil)
        }
        for activity in removed {
            await finish(activity, record: ledger.records[activity.id], reason: "instance_switch")
        }
    }

    func selectTarget(_ target: Target?) {
        guard selectedTarget != target else { return }
        selectedTarget = target
        cachedAvatar = nil
        clearObservation()
        epoch += 1
        tokenTasks.values.forEach { $0.cancel() }
        tokenTasks.removeAll()
    }

    func reconcile(target: Target?) async {
        guard target == selectedTarget else { return }
        guard deviceEnabled else { return }
        guard enabled() else { await endAll(reason: "disabled"); return }
        let generation = epoch
        // Upgrade surviving ledger rows persisted before Target carried instanceID.
        if let target, let instanceID = target.instanceID {
            var upgraded = false
            for (id, var record) in ledger.records where record.target.instanceID == nil
                && record.target.accountID == target.accountID
                && record.target.instanceOrigin == target.instanceOrigin
                && record.target.storeID == target.storeID
            {
                record.target = Target(
                    accountID: record.target.accountID,
                    instanceOrigin: record.target.instanceOrigin,
                    storeID: record.target.storeID,
                    instanceID: instanceID
                )
                ledger.records[id] = record
                upgraded = true
            }
            if upgraded { save() }
        }
        let current = activities()
        for record in Array(ledger.records.values) where !current.contains(where: { $0.id == record.id }) {
            if record.isPartner {
                if now().timeIntervalSince1970 >= Double(record.requestedAt + 28800 - 60) {
                    await remove(record, reason: "system_ended")
                } else {
                    await handleExternalPartnerDismissal(record)
                }
            } else {
                await remove(record, reason: "dismissed")
            }
        }
        for activity in current {
            guard generation == epoch else { return }
            let record = ledger.records[activity.id]
            guard let target, activity.attributes.accountID == target.accountID,
                  activity.attributes.instanceOrigin == target.instanceOrigin else {
                await finish(activity, record: record, reason: "instance_switch")
                continue
            }
            guard let record else {
                await finish(activity, record: nil, reason: "system_ended")
                continue
            }
            if activity.state == .dismissed {
                if record.isPartner {
                    if now().timeIntervalSince1970 >= Double(record.requestedAt + 28800 - 60) {
                        await remove(record, reason: "system_ended")
                    } else {
                        await handleExternalPartnerDismissal(record)
                    }
                } else {
                    await remove(record, reason: "dismissed")
                }
                continue
            }
            if activity.state != .ended {
                observeState(activity, record: record)
                observeTokens(activity, record: record)
            }
            do {
                if record.registeredAt == nil || activity.token.map({ $0 != record.observedToken }) == true {
                    // A terminal PUT response already supplied the final one-hour card.
                    if activity.state == .ended { continue }
                    if now().timeIntervalSince1970 >= Double(record.requestedAt + 28800) {
                        await finish(activity, record: record, reason: "system_ended")
                    } else if let token = activity.token {
                        _ = try await register(token, activity: activity, record: record, generation: generation)
                    }
                    continue
                }
                let response = try await request(record.target, "GET", Self.base + "/" + record.id, nil)
                // A GET describes the token registered when it began. Rotation may
                // have started a PUT while this request was suspended.
                guard generation == epoch, let current = ledger.records[record.id],
                      current.registeredAt != nil, current.observedToken == record.observedToken,
                      activity.token == nil || activity.token == record.observedToken else { continue }
                if response.status == 404 {
                    await finish(activity, record: record, reason: "system_ended")
                } else if response.status == 200, let body = response.json?["activity"] as? [String: Any] {
                    await apply(body, activity: activity, record: record)
                }
            } catch { /* Offline: keep the server's stale deadline; never advance it locally. */ }
        }
    }

    /// Synchronously fences suspended work and releases account-owned WebViews.
    /// Actual logout cleanup runs in the account coordinator's awaited push hook.
    func invalidateRequests() -> [WebsiteDataStoreReleaseBarrier] {
        selectedTarget = nil
        cachedAvatar = nil
        clearObservation()
        dryRunShownTurns.removeAll()
        pendingPartnerDismissalChecks.removeAll()
        dismissalCheckingIDs.removeAll()
        departureTask?.cancel()
        epoch += 1
        tokenTasks.values.forEach { $0.cancel() }
        tokenTasks.removeAll()
        stateTasks.values.forEach { $0.cancel() }
        stateTasks.removeAll()
        let barriers = clients.values.compactMap(\.releaseBarrier)
        clients.values.forEach { $0.close() }
        clients.removeAll()
        return barriers
    }

    func attributes(for url: URL) -> TurnActivityAttributes? {
        guard let id = TurnActivityAttributes.activityID(from: url) else { return nil }
        return activities().first { $0.id == id && $0.state != .dismissed }?.attributes
    }

    private static let base = "/api/web-push/live-activities"
    private func save() {
        if let data = try? JSONEncoder().encode(ledger) { defaults.set(data, forKey: Self.ledgerKey) }
    }

    /// A request that got no answer from the instance this soon lost its
    /// connection rather than ran out of time.
    static let lostConnectionWithin: TimeInterval = 5

    private func request(_ target: Target, _ method: String, _ path: String, _ body: [String: Any]?) async throws -> VoiceCaptureInstanceClient.Response {
        // Each request has a hidden WebView and a store of its own
        // (`VoiceCaptureInstanceClient`), so nothing the instance page does
        // can close its connection. One that still fails at once, with no
        // answer, lost its connection some other way (the network changed
        // under it) and is made once more; every request here is safe to
        // repeat (two reads, a replace, a removal). One that waited out its
        // deadline is not: the instance is not answering, and a second wait
        // helps nobody.
        let started = now()
        do {
            let response = try await requestOnce(target, method, path, body)
            // A redirect arrives with status 0 too (it is not followed),
            // and it is an answer.
            if response.status != 0 || response.redirected
                || now().timeIntervalSince(started) >= Self.lostConnectionWithin { return response }
        } catch VoiceCaptureInstanceClient.Failure.offline where now().timeIntervalSince(started) < Self.lostConnectionWithin {
            // Made again below.
        }
        return try await requestOnce(target, method, path, body)
    }

    private func requestOnce(_ target: Target, _ method: String, _ path: String, _ body: [String: Any]?) async throws -> VoiceCaptureInstanceClient.Response {
        // The one way out to an instance: refused for an address the
        // session no longer vouches for. A refused removal is left to the
        // instance's own expiry.
        guard mayRequest(target) else { throw NativePushError.unavailable }
        if let requestOverride { return try await requestOverride(target, method, path, body) }
        guard let voiceTarget = Self.voiceTarget(for: target) else { throw NativePushError.unavailable }
        let id = UUID()
        let client = VoiceCaptureInstanceClient(target: voiceTarget)
        clients[id] = client
        defer { client.close(); clients.removeValue(forKey: id) }
        return try await client.request(method, path, json: body)
    }
    static func content(_ body: [String: Any]) -> TurnActivityAttributes.ContentState? {
        guard let phaseString = body["phase"] as? String, let phase = TurnActivityAttributes.Phase(rawValue: phaseString),
              let started = body["started_at"] as? Int, let confirmed = body["confirmed_at"] as? Int else { return nil }
        let ended = body["ended_at"] as? Int
        guard phase.isRunning || ended != nil else { return nil }
        return .init(phase: phase, startedAt: started, endedAt: ended, confirmedAt: confirmed)
    }
    private func firstToken(_ activity: any TurnActivityHandle) async -> Data? {
        if let token = activity.token { return token }
        let stream = activity.tokens
        return await withTaskGroup(of: Data?.self) { group in
            group.addTask { for await token in stream { return token }; return nil }
            group.addTask { try? await Task.sleep(for: .seconds(10)); return nil }
            let token = await group.next() ?? nil
            group.cancelAll()
            return token
        }
    }
    private func observeTokens(_ activity: any TurnActivityHandle, record: Record) {
        guard tokenTasks[record.id] == nil, !locallyEnding.contains(record.id) else { return }
        let generation = epoch
        // Subscribe before returning, so a rotation cannot fall between start and observation.
        let stream = activity.tokens
        tokenTasks[record.id] = Task { [weak self] in
            var previous = self?.ledger.records[record.id]?.observedToken ?? activity.token
            if let token = activity.token, token != previous {
                previous = token
                do { _ = try await self?.register(token, activity: activity, record: record, generation: generation) }
                catch { /* Retry an unregistered card on the next foreground. */ }
            }
            for await token in stream {
                guard let self, !Task.isCancelled, generation == self.epoch else { return }
                guard token != previous else { continue }
                previous = token
                do {
                    guard try await self.register(token, activity: activity, record: record, generation: generation) else { return }
                } catch { /* The next rotation or unregistered foreground retries. */ }
            }
        }
    }
    private func observeState(_ activity: any TurnActivityHandle, record: Record) {
        guard stateTasks[record.id] == nil else { return }
        stateTasks[record.id] = Task { [weak self] in
            for await state in activity.states {
                guard let self, !Task.isCancelled else { return }
                if state == .dismissed || state == .ended {
                    if !self.locallyEnding.contains(record.id) {
                        if state == .dismissed && record.isPartner {
                            await self.handleExternalPartnerDismissal(record)
                        } else {
                            await self.remove(record, reason: state == .dismissed ? "dismissed" : "system_ended", keepCard: state == .ended)
                        }
                    }
                    return
                }
            }
        }
    }
    private func register(_ token: Data, activity: any TurnActivityHandle, record: Record, generation: Int) async throws -> Bool {
        guard generation == epoch, ledger.records[record.id] != nil, !locallyEnding.contains(record.id) else { return false }
        // Invalidate registration before yielding to queued work or a GET response.
        if ledger.records[record.id]?.observedToken != token {
            ledger.records[record.id]?.registeredAt = nil
            ledger.records[record.id]?.observedToken = token
            save()
        }
        let previous = mutations[record.id]
        let operation = Task { @MainActor in
            _ = try? await previous?.value
            return try await self.registerNow(token, activity: activity, record: record, generation: generation)
        }
        mutations[record.id] = operation
        return try await operation.value
    }

    private func registerNow(_ token: Data, activity: any TurnActivityHandle, record: Record, generation: Int) async throws -> Bool {
        guard generation == epoch, ledger.records[record.id] != nil, !locallyEnding.contains(record.id),
              activity.state == .active || activity.state == .stale else { return false }
        // Foreground reconciliation and the token stream can observe the same
        // rotation. A newer token supersedes queued work; a successful PUT needs
        // no duplicate registration for the same token.
        guard ledger.records[record.id]?.observedToken == token else { return true }
        if ledger.records[record.id]?.registeredAt != nil { return true }
        var body: [String: Any] = [
            "session_id": record.sessionID, "turn_id": record.turnID,
            "push_registration_id": record.registrationID, "requested_at": record.requestedAt,
            "activity_token": token.map { String(format: "%02x", $0) }.joined(),
        ]
        if record.isPartner {
            body["scope"] = "partner"
        }
        let response: VoiceCaptureInstanceClient.Response
        do {
            response = try await request(record.target, "PUT", Self.base + "/" + record.id, body)
        } catch { throw Failure.unavailable }
        guard generation == epoch, ledger.records[record.id] != nil,
              !locallyEnding.contains(record.id), !dismissalCheckingIDs.contains(record.id) else {
            // A PUT may have reached the instance after a concurrent DELETE.
            // If a partner dismissal check is already verifying this activity,
            // leave the row untouched so handleExternalPartnerDismissal observes
            // `tracking` and sends DELETE `dismissed` itself.
            let dismissalChecking = record.isPartner && (
                dismissalCheckingIDs.contains(record.id)
                    || pendingPartnerDismissalChecks.contains(
                        Self.partnerSuppressionKey(
                            accountID: record.target.accountID,
                            instanceOrigin: record.target.instanceOrigin,
                            turnID: record.turnID
                        )
                    )
            )
            if selectedTarget?.matches(record.target) == true && !dismissalChecking {
                _ = try? await request(record.target, "DELETE", Self.base + "/" + record.id, ["reason": "system_ended"])
            }
            return false
        }
        // A response for an obsolete token cannot retire or register the current
        // token. Its observer will submit the replacement through this same queue.
        guard ledger.records[record.id]?.observedToken == token,
              activity.token == nil || activity.token == token else { return true }
        if response.status == 503 || response.status == 0 && !response.redirected { throw Failure.unavailable }
        if [400, 403, 404].contains(response.status)
            || (response.status == 409 && ["activity_conflict", "activity_expired"].contains(response.errorCode ?? ""))
            || (response.status == 409 && response.errorCode == "turn_not_active" && (response.json?["activity"] as? [String: Any]) == nil) {
            // Retire locally here; remove() awaits this mutation and would deadlock.
            await retire(activity, record: record)
            throw Failure.rejected(response.status == 403 ? "push_unavailable" : "failed")
        }
        guard (response.status == 200 || response.status == 409 && response.errorCode == "turn_not_active"),
              let body = response.json?["activity"] as? [String: Any], Self.content(body) != nil else {
            throw NativePushError.invalidResponse
        }
        if response.status == 200 {
            ledger.records[record.id]?.registeredAt = now()
            save()
        }
        await apply(body, activity: activity, record: record)
        return response.status == 200
    }
    private func apply(_ body: [String: Any], activity: any TurnActivityHandle, record: Record) async {
        // Stopped is authoritative even when the last delivered content was newer.
        if body["status"] as? String == "stopped" {
            await retire(activity, record: record)
            return
        }
        guard let content = Self.content(body), content.confirmedAt >= activity.content.confirmedAt else { return }
        if !content.phase.isRunning {
            if activity.attributes.isPartner && content.phase == .done {
                // Partner stopped cleanly: gone immediately, no last picture.
                await retire(activity, record: record)
                return
            }
            locallyEnding.insert(record.id)
            tokenTasks.removeValue(forKey: record.id)?.cancel()
            await activity.end(content, immediately: false)
        } else if activity.state == .active || activity.state == .stale {
            await activity.update(content)
        }
    }
    private func retire(_ activity: any TurnActivityHandle, record: Record) async {
        locallyEnding.insert(record.id)
        tokenTasks.removeValue(forKey: record.id)?.cancel()
        stateTasks.removeValue(forKey: record.id)?.cancel()
        ledger.records.removeValue(forKey: record.id)
        save()
        await activity.end(nil, immediately: true)
    }
    private func finish(_ activity: any TurnActivityHandle, record: Record?, reason: String) async {
        locallyEnding.insert(activity.id)
        tokenTasks.removeValue(forKey: activity.id)?.cancel()
        stateTasks.removeValue(forKey: activity.id)?.cancel()
        await activity.end(nil, immediately: true)
        if let record { await remove(record, reason: reason) }
    }
    private func handleExternalPartnerDismissal(_ record: Record) async {
        // Guard against observeState and reconcile racing on the same dismissal.
        // Keep the ledger row until the home answers so an app suspension or
        // offline error retries the check on the next foreground instead of
        // silently losing a user swipe.
        guard let current = ledger.records[record.id], !dismissalCheckingIDs.contains(current.id) else { return }
        tokenTasks.removeValue(forKey: current.id)?.cancel()
        // Remove without cancelling: when invoked from observeState, this IS the running task.
        stateTasks.removeValue(forKey: current.id)
        let key = Self.partnerSuppressionKey(
            accountID: current.target.accountID,
            instanceOrigin: current.target.instanceOrigin,
            turnID: current.turnID
        )
        dismissalCheckingIDs.insert(current.id)
        pendingPartnerDismissalChecks.insert(key)
        let endBackgroundTask = beginBackgroundTask {}
        defer {
            endBackgroundTask()
            dismissalCheckingIDs.remove(current.id)
            pendingPartnerDismissalChecks.remove(key)
        }
        _ = try? await mutations[current.id]?.value
        // Always check with the home before treating a missing/dismissed partner
        // card as a user swipe, even when `registeredAt` is nil (a lost PUT
        // response or token rotation clears `registeredAt` while the home can
        // still end the card via APNs). Only a real answer (`404`, or `200` with
        // `activity.status`) retires the ledger row: `tracking` or `404`
        // suppresses for one hour; `ended`/`stopped` clears without suppressing.
        // Thrown errors, WebKit status `0`, `401`, `5xx`/tunnel errors, or
        // malformed answers keep the row so the next foreground retries (bounded
        // by `reconcile`'s 8-hour ceiling).
        guard let response = try? await request(current.target, "GET", Self.base + "/" + current.id, nil) else {
            return
        }
        if response.status == 404 {
            ledger.records.removeValue(forKey: current.id)
            ledger.dismissedPartners[key] = Int(now().timeIntervalSince1970)
            save()
            return
        }
        guard response.status == 200,
              let activity = response.json?["activity"] as? [String: Any],
              let status = activity["status"] as? String else {
            return
        }
        ledger.records.removeValue(forKey: current.id)
        guard status == "tracking" else {
            save()
            return
        }
        ledger.dismissedPartners[key] = Int(now().timeIntervalSince1970)
        save()
        _ = try? await request(current.target, "DELETE", Self.base + "/" + current.id, ["reason": "dismissed"])
    }
    private func remove(_ record: Record, reason: String, keepCard: Bool = false) async {
        tokenTasks.removeValue(forKey: record.id)?.cancel()
        if !keepCard { ledger.records.removeValue(forKey: record.id) }
        save()
        _ = try? await mutations[record.id]?.value
        _ = try? await request(record.target, "DELETE", Self.base + "/" + record.id, ["reason": reason])
    }
}

/// Keeps UIKit's expiration handler and the normal completion on one owner.
@MainActor
private final class TurnActivityBackgroundLease {
    private var identifier = UIBackgroundTaskIdentifier.invalid
    init(expiration: @escaping @MainActor () -> Void) {
        identifier = UIApplication.shared.beginBackgroundTask(withName: "TurnActivityRegistration") { [weak self] in
            MainActor.assumeIsolated { expiration(); self?.end() }
        }
    }
    func end() {
        guard identifier != .invalid else { return }
        UIApplication.shared.endBackgroundTask(identifier)
        identifier = .invalid
    }
}
