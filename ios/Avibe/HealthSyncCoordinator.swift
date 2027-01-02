import Foundation
import HealthKit
import SwiftUI
import UIKit
import Security
import OSLog

struct HealthConnectionOptions {
    var supportedMetrics = HealthQueryWindow.legacyMetrics
    var requestedMetrics = HealthQueryWindow.legacyMetrics
    var expansion = false
}

struct HealthConsentRequest: Identifiable {
    let id = UUID()
    let target: HealthConnectionTarget
    var metrics = HealthQueryWindow.legacyMetrics
    /// A claim over the device link: the opaque `display_id` of the decision
    /// this sheet shows (frozen with the sheet, and the only one the signed
    /// approval may carry), and the phone it replaces as the Health source,
    /// already made safe to show (`safeReplacesName`).
    var displayID: String?
    var replacesName: String?
    /// Whether the sheet words the history the instance will invite once this
    /// is allowed (#4510): only a claim over the device link, whose instance
    /// invites history with the grant. A page-driven connect (an instance
    /// without the channel) never offers history, so its sheet is the
    /// released one.
    var offersHistory = false

    /// The replaced phone's name is the instance's text, not ours: control
    /// and format characters (bidi marks, zero-width) are dropped, any
    /// whitespace (a line or paragraph separator included) becomes one
    /// space, the result is trimmed and capped at 80 characters (graphemes)
    /// with an ellipsis, and nothing left means no sentence.
    static func safeReplacesName(_ raw: String?) -> String? {
        guard let raw else { return nil }
        var kept = String.UnicodeScalarView()
        for scalar in raw.unicodeScalars {
            if scalar.properties.isWhitespace {
                kept.append(" ")
            } else if scalar.properties.generalCategory != .control, scalar.properties.generalCategory != .format {
                kept.append(scalar)
            }
        }
        let words = String(kept).split(separator: " ", omittingEmptySubsequences: true)
        let collapsed = words.joined(separator: " ")
        guard !collapsed.isEmpty else { return nil }
        guard collapsed.count > 80 else { return collapsed }
        return String(collapsed.prefix(80)).trimmingCharacters(in: .whitespaces) + "\u{2026}"
    }
}

/// A `health.connect` or `health.refresh` claim over a device link, as Health
/// takes it (#4510 D7, part b). Built by the claim handler from a validated
/// claim; nothing in it is a credential.
struct HealthLinkRequest {
    let id: String
    let operation: DeviceRequestOperation
    let leaseToken: String
    /// What was asked for, in the order the claim gave.
    let metrics: [String]
    /// `health.connect` only.
    let displayID: String?
    /// `health.connect` only: the instance's text, shown only once made safe.
    let replacesName: String?
    /// When the request ends (its deadline; the claim's lease is no bound): the
    /// sheet is withdrawn then and nothing is asked after it.
    let expiresAt: Date
    let accountID: String
    let instanceID: String
    let origin: String
    /// The link's device, and `deviceID#linkEpoch`.
    let deviceID: String
    let link: String
    /// `health.connect`: what the instance still confirms for this phone.
    var confirmedMetrics: [String] = []
}

/// What the page's approval gave: the proof to send, and when it ends.
struct HealthPageApproval {
    let approval: String
    let expiresAt: Date
}

/// What the page answered: the signed approval, or that the decision it was
/// asked about was overtaken (its signed approval endpoint's `409
/// source_changed`). The second is never authority, only a reason to ask again.
enum HealthPageAnswer {
    case approval(HealthPageApproval)
    case sourceChanged
}

/// What a request on the link ended in here.
enum HealthLinkOutcome {
    /// Its status-only receipt (`{outcome, result?, error?}`).
    case receipt([String: Any])
    /// Nothing to settle now: left to its lease, to be claimed again.
    case leave
    /// The decision shown was overtaken (`409 source_changed`): claimed
    /// again for a fresh one, nothing approved.
    case claimAgain
}

/// What the App supplies to a connect: the progress report once its sheet is
/// on screen, the page's signed approval for exactly the frozen decision,
/// and the consent over the claim's link.
struct HealthLinkHooks {
    let presented: @MainActor () -> Void
    let approval: @MainActor (_ displayID: String) async -> HealthPageAnswer?
    /// Sent only if the request and the proof are both still open; the same
    /// approval may be sent again (the instance answers it identically).
    let consent: @MainActor (_ approval: HealthPageApproval) async -> DeviceConsentOutcome
    /// The claim's own link and account are still the current ones.
    let isOpen: @MainActor () -> Bool
    /// The instance's current retry floor, if one currently delays claims.
    var retryFloor: @MainActor () -> Date? = { nil }
    /// The App is in front: the consent is a foreground act, and so is its route.
    var isInFront: @MainActor () -> Bool = { true }
}

/// How a consent that was not applied yet (or whose reply was lost) is sent
/// again by itself while its proof is still good. Fixed and short: the same
/// approval, the same body, a bounded number of times.
struct HealthConsentRetry {
    /// Waits before the second, third, ... attempt; the last one repeats.
    var waits: [Duration] = [.seconds(1), .seconds(2), .seconds(4), .seconds(5)]
    /// Attempts in all, the first included.
    var maxAttempts = 8
    /// No attempt is begun this close to the proof's end.
    var proofMargin: TimeInterval = 3
    /// The longest, from the approval's arrival on this phone, that any
    /// attempt may be begun or waited for (the proof's own 120 s): counted on
    /// a clock that keeps running while the phone sleeps, whatever the page
    /// or the request claim.
    var budget: Duration = .seconds(120)

    func wait(afterAttempt attempt: Int) -> Duration {
        waits.isEmpty ? .zero : waits[min(attempt - 1, waits.count - 1)]
    }
}

/// The first of several results for a continuation; later ones are ignored.
@MainActor
private final class FirstResult<T> {
    private var continuation: CheckedContinuation<T?, Never>?
    init(_ continuation: CheckedContinuation<T?, Never>) { self.continuation = continuation }
    func finish(_ value: T?) {
        continuation?.resume(returning: value)
        continuation = nil
    }
}

/// One live setup owns its deadline and every late callback. This is not a
/// second device identity: provisional credentials never publish authorization.
@MainActor
private final class HealthConnectionAttempt {
    let id: UUID
    var epoch: UUID
    var preservesConnection = false
    var provisional: HealthDeviceIdentity?
    var work: Task<Void, Never>?
    var timer: Task<Void, Never>?
    var completion: CheckedContinuation<String, Never>?
    var deadline: ContinuousClock.Instant?

    init(id: UUID, epoch: UUID) { self.id = id; self.epoch = epoch }

    func finish(_ state: String) {
        let completion = self.completion
        self.completion = nil
        timer?.cancel()
        timer = nil
        work = nil
        completion?.resume(returning: state)
    }
}

@MainActor
final class HealthSyncCoordinator: ObservableObject {
    @Published private(set) var consent: HealthConsentRequest?
    @Published private(set) var notice: String?
    private let credentials: HealthCredentialStoring
    private let reader: HealthDataReading
    private let client: HealthDeviceRequesting
    private let uploader: HealthUploading
    private let directory: URL
    private let now: () -> Date
    private var store: HealthDeviceStore?
    private var identity: HealthDeviceIdentity?
    private var authorizationPaused = false
    private var authorizationResumePending = false
    private var authorizationResumeID: UUID?
    private var epoch = UUID()
    private var consentContinuation: CheckedContinuation<Bool, Never>?
    /// A `health.connect` request ID whose consent the user just accepted on
    /// the Account page's `HealthConsentView` sheet. Consumed once inside
    /// `connectOnLink` when the claim has no `replacesName` warning to add.
    private var accountPreApprovedRequestID: String?

    func setAccountPreApprovedRequestID(_ requestID: String?) {
        accountPreApprovedRequestID = requestID
    }

    /// Resolves the Account page's Apple Health row status and sheet form from
    /// this phone's live Health pairing and the account's instance list.
    ///
    /// A link-only device (`channelLink != nil`) counts as connected ONLY once a
    /// committed grant (`channelGrant`) exists in its store; an unconfirmed journal
    /// entry left after an ambiguous network answer stays "not connected" so the
    /// owner can retry via Account. Old-style devices (`channelLink == nil`) stay
    /// connected as before.
    func accountStatus(
        accountID: String?,
        instances: [MobileInstance],
        selectedInstanceID: String?,
        healthDataAvailable: Bool = HKHealthStore.isHealthDataAvailable()
    ) -> (status: HealthAccountStatus, form: HealthAccountSheetForm?) {
        let pairing: HealthAccountSnapshot.ConnectedPairing?
        if let snapshot = try? deviceSnapshot(), let saved = snapshot.saved {
            let state = snapshot.store.state
            let isCommitted: Bool
            if saved.isLinkOnly {
                isCommitted = (state.channelGrant?.isEmpty == false)
            } else {
                isCommitted = state.committedDeviceID == nil || state.committedDeviceID == saved.deviceID
            }
            if isCommitted {
                let confirmed = saved.isLinkOnly
                    ? (state.confirmedMetrics ?? [])
                    : (state.confirmedMetrics ?? HealthQueryWindow.legacyMetrics)
                pairing = HealthAccountSnapshot.ConnectedPairing(
                    accountID: saved.accountID,
                    instanceID: saved.instanceID,
                    origin: saved.origin,
                    confirmedMetrics: confirmed
                )
            } else {
                pairing = nil
            }
        } else {
            pairing = nil
        }
        return HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: healthDataAvailable,
                accountID: accountID,
                instances: instances,
                selectedInstanceID: selectedInstanceID,
                connectedPairing: pairing,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )
    }
    private var approvedConsentID: UUID?
    private var connectionAttempt: HealthConnectionAttempt?
    // Only a new local commitment may offer this help. Restoration does not
    // repeat a dismissed offer; no new persisted health or permission state.
    private var firstSyncHelpDeviceID: String?
    private let connectionTimeout: Duration
    private let consentRetry: HealthConsentRetry
    /// Counts the times the App entered the background: a consent that waits
    /// is not sent again after one, even if the App is back in front.
    private var backgroundings = 0
    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "health-connection")
    private var connecting: UUID?
    private var cleanupTask: Task<Void, Never>?
    private var startupBindingUntrusted = false
    var websiteDataStoreIDProvider: (() -> UUID?)?
    var protectedDataAvailable: () -> Bool = { UIApplication.shared.isProtectedDataAvailable }
    private var foreground = false
    private var restoring = false

    /// Cleanups still running (`cleanupTask` stays set once one has run).
    private var cleanupsRunning = 0

    /// A connection, restoration, sync, history read, the connect's foreground
    /// upload, convergence or cleanup under way (not the idle poll or retry
    /// timers), for voice capture's check before it ends a background process.
    var hasWorkInFlight: Bool {
        connecting != nil || restoring || syncTask != nil || historyTask != nil || foregroundUpload != nil
            || convergeTask != nil || cleanupsRunning > 0
    }
    private var uploadingIDs: Set<String> = []
    private var backgroundDelivery = false
    private var pollTask: Task<Void, Never>?
    // Identifies the loop `pollTask` tracks; a retired loop never clears a newer handle.
    private var pollID: UUID?
    private var syncTask: Task<[String: String], Error>?
    private var syncID: UUID?
    /// Syncs started so far, the running one's number, and whether it is a
    /// plain enqueue-only sync (observer and background wakes) that a later
    /// plain call can share.
    private var syncStarts = 0
    private var syncStart = 0
    private var syncShared = false
    /// The instance's `health_history` offer from a manifest reply in this
    /// process (version 1), read-only outside. Extended envelopes (`stream`)
    /// are sent or replayed only while it is set; nil before this process's
    /// first manifest reply or when the instance offers no history.
    private(set) var historyAdvertisement: [String: Any]?
    /// The Health grant incarnation (device-channel.md, Health uploads) that
    /// the instance issued at consent or reported on the candidate-
    /// authenticated manifest; the device-channel side assigns it. A query
    /// freezes the value current when it starts and its outbox entry carries
    /// it unchanged on every retry; a change drops entries stamped with any
    /// other, failing their waiters. nil: no grant (the released channel).
    var currentGrantID: String? {
        didSet {
            grantKnown = true
            guard currentGrantID != oldValue else { return }
            if !grantIsRetired { retiredGrant = nil }
            dropForeignGrantUploads()
            // Data the instance refused under the retired grant is read again
            // only once a new grant is known, never under the refused one.
            if rereadOnNewGrant, currentGrantID != nil {
                rereadOnNewGrant = false
                let token = epoch
                Task { @MainActor [weak self] in
                    guard let self, self.epoch == token else { return }
                    _ = try? await self.synchronize(waitForUpload: false)
                    if self.epoch == token { self.requestConvergence() }
                }
            }
        }
    }
    private var rereadOnNewGrant = false
    /// The stamp the instance refused with `409 grant_retired` (`.some(nil)`
    /// for an unstamped upload): while it is the current grant, nothing is
    /// read, stamped or sent.
    private var retiredGrant: String??

    private var grantIsRetired: Bool {
        if case .some(let retired) = retiredGrant { return retired == currentGrantID }
        return false
    }

    /// The refusal names the entry's own stamp. If a different, known grant
    /// is already current, the data is read again under it at once; otherwise
    /// that stamp is blocked until another grant arrives.
    private func noteGrantRetired(stamp: String?) {
        markManifestDue()
        onGrantRetired?()
        if stamp != currentGrantID, currentGrantID != nil {
            let token = epoch
            Task { @MainActor [weak self] in
                guard let self, self.epoch == token else { return }
                _ = try? await self.synchronize(waitForUpload: false)
                if self.epoch == token { self.requestConvergence() }
            }
            return
        }
        retiredGrant = .some(stamp)
        rereadOnNewGrant = true
        // Everything else queued under that stamp would be refused the same
        // way: drop it now (waiters fail) rather than keep sending it.
        guard let store else { return }
        let retired = HealthSyncError.code("grant_retired")
        for id in store.state.uploads where entryGrant(store.file(id)) == stamp {
            try? discardUpload(id, store: store, error: retired)
        }
        if let id = store.state.history?.uploads.first, entryGrant(store.file(id)) == stamp {
            uploadingIDs.remove(id)
            try? store.removeHistoryUploads()
        }
    }
    /// Whether this process has been told the grant: before that (a relaunch
    /// before the channel side restores it) nothing queued is judged foreign.
    private var grantKnown = false
    /// Asks the device-channel side for a fresh manifest after `409
    /// grant_retired`, so the current grant (or its absence) is learned.
    var onGrantRetired: (() -> Void)?
    /// Recent-first and the history walk (#4510) follow the channel's release
    /// switch and a device on the link; with it off (a test seam), or on a
    /// page-driven device, an instance's offer is ignored and every upload is
    /// exactly as released. Fixed at construction, like the
    /// bridge's `deviceLinkEnabled`.
    let historyEnabled: Bool
    /// One history slice is read at a time, only while unlocked and idle.
    private var historyTask: Task<Void, Never>?
    /// The step `historyTask` tracks: a step that ends after it began the
    /// next one never releases that one's handle, which would let a later
    /// pass read the same slice again.
    private var historyStep: UUID?
    /// A new wake for counting history read failures: each resume, and a
    /// HealthKit delivery a minute or more after the wake began (the
    /// registration burst and one delivery's callbacks stay one wake).
    private var wakeID = UUID().uuidString
    private var wakeStartedAt = Date.distantPast
    private func beginWake(ifOlderThan age: TimeInterval = 0) {
        // A resume always begins one; a clock set back never pins the old wake.
        let elapsed = now().timeIntervalSince(wakeStartedAt)
        guard age == 0 || elapsed >= age || elapsed < 0 else { return }
        wakeID = UUID().uuidString
        wakeStartedAt = now()
    }
    /// The connect's recent upload while the foreground send owns it.
    private var foregroundUpload: String?
    /// The wake that last asked for a recent upload to seed the frontier.
    private var seedWake: String?
    /// The wake in which the instance refused a history slice (422).
    private var historyRejectedWake: String?
    private var retryTask: Task<Void, Never>?
    // One convergence pass at a time per epoch; requests during a pass coalesce.
    private var convergeTask: Task<Void, Never>?
    private var convergeEpoch: UUID?
    private var convergeAgain = false
    // In memory: each epoch, each resume entry and each background-delivery change
    // make the manifest due again; a success clears only what it actually reported.
    private var manifestDue = true
    private var manifestGeneration = 0
    private var uploadWaiters: [String: [CheckedContinuation<Void, Error>]] = [:]
    private var retryAfter: Date?
    var targetProvider: (() -> HealthConnectionTarget?)?
    var accountIDProvider: (() -> String?)?
    /// The account's instances as avibe.bot last confirmed them in this
    /// process, instance id to origin; `nil` while that is unknown.
    var instancesProvider: (() -> [String: String]?)?
    private var cleanupPending = false

    private var currentAccountID: String? {
        if let accountIDProvider { return accountIDProvider() }
        return targetProvider?()?.accountID
    }

    /// The committed connection, while the current account and WebKit
    /// store still own it; read without side effects.
    private var authorizedIdentity: HealthDeviceIdentity? {
        guard let identity, currentAccountID == identity.accountID, !cleanupPending,
              !startupBindingUntrusted, bindingMatches(identity),
              store?.state.committedDeviceID == identity.deviceID else { return nil }
        return identity
    }

    private func requireAccount() throws {
        guard let identity = authorizedIdentity else {
            throw HealthSyncError.code("connection_changed")
        }
        // Nothing more goes to an origin the account no longer lists for
        // this instance: the device is disconnected here, without a revoke.
        // A connect under way replaces it instead.
        if delisted(identity) {
            if connecting == nil { beginCleanup(unregister: false) }
            throw HealthSyncError.code("connection_changed")
        }
    }

    /// Whether a confirmed instance list no longer lists `candidate`'s
    /// instance at its origin: gone from the list, or listed at another
    /// origin (renamed). Only the current account's list decides, and an
    /// unknown list decides nothing. A confirmed empty list (the account has
    /// no instance left) does not list it either: a deleted instance's name
    /// can later belong to another account.
    private func delisted(_ candidate: HealthDeviceIdentity) -> Bool {
        guard candidate.accountID == currentAccountID,
              let listed = instancesProvider?() else { return false }
        return listed[candidate.instanceID] != candidate.origin
    }

    init(credentials: HealthCredentialStoring = HealthCredentialStore(),
         reader: HealthDataReading? = nil,
         client: HealthDeviceRequesting = HealthDeviceClient(),
         uploader: HealthUploading = HealthBackgroundUploader(),
         directory: URL = URL.applicationSupportDirectory.appendingPathComponent("HealthSync", isDirectory: true),
          connectionTimeout: Duration = .seconds(90),
         consentRetry: HealthConsentRetry = HealthConsentRetry(),
         historyEnabled: Bool = DeviceChannelRelease.shipsV1,
         now: @escaping () -> Date = Date.init) {
        self.historyEnabled = historyEnabled
        self.credentials = credentials
        self.reader = reader ?? HealthDataReader()
        self.client = client
        self.uploader = uploader
        self.directory = directory
        self.now = now
        self.connectionTimeout = connectionTimeout
        self.consentRetry = consentRetry
        uploader.onComplete = { [weak self] id, result in
            self?.uploadCompleted(id: id, result: result)
        }
    }

    var backgroundUploader: HealthBackgroundUploader? { uploader as? HealthBackgroundUploader }

    func dismissNotice() { notice = nil }

    /// A connection the account page asked for could not be made.
    func connectionFailed() { notice = "health.connection_failed" }

    /// A consent sheet is up or a connection is being made: no other decision
    /// is put in front of the person meanwhile.
    var consentInProgress: Bool { consent != nil || connecting != nil }

    /// How long a link consent sheet may stay unshown before it is withdrawn.
    var sheetAppearanceTimeout: Duration = .seconds(10)

    /// The sheet of a claim over the device link is on screen: reported once.
    private var consentShown: (() -> Void)?

    /// The consent host's sheet appeared for `id`.
    func consentAppeared(id: UUID) {
        guard consent?.id == id, let shown = consentShown else { return }
        consentShown = nil
        shown()
    }

    func answerConsent(_ allowed: Bool, afterDismissal: Bool = false) {
        consentShown = nil
        if allowed, let attempt = connectionAttempt { startConnectionDeadline(attempt) }
        if allowed, afterDismissal, let consent {
            approvedConsentID = consent.id
            self.consent = nil
            return
        }
        approvedConsentID = nil
        let continuation = consentContinuation
        consentContinuation = nil
        consent = nil
        continuation?.resume(returning: allowed)
    }

    func consentDismissed(id: UUID) {
        guard approvedConsentID == id else { return }
        answerConsent(true)
    }

    private func startConnectionDeadline(_ attempt: HealthConnectionAttempt) {
        guard attempt.timer == nil else { return }
        let deadline = ContinuousClock.now.advanced(by: connectionTimeout)
        attempt.deadline = deadline
        attempt.timer = Task { @MainActor [weak self, weak attempt] in
            do { try await Task.sleep(until: deadline, clock: .continuous) }
            catch { return }
            guard let self, let attempt, self.connectionAttempt === attempt else { return }
            Self.logger.error("Health connection setup timed out")
            // Freeze authority before settling Native. Cancellation alone
            // cannot stop a HealthKit or URLSession callback already issued.
            attempt.work?.cancel()
            if self.epoch == attempt.epoch && !attempt.preservesConnection {
                self.beginCleanup(unregister: true, capturedIdentity: attempt.provisional)
            }
            self.connectionAttempt = nil
            self.notice = "health.connection_timed_out"
            attempt.finish("failed")
        }
    }

    private func requireConnection(_ attempt: HealthConnectionAttempt) throws {
        try requireCurrent(attempt.epoch)
        // A resumed callback can be scheduled ahead of the timer after the App
        // was suspended. Its deadline still forbids starting pair or commit.
        guard connectionAttempt === attempt,
              let deadline = attempt.deadline, ContinuousClock.now < deadline else {
            throw HealthSyncError.code("connection_timed_out")
        }
    }

    /// Capture before account-store construction; an AFU Keychain read can
    /// distinguish first-unlock protection from an ordinary later lock.
    func captureStartupReadiness() {
        do { _ = try credentials.load() }
        catch HealthCredentialReadError.status(let status) where status == errSecInteractionNotAllowed {
            startupBindingUntrusted = true
        } catch { /* Restore classifies corruption and other read failures. */ }
    }

    private func bindingMatches(_ candidate: HealthDeviceIdentity) -> Bool {
        guard let binding = candidate.websiteDataStoreID else { return false }
        return websiteDataStoreIDProvider?() == binding
    }

    func accountEvent(_ event: HealthAccountEvent) {
        switch event {
        case .signedOut(let explicit):
            if startupBindingUntrusted && !explicit {
                guard protectedDataAvailable() else { return }
                startupBindingUntrusted = false
            }
            HealthConsentJournal.clear(in: directory)
            _ = beginCleanup(unregister: true)
        case .authorizationUnavailable:
            guard !cleanupPending else { return }
            // A consent over the device link only pauses: what is here (its
            // credentials, queued uploads, sync state) survives.
            if connecting != nil, connectionAttempt?.preservesConnection != true, linkConnectingID == nil {
                _ = beginCleanup(unregister: true)
            } else { pauseAuthority() }
        case .authenticated(let accountID, let instances):
            if startupBindingUntrusted {
                guard protectedDataAvailable() else { return }
                startupBindingUntrusted = false
            }
            if let identity, identity.accountID != accountID || !bindingMatches(identity)
                || (!instances.isEmpty && !instances.contains(identity.instanceID)) {
                _ = beginCleanup(unregister: true)
            } else if identity == nil || authorizationPaused {
                authorizationResumePending = true
                resumeAuthorizedConnection()
            } else if manifestDue || (foreground && pollTask == nil) {
                // A converged identity triggers no network; an unconverged one finishes setup.
                requestConvergence()
            }
            // The list this answer carries is published after this event, so
            // the instance-list gate reads it on the next turn: a rename ends
            // the device now, not at a later sign-out that would revoke it at
            // the old origin.
            if identity != nil {
                Task { @MainActor [weak self] in _ = try? self?.requireAccount() }
            }
        }
    }

    private func resumeAuthorizedConnection() {
        if identity != nil, !authorizationPaused, !restoring {
            authorizationResumePending = false
        }
        guard authorizationResumePending, authorizationResumeID == nil else { return }
        let attempt = UUID()
        authorizationResumeID = attempt
        let token = epoch
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.authorizationResumeID == attempt {
                    self.authorizationResumeID = nil
                    if self.identity != nil, !self.authorizationPaused {
                        self.authorizationResumePending = false
                    } else if !self.restoring, self.connecting == nil, !self.cleanupPending,
                              self.currentAccountID != nil {
                        self.resumeAuthorizedConnection()
                    }
                }
            }
            // The account callback publishes its snapshot before this task
            // runs. Blocked owners retain one pass for their completion.
            guard self.epoch == token, self.authorizationResumeID == attempt,
                  !self.restoring, self.connecting == nil, !self.cleanupPending,
                  self.currentAccountID != nil else { return }
            self.authorizationResumePending = false
            await self.resume(foreground: self.foreground)
        }
    }

    /// The `health.connect` over the device link that is under way (its
    /// attempt): only its owner retires the marker.
    private var linkConnectingID: UUID?

    private func pauseAuthority() {
        authorizationPaused = true
        epoch = UUID()
        // An interrupted link consent ends its sheet; its work finds the epoch gone.
        if linkConnectingID != nil { answerConsent(false) }
        if let attempt = connectionAttempt, attempt.preservesConnection {
            // An interrupted expansion retires only its foreground attempt.
            // Existing credentials, approval intent and durable uploads survive.
            connecting = nil
            connectionAttempt = nil
            answerConsent(false)
            attempt.work?.cancel()
            attempt.finish("failed")
        }
        retireConvergence()
        authorizationResumeID = nil
        authorizationResumePending = false
        reader.stopObserving()
        uploader.invalidate()
        uploadingIDs.removeAll()
        pollTask?.cancel()
        pollTask = nil
        pollID = nil
        syncTask?.cancel()
        syncTask = nil
        syncID = nil
        historyTask?.cancel()
        historyTask = nil
        foregroundUpload = nil
        retryTask?.cancel()
        retryTask = nil
        for id in Array(uploadWaiters.keys) {
            finishWaiters(id, result: .failure(HealthSyncError.code("connection_changed")))
        }
        let previous = cleanupTask
        cleanupsRunning += 1
        cleanupTask = Task { @MainActor in
            defer { self.cleanupsRunning -= 1 }
            await previous?.value
            await self.uploader.cancelAll()
            _ = await self.reader.disableBackgroundDelivery()
        }
    }

    func connect(requestID: String, pairingCode: String, origin: WebOrigin,
                 options: HealthConnectionOptions = .init()) async -> String {
        guard connecting == nil, connectionAttempt == nil, !startupBindingUntrusted,
              let binding = websiteDataStoreIDProvider?(),
              let target = targetProvider?(), currentAccountID == target.accountID,
              target.origin == origin.serialized,
              !requestID.isEmpty, !pairingCode.isEmpty else { return "failed" }
        let requested = HealthQueryWindow.metrics.filter {
            options.supportedMetrics.contains($0) && options.requestedMetrics.contains($0)
        }
        guard !requested.isEmpty else { return "failed" }
        if options.expansion {
            guard let saved = authorizedIdentity, saved.instanceID == target.instanceID,
                  saved.origin == target.origin, store?.state.pendingConsent == nil else { return "failed" }
        }
        let connection = UUID()
        connecting = connection
        defer {
            if connecting == connection { connecting = nil }
            if connectionAttempt?.id == connection {
                connectionAttempt?.timer?.cancel()
                connectionAttempt = nil
            }
            resumeAuthorizedConnection()
        }
        let token = epoch
        let attempt = HealthConnectionAttempt(id: connection, epoch: token)
        attempt.preservesConnection = options.expansion
        connectionAttempt = attempt
        let approved = await withCheckedContinuation { continuation in
            consentContinuation = continuation
            consent = HealthConsentRequest(target: target, metrics: requested)
        }
        guard epoch == token, targetProvider?() == target else { return "failed" }
        guard approved else { return "declined" }
        return await withCheckedContinuation { completion in
            attempt.completion = completion
            attempt.work = Task { @MainActor in
                let state: String
                if options.expansion {
                    state = await self.expand(requestID: requestID, pairingCode: pairingCode, metrics: requested, attempt: attempt)
                } else {
                    state = await self.establishConnection(
                        requestID: requestID, pairingCode: pairingCode,
                        target: target, binding: binding, attempt: attempt, metrics: requested)
                }
                if self.connectionAttempt === attempt { self.connectionAttempt = nil }
                attempt.finish(state)
            }
        }
    }

    private func establishConnection(requestID: String, pairingCode: String,
                                     target: HealthConnectionTarget, binding: UUID,
                                     attempt: HealthConnectionAttempt, metrics: [String]) async -> String {
        var committed = false
        do {
            try requireConnection(attempt)
            Self.logger.info("Health authorization requested")
            reader.configure(metrics: metrics)
            try await reader.authorize()
            Self.logger.info("Health authorization request completed")
            try requireConnection(attempt)
            let installationID = try credentials.installationID()
            // The device being replaced is revoked, unless its origin is no
            // longer listed for it: nothing more is sent there.
            let replaced = identity ?? (try? credentials.load())
            Self.logger.info("Health replacement cleanup started")
            attempt.epoch = beginCleanup(unregister: replaced.map { !delisted($0) } ?? true,
                                         preservingConnection: attempt.id)
            connecting = attempt.id
            await cleanupTask?.value
            // This connect still owns its generation after replacing the old device.
            try requireConnection(attempt)
            guard connecting == nil || connecting == attempt.id else { throw HealthSyncError.code("connection_changed") }
            connecting = attempt.id
            guard !cleanupPending, targetProvider?() == target, currentAccountID == target.accountID,
                  websiteDataStoreIDProvider?() == binding else { throw HealthSyncError.code("connection_changed") }
            Self.logger.info("Health replacement cleanup completed; pairing requested")
            let response = try await client.request(origin: target.origin, credential: nil, method: "POST",
                path: "/api/mobile/device/v1/pair", body: [
                    "pairing_code": pairingCode, "installation_id": installationID,
                    "device_name": UIDevice.current.name, "platform": "ios",
                    "app_version": Self.appVersion, "metrics": metrics,
                ])
            guard let deviceID = response["device_id"] as? String, !deviceID.isEmpty,
                  let credential = response["credential"] as? String, !credential.isEmpty else {
                throw HealthSyncError.code("invalid_pair")
            }
            let candidate = HealthDeviceIdentity(installationID: installationID,
                accountID: target.accountID, instanceID: target.instanceID,
                instanceName: target.name, origin: target.origin, deviceID: deviceID,
                credential: credential, websiteDataStoreID: binding)
            attempt.provisional = candidate
            guard epoch == attempt.epoch, !Task.isCancelled else {
                await revoke(candidate)
                return "failed"
            }
            try requireConnection(attempt)
            guard targetProvider?() == target, currentAccountID == target.accountID,
                  let instance = response["instance"] as? [String: Any],
                  instance["id"] as? String == target.instanceID else { throw HealthSyncError.code("invalid_pair") }
            let provisionalStore = try HealthDeviceStore(directory: directory)
            try provisionalStore.update { $0 = HealthSyncState(); $0.confirmedMetrics = metrics }
            store = provisionalStore
            try credentials.save(candidate)
            func setup(_ method: String, _ path: String, _ body: [String: Any]) async throws -> [String: Any] {
                let response = try await client.request(origin: candidate.origin, credential: candidate.credential,
                    method: method, path: "/api/mobile/device/v1/" + path, body: body)
                try requireConnection(attempt)
                guard currentAccountID == target.accountID, bindingMatches(candidate) else {
                    throw HealthSyncError.code("connection_changed")
                }
                return response
            }
            Self.logger.info("Health pairing completed; manifest requested")
            let setupManifest = try await setup("PUT", "manifest", manifestBody(background: false))
            Self.logger.info("Health manifest completed; claim requested")
            let responseClaim = try await setup("POST", "requests/claim", ["request_id": requestID, "wait_seconds": 0, "max": 1])
            guard let claims = responseClaim["requests"] as? [[String: Any]], claims.count == 1,
                  claims[0]["id"] as? String == requestID,
                  claims[0]["operation"] as? String == "health.connect" else {
                throw HealthSyncError.code("request_unavailable")
            }
            let reservation = try Self.reservation(claims[0])
            try requireConnection(attempt)
            // This single replacement is the commitment point. No await or
            // observer/query/upload can interleave with publishing the owner.
            try provisionalStore.update {
                $0.completed[requestID] = reservation
                $0.committedDeviceID = candidate.deviceID
            }
            identity = candidate
            firstSyncHelpDeviceID = candidate.deviceID
            authorizationPaused = false
            authorizationResumePending = false
            committed = true
            uploader.reconnect()
            Self.logger.info("Health connection committed")
            let workEpoch = attempt.epoch
            try? applyHistoryAdvertisement(setupManifest)
            Task { @MainActor [weak self] in
                guard let self, self.epoch == workEpoch else { return }
                // With the instance's history offer the recent window goes
                // first, alone, and the connect result follows its ACK;
                // observers register after it, so their registration wakes
                // cannot queue ahead of it. Without the offer: as shipped.
                let recentFirst = self.historyAdvertisement != nil
                if !recentFirst {
                    await self.registerObservers()
                    guard self.epoch == workEpoch else { return }
                }
                do {
                    if recentFirst {
                        try await self.startRecentFirstSync(requestID: requestID)
                        try await self.sendResults()
                    } else { _ = try await self.synchronize(requestID: requestID, waitForUpload: false) }
                } catch { await self.handle(error, expectedEpoch: workEpoch) }
                guard self.epoch == workEpoch else { return }
                // A 426 on that upload or its result suspends sync and stops
                // observers; registering them now would undo that.
                if recentFirst, self.store?.state.suspended != true { await self.registerObservers() }
                // Polling, the manifest and any unready reservation converge whatever the first sync did.
                if self.epoch == workEpoch { self.requestConvergence() }
            }
            return "connected"
        } catch {
            guard epoch == attempt.epoch else {
                if let provisional = attempt.provisional { await revoke(provisional) }
                return "failed"
            }
            if !committed {
                Self.logger.info("Health setup failed; rollback started")
                _ = await stopLocal(unregister: !Self.isAuthorizationFailure(error),
                                    expectedEpoch: attempt.epoch, capturedIdentity: attempt.provisional,
                                    preservingConnection: attempt.id)
            }
            guard connectionAttempt === attempt else { return "failed" }
            if Self.safeCode(error) == "connection_timed_out" {
                notice = "health.connection_timed_out"
            } else {
                notice = Self.safeCode(error) == "contract_unsupported" || Self.httpStatus(error) == 426
                    ? "health.update_required" : "health.connection_failed"
            }
            return "failed"
        }
    }

    private var confirmedMetrics: [String] {
        store?.state.confirmedMetrics ?? HealthQueryWindow.legacyMetrics
    }

    /// An approved expansion keeps the committed device and its upload sequence.
    /// Persist intent before HTTP: a lost response is reconciled by the next manifest.
    private func expand(requestID: String, pairingCode: String, metrics: [String],
                        attempt: HealthConnectionAttempt) async -> String {
        do {
            try requireConnection(attempt)
            try requireAccount()
            reader.configure(metrics: metrics)
            defer { reader.configure(metrics: confirmedMetrics) }
            try await reader.authorize()
            try requireConnection(attempt)
            try requireAccount()
            guard let store else { return "failed" }
            try store.update { $0.pendingConsent = .init(requestID: requestID, pairingCode: pairingCode, metrics: metrics) }
            // Durable approval belongs to the shared convergence owner. Its HTTP,
            // error policy and retries survive the foreground reply's deadline.
            markManifestDue()
            await requestConvergence().value
            try requireConnection(attempt)
            guard Set(metrics).isSubset(of: Set(confirmedMetrics)) else { throw HealthSyncError.code("request_unavailable") }
            let token = epoch
            Task { @MainActor [weak self] in
                guard let self, self.epoch == token else { return }
                do { try await self.claimAndProcess(requestID: requestID, wait: 0) }
                catch { await self.handle(error, expectedEpoch: token) }
                if self.epoch == token { self.requestConvergence() }
            }
            return "connected"
        } catch {
            // A failed permission sheet or code does not revoke an existing device.
            // Persisted approval already has a convergence owner: keep its retry
            // timing and any terminal update-required notice.
            guard epoch == attempt.epoch, connectionAttempt === attempt else { return "failed" }
            if store?.state.suspended != true { notice = "health.connection_failed" }
            return "failed"
        }
    }

    private static func reservation(_ claim: [String: Any]) throws -> HealthPendingResult {
        guard let id = claim["id"] as? String, validID(id),
              let token = claim["claim_token"] as? String, !token.isEmpty,
              let operation = claim["operation"] as? String,
              ["health.connect", "health.refresh"].contains(operation),
              let metrics = claim["metrics"] as? [String], !metrics.isEmpty,
              Set(metrics).count == metrics.count,
              Set(metrics).isSubset(of: Set(HealthQueryWindow.metrics)) else { throw HealthSyncError.code("invalid_claim") }
        return HealthPendingResult(id: id, claimToken: token, outcome: "failed",
            states: Dictionary(uniqueKeysWithValues: metrics.map { ($0, "internal") }), error: "internal", uploadID: nil)
    }

    /// Called on launch and whenever the account becomes active. Background
    /// observer delivery needs its persisted device even without a WebView.
    func resume(foreground: Bool) async {
        self.foreground = foreground
        if let identity, let accountID = currentAccountID,
           identity.accountID != accountID || (!startupBindingUntrusted && !bindingMatches(identity)) {
            await stopLocal(unregister: true)
            return
        }
        guard connecting == nil, !restoring else {
            // Every resume entry converges, including one that meets a running restoration.
            if identity != nil {
                markManifestDue()
                requestConvergence()
            }
            return
        }
        restoring = true
        markManifestDue()
        beginWake()
        let token = epoch
        defer {
            restoring = false
            resumeAuthorizedConnection()
        }
        await cleanupTask?.value
        guard epoch == token else { return }
        do {
            if store == nil { store = try HealthDeviceStore(directory: directory) }
            if cleanupPending || store?.state.cleanupPending == true {
                await stopLocal(unregister: true)
                return
            }
            guard !startupBindingUntrusted else { return }
            let saved: HealthDeviceIdentity?
            do { saved = try credentials.load() }
            catch is DecodingError {
                await stopLocal(unregister: false)
                return
            }
            guard let saved else {
                if store?.state.committedDeviceID != nil { await stopLocal(unregister: false) }
                return
            }
            guard store?.state.committedDeviceID == saved.deviceID else {
                await stopLocal(unregister: true, capturedIdentity: saved)
                return
            }
            guard let accountID = currentAccountID else { return }
            guard accountID == saved.accountID, bindingMatches(saved) else {
                await stopLocal(unregister: true, capturedIdentity: saved)
                return
            }
            guard !delisted(saved) else {
                await stopLocal(unregister: false, capturedIdentity: saved)
                return
            }
            // On the device link the last grant it named is restored first,
            // before any queued entry is judged; an adoption's outbox
            // reconciliation still owed is done before anything is sent; and
            // with no grant nothing is read or sent.
            if let store, store.state.channelLink != nil {
                currentGrantID = store.state.channelGrant
                guard finishAdoption(store), store.state.channelGrant != nil else { return }
            }
            guard store?.state.suspended != true else { return }
            identity = saved
            authorizationPaused = false
            uploader.reconnect()
            await registerObservers()
            try requireCurrent(token)
            await requestConvergence().value
            try requireCurrent(token)
            // The activation refresh belongs to this entry only; convergence never
            // queries for freshness.
            if self.foreground {
                _ = try await synchronize()
                if historyAdvertisement == nil, !(store?.state.backfillMetrics ?? []).isEmpty {
                    _ = try await synchronize(backfillOnly: true)
                }
            }
        } catch is DecodingError {
            await stopLocal(unregister: true, expectedEpoch: token)
        } catch { await handle(error, expectedEpoch: token) }
    }

    /// Lifecycle only. Internal stops cancel work without rewriting `foreground`.
    func setBackground() {
        foreground = false
        backgroundings += 1
        stopForegroundWork()
    }

    private func stopForegroundWork() {
        pollTask?.cancel()
        pollTask = nil
        pollID = nil
        retryTask?.cancel()
        retryTask = nil
    }

    func logout() async {
        HealthConsentJournal.clear(in: directory)
        await stopLocal(unregister: true)
    }

    // MARK: Binding ticket (the Devices page's proof)

    /// How long `device.describe` waits for a ticket before it answers
    /// without one.
    var bindingTicketBudget: Duration = .seconds(3)
    /// Origins whose instance has no ticket endpoint (an older server),
    /// for this process.
    private var bindingTicketUnsupported: Set<String> = []
    /// No ticket is asked for before this: the instance issues at most one
    /// every 30 seconds per pairing.
    private var bindingTicketNotBefore: Date?

    /// A one-use ticket from the paired instance proving this App's Health
    /// pairing to the Devices page (`device.describe` with
    /// `health_binding`). Only in front, only for the pairing of
    /// `instanceID` at `origin` on `accountID`, while it is connected; nil
    /// otherwise, on any failure and after the budget. It is handed out
    /// once and kept nowhere.
    ///
    /// A side path: it never goes through `handle()`. No answer here
    /// (a 401 or 404 from an older server, 422, 429 or 503 included)
    /// disconnects, suspends or delays Health; sync's own requests
    /// discover a revocation.
    func bindingTicket(accountID: String, instanceID: String, origin: String) async -> String? {
        guard foreground, !authorizationPaused, let identity = authorizedIdentity, !identity.isLinkOnly,
              !delisted(identity), identity.accountID == accountID, identity.instanceID == instanceID, identity.origin == origin,
              !bindingTicketUnsupported.contains(origin) else { return nil }
        if let notBefore = bindingTicketNotBefore, notBefore > now() { return nil }
        bindingTicketNotBefore = now().addingTimeInterval(30)
        let token = epoch
        let client = self.client
        let budget = bindingTicketBudget
        let response: [String: Any]?
        do {
            response = try await withThrowingTaskGroup(of: [String: Any]?.self) { group in
                group.addTask {
                    try await client.request(origin: identity.origin, credential: identity.credential,
                        method: "POST", path: "/api/mobile/device/v1/binding-ticket", body: [:])
                }
                group.addTask {
                    try await Task.sleep(for: budget)
                    return nil
                }
                defer { group.cancelAll() }
                return try await group.next() ?? nil
            }
        } catch HealthSyncError.http(let status, let code, let delay) {
            if status == 404 || status == 405 || (status == 401 && code != "device_unauthorized") {
                bindingTicketUnsupported.insert(origin)
            } else if status == 429 {
                bindingTicketNotBefore = now().addingTimeInterval(max(30, delay ?? 30))
            }
            return nil
        } catch {
            return nil
        }
        // The same connection, still in front, once the answer is back.
        guard epoch == token, foreground, authorizedIdentity == identity, !delisted(identity),
              let response else { return nil }
        return Self.bindingTicket(from: response, now: now())
    }

    /// The ticket in an issue answer: 43 base64url characters (32 bytes,
    /// unpadded), and not yet expired.
    nonisolated static func bindingTicket(from response: [String: Any], now: Date) -> String? {
        guard let ticket = response["health_binding_ticket"] as? String, ticket.utf8.count == 43,
              ticket.unicodeScalars.allSatisfy({ ($0.isASCII && CharacterSet.alphanumerics.contains($0)) || $0 == "-" || $0 == "_" }),
              let text = response["expires_at"] as? String,
              let expires = ISO8601DateFormatter.healthTicket.date(from: text)
                ?? ISO8601DateFormatter().date(from: text),
              expires > now else { return nil }
        return ticket
    }

    private func registerObservers() async {
        let token = epoch
        reader.configure(metrics: confirmedMetrics)
        let enabled = await reader.startObserving { [weak self] in
            guard let self, self.epoch == token, self.identity != nil else { return }
            self.beginWake(ifOlderThan: 60)
            do {
                // Return after durable enqueue, leaving transfers to URLSession.
                _ = try await self.synchronize(waitForUpload: false)
                if self.epoch == token { self.requestConvergence() }
            } catch {
                guard self.epoch == token else { return }
                await self.handle(error, expectedEpoch: token)
                if !Self.isTerminal(error) { self.scheduleRetry(token) }
            }
        }
        if epoch == token {
            if backgroundDelivery != enabled { markManifestDue() }
            backgroundDelivery = enabled
        }
    }

    private func manifestBody(background: Bool) -> [String: Any] {
        [
            "contract": 1, "app_version": Self.appVersion,
            "os_version": UIDevice.current.systemVersion,
            "timezone": TimeZone.current.identifier, "metrics": confirmedMetrics,
            "background_delivery": background, "push_wake": false,
        ]
    }

    private func manifest(background: Bool) async throws {
        // On the device link the manifest is the link's (#4510 D7): its reply
        // brings the current grant and history frontier back before this
        // returns.
        if isOnLink {
            channelFrontierDue = true
            guard await onChannelManifestDue?() == true else { throw HealthSyncError.code("link_unavailable") }
            channelFrontierDue = false
            return
        }
        let token = epoch
        let pending = store?.state.pendingConsent
        var body = manifestBody(background: background)
        if let pending {
            body["pairing_code"] = pending.pairingCode
            body["request_id"] = pending.requestID
            body["metrics"] = HealthQueryWindow.metrics.filter { confirmedMetrics.contains($0) || pending.metrics.contains($0) }
        }
        let response: [String: Any]
        do { response = try await request("PUT", "manifest", body) }
        catch {
            try requireCurrent(token)
            // An expired/declined expansion is independent of the existing authorization.
            if let pending, store?.state.pendingConsent?.requestID == pending.requestID,
               [404, 410].contains(Self.httpStatus(error) ?? 0) {
                try store?.update { $0.pendingConsent = nil }
                notice = "health.connection_failed"
                return
            }
            throw error
        }
        try requireCurrent(token)
        if let confirmed = response["confirmed_metrics"] as? [String],
           let supported = response["supported_metrics"] as? [String] {
            // Consent only grows for this device. A manifest started before an
            // expansion may finish afterward with the previous confirmed set.
            let next = HealthQueryWindow.metrics.filter {
                (confirmed.contains($0) || confirmedMetrics.contains($0)) && supported.contains($0)
            }
            guard !next.isEmpty, let store else { throw HealthSyncError.code("invalid_payload") }
            let added = next.filter { !confirmedMetrics.contains($0) }
            try store.update {
                $0.confirmedMetrics = next
                $0.backfillMetrics = Array(Set(($0.backfillMetrics ?? []) + added)).sorted()
                if $0.pendingConsent?.requestID == pending?.requestID { $0.pendingConsent = nil }
            }
            reader.configure(metrics: next)
            if !added.isEmpty { await registerObservers() }
        }
        try requireCurrent(token)
        try applyHistoryAdvertisement(response, seedsFrontier: true)
    }

    private func markManifestDue() {
        manifestDue = true
        manifestGeneration += 1
    }

    private func beginPolling() {
        // On the device link its requests come through the common loop.
        guard !isOnLink, pollTask == nil, foreground, identity != nil, store?.state.suspended != true else { return }
        let token = epoch
        let id = UUID()
        pollID = id
        pollTask = Task { [weak self] in
            guard let self else { return }
            defer {
                if self.pollID == id {
                    self.pollTask = nil
                    self.pollID = nil
                }
            }
            while !Task.isCancelled && self.pollID == id && self.epoch == token
                    && self.foreground && self.identity != nil {
                do { try await self.claimAndProcess(requestID: nil, wait: 25) }
                catch {
                    // A retired loop handles nothing, schedules nothing and does not wait.
                    guard !Task.isCancelled, self.pollID == id, self.epoch == token else { break }
                    await self.handle(error, expectedEpoch: token)
                    if self.identity == nil { break }
                    if !Self.isTerminal(error) { self.scheduleRetry(token) }
                    let delay = max(5, self.retryAfter?.timeIntervalSince(self.now()) ?? 5)
                    try? await Task.sleep(for: .seconds(delay))
                }
            }
        }
    }

    private func claimAndProcess(requestID: String?, wait: Int) async throws {
        var body: [String: Any] = ["wait_seconds": wait, "max": 1]
        if let requestID { body["request_id"] = requestID }
        let token = epoch
        let response = try await request("POST", "requests/claim", body)
        guard let claims = response["requests"] as? [[String: Any]] else { throw HealthSyncError.code("invalid_claim") }
        if requestID != nil && claims.isEmpty { throw HealthSyncError.code("request_unavailable") }
        for claim in claims {
            try requireCurrent(token)
            guard let id = claim["id"] as? String, Self.validID(id),
                  let claimToken = claim["claim_token"] as? String,
                  let operation = claim["operation"] as? String,
                  ["health.connect", "health.refresh"].contains(operation),
                  let metrics = claim["metrics"] as? [String],
                  Set(metrics).isSubset(of: Set(HealthQueryWindow.metrics)), !metrics.isEmpty,
                  Set(metrics).count == metrics.count, !claimToken.isEmpty,
                  let store else { throw HealthSyncError.code("invalid_claim") }
            if !Set(metrics).isSubset(of: Set(confirmedMetrics)) {
                try await manifest(background: backgroundDelivery)
                try requireCurrent(token)
                guard Set(metrics).isSubset(of: Set(confirmedMetrics)) else { throw HealthSyncError.code("invalid_claim") }
            }
            if var previous = store.state.completed[id] {
                previous.claimToken = claimToken
                previous.acknowledged = false
                try store.update { $0.completed[id] = previous }
                if !previous.ready { _ = try await synchronize(requestID: id) }
                try requireCurrent(token)
                try await drainUploads()
                try requireCurrent(token)
                try await sendResults()
                continue
            }
            // A bound connect is authorized by the preceding native consent.
            // Record before executing so lease reclaim cannot execute it twice.
            let reservation = HealthPendingResult(id: id, claimToken: claimToken,
                outcome: "failed", states: Dictionary(uniqueKeysWithValues: metrics.map { ($0, "internal") }),
                error: "internal", uploadID: nil)
            try store.update { $0.completed[id] = reservation }
            do {
                _ = try await synchronize(requestID: id)
                try requireCurrent(token)
            } catch {
                try requireCurrent(token)
                // Network interruption keeps the upload/result dependency durable;
                // a result its dropped upload already decided stays as it is.
                if store.state.completed[id]?.uploadID == nil, store.state.completed[id]?.ready != true {
                    let code = Self.safeCode(error)
                    try store.update {
                        $0.completed[id] = HealthPendingResult(id: id, claimToken: claimToken,
                            outcome: "failed", states: Dictionary(uniqueKeysWithValues: metrics.map { ($0, code) }),
                            error: code, uploadID: nil, ready: true)
                    }
                }
                throw error
            }
            try await sendResults()
        }
    }

    private func synchronize(requestID: String? = nil, waitForUpload: Bool = true, backfillOnly: Bool = false,
                             reserveForeground: Bool = false) async throws -> [String: String] {
        // On the device link nothing is read while the link cannot take it.
        guard channelAllowsWork else { throw HealthSyncError.code("link_unavailable") }
        let token = epoch
        // Every invocation represents work requested after the active query began.
        // Keep it waiting, then query again; an older snapshot cannot satisfy it.
        // A plain call shares a plain sync that started after it was requested:
        // that snapshot is newer than the request, so nine observer wakes at
        // registration cost one follow-up query, not nine in a row.
        let shares = requestID == nil && !waitForUpload && !backfillOnly && !reserveForeground
        let requestedAt = syncStarts
        while let active = syncTask {
            let activeID = syncID
            if shares, syncShared, syncStart > requestedAt {
                let states = try await active.value
                try requireCurrent(token)
                return states
            }
            _ = try? await active.value
            try requireCurrent(token)
            if syncID == activeID { syncTask = nil; syncID = nil }
        }
        if let requestID, let completed = store?.state.completed[requestID], completed.ready {
            try requireAccount()
            try await drainUploads()
            return completed.states
        }
        let taskID = UUID()
        let task = Task { @MainActor () throws -> [String: String] in
            try self.requireAccount()
            guard let store = self.store, !store.state.suspended else { throw HealthSyncError.code("not_connected") }
            // With the instance's history offer the recent lane is always the
            // last 8 days of the whole confirmed set; the history walk, not a
            // 30-day first or expansion read, fills everything older.
            let recent = self.historyAdvertisement != nil
            // Checked again where the read starts: a grant lost while this
            // call waited for another sync reads nothing.
            let grant = self.currentGrantID
            if self.grantIsRetired { throw HealthSyncError.code("grant_retired") }
            guard self.linkAuthorizes(grant: grant) else { throw HealthSyncError.code("link_unavailable") }
            let pendingBackfill = recent ? [] : store.state.backfillMetrics ?? []
            let requested = requestID.flatMap { store.state.completed[$0]?.states.keys.map { $0 } }
            let backfill = !pendingBackfill.isEmpty && (backfillOnly || requested.map { Set($0).isSubset(of: Set(pendingBackfill)) } == true)
            let selected = backfill ? pendingBackfill : self.confirmedMetrics
            self.reader.configure(metrics: selected)
            let window: HealthQueryWindow
            do {
                let days = !recent && (backfill || store.state.initialBackfillPending) ? 30 : 8
                window = try await self.reader.query(days: days, now: self.now()).selecting(selected)
            } catch {
                self.reader.configure(metrics: self.confirmedMetrics)
                throw error
            }
            self.reader.configure(metrics: self.confirmedMetrics)
            try self.requireCurrent(token)
            try self.requireAccount()
            let seq = try store.nextSequence()
            var payload = window.payload(sequence: seq)
            // Read the offer again: a manifest without it may have come back during the query.
            // Data read under a grant that changed meanwhile is never relabelled.
            // ... nor enqueued under a grant refused while it was read.
            guard self.currentGrantID == grant, !self.grantIsRetired else { throw HealthSyncError.code("grant_retired") }
            // On the device link nothing is queued without its grant.
            guard grant != nil || !self.isOnLink else { throw HealthSyncError.code("link_unavailable") }
            if let grant { payload["grant_id"] = grant }
            if recent, self.historyAdvertisement != nil {
                payload["stream"] = "recent"
                // A marked recent upload is this wake's seed; no extra one is asked for.
                self.seedWake = self.wakeID
            }
            let onLink = self.isOnLink
            let id = try store.enqueue(payload) { state, uploadID in
                // On the device link any recent window queued under its grant
                // pays the fresh window owed after adoption, in this write.
                if onLink, grant != nil { state.channelFreshWindowOwed = nil }
                if let requestID, var result = state.completed[requestID] {
                    result.states = Dictionary(uniqueKeysWithValues: result.states.keys.map {
                        ($0, window.metricStates[$0] ?? "internal")
                    })
                    let failure = result.states.values.first { !["ok", "empty"].contains($0) }
                    result.error = failure
                    result.outcome = failure == nil ? "succeeded" : "failed"
                    result.uploadID = uploadID
                    result.ready = true
                    state.completed[requestID] = result
                }
            }
            if let deviceID = self.firstSyncHelpDeviceID, deviceID == self.authorizedIdentity?.deviceID {
                self.firstSyncHelpDeviceID = nil
                if self.protectedDataAvailable(), window.hasCompleteEmptyRecentSteps, self.notice == nil {
                    self.notice = "health.no_recent_steps"
                }
            }
            // The connect's recent upload is kept for its foreground send.
            if reserveForeground { self.foregroundUpload = id } else { try await self.drainUploads() }
            if waitForUpload { try await self.waitForUpload(id) }
            try self.requireCurrent(token)
            return window.metricStates
        }
        syncStarts += 1
        syncStart = syncStarts
        syncShared = shares
        syncID = taskID
        syncTask = task
        defer {
            if syncID == taskID { syncTask = nil; syncID = nil }
        }
        return try await task.value
    }

    private func waitForUpload(_ id: String) async throws {
        guard store?.state.uploads.contains(id) == true else { return }
        let token = epoch
        try await withCheckedThrowingContinuation { continuation in
            uploadWaiters[id, default: []].append(continuation)
            Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(40))
                guard let self, self.epoch == token else { return }
                self.finishWaiters(id, result: .failure(HealthSyncError.code("upload_pending")))
            }
        }
    }

    private func drainUploads() async throws {
        guard let store, !store.state.suspended, let identity else { return }
        // On the device link nothing is sent while the link cannot take it.
        guard channelAllowsWork else { throw HealthSyncError.code("link_unavailable") }
        try requireAccount()
        if let retryAfter, retryAfter > now() { throw HealthSyncError.http(503, "retry_later", retryAfter.timeIntervalSince(now())) }
        dropForeignGrantUploads(headsOnly: true)
        // Send one monotonic sequence at a time; background completion advances it.
        // An extended envelope waits for this process's manifest to offer history.
        if let id = store.state.uploads.first, !uploadingIDs.contains(id), id != foregroundUpload,
           historyAdvertisement != nil || !Self.isExtended(store.file(id)) {
            uploadingIDs.insert(id)
            do { try await uploader.upload(id: id, file: store.file(id), identity: identity) }
            catch { uploadingIDs.remove(id); throw error }
        }
        // History has its own queue and sequence, so a slice in flight never
        // holds a refresh back; a new slice is read only once recent work is done.
        if historyAdvertisement != nil, let id = store.state.history?.uploads.first, !uploadingIDs.contains(id) {
            uploadingIDs.insert(id)
            do { try await uploader.upload(id: id, file: store.file(id), identity: identity) }
            catch { uploadingIDs.remove(id); throw error }
        }
        if store.state.uploads.isEmpty { startHistorySlice() }
    }

    private static func isExtended(_ file: URL) -> Bool {
        guard let data = try? Data(contentsOf: file),
              let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
        return body["stream"] != nil
    }

    private func uploadCompleted(id: String, result: Result<[String: Any], Error>) {
        guard !cleanupPending else { return }
        let token = epoch
        let completedStore: HealthDeviceStore
        do {
            // Each upload UUID is minted by enqueue for one immutable payload.
            // Pair/cleanup replace the queue; IDs are never reused across
            // devices. Thus a task's exact current head identifies its durable
            // committed owner even before Keychain/account restoration.
            guard FileManager.default.fileExists(atPath: directory.appendingPathComponent("state.json").path) else { return }
            completedStore = try store ?? HealthDeviceStore(directory: directory)
            guard !completedStore.state.cleanupPending,
                  completedStore.state.committedDeviceID != nil else { return }
            if completedStore.state.history?.uploads.first == id {
                historyUploadCompleted(id: id, result: result, store: completedStore)
                return
            }
            guard completedStore.state.uploads.first == id else { return }
            // The entry stays marked in flight until its fate is decided, here
            // on success or failure, so no drain in between sends it again.
            let response = try result.get()
            guard let accepted = response["accepted_seq"] as? NSNumber,
                  CFGetTypeID(accepted) != CFBooleanGetTypeID(),
                  accepted.int64Value > 0,
                  accepted.compare(NSNumber(value: accepted.int64Value)) == .orderedSame,
                  let data = try JSONSerialization.jsonObject(with: Data(contentsOf: completedStore.file(id))) as? [String: Any],
                  data["device_seq"] as? NSNumber == accepted,
                  // The matching incarnation and stream: a late ACK for a retired
                  // grant, or a history answer, never clears this entry.
                  data["grant_id"] as? String == response["grant_id"] as? String,
                  response["history"] == nil else { throw HealthSyncError.code("invalid_ack") }
            uploadingIDs.remove(id)
            try completedStore.removeUpload(id) {
                if (data["failures"] as? [[String: Any]])?.isEmpty == true {
                    $0.initialBackfillPending = false
                    if let window = data["window"] as? [String: Any],
                       let names = window["metrics"] as? [String],
                       let from = window["from"] as? String, let to = window["to"] as? String {
                        let formatter = DateFormatter()
                        formatter.locale = Locale(identifier: "en_US_POSIX")
                        formatter.timeZone = TimeZone(secondsFromGMT: 0)
                        formatter.dateFormat = "yyyy-MM-dd"
                        if let start = formatter.date(from: from), let end = formatter.date(from: to),
                           end.timeIntervalSince(start) >= 29 * 86400 {
                            $0.backfillMetrics = ($0.backfillMetrics ?? []).filter { !names.contains($0) }
                        }
                    }
                }
                for key in $0.completed.keys where $0.completed[key]?.uploadID == id { $0.completed[key]?.uploadID = nil }
            }
            if store == nil { store = completedStore }
            // A full-scope recent upload with no failures seeds the instance's
            // frontier; the next manifest reply carries it.
            if data["stream"] as? String == "recent", completedStore.state.history?.from == nil,
               (data["failures"] as? [[String: Any]])?.isEmpty == true { markManifestDue() }
            finishWaiters(id, result: .success(()))
        } catch {
            // Decided now, before this completion returns: until then the entry
            // reads as in flight, so a pass in between (a wake's, already under
            // way) would skip it, and in the background nothing sends it again
            // before the next wake. Only an authorized connection acts on
            // device errors; inaccessible storage retains its outbox and cannot
            // prove ACK.
            defer { uploadingIDs.remove(id) }
            guard (try? requireAccount()) != nil else { return }
            // The refused entry's own stamp, read before anything drops its file.
            let stamp = entryGrant(directory.appendingPathComponent(id + ".json"))
            // A 426 suspends sync until the App is updated; the entry stays queued.
            let terminal = (Self.isTerminal(error) && Self.httpStatus(error) != 426)
                || (error as? HealthSyncError)?.code == "stale_seq"
            if terminal, let store, store.state.uploads.first == id {
                Self.logRejection(error, file: store.file(id))
                try? store.removeUpload(id) { Self.failDropped(id, in: &$0) }
            }
            finishWaiters(id, result: .failure(error))
            // The entry belonged to a retired grant: block its stamp and drop
            // everything queued under it now, before a drain can send the next
            // entry; read again once a new grant arrives.
            if (error as? HealthSyncError)?.code == "grant_retired" {
                noteGrantRetired(stamp: stamp)
            }
            applyErrorPolicy(error, expectedEpoch: token)
            // A retired payload is progress; a transient failure only retries.
            if terminal { if epoch == token { requestConvergence() } } else { scheduleRetry(token) }
            return
        }
        // URLSession's completion barrier waits only for local accounting.
        // Network work belongs to the convergence owner of this epoch.
        if epoch == token { requestConvergence() }
    }

    /// Starts, or coalesces into, the single convergence pass of the current
    /// epoch. A task from a retired epoch is never reused.
    @discardableResult
    private func requestConvergence() -> Task<Void, Never> {
        let token = epoch
        if let convergeTask, convergeEpoch == token {
            convergeAgain = true
            return convergeTask
        }
        convergeAgain = false
        convergeEpoch = token
        let task = Task { @MainActor [weak self] in
            guard let self else { return }
            repeat {
                self.convergeAgain = false
                await self.convergencePass(token)
            } while self.convergeAgain && self.epoch == token && !Task.isCancelled
            if self.convergeEpoch == token {
                self.convergeTask = nil
                self.convergeEpoch = nil
            }
        }
        convergeTask = task
        return task
    }

    private func retireConvergence() {
        convergeTask?.cancel()
        convergeTask = nil
        convergeEpoch = nil
        convergeAgain = false
        markManifestDue()
    }

    /// Foreground polling first, then the due manifest, unready reservations,
    /// results and the outbox. Lost authority stops the pass; transient failures
    /// are recorded, later steps still run, and one retry is scheduled at the end.
    private func convergencePass(_ token: UUID) async {
        guard networkAuthorized(token) else { return }
        var transient = false
        if foreground { beginPolling() }
        if manifestDue {
            // The setup manifest from pairing does not clear this. A success clears it
            // only if nothing made it due again and the reported delivery is current.
            let generation = manifestGeneration
            let background = backgroundDelivery
            do {
                try await manifest(background: background)
                if epoch == token, generation == manifestGeneration, background == backgroundDelivery {
                    manifestDue = false
                }
            } catch { transient = await recordFailure(error, token) || transient }
            guard networkAuthorized(token) else { return }
        }
        if let store {
            for reservation in Array(store.state.completed.values) where !reservation.ready {
                do { _ = try await synchronize(requestID: reservation.id, waitForUpload: false) }
                catch { transient = await recordFailure(error, token) || transient }
                guard networkAuthorized(token) else { return }
            }
        }
        do { try await sendResults() } catch { transient = await recordFailure(error, token) || transient }
        guard networkAuthorized(token) else { return }
        do { try await drainUploads() } catch { transient = await recordFailure(error, token) || transient }
        if transient, networkAuthorized(token) { scheduleRetry(token) }
    }

    /// Applies the existing error policy and reports whether the failure is transient.
    private func recordFailure(_ error: Error, _ token: UUID) async -> Bool {
        await handle(error, expectedEpoch: token)
        return !Self.isTerminal(error)
    }

    private func networkAuthorized(_ token: UUID) -> Bool {
        epoch == token && !authorizationPaused && (try? requireAccount()) != nil && store?.state.suspended != true
            // On the link nothing goes out without a grant.
            && !(isOnLink && store?.state.channelGrant == nil)
    }

    private func finishWaiters(_ id: String, result: Result<Void, Error>) {
        for continuation in uploadWaiters.removeValue(forKey: id) ?? [] { continuation.resume(with: result) }
    }

    private func sendResults() async throws {
        // On the device link results go back through the common loop.
        guard let store, !store.state.suspended, !isOnLink else { return }
        let token = epoch
        for result in Array(store.state.completed.values) where result.ready && !result.acknowledged && result.uploadID == nil {
            try requireCurrent(token)
            var body: [String: Any] = ["claim_token": result.claimToken, "outcome": result.outcome,
                                      "result": ["metrics": result.states]]
            if let error = result.error { body["error"] = ["code": error] }
            do { _ = try await request("POST", "requests/\(result.id)/result", body) }
            catch {
                // A refused result is not sent again either.
                if ["claim_mismatch", "request_terminal"].contains((error as? HealthSyncError)?.code ?? "")
                    || Self.httpStatus(error) == 422 {
                    try requireCurrent(token)
                    try store.update {
                        if $0.completed[result.id]?.claimToken == result.claimToken { $0.completed[result.id]?.acknowledged = true }
                    }
                    continue
                }
                throw error
            }
            try requireCurrent(token)
            try store.update {
                if $0.completed[result.id]?.claimToken == result.claimToken { $0.completed[result.id]?.acknowledged = true }
            }
            // Keep value-free execution records across lease expiry and relaunch.
        }
    }

    private func request(_ method: String, _ path: String, _ body: [String: Any]? = nil) async throws -> [String: Any] {
        guard let identity else { throw HealthSyncError.code("not_connected") }
        // The legacy device paths are never used once on the device link, nor
        // by a device that only ever had one.
        guard !isOnLink, !identity.isLinkOnly else { throw HealthSyncError.code("not_connected") }
        try requireAccount()
        if let retryAfter, retryAfter > now() {
            throw HealthSyncError.http(503, "retry_later", retryAfter.timeIntervalSince(now()))
        }
        let token = epoch
        let result = try await client.request(origin: identity.origin, credential: identity.credential,
            method: method, path: "/api/mobile/device/v1/" + path, body: body)
        try requireCurrent(token)
        try requireAccount()
        return result
    }

    private func handle(_ error: Error, expectedEpoch: UUID) async {
        if applyErrorPolicy(error, expectedEpoch: expectedEpoch) { await cleanupTask?.value }
    }

    /// The error policy, applied at once; true when it began this device's
    /// local cleanup, which `handle` waits for. An upload's completion
    /// applies it directly, so the failure is decided before it returns.
    @discardableResult
    private func applyErrorPolicy(_ error: Error, expectedEpoch: UUID) -> Bool {
        guard epoch == expectedEpoch else { return false }
        guard let error = error as? HealthSyncError else { return false }
        let status: Int?
        if case .http(let value, _, _) = error { status = value } else { status = nil }
        if isOnLink, status == 401 || status == 403 {
            // The link's own refusal: the link layer decides about the link,
            // and Health keeps its device and data (#4510 D7).
            return false
        } else if isOnLink, status == 426 || error.code == "contract_unsupported" {
            // The link's version stop belongs to that credential (the request
            // loop holds it); Health's row is not suspended for it.
            notice = "health.update_required"
            stopForegroundWork()
        } else if status == 401 || ["device_unauthorized", "device_revoked", "instance_not_eligible"].contains(error.code) {
            beginCleanup(unregister: false, expectedEpoch: expectedEpoch)
            return true
        } else if status == 426 || error.code == "contract_unsupported" {
            notice = "health.update_required"
            try? store?.update { $0.suspended = true }
            reader.stopObserving()
            stopForegroundWork()
        } else if status == 422 || ["invalid_payload", "incomplete_window"].contains(error.code) {
            // A refused payload: that one is dropped where it was refused, and
            // the phone keeps observing; the next wake or refresh reads again.
            notice = "health.connection_failed"
        } else if case .http(let status, _, let delay) = error, [429, 503].contains(status) {
            retryAfter = now().addingTimeInterval(max(1, delay ?? 30))
        }
        return false
    }

    /// The single foreground retry slot for every transient failure, never before
    /// Retry-After. Background recovery waits for existing system events.
    private func scheduleRetry(_ token: UUID) {
        guard retryTask == nil, foreground, networkAuthorized(token) else { return }
        retryTask = Task { [weak self] in
            guard let self else { return }
            try? await Task.sleep(for: .seconds(max(5, self.retryAfter?.timeIntervalSince(self.now()) ?? 30)))
            guard !Task.isCancelled, self.epoch == token else { return }
            self.retryTask = nil
            self.requestConvergence()
        }
    }

    private func revoke(_ captured: HealthDeviceIdentity) async {
        // A link-only device has no legacy bearer to revoke.
        guard !captured.isLinkOnly, !linkAdoptedDeviceIDs.contains(captured.deviceID) else { return }
        _ = try? await client.request(origin: captured.origin, credential: captured.credential,
            method: "DELETE", path: "/api/mobile/device/v1/", body: nil)
    }

    /// Revocation authority is removed synchronously, before account consumers
    /// can await their unrelated push/network cleanup.
    @discardableResult
    private func beginCleanup(unregister: Bool, expectedEpoch: UUID? = nil,
                              capturedIdentity: HealthDeviceIdentity? = nil,
                              preservingConnection: UUID? = nil) -> UUID {
        if let expectedEpoch, expectedEpoch != epoch { return epoch }
        let old = capturedIdentity ?? identity ?? (try? credentials.load())
        // A device a link adopted has no legacy authority left to revoke:
        // its bearer never goes to the legacy paths again.
        if let old, old.isLinkOnly { linkAdoptedDeviceIDs.insert(old.deviceID) }
        if let old {
            let durable = store ?? (try? HealthDeviceStore(directory: directory))
            // On a link, or unknown with the channel announced: no legacy
            // revoke (the bearer never goes there again).
            if durable?.state.channelLink != nil || (durable == nil && historyEnabled) {
                linkAdoptedDeviceIDs.insert(old.deviceID)
            }
        }
        epoch = UUID()
        let stoppedEpoch = epoch
        connecting = nil
        answerConsent(false)
        identity = nil
        firstSyncHelpDeviceID = nil
        authorizationPaused = false
        authorizationResumePending = false
        authorizationResumeID = nil
        retireConvergence()
        reader.stopObserving()
        uploader.invalidate()
        stopForegroundWork()
        syncTask?.cancel()
        syncTask = nil
        syncID = nil
        historyTask?.cancel()
        historyTask = nil
        foregroundUpload = nil
        for id in Array(uploadWaiters.keys) { finishWaiters(id, result: .failure(HealthSyncError.code("connection_changed"))) }
        cleanupPending = true
        let cleanupStore = store ?? (try? HealthDeviceStore(directory: directory))
        do { try cleanupStore?.prepareForCleanup() } catch { notice = "health.cleanup_failed" }
        var credentialsCleared = false
        do { try credentials.clear(); credentialsCleared = true } catch { notice = "health.cleanup_failed" }
        store = nil
        uploadingIDs.removeAll()
        retryAfter = nil
        if let attempt = connectionAttempt, attempt.id != preservingConnection {
            // Logout/supersession frees its bridge owner only after authority
            // and local credentials have been retired. The late task still has
            // its captured identity and can only revoke that identity.
            connectionAttempt = nil
            attempt.finish("failed")
        }
        let previous = cleanupTask
        cleanupsRunning += 1
        cleanupTask = Task { @MainActor in
            defer { self.cleanupsRunning -= 1 }
            Self.logger.info("Health cleanup waiting for previous cleanup")
            await previous?.value
            Self.logger.info("Health cleanup waiting for upload cancellation")
            await self.uploader.cancelAll()
            Self.logger.info("Health cleanup waiting for background delivery shutdown")
            let disabled = await self.reader.disableBackgroundDelivery()
            Self.logger.info("Health background delivery shutdown completed")
            guard self.epoch == stoppedEpoch else {
                if unregister, let old { await self.revoke(old) }
                return
            }
            if credentialsCleared && disabled {
                do {
                    // Explicit cleanup intent: an unreadable store is removed by
                    // directory, without decoding it.
                    if let cleanupStore { try cleanupStore.clear() }
                    else { try HealthDeviceStore.removeDirectory(self.directory) }
                    self.cleanupPending = false
                } catch { self.notice = "health.cleanup_failed" }
            } else { self.notice = "health.cleanup_failed" }
            self.resumeAuthorizedConnection()
            if unregister, let old { await self.revoke(old) }
        }
        return stoppedEpoch
    }

    @discardableResult
    private func stopLocal(unregister: Bool, expectedEpoch: UUID? = nil,
                           capturedIdentity: HealthDeviceIdentity? = nil,
                           preservingConnection: UUID? = nil) async -> UUID {
        let stopped = beginCleanup(unregister: unregister, expectedEpoch: expectedEpoch,
                                   capturedIdentity: capturedIdentity, preservingConnection: preservingConnection)
        await cleanupTask?.value
        return stopped
    }

    private static func httpStatus(_ error: Error) -> Int? {
        guard case .http(let status, _, _) = error as? HealthSyncError else { return nil }
        return status
    }

    private static func isAuthorizationFailure(_ error: Error) -> Bool {
        httpStatus(error) == 401 || ["device_unauthorized", "device_revoked", "instance_not_eligible"].contains((error as? HealthSyncError)?.code ?? "")
    }

    private func requireCurrent(_ token: UUID) throws {
        guard token == epoch, !Task.isCancelled else { throw HealthSyncError.code("connection_changed") }
    }

    private static func safeCode(_ error: Error) -> String {
        let code = (error as? HealthSyncError)?.code ?? HealthReadError.code(for: error)
        return ["protected_data_unavailable", "capability_unavailable", "user_declined", "contract_unsupported"].contains(code) ? code : "internal"
    }

    // MARK: Grant incarnation (device-channel.md, Health uploads)

    private func entryGrant(_ file: URL) -> String? {
        guard let data = try? Data(contentsOf: file),
              let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return body["grant_id"] as? String
    }

    /// Drops a queued recent upload locally: its waiters fail and any request
    /// it would have answered reads failed. None of it succeeds.
    private func discardUpload(_ id: String, store: HealthDeviceStore, error: Error) throws {
        try store.removeUpload(id) { Self.failDropped(id, in: &$0) }
        uploadingIDs.remove(id)
        finishWaiters(id, result: .failure(error))
    }

    /// A request answered by a dropped upload reads failed (`internal`, the
    /// receipt grammar's only code for it); each metric keeps the state it
    /// was read with.
    private static func failDropped(_ id: String, in state: inout HealthSyncState) {
        for key in state.completed.keys where state.completed[key]?.uploadID == id {
            state.completed[key]?.uploadID = nil
            state.completed[key]?.outcome = "failed"
            state.completed[key]?.error = "internal"
        }
    }

    /// One line, closed fields only, for an upload the instance refused as a
    /// payload: its status, the instance's code (`other` outside the closed
    /// set) and how many metrics it carried. No value, URL or identifier.
    private static func logRejection(_ error: Error, file: URL) {
        guard case .http(let status, let code, _) = error as? HealthSyncError,
              status == 422 || ["invalid_payload", "incomplete_window"].contains(code) else { return }
        let known = ["invalid_payload", "incomplete_window", "unsupported_metric"].contains(code) ? code : "other"
        let body = (try? Data(contentsOf: file)).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        let metrics = ((body?["window"] as? [String: Any])?["metrics"] ?? body?["metrics"]) as? [String]
        logger.error("Health upload rejected: status=\(status, privacy: .public) code=\(known, privacy: .public) metrics=\(metrics?.count ?? 0, privacy: .public)")
    }

    /// Entries stamped with a grant other than the current one (or stamped
    /// while none is current) can never write; drop them before sending.
    /// A grant change checks the whole queue once; a drain checks only the
    /// heads, since entries are sent in order.
    private func dropForeignGrantUploads(headsOnly: Bool = false) {
        guard grantKnown, let store else { return }
        let retired = HealthSyncError.code("grant_retired")
        // Includes the connect's foreground entry: its late ACK then finds no
        // queued entry and clears nothing, and its result already reads failed.
        func foreign(_ id: String) -> Bool {
            // An unstamped legacy entry waits for `reconcileAfterAdoption()`.
            guard let grant = entryGrant(store.file(id)) else { return false }
            return grant != currentGrantID
        }
        if headsOnly {
            // Drop foreign heads until the head may be sent or the queue is empty.
            while let id = store.state.uploads.first, foreign(id) {
                guard (try? discardUpload(id, store: store, error: retired)) != nil else { break }
            }
        } else {
            for id in store.state.uploads where foreign(id) { try? discardUpload(id, store: store, error: retired) }
        }
        if let id = store.state.history?.uploads.first, let grant = entryGrant(store.file(id)), grant != currentGrantID {
            uploadingIDs.remove(id)
            try? store.removeHistoryUploads()
        }
    }

    /// After verified, durable adoption (device-channel.md, switch §5): the
    /// released App may have dropped its outbox head on 426. Discard the whole
    /// legacy outbox and fail its waiters (nothing succeeds by migration), then
    /// queue one freshly read recent window on a sequence above this App's own
    /// last one. History resumes from the frontier the manifest reported. Call
    /// after the adoption write, `suspended = false`, and storing the
    /// manifest reply's grant and history. Local only; throws only if the
    /// store cannot be written.
    func reconcileAfterAdoption() throws {
        try discardLegacyOutbox()
        startFreshRecentWindow()
    }

    /// The legacy outbox discarded (recent and history), its waiters
    /// failed. Idempotent; starts nothing.
    func discardLegacyOutbox() throws {
        guard let store else { throw HealthSyncError.code("not_connected") }
        let adopted = HealthSyncError.code("connection_changed")
        for id in store.state.uploads { try discardUpload(id, store: store, error: adopted) }
        for id in store.state.history?.uploads ?? [] { uploadingIDs.remove(id) }
        try store.removeHistoryUploads()
    }

    /// The one fresh recent window after adoption.
    func startFreshRecentWindow() {
        let token = epoch
        Task { @MainActor [weak self] in
            guard let self, self.epoch == token else { return }
            do {
                _ = try await self.synchronize(waitForUpload: false)
                if self.epoch == token { self.requestConvergence() }
            } catch {
                guard self.epoch == token else { return }
                await self.handle(error, expectedEpoch: token)
                if !Self.isTerminal(error) { self.scheduleRetry(token) }
            }
        }
    }

    // MARK: Recent first, then history (health-data.md #4510 §4)

    /// The connect's first upload. With the instance's history offer: the
    /// recent window alone, sent on the foreground connection when it is next
    /// in order, returning once its ACK is processed so the caller can submit
    /// the connect result at once. Without it: the shipped enqueue for the
    /// background session. Throws HealthSyncError unchanged; checks the epoch
    /// across every await.
    func startRecentFirstSync(requestID: String) async throws {
        let token = epoch
        guard historyAdvertisement != nil else {
            // An instance without history gets the shipped background upload.
            _ = try await synchronize(requestID: requestID, waitForUpload: false)
            return
        }
        defer { foregroundUpload = nil }
        _ = try await synchronize(requestID: requestID, waitForUpload: false, reserveForeground: true)
        try requireCurrent(token)
        guard let store, let id = store.state.completed[requestID]?.uploadID else { return }
        guard foregroundUpload == id, store.state.uploads.first == id, !uploadingIDs.contains(id), let identity else {
            foregroundUpload = nil
            // Something older is queued ahead: keep the order and wait for it.
            try await drainUploads()
            try await waitForUpload(id)
            return
        }
        let body = try JSONSerialization.jsonObject(with: Data(contentsOf: store.file(id))) as? [String: Any] ?? [:]
        uploadingIDs.insert(id)
        let response: [String: Any]
        do {
            response = try await client.request(origin: identity.origin, credential: identity.credential,
                method: "PUT", path: "/api/mobile/device/v1/health/days", body: body)
        } catch {
            foregroundUpload = nil
            do { try requireCurrent(token) } catch { uploadingIDs.remove(id); throw error }
            let code = (error as? HealthSyncError)?.code
            if Self.isTerminal(error) || code == "stale_seq" {
                // Still marked in flight: the completion decides.
                uploadCompleted(id: id, result: .failure(error))
                throw error
            }
            uploadingIDs.remove(id)
            // A transient failure hands the queued file to the background
            // session, after the error policy has recorded any Retry-After.
            await handle(error, expectedEpoch: token)
            try requireCurrent(token)
            try await drainUploads()
            try await waitForUpload(id)
            return
        }
        try requireCurrent(token)
        guard self.store?.state.uploads.first == id else { return }
        uploadCompleted(id: id, result: .success(response))
        guard self.store?.state.uploads.contains(id) == false else { throw HealthSyncError.code("invalid_ack") }
    }

    /// Reads the instance's `health_history` offer from a manifest reply.
    /// Without it, nothing extended is sent or replayed: queued recent files
    /// lose their `stream` key and queued history slices are dropped.
    private func applyHistoryAdvertisement(_ response: [String: Any], seedsFrontier: Bool = false) throws {
        guard let store else { return }
        // Only over the device link: a page-driven (legacy) device ignores an
        // instance's offer exactly as before, whatever instance it is (a
        // 3.2.10-era instance offers history in its pairing reply, and the
        // connect sheet for that path promises only the 30-day window).
        let offer = historyEnabled && store.state.channelLink != nil ? response["health_history"] as? [String: Any] : nil
        let from = offer?["from"] as? String
        guard let offer, (offer["version"] as? NSNumber)?.intValue == 1,
              let accepted = offer["accepted_seq"] as? NSNumber, CFGetTypeID(accepted) != CFBooleanGetTypeID(),
              accepted.int64Value >= 0, let complete = offer["complete"] as? Bool,
              offer["from"] is NSNull || from.flatMap({ HealthHistory.day($0, calendar: HealthHistory.calendar()) }) != nil else {
            historyAdvertisement = nil
            if store.state.history?.uploads.isEmpty == false { try store.removeHistoryUploads() }
            for id in store.state.uploads where Self.isExtended(store.file(id)) {
                guard var body = try JSONSerialization.jsonObject(with: Data(contentsOf: store.file(id))) as? [String: Any] else { continue }
                body.removeValue(forKey: "stream")
                try JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])
                    .write(to: store.file(id), options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
            }
            return
        }
        historyAdvertisement = offer
        let scope = confirmedMetrics
        if store.state.history.map({ $0.metrics != scope }) ?? false { try store.removeHistoryUploads() }
        try store.update {
            // Any change of scope retires the instance's cursor; start over with it.
            var history = $0.history.flatMap { $0.metrics == scope ? $0 : nil } ?? HealthHistoryState(metrics: scope)
            history.from = from
            history.complete = complete
            history.acceptedSeq = accepted.int64Value
            history.sequence = max(history.sequence, accepted.int64Value)
            $0.history = history
        }
        // An unseeded frontier waits for a full recent upload marked `recent`.
        // In the background nothing else asks for one: observer syncs queued
        // before this reply went out unmarked, and there is no activation
        // refresh. Ask once per wake; a foreground resume's refresh does it.
        guard seedsFrontier, !foreground, from == nil, seedWake != wakeID else { return }
        seedWake = wakeID
        let token = epoch
        Task { @MainActor [weak self] in
            guard let self, self.epoch == token, self.identity != nil else { return }
            do {
                _ = try await self.synchronize(waitForUpload: false)
                if self.epoch == token { self.requestConvergence() }
            } catch {
                guard self.epoch == token else { return }
                await self.handle(error, expectedEpoch: token)
                if !Self.isTerminal(error) { self.scheduleRetry(token) }
            }
        }
    }

    private func historyUploadCompleted(id: String, result: Result<[String: Any], Error>, store: HealthDeviceStore) {
        let token = epoch
        do {
            let response = try result.get()
            let data = try JSONSerialization.jsonObject(with: Data(contentsOf: store.file(id))) as? [String: Any]
            guard let accepted = response["accepted_seq"] as? NSNumber, CFGetTypeID(accepted) != CFBooleanGetTypeID(),
                  let sent = data?["device_seq"] as? NSNumber, accepted == sent,
                  data?["grant_id"] as? String == response["grant_id"] as? String,
                  let progress = response["history"] as? [String: Any],
                  let from = progress["from"] as? String, HealthHistory.day(from, calendar: HealthHistory.calendar()) != nil,
                  let complete = progress["complete"] as? Bool else { throw HealthSyncError.code("invalid_ack") }
            uploadingIDs.remove(id)
            try store.removeHistoryUploads {
                $0.from = from
                $0.complete = complete
                $0.acceptedSeq = max($0.acceptedSeq, accepted.int64Value)
                $0.failedWakes = [:]
                $0.failedThrough = nil
                $0.countedWake = nil
                $0.countedWakes = [:]
            }
            if self.store == nil { self.store = store }
            if epoch == token { requestConvergence() }
        } catch {
            // Decided now, before this completion returns, as a recent
            // upload's failure is (`uploadCompleted`).
            defer { uploadingIDs.remove(id) }
            guard (try? requireAccount()) != nil else { return }
            let stamp = entryGrant(store.file(id))
            let code = (error as? HealthSyncError)?.code
            if Self.httpStatus(error) == 426 {
                applyErrorPolicy(error, expectedEpoch: token)
                return
            }
            if Self.isTerminal(error) || code == "invalid_ack" {
                // A conflict, a stale sequence or a changed scope: resume
                // from the instance's progress, never a guessed window.
                // A refused slice is read again in the next wake, not this one.
                Self.logRejection(error, file: store.file(id))
                if Self.httpStatus(error) == 422, code != "unsupported_metric" { historyRejectedWake = wakeID }
                try? self.store?.removeHistoryUploads()
                markManifestDue()
                if code == "grant_retired" { noteGrantRetired(stamp: stamp) }
                if !["stale_seq", "history_conflict", "unsupported_metric", "invalid_ack", "grant_retired"].contains(code ?? "") {
                    applyErrorPolicy(error, expectedEpoch: token)
                }
                if epoch == token { requestConvergence() }
            } else {
                applyErrorPolicy(error, expectedEpoch: token)
                scheduleRetry(token)
            }
        }
    }

    /// Reads and queues the next earlier slice when the instance offers
    /// history, its frontier is seeded and incomplete, nothing else is queued
    /// or reading, and protected data is available. A locked store never
    /// counts toward a metric's failed wakes.
    private func startHistorySlice() {
        // On the device link: not before the link can take it, nor before a
        // manifest asked for (after a history conflict) brought the frontier.
        guard channelAllowsWork, !channelFrontierDue, store?.state.channelFreshWindowOwed != true else { return }
        guard historyTask == nil, syncTask == nil, historyAdvertisement != nil,
              let store, !store.state.suspended, store.state.uploads.isEmpty,
              let history = store.state.history, history.uploads.isEmpty, !history.complete,
              let fromName = history.from, history.metrics == confirmedMetrics,
              !grantIsRetired,
              // A metric that failed in this wake is tried again in the next one.
              history.countedWake != wakeID || history.failedWakes.isEmpty,
              historyRejectedWake != wakeID,
              authorizedIdentity != nil, protectedDataAvailable() else { return }
        let token = epoch
        let wake = wakeID
        let step = UUID()
        historyStep = step
        historyTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer { if self.historyStep == step { self.historyTask = nil } }
            let calendar = HealthHistory.calendar()
            guard let from = HealthHistory.day(fromName, calendar: calendar) else { return }
            let metrics = history.metrics
            // Checked again where the walk starts, and never without a grant
            // on the device link.
            guard self.channelAllowsWork, !self.channelFrontierDue,
                  self.currentGrantID != nil || !self.isOnLink else { return }
            let grant = self.currentGrantID
            func stamped(_ body: [String: Any]) -> [String: Any] {
                var body = body
                if let grant { body["grant_id"] = grant }
                return body
            }
            let through = HealthHistory.name(calendar.date(byAdding: .day, value: -1, to: from)!, calendar: calendar)
            /// Counts this wake against each failing metric for the window
            /// ending on `through`; true once every failing metric reached the
            /// limit, so the slice may go out with their failures.
            func reachedLimit(_ failing: Set<String>) throws -> Bool {
                guard !failing.isEmpty else { return true }
                var counted = store.state.history ?? history
                if counted.failedThrough != through {
                    counted.failedThrough = through
                    counted.failedWakes = [:]
                    counted.countedWakes = [:]
                }
                for metric in failing where counted.countedWakes[metric] != wake {
                    counted.countedWakes[metric] = wake
                    counted.failedWakes[metric, default: 0] += 1
                }
                counted.countedWake = wake
                try store.update { $0.history = counted }
                return failing.allSatisfy { counted.failedWakes[$0, default: 0] >= HealthHistory.failedWakeLimit }
            }
            do {
                // Configure in the same turn as each read: expand() may set the
                // reader to another set while this task waits.
                defer { self.reader.configure(metrics: self.confirmedMetrics) }
                self.reader.configure(metrics: metrics)
                guard self.linkAuthorizes(grant: grant) else { return }
                let discovery = try await self.reader.oldestSampleDay(now: self.now())
                try self.requireCurrent(token)
                // A type whose discovery fails is retried in later wakes like a
                // failing read; at the limit the walk goes on without it, and
                // its slice read fails and is sent as a failure the same way.
                let undiscovered = Set(discovery.failures.keys).intersection(metrics)
                guard try reachedLimit(undiscovered) else { return }
                let oldest = discovery.day
                var limit = HealthHistory.sliceDays
                while true {
                    var slice = HealthHistory.next(from: from, oldest: oldest, sent: history.acceptedSeq > 0,
                                                   limit: limit, calendar: calendar)
                    // An undiscovered type leaves the lower bound unknown: walk
                    // what the readable types reach, but never claim complete.
                    // With nothing readable left below the frontier, wait for
                    // discovery to recover rather than end the walk.
                    if !undiscovered.isEmpty {
                        switch slice {
                        case .completionOnly: return
                        case .window(let through, let days, let complete):
                            if complete, oldest.map({ $0 > through }) ?? true { return }
                            slice = .window(through: through, days: days, complete: false)
                        }
                    }
                    guard case .window(let through, let days, let complete) = slice else {
                        guard self.currentGrantID == grant, !self.grantIsRetired else { return }
                        _ = try store.enqueueHistory { stamped(HealthHistory.completionPayload(metrics: metrics, sequence: $0)) }
                        break
                    }
                    self.reader.configure(metrics: metrics)
                    // Each read only under the authority it was frozen with.
                    guard self.linkAuthorizes(grant: grant) else { return }
                    let window = try await self.reader.query(days: days, through: through, now: self.now())
                        .selecting(metrics)
                    try self.requireCurrent(token)
                    guard self.store === store, store.state.history?.from == fromName,
                          store.state.history?.metrics == metrics,
                          Set(window.metricStates.keys) == Set(metrics) else { return }
                    let failures = window.failures.filter { metrics.contains($0["metric"] as? String ?? "") }
                    let failing = Set(failures.compactMap { $0["metric"] as? String })
                    let codes = Set(failures.compactMap { $0["code"] as? String })
                    if codes.contains("protected_data_unavailable") || codes.contains("capability_unavailable") { return }
                    guard try reachedLimit(failing) else { return }
                    let size = try JSONSerialization.data(
                        withJSONObject: HealthHistory.payload(window, sequence: Int64.max, complete: complete)).count
                    if size > 250 * 1024, days > 1 {
                        limit = max(1, days / 2)
                        continue
                    }
                    guard self.currentGrantID == grant, !self.grantIsRetired else { return }
                    _ = try store.enqueueHistory { stamped(HealthHistory.payload(window, sequence: $0, complete: complete)) }
                    break
                }
            } catch {
                // A local read or write failure leaves the frontier where it
                // is; the next wake tries again. It never reaches the error
                // policy, which would treat a local `invalid_payload` as the
                // instance refusing the upload.
                return
            }
            guard self.epoch == token else { return }
            self.historyTask = nil
            do { try await self.drainUploads() }
            catch {
                guard self.epoch == token else { return }
                await self.handle(error, expectedEpoch: token)
                if !Self.isTerminal(error) { self.scheduleRetry(token) }
            }
        }
    }

    // MARK: On the device link (#4510 D7)

    /// Health's device has been adopted by a device link: its traffic goes
    /// over that link, never to the legacy paths.
    var isOnLink: Bool { store?.state.channelLink != nil }

    /// Asks the device link for its manifest now and returns once its reply
    /// (grant, history frontier) has been delivered here.
    /// True only when this very request's reply was accepted and delivered.
    var onChannelManifestDue: (() async -> Bool)?
    /// A channel manifest was asked for and has not yet brought its reply:
    /// history waits for the frontier it carries.
    private var channelFrontierDue = false

    /// Whether Health may read or send now: always off the link; on it, only
    /// with a grant and the adoption's reconciliation done.
    private var channelAllowsWork: Bool {
        guard let state = store?.state, state.channelLink != nil else { return true }
        // A grant with no scope approved under it (a link-only device whose
        // consent's reply was lost) reads nothing until its next approval.
        return !channelHeld && state.channelGrant != nil && state.channelReconcilePending != true
            && state.confirmedMetrics?.isEmpty != true
    }

    /// The one authority for Health's data on the device link, checked at
    /// every read and every send: true off the link; on it, only for the
    /// exact current grant, not retired, with nothing held, owed or
    /// suspended. `grant` is the grant the work was frozen under.
    func linkAuthorizes(grant: String?) -> Bool {
        guard let state = store?.state, state.channelLink != nil else { return true }
        guard let grant else { return false }
        return channelAllowsWork && !state.suspended && grant == currentGrantID && !grantIsRetired
    }

    /// A manifest reply that could not be recorded: nothing is read or sent
    /// until one is (held in memory, so it never runs on the old grant).
    private var channelHeld = false

    /// The link (`deviceID#linkEpoch`) Health accepted, for the App's transport.
    var adoptedLink: String? { store?.state.channelLink }

    /// Devices whose legacy authority a link took over: never revoked on the
    /// legacy paths.
    private var linkAdoptedDeviceIDs: Set<String> = []

    /// The legacy bearer a new link to `instanceID` adopts: this account's
    /// committed device there, readable, bound to this App's data store, with
    /// nothing to clean up and not already on a link. A suspended device
    /// (the instance answered 426 to its legacy paths) is adopted too.
    func adoptionBearer(accountID: String, instanceID: String, origin: String) -> String? {
        guard !cleanupPending, !startupBindingUntrusted,
              let store = store ?? (try? HealthDeviceStore(directory: directory)),
              !store.state.cleanupPending, store.state.channelLink == nil,
              let saved = (try? credentials.load()) ?? nil,
              !saved.isLinkOnly, saved.accountID == accountID, saved.instanceID == instanceID, saved.origin == origin,
              currentAccountID == accountID, store.state.committedDeviceID == saved.deviceID, bindingMatches(saved)
        else {
            return nil
        }
        return saved.credential
    }

    /// The App's link transport for this device's uploads (#4510 D7).
    var linkTransport: HealthLinkProvider? {
        get { (client as? HealthDeviceClient)?.link }
        set {
            (client as? HealthDeviceClient)?.link = newValue
            (uploader as? HealthBackgroundUploader)?.link = newValue
        }
    }

    /// The App's handling of an instance's typed refusal of a link
    /// credential a background upload carried.
    var onLinkRefused: (@MainActor (_ bearer: String, _ updateRequired: Bool) -> Void)? {
        get { (uploader as? HealthBackgroundUploader)?.onLinkRefused }
        set { (uploader as? HealthBackgroundUploader)?.onLinkRefused = newValue }
    }

    /// The committed device on a link, for the App's transport: its account,
    /// instance and the origin and legacy credential its uploads carry.
    var linkedDevice: HealthDeviceIdentity? { isOnLink ? identity : nil }

    /// What a new link to `instanceID` takes over from Health: its legacy
    /// bearer for adoption; nothing for an instance Health is not paired
    /// with or whose device a link already adopted (the next link carries no
    /// legacy authority); and a block for a paired device that cannot be
    /// adopted now, since a link made without it would make adoption
    /// impossible.
    func linkAdoption(accountID: String, instanceID: String, origin: String) -> DeviceLinkAdoption {
        let saved: HealthDeviceIdentity?
        do { saved = try credentials.load() } catch { return .blocked }
        guard let saved, !saved.isLinkOnly, saved.accountID == accountID, saved.instanceID == instanceID else { return .none }
        if let store = store ?? (try? HealthDeviceStore(directory: directory)), store.state.channelLink != nil {
            return .none
        }
        // Only to the origin it was paired at: a device whose instance moved
        // is not adopted elsewhere (the move ends it here).
        return adoptionBearer(accountID: accountID, instanceID: instanceID, origin: origin).map { .bearer($0) } ?? .blocked
    }

    /// An accepted manifest reply on the link of Health's instance (`link`
    /// is its `deviceID#linkEpoch`). The first one adopts the device: the
    /// adoption is written durably with `suspended` cleared, then the grant
    /// it names is assigned, its history offer applied and the legacy outbox
    /// reconciled (in that order). Later ones refresh the grant and offer.
    @discardableResult
    func channelManifest(
        accountID: String, instanceID: String, origin: String, link: String, grantID: String?, history: [String: Any]?
    ) async -> Bool {
        guard !cleanupPending, !startupBindingUntrusted, currentAccountID == accountID,
              let store = store ?? (try? HealthDeviceStore(directory: directory)),
              !store.state.cleanupPending, let saved = (try? credentials.load()) ?? nil,
              saved.accountID == accountID, saved.instanceID == instanceID, saved.origin == origin,
              store.state.committedDeviceID == saved.deviceID, bindingMatches(saved)
        else {
            return false
        }
        self.store = store
        let offer: [String: Any] = ["health_history": history ?? NSNull()]
        // A link adopts the device only with the grant the adoption gives it
        // (the candidate-authenticated manifest names it); a link made
        // without the legacy bearer names none and adopts nothing.
        guard store.state.channelLink != nil || grantID != nil else { return false }
        guard store.state.channelLink == nil else {
            // An adoption's reconciliation still owed comes before anything.
            guard finishAdoption(store) else { return false }
            let hadGrant = store.state.channelGrant != nil
            // Written first; nothing changes if it cannot be.
            if store.state.channelLink != link || store.state.channelGrant != grantID {
                do {
                    try store.update {
                        $0.channelLink = link
                        $0.channelGrant = grantID
                    }
                } catch {
                    // Not recorded: hold everything until a reply is.
                    channelHeld = true
                    reader.stopObserving()
                    stopForegroundWork()
                    return false
                }
            }
            let wasHeld = channelHeld
            channelHeld = false
            currentGrantID = grantID
            guard grantID != nil else {
                // On the link with no grant (it was retired, or this is a new
                // link not yet consented): nothing is read or sent until one is
                // named. The pairing stays.
                reader.stopObserving()
                stopForegroundWork()
                return true
            }
            do { try applyHistoryAdvertisement(offer, seedsFrontier: true) } catch { return false }
            // Any accepted reply carries the current frontier.
            channelFrontierDue = false
            // A confirmed link: what waited for it goes now; a grant named
            // again after none brings the readers back.
            // Restored after this reply returns: this call may come from inside
            // the convergence pass that asked for the manifest, which resume
            // would otherwise wait on.
            if identity == nil || authorizationPaused || !hadGrant || wasHeld { resumeAfterReply() }
            else { requestConvergence() }
            return true
        }
        // No grant is set unless the adoption is durable, with the outbox
        // reconciliation it owes recorded in the same write.
        do {
            try store.update {
                $0.channelLink = link
                $0.channelGrant = grantID
                $0.channelReconcilePending = true
                $0.channelFreshWindowOwed = true
                $0.suspended = false
            }
        } catch {
            return false
        }
        // Legacy work under way (a held claim, a late 426) acts on nothing
        // from here.
        epoch = UUID()
        stopForegroundWork()
        historyTask?.cancel()
        historyTask = nil
        currentGrantID = grantID
        // The adoption stays recorded whatever follows; what did not apply
        // is retried (history waits for a frontier, the reconciliation is owed)
        // and the reply is not acknowledged.
        var applied = true
        do { try applyHistoryAdvertisement(offer, seedsFrontier: false) } catch {
            channelFrontierDue = true
            applied = false
        }
        if !finishAdoption(store) { applied = false }
        resumeAfterReply()
        return applied
    }

    /// Health's work taken up again once the reply being delivered returns.
    private func resumeAfterReply() {
        let token = epoch
        Task { @MainActor [weak self] in
            guard let self, self.epoch == token else { return }
            await self.resume(foreground: self.foreground)
        }
    }

    /// One owed fresh window at a time.
    private var freshWindowRunning = false

    /// The post-adoption recent window: owed (durably) until it is queued.
    private func startOwedFreshWindow(_ store: HealthDeviceStore) {
        guard !freshWindowRunning else { return }
        freshWindowRunning = true
        let token = epoch
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.freshWindowRunning = false }
            guard self.epoch == token else { return }
            do {
                // Its enqueue pays the debt in the same write.
                _ = try await self.synchronize(waitForUpload: false)
                if self.epoch == token { self.requestConvergence() }
            } catch {
                guard self.epoch == token else { return }
                await self.handle(error, expectedEpoch: token)
                if !Self.isTerminal(error) { self.scheduleRetry(token) }
            }
        }
    }

    /// The legacy outbox discarded once after adoption; retried at launch
    /// until it is, and nothing is sent before.
    @discardableResult
    private func finishAdoption(_ store: HealthDeviceStore) -> Bool {
        if store.state.channelReconcilePending == true {
            do {
                try discardLegacyOutbox()
                try store.update { $0.channelReconcilePending = nil }
            } catch {
                return false
            }
        }
        // The fresh recent window after adoption stays owed until it is
        // queued; history waits for it.
        if store.state.channelFreshWindowOwed == true { startOwedFreshWindow(store) }
        return true
    }

    // MARK: Health requests on the device link (#4510 D7, part b)

    /// The status-only receipt of a failed request.
    static func failedReceipt(_ metrics: [String], code: String) -> [String: Any] {
        ["outcome": "failed", "result": ["metrics": Dictionary(uniqueKeysWithValues: metrics.map { ($0, code) })],
         "error": ["code": code]]
    }

    /// A phone error the receipt grammar knows.
    private static func phoneCode(_ error: Error) -> String {
        let code = safeCode(error)
        return code == "contract_unsupported" ? "internal" : code
    }

    private static func receipt(from result: HealthPendingResult) -> [String: Any] {
        var body: [String: Any] = ["outcome": result.outcome, "result": ["metrics": result.states]]
        if let error = result.error { body["error"] = ["code": error] }
        return body
    }

    /// One read of Health's device: its store and its identity. Throws when
    /// either cannot be read, so an inconclusive read is never taken for an
    /// absent device.
    private func deviceSnapshot() throws -> (store: HealthDeviceStore, saved: HealthDeviceIdentity?) {
        (try store ?? HealthDeviceStore(directory: directory), try credentials.load())
    }

    /// Health's device on this request's link in `snapshot`: the store and the
    /// identity (this account's, this instance's, this origin's, bound to this
    /// App's data store). nil when there is none.
    private func linkedDevice(
        for request: HealthLinkRequest, in snapshot: (store: HealthDeviceStore, saved: HealthDeviceIdentity?)
    ) -> (store: HealthDeviceStore, saved: HealthDeviceIdentity)? {
        guard !snapshot.store.state.cleanupPending, snapshot.store.state.channelLink == request.link,
              let saved = snapshot.saved, saved.accountID == request.accountID,
              saved.instanceID == request.instanceID, saved.origin == request.origin,
              snapshot.store.state.committedDeviceID == saved.deviceID, bindingMatches(saved)
        else {
            return nil
        }
        return (snapshot.store, saved)
    }

    /// The request's recent window queued, sent and acknowledged, or not yet.
    /// Re-entrant: a request this phone already worked on answers from its
    /// record (a relaunch, the lease claimed again). Success needs the ACK of
    /// the requested recent window for this grant, so a receipt is only ever
    /// built from an entry whose upload is no longer queued.
    private func finishOnLink(_ request: HealthLinkRequest, token: UUID) async -> HealthLinkOutcome {
        guard let store, epoch == token else { return .leave }
        do {
            if var previous = store.state.completed[request.id] {
                previous.claimToken = request.leaseToken
                previous.acknowledged = false
                try store.update { $0.completed[request.id] = previous }
                if !previous.ready { _ = try await synchronize(requestID: request.id) }
                try requireCurrent(token)
                try await drainUploads()
                if let uploadID = store.state.completed[request.id]?.uploadID { try await waitForUpload(uploadID) }
            }
        } catch {
            guard epoch == token else { return .leave }
            await handle(error, expectedEpoch: token)
            failReservation(request, store: store, error: error)
        }
        guard epoch == token, let result = store.state.completed[request.id], result.ready, result.uploadID == nil
        else {
            return .leave
        }
        return .receipt(Self.receipt(from: result))
    }

    /// A request that could not even queue its window reads failed, once.
    private func failReservation(_ request: HealthLinkRequest, store: HealthDeviceStore, error: Error) {
        guard let result = store.state.completed[request.id], !result.ready, result.uploadID == nil else { return }
        let code = Self.phoneCode(error)
        try? store.update {
            $0.completed[request.id] = HealthPendingResult(
                id: request.id, claimToken: request.leaseToken, outcome: "failed",
                states: Dictionary(uniqueKeysWithValues: request.metrics.map { ($0, code) }), error: code,
                uploadID: nil, ready: true
            )
        }
    }

    /// The receipt reached the request loop, which keeps it until its
    /// instance has it.
    func receiptKept(requestID: String) {
        try? store?.update { $0.completed[requestID]?.acknowledged = true }
    }

    private func reservation(_ request: HealthLinkRequest) -> HealthPendingResult {
        HealthPendingResult(
            id: request.id, claimToken: request.leaseToken, outcome: "failed",
            states: Dictionary(uniqueKeysWithValues: request.metrics.map { ($0, "internal") }), error: "internal",
            uploadID: nil
        )
    }

    /// `health.refresh` on the link: a fresh recent window of the requested
    /// metrics (within the active grant), receipted once it is acknowledged.
    func refreshOnLink(_ request: HealthLinkRequest) async -> HealthLinkOutcome {
        guard request.operation == .healthRefresh, connecting == nil, !cleanupPending, !startupBindingUntrusted,
              currentAccountID == request.accountID, let store, store.state.channelLink == request.link,
              let identity = authorizedIdentity, identity.deviceID == store.state.committedDeviceID,
              let grant = currentGrantID, linkAuthorizes(grant: grant),
              Set(request.metrics).isSubset(of: Set(confirmedMetrics))
        else {
            return .leave
        }
        let token = epoch
        if store.state.completed[request.id] == nil {
            do { try store.update { $0.completed[request.id] = reservation(request) } } catch { return .leave }
            do { _ = try await synchronize(requestID: request.id) } catch {
                guard epoch == token else { return .leave }
                await handle(error, expectedEpoch: token)
                failReservation(request, store: store, error: error)
            }
        }
        return await finishOnLink(request, token: token)
    }

    /// `health.connect` on the link. In order: the sheet (its `display_id`
    /// frozen), the system's Health authorization for the request, the
    /// page's signed approval for exactly that frozen decision, the consent
    /// journaled, the consent over the link, then (with its grant) the recent
    /// window. Nothing is approved until the instance consumed the approval; a
    /// refusal or an overtaken decision leaves no device behind that this call
    /// made, and a device that was already there is never replaced before the
    /// grant for the new one is in hand. A reply that is lost is recovered by
    /// claiming the request again: no manifest ever takes up a scope.
    func connectOnLink(_ request: HealthLinkRequest, hooks: HealthLinkHooks) async -> HealthLinkOutcome {
        guard request.operation == .healthConnect, let displayID = request.displayID,
              connecting == nil, connectionAttempt == nil, consent == nil, !cleanupPending, !startupBindingUntrusted,
              let binding = websiteDataStoreIDProvider?(), let target = targetProvider?(),
              currentAccountID == target.accountID, target.accountID == request.accountID,
              target.instanceID == request.instanceID, target.origin == request.origin,
              request.expiresAt > now()
        else {
            return .leave
        }
        // What is here, read once: an unreadable device decides nothing. A
        // legacy device of this very instance that no link adopted is
        // adoption's to settle first: no sheet, nothing replaces it here.
        guard let early = try? deviceSnapshot() else { return .leave }
        if let saved = early.saved, saved.accountID == request.accountID, saved.instanceID == request.instanceID,
           early.store.state.channelLink == nil {
            return .leave
        }
        // A request this phone already carried out answers from its record.
        if let kept = linkedDevice(for: request, in: early), kept.store.state.completed[request.id] != nil,
           kept.store.state.channelGrant != nil {
            return await resumeOnLink(request, device: kept)
        }
        let attempt = UUID()
        connecting = attempt
        linkConnectingID = attempt
        defer {
            if linkConnectingID == attempt { linkConnectingID = nil }
            if connecting == attempt { connecting = nil }
            resumeAuthorizedConnection()
        }
        var token = epoch
        func current() -> Bool {
            epoch == token && targetProvider?() == target && currentAccountID == target.accountID
        }
        // The failure the person is told about, after they allowed.
        // Outcomes that leave an open request on an open link with enough
        // lifetime left for the loop's hold-back, any instance retry floor,
        // and a new page approval say so; final outcomes keep the shared string.
        func failed(willAskAgain: Bool, at moment: Date? = nil) {
            let now = moment ?? self.now()
            let cutoff = DeviceRequestLoop.healthReturnCutoff(now: now, retryFloor: hooks.retryFloor())
            let canReturn = willAskAgain && hooks.isOpen() && !cleanupPending && request.expiresAt > cutoff
            notice = canReturn ? "health.connection_failed_will_ask_again" : "health.connection_failed"
        }
        // 1. The sheet. The decision it shows is the one the approval is for.
        // It withdraws itself when the request ends (its deadline), or at
        // the person's answer or an overtaken decision.
        // When the user just accepted this exact request from the Account
        // page's `HealthConsentView` and there is no replaced-phone warning to
        // disclose, that sheet's own yes stands as the yes.
        let safeReplaces = HealthConsentRequest.safeReplacesName(request.replacesName)
        let preApproved = accountPreApprovedRequestID == request.id && safeReplaces == nil
        if accountPreApprovedRequestID == request.id {
            accountPreApprovedRequestID = nil
        }
        let sheet = HealthConsentRequest(
            target: target, metrics: request.metrics, displayID: displayID,
            replacesName: safeReplaces,
            offersHistory: historyEnabled
        )
        if preApproved {
            hooks.presented()
        } else {
            var withdrawn = false
            let timer = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(max(0, request.expiresAt.timeIntervalSince(self?.now() ?? Date()))))
                // Still waiting for the answer: the sheet is up, or allowed and not
                // yet dismissed.
                guard !Task.isCancelled, let self,
                      self.consent?.id == sheet.id || self.approvedConsentID == sheet.id else { return }
                withdrawn = true
                self.answerConsent(false)
            }
            // A sheet that was set but never put on screen (something else is
            // presented over the root) is withdrawn after a short while, so it
            // cannot hold every decision until the request's deadline.
            var shown = false
            let appearance = Task { @MainActor [weak self] in
                guard let timeout = self?.sheetAppearanceTimeout else { return }
                try? await Task.sleep(for: timeout)
                guard !Task.isCancelled, let self, !shown, self.consent?.id == sheet.id else { return }
                withdrawn = true
                self.answerConsent(false)
            }
            let approved = await withCheckedContinuation { (continuation: CheckedContinuation<Bool, Never>) in
                consentContinuation = continuation
                consentShown = {
                    shown = true
                    hooks.presented()
                }
                consent = sheet
            }
            appearance.cancel()
            timer.cancel()
            guard current(), !withdrawn else { return .leave }
            guard approved else {
                return .receipt(Self.failedReceipt(request.metrics, code: "user_declined"))
            }
        }
        let frozen = sheet.displayID ?? displayID
        // 2. The system's authorization (not evidence that reads were granted),
        // within the request's own time: a system sheet left unanswered
        // releases this connect when the request ends, and what the system
        // answers later is ignored.
        var deadline: Task<Void, Never>?
        let authorization: Result<Void, Error>? = await withCheckedContinuation { continuation in
            let first = FirstResult(continuation)
            Task { @MainActor [reader] in
                // Configured and asked in one turn: no other work can
                // reconfigure the shared reader in between.
                reader.configure(metrics: request.metrics)
                do {
                    try await reader.authorize()
                    first.finish(.success(()))
                } catch {
                    first.finish(.failure(error))
                }
            }
            deadline = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(max(0, request.expiresAt.timeIntervalSince(self?.now() ?? Date()))))
                first.finish(nil)
            }
        }
        deadline?.cancel()
        reader.configure(metrics: confirmedMetrics)
        guard current(), let authorization else { return .leave }
        if case .failure(let error) = authorization {
            failed(willAskAgain: false)
            return .receipt(Self.failedReceipt(request.metrics, code: Self.phoneCode(error)))
        }
        // 3. The page's signed approval of the frozen decision.
        guard let pageAnswer = await hooks.approval(frozen), current() else {
            if current() { failed(willAskAgain: true) }
            return .leave
        }
        let page: HealthPageApproval
        switch pageAnswer {
        case .approval(let value):
            page = value
        case .sourceChanged:
            // The decision shown was overtaken before any approval was issued:
            // nothing was approved, and the exact request is claimed again.
            return .claimAgain
        }
        let approvedAt = ContinuousClock.now
        let moment = now()
        guard page.expiresAt > moment, request.expiresAt > moment else {
            failed(willAskAgain: true, at: moment)
            return .leave
        }
        // 4. What is here, from one read of the store and one of the identity:
        // an unreadable one decides nothing. Health's device on this link is
        // kept. With no Health device at all, a link-only one is made now (the
        // store first, then the identity). A different device is left alone
        // until the grant for this one is in hand: nothing is replaced on a
        // consent that may be refused.
        let snapshot: (store: HealthDeviceStore, saved: HealthDeviceIdentity?)
        do { snapshot = try deviceSnapshot() } catch { return .leave }
        var created = false
        var replacing = false
        var device: (store: HealthDeviceStore, saved: HealthDeviceIdentity)?
        if let kept = linkedDevice(for: request, in: snapshot) {
            device = kept
            store = kept.store
        } else if snapshot.saved != nil || snapshot.store.state.committedDeviceID != nil {
            replacing = true
        } else {
            do {
                device = try makeLinkOnlyDevice(request, target: target, binding: binding, confirmed: [], grant: nil)
                created = true
            } catch {
                failed(willAskAgain: true)
                return .leave
            }
        }
        let priorGrant = device?.store.state.channelGrant
        // The consent's reply is applied only if this approval still owns the
        // device: the same epoch, the claim's own link and account, and the
        // device's link and grant as they were when it was journaled.
        func ownsConsent() -> Bool {
            guard current(), hooks.isOpen() else { return false }
            guard let device else { return true }
            return store === device.store && device.store.state.channelLink == request.link
                && device.store.state.channelGrant == priorGrant
        }
        // What this call made is undone when the instance refuses it; false
        // when that could not be completed (nothing is then claimed again).
        func undo() async -> Bool {
            HealthConsentJournal.clear(in: directory)
            guard created else { return true }
            await stopLocal(unregister: false, expectedEpoch: token)
            return !cleanupPending
        }
        // A send, the first included, is begun only with time left (before
        // the proof's end less the margin, the request's deadline and the
        // phone's own budget from the approval), the App in front and not
        // gone to the background since, and this task not cancelled.
        let backgroundedBefore = backgroundings
        func timeLeft() -> Duration {
            let moment = now()
            let proof = Duration.seconds(page.expiresAt.timeIntervalSince(moment) - consentRetry.proofMargin)
            let deadline = Duration.seconds(request.expiresAt.timeIntervalSince(moment))
            let native = approvedAt.advanced(by: consentRetry.budget - .seconds(consentRetry.proofMargin)) - ContinuousClock.now
            return min(proof, deadline, native)
        }
        func mayConsent() -> Bool {
            !Task.isCancelled && hooks.isInFront() && backgroundings == backgroundedBefore && timeLeft() > .zero
        }
        // 5. The consent journaled, then sent over the link while the proof,
        // the lease and the request are all still open.
        do {
            try HealthConsentJournal(
                requestID: request.id, metrics: request.metrics, link: request.link, priorGrant: priorGrant
            ).write(in: directory)
        } catch {
            _ = await undo()
            failed(willAskAgain: true)
            return .leave
        }
        // The same approval and body are sent again, by itself, only while
        // nothing definite has been answered and everything that allowed a
        // send still holds, checked right before each one and after each wait;
        // whatever stops it falls back to the handling of the last answer.
        var attempts = 0
        var ambiguous = false
        var answer = DeviceConsentOutcome.notSent
        while true {
            guard ownsConsent() else { return .leave }
            guard mayConsent() else {
                if attempts == 0 {
                    _ = await undo()
                    failed(willAskAgain: true)
                    return .leave
                }
                break
            }
            attempts += 1
            answer = await hooks.consent(page)
            // A send that got no answer may have been applied, whatever comes after.
            if answer == .unavailable { ambiguous = true }
            guard ownsConsent() else { return .leave }
            guard answer == .unavailable || answer == .notSentYet, attempts < consentRetry.maxAttempts else { break }
            var pause = consentRetry.wait(afterAttempt: attempts)
            if let floor = hooks.retryFloor() {
                pause = max(pause, .seconds(max(0, floor.timeIntervalSince(now()))))
            }
            // Ends rather than waits past what is left.
            guard pause < timeLeft() else { break }
            try? await Task.sleep(for: pause)
        }
        // An earlier send with no answer may have been applied, and a later
        // refusal only describes its own attempt: the journal and the device
        // stay for the re-claim, whatever else comes back.
        if ambiguous, case .granted = answer {} else if ambiguous { return .leave }
        let grantID: String
        switch answer {
        case .granted(let grant):
            grantID = grant
        case .sourceChanged:
            return await undo() ? .claimAgain : .leave
        case .notSent, .notSentYet:
            _ = await undo()
            failed(willAskAgain: true)
            return .leave
        case .refused:
            _ = await undo()
            failed(willAskAgain: false)
            return .leave
        case .unavailable:
            // Journaled, and recovered by claiming the request again.
            return .leave
        }
        // 6. Granted: the approved scope, the grant and the request's record
        // are one write; nothing is widened from what the instance reports. A
        // scope belongs to the grant it was approved under: another
        // incarnation's is no base for this one beyond what the instance still
        // confirms, nor is its queued backfill.
        // The most of the old scope that can stand is what the instance still
        // confirms for this phone (the claim's `confirmed_metrics`): a grant
        // retired or re-issued meanwhile, cached locally or not, confirms none.
        var before: [String] = []
        if let device, device.store.state.channelGrant != nil {
            let old = device.store.state.confirmedMetrics ?? HealthQueryWindow.legacyMetrics
            before = old.filter { request.confirmedMetrics.contains($0) }
        }
        let confirmed = HealthQueryWindow.metrics.filter { before.contains($0) || request.metrics.contains($0) }
        let added = confirmed.filter { !before.contains($0) }
        if replacing {
            // The device that was here goes now, locally (it has no legacy
            // bearer to revoke on this path), and the link-only one takes its place.
            token = beginCleanup(unregister: false)
            connecting = attempt
            await cleanupTask?.value
            guard current(), hooks.isOpen(), !cleanupPending else { return .leave }
            do {
                device = try makeLinkOnlyDevice(
                    request, target: target, binding: binding, confirmed: confirmed, grant: grantID
                )
            } catch {
                failed(willAskAgain: true)
                return .leave
            }
        }
        guard let device else { return .leave }
        do {
            try device.store.update {
                $0.confirmedMetrics = confirmed
                $0.backfillMetrics = Array(Set(($0.backfillMetrics ?? []).filter { confirmed.contains($0) } + added)).sorted()
                $0.channelGrant = grantID
                $0.suspended = false
                $0.completed[request.id] = reservation(request)
            }
        } catch {
            return .leave
        }
        HealthConsentJournal.clear(in: directory)
        store = device.store
        identity = device.saved
        authorizationPaused = false
        firstSyncHelpDeviceID = device.saved.deviceID
        uploader.reconnect()
        currentGrantID = grantID
        reader.configure(metrics: confirmed)
        // The grant first, then its manifest (history frontier), then the
        // recent window; observers after it, so their registration wakes
        // cannot queue ahead of it.
        channelFrontierDue = true
        let manifested = await onChannelManifestDue?() == true
        channelFrontierDue = false
        guard epoch == token else { return .leave }
        guard manifested else {
            // The manifest is retried by convergence; the observers do not
            // wait for it.
            if device.store.state.suspended != true { await registerObservers() }
            markManifestDue()
            requestConvergence()
            return .leave
        }
        do { try await startRecentFirstSync(requestID: request.id) }
        catch {
            guard epoch == token else { return .leave }
            await handle(error, expectedEpoch: token)
            failReservation(request, store: device.store, error: error)
        }
        guard epoch == token else { return .leave }
        if device.store.state.suspended != true { await registerObservers() }
        requestConvergence()
        return await finishOnLink(request, token: token)
    }

    /// A link-only device for this request's link: its store written first,
    /// then its identity (so one is never left without the other's link). Both
    /// or neither: a failure part-way removes what was written.
    /// `grant` and `confirmed` are set when the grant is already in hand.
    private func makeLinkOnlyDevice(
        _ request: HealthLinkRequest, target: HealthConnectionTarget, binding: UUID,
        confirmed: [String], grant: String?
    ) throws -> (store: HealthDeviceStore, saved: HealthDeviceIdentity) {
        let installation = try credentials.installationID()
        let fresh = try HealthDeviceStore(directory: directory)
        do {
            try fresh.update {
                $0 = HealthSyncState()
                $0.confirmedMetrics = confirmed
                $0.committedDeviceID = request.deviceID
                $0.channelLink = request.link
                $0.channelGrant = grant
            }
            let saved = HealthDeviceIdentity.linkOnly(
                installationID: installation, accountID: target.accountID, instanceID: target.instanceID,
                instanceName: target.name, origin: target.origin, deviceID: request.deviceID,
                websiteDataStoreID: binding
            )
            try credentials.save(saved)
            store = fresh
            return (fresh, saved)
        } catch {
            try? fresh.clear()
            throw error
        }
    }

    /// A connect this phone already took to its grant: its recent window's
    /// record answers, and a window not yet queued is read now.
    private func resumeOnLink(
        _ request: HealthLinkRequest, device: (store: HealthDeviceStore, saved: HealthDeviceIdentity)
    ) async -> HealthLinkOutcome {
        guard connecting == nil, currentGrantID != nil, store === device.store, identity != nil,
              linkAuthorizes(grant: currentGrantID)
        else {
            return .leave
        }
        return await finishOnLink(request, token: epoch)
    }

    private static func validID(_ id: String) -> Bool {
        !id.isEmpty && id.count <= 256 && id.unicodeScalars.allSatisfy { CharacterSet.alphanumerics.contains($0) || "_-".unicodeScalars.contains($0) }
    }

    private static func isTerminal(_ error: Error) -> Bool {
        guard let syncError = error as? HealthSyncError, case .http(let status, _, _) = syncError else { return false }
        return (400..<500).contains(status) && ![403, 408, 429].contains(status)
    }

    private static var appVersion: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0"
    }
}

private extension ISO8601DateFormatter {
    /// RFC 3339 with fractional seconds; the plain form is tried after it.
    static let healthTicket: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter
    }()
}
