import ActivityKit
import Foundation
import UIKit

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
    }
    struct Record: Codable {
        let id: String
        let target: Target
        let sessionID: String
        let turnID: String
        let registrationID: String
        let requestedAt: Int
        var registeredAt: Date?
        var observedToken: Data?
    }
    private struct Ledger: Codable {
        var records: [String: Record] = [:]
        var shownTurns: [String: Int] = [:]
        enum CodingKeys: CodingKey { case records, shownTurns }
        init() {}
        init(from decoder: Decoder) throws {
            let values = try decoder.container(keyedBy: CodingKeys.self)
            records = try values.decode([String: Record].self, forKey: .records)
            shownTurns = try values.decodeIfPresent([String: Int].self, forKey: .shownTurns) ?? [:]
            // An older build's surviving cards count as already shown, too.
            for record in records.values { shownTurns[record.turnID] = record.requestedAt }
        }
    }
    struct Observation: Equatable {
        let sessionID: String
        let agentName: String
        let sessionTitle: String?
        let running: Bool
        let target: Target
    }
    private struct PrefetchedTurn {
        let id: String
        let content: TurnActivityAttributes.ContentState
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
    private var observation: Observation?
    private var prefetched: PrefetchedTurn?
    private var runningSince: Date?
    private var lookupState: LookupState = .none
    private var dryRunShownTurns: [String: Int] = [:]
    private static let dryRunShownLimit = 128
    private var observationRevision = 0
    private var departureTask: Task<Void, Never>?
    private let beginBackgroundTask: BackgroundTask
    private let isActive: @MainActor () -> Bool
    private let pathUse: DirectPathUse
    private static let settingKey = "avibe.liveActivities.enabled"
    /// Lock Screen and Dynamic Island progress is switched off again (11-28)
    /// for the public build, until the owner approves the card on his phone
    /// (it was off 11-26, on 11-27). Off, the setting reads off (the user's
    /// stored choice is kept for a later switched-on build), nothing starts a
    /// card, and a card an earlier build left ends at launch and whenever the
    /// App comes to the front. Switching on again also means
    /// adding `lockScreenProgress: 1` to NativeShellMetadata.capabilities.
    static let shipsLockScreenProgress = false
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
         mayRequest: @escaping @MainActor (Target) -> Bool,
         available: Bool = TurnActivityCoordinator.shipsLockScreenProgress,
         isActive: @escaping @MainActor () -> Bool = { UIApplication.shared.applicationState == .active },
         beginBackgroundTask: @escaping BackgroundTask = { expiration in
             let lease = TurnActivityBackgroundLease(expiration: expiration)
             return { lease.end() }
         },
         pathUse: DirectPathUse = .shared) {
        self.isActive = isActive
        self.beginBackgroundTask = beginBackgroundTask
        self.pathUse = pathUse
        self.defaults = defaults
        self.available = available
        // Switched off, the stored setting is left as the user set it:
        // `deviceEnabled` reads off meanwhile, and a later switched-on build
        // finds the user's own choice.
        self.mayRequest = mayRequest
        self.now = now
        self.enabled = enabled
        self.activities = activities
        self.create = create
        requestOverride = request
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
        tokenTasks.values.forEach { $0.cancel() }
        stateTasks.values.forEach { $0.cancel() }
    }

    func setting() -> [String: Any] {
        ["enabled": deviceEnabled, "systemEnabled": enabled()]
    }

    func setSetting(_ value: Bool) async {
        // Switched off: no page shows the row; store nothing, start nothing.
        guard available else { await endAll(reason: "disabled"); return }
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
            prefetched = nil
            lookupState = .none
            return
        }
        await refreshObservation()
    }

    private func clearObservation() {
        observation = nil
        prefetched = nil
        runningSince = nil
        lookupState = .none
        observationRevision += 1
    }

    private func elapsedMs(from start: Date, to end: Date) -> Int {
        let delta = end.timeIntervalSince(start)
        guard delta.isFinite, delta > 0 else { return 0 }
        let maxSeconds = Double(TurnCardRecord.maxMilliseconds) / 1000.0
        if delta >= maxSeconds { return TurnCardRecord.maxMilliseconds }
        return TurnCardRecord.clampMs(Int((delta * 1000.0).rounded()))
    }

    private func refreshObservation() async {
        observationRevision += 1
        let revision = observationRevision
        prefetched = nil
        lookupState = .none
        guard let observation, observation.running, observation.target == selectedTarget else { return }
        let startedAt = now()
        lookupState = .pending(startedAt)
        var query = URLComponents()
        query.queryItems = [URLQueryItem(name: "session_id", value: observation.sessionID)]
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
                    prefetched = PrefetchedTurn(id: id, content: content)
                    lookupState = .finished(.ok, durationMs)
                } else {
                    lookupState = .finished(.badAnswer, durationMs)
                }
                return
            }
            if response.status == 409, response.errorCode == "no_active_turn" {
                lookupState = .finished(.noActiveTurn, durationMs)
                return
            }
            if response.status == 0
                || response.status == 502
                || response.status == 503
                || response.status == 504
                || (520...599).contains(response.status) {
                lookupState = .finished(.noAnswer, durationMs)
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
        await refreshObservation()
        await reconcile(target: target)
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
        } else {
            dryRunShownTurns = dryRunShownTurns.filter { timestamp - Double($0.value) < 30 * 86400 }
        }
        guard let turn = prefetched else { return .skip(.noTurn) }
        let shownInLedger = ledger.shownTurns[turn.id].map { timestamp - Double($0) < 30 * 86400 } == true
        let alreadyShown = available ? shownInLedger : (shownInLedger || dryRunShownTurns[turn.id] != nil)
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

    private func recordDryRun(outcome: TurnCardRecord.Outcome, observation: Observation, target: Target?) {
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
        guard !starting, let observation else { return nil }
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
                recordDryRunShownTurn(turn.id)
            case .skip(let reason):
                outcome = reason
            }
            recordDryRun(outcome: outcome, observation: observation, target: target)
            return nil
        }
        guard case .start(let turn, let registrationID) = decision else { return nil }
        starting = true
        let generation = epoch
        let displaced = activities()
        let oldRecords = Array(ledger.records.values)
        let activity: any TurnActivityHandle
        let requestedAt = Int(now().timeIntervalSince1970)
        do {
            activity = try create(TurnActivityAttributes(
                agentName: TurnActivityAttributes.displayName(observation.agentName, limit: 40),
                sessionTitle: TurnActivityAttributes.displayTitle(observation.sessionTitle, agentName: observation.agentName),
                accountID: observation.target.accountID, instanceOrigin: observation.target.instanceOrigin,
                sessionID: observation.sessionID, turnID: turn.id), turn.content)
        } catch {
            starting = false
            return nil // The previous card and its observers remain untouched.
        }
        for old in displaced {
            locallyEnding.insert(old.id)
            tokenTasks.removeValue(forKey: old.id)?.cancel()
            stateTasks.removeValue(forKey: old.id)?.cancel()
        }
        // Persist retirement together with the replacement. Even if the process
        // exits before end(), an old card cannot register or accept a suspended
        // GET; its captured row is only used for best-effort DELETE.
        ledger.records.removeAll()
        let record = Record(id: activity.id, target: observation.target, sessionID: observation.sessionID,
                            turnID: turn.id, registrationID: registrationID, requestedAt: requestedAt)
        ledger.records[record.id] = record
        ledger.shownTurns[turn.id] = requestedAt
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
        for activity in activities() {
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
        let current = activities()
        for record in Array(ledger.records.values) where !current.contains(where: { $0.id == record.id }) {
            await remove(record, reason: "dismissed")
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
                await remove(record, reason: "dismissed")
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
        clearObservation()
        dryRunShownTurns.removeAll()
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
        guard let url = URL(string: target.instanceOrigin), let origin = WebOrigin(url: url) else { throw NativePushError.unavailable }
        let id = UUID()
        let client = VoiceCaptureInstanceClient(target: VoiceCaptureTarget(accountID: target.accountID,
            instanceID: "", origin: origin, storeIdentifier: target.storeID))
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
                        await self.remove(record, reason: state == .dismissed ? "dismissed" : "system_ended", keepCard: state == .ended)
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
        let response: VoiceCaptureInstanceClient.Response
        do {
            response = try await request(record.target, "PUT", Self.base + "/" + record.id, [
                "session_id": record.sessionID, "turn_id": record.turnID,
                "push_registration_id": record.registrationID, "requested_at": record.requestedAt,
                "activity_token": token.map { String(format: "%02x", $0) }.joined(),
            ])
        } catch { throw Failure.unavailable }
        guard generation == epoch, ledger.records[record.id] != nil, !locallyEnding.contains(record.id) else {
            // A PUT may have reached the instance after a concurrent DELETE.
            if selectedTarget == record.target {
                _ = try? await request(record.target, "DELETE", Self.base + "/" + record.id, ["reason": "system_ended"])
            }
            return false
        }
        // A response for an obsolete token cannot retire or register the current
        // token. Its observer will submit the replacement through this same queue.
        guard ledger.records[record.id]?.observedToken == token,
              activity.token == nil || activity.token == token else { return true }
        if response.status == 503 || response.status == 0 && !response.redirected { throw Failure.unavailable }
        if [400, 403, 404].contains(response.status) || response.status == 409 && ["activity_conflict", "activity_expired"].contains(response.errorCode ?? "") {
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
