import os
import SwiftUI
import HealthKit
import WebKit

@MainActor
protocol RuntimeOpenTimer: AnyObject {
    func cancel()
}

@MainActor
protocol RuntimeOpenTiming: AnyObject {
    var now: Duration { get }

    /// The deadlines of the account transports the App opens. The App's are
    /// `.standard`; a timing for the CI simulator may give the control-plane
    /// page a web content launch's time there.
    var accountTransportDeadlines: MobileAuthTransportDeadlines { get }

    func schedule(
        after delay: Duration,
        _ action: @escaping @MainActor () -> Void
    ) -> any RuntimeOpenTimer
}

extension RuntimeOpenTiming {
    var accountTransportDeadlines: MobileAuthTransportDeadlines { .standard }
}

@MainActor
final class ContinuousRuntimeOpenTiming: RuntimeOpenTiming {
    private final class TaskTimer: RuntimeOpenTimer {
        private let task: Task<Void, Never>

        init(task: Task<Void, Never>) {
            self.task = task
        }

        deinit {
            task.cancel()
        }

        func cancel() {
            task.cancel()
        }
    }

    private let clock = ContinuousClock()
    private let origin: ContinuousClock.Instant

    init() {
        origin = clock.now
    }

    var now: Duration {
        origin.duration(to: clock.now)
    }

    func schedule(
        after delay: Duration,
        _ action: @escaping @MainActor () -> Void
    ) -> any RuntimeOpenTimer {
        let boundedDelay = max(.zero, delay)
        let deadline = clock.now.advanced(by: boundedDelay)
        return TaskTimer(
            task: Task { @MainActor in
                do {
                    try await Task.sleep(until: deadline, clock: clock)
                } catch {
                    return
                }
                guard !Task.isCancelled else {
                    return
                }
                action()
            }
        )
    }
}

/// What an earlier version stored, in the App's preferences, to run the
/// launch after a listener fault without a listener. Nothing reads it any
/// more; a launch with a direct transport removes it.
enum RetiredListenerFaultNote {
    static let key = "avibe.direct.listenerFault"
}

enum RuntimeNavigationStage: Equatable {
    case started
    case committed
    case finished
    case handedOff
    case cancelled
    case restarting
    case failed
}

struct RuntimeNavigationEvent: Equatable {
    let stage: RuntimeNavigationStage
    let destination: NavigationDestination?
    /// The document came from the App's cache of the instance's last page
    /// (`RuntimePageCache`), not from the network.
    let fromCache: Bool
    /// The failure came from an HTTP error response (status 400 and above)
    /// rather than a transport failure: the path reached the server, so it
    /// must not revert the user's connection choice.
    let receivedHTTPResponse: Bool

    init(
        stage: RuntimeNavigationStage,
        destination: NavigationDestination?,
        fromCache: Bool = false,
        receivedHTTPResponse: Bool = false
    ) {
        self.stage = stage
        self.destination = destination
        self.fromCache = fromCache
        self.receivedHTTPResponse = receivedHTTPResponse
    }
}

enum RuntimeOpenPhase: Equatable {
    case preparingRoute
    case connecting
    case authenticating
    case loadingPage
    /// The instance's last page has loaded from the App's cache, still
    /// covered: the instance itself has not answered yet.
    case showingCached
    /// The instance's last page is on screen from the App's cache, live to
    /// touch (its shell waits out an unreachable instance); the instance
    /// itself has not answered yet.
    case showingCachedLive
    /// The open of a page shown from the cache ran out of time: the page
    /// stays, with a banner offering Retry.
    case cachedUnreachable
    /// avibe.bot lists the instance offline while its last page is shown
    /// uncovered from the cache: the page stays, with a row offering Retry
    /// and Switch instance, until the instance answers the page.
    case cachedOffline
    case awaitingUser
    /// A legacy document finished without a product-ready contract. The page
    /// is handed to the user, but Native does not claim the Runtime is ready.
    case documentLoaded
    case failed
}

struct RuntimeOpenAttempt: Equatable {
    let id: Int
    let runtime: MobileRuntimeContext
    let startedAt: Duration
    var phase: RuntimeOpenPhase
    var remainingAutomaticBudget: Duration
    var automaticStartedAt: Duration?
    var deadline: Duration?
    /// A paused authentication/restart budget may resume. A handoff or
    /// terminal outcome has ended automatic timing even if its loading layer
    /// remains visible until the user cancels or a later document arrives.
    var canResumeAutomaticBudget: Bool
    var isTakingLong: Bool
    /// The instance's unauthenticated `/health` probe reported
    /// `phase == "database_migrating"` while this open was taking long.
    /// While true, the 60-second automatic budget is paused up to
    /// `AppModel.runtimeOpenMigrationBudgetCeiling`.
    var isDatabaseMigrating = false
    /// Cumulative foreground time already spent in the migration extension
    /// on this attempt (excluding any currently active span).
    var migrationExtensionElapsed: Duration = .zero
    /// Start of the active migration extension span on `runtimeOpenNow`.
    var migrationExtensionStartedAt: Duration? = nil
    /// A non-cached live navigation failed while the instance was migrating;
    /// once `/health` stops reporting `database_migrating`, the attempt
    /// reopens via `openRuntime`.
    var liveNavigationFailedWhileMigrating = false
    /// avibe.bot lists the instance offline. Only a page shown uncovered
    /// from the cache keeps such an open (`.cachedOffline`); until that is
    /// decided the open waits, and any other outcome ends at the list.
    var listedOffline = false
    /// A live load of the instance has started in this open.
    var startedLive = false

    /// Whether the open's loading layer offers Cancel: past the long-wait
    /// mark, or once automatic timing has ended for good (a handoff) while
    /// the layer stays, since no timeout will end it then.
    var offersCancel: Bool {
        isTakingLong || (automaticStartedAt == nil && !canResumeAutomaticBudget)
    }

    /// Native-only v1 has no product-ready signal. `documentLoaded` therefore
    /// remains explicitly readiness-unknown.
    var isVerifiedReady: Bool { false }
}

enum RuntimeOpenTerminationReason: Equatable {
    case timedOut
    case cancelled
    case replaced
    case accountTransition
}

struct RuntimeOpenTermination: Equatable {
    let attemptID: Int
    let instanceName: String
    let lastPhase: RuntimeOpenPhase
    let reason: RuntimeOpenTerminationReason
}

struct RuntimeOpenNotice: Equatable {
    let instanceID: String
    let instanceName: String
    let lastPhase: RuntimeOpenPhase
}

enum AppRoute: Equatable {
    case loading
    case onboarding(MobileOnboardingStartScreen)
    case browser(MobileRuntimeContext)
    /// The bundled account page covers the runtime it was opened from. That
    /// runtime keeps its document until an instance switch or an account
    /// transition releases it.
    case accountOverBrowser(MobileRuntimeContext)

    /// The runtime the root keeps alive, shown or covered by Account.
    var runtime: MobileRuntimeContext? {
        switch self {
        case .browser(let runtime), .accountOverBrowser(let runtime):
            return runtime
        case .loading, .onboarding:
            return nil
        }
    }

    /// The bundled page the root shows, above any covered runtime.
    var onboardingStartScreen: MobileOnboardingStartScreen? {
        switch self {
        case .onboarding(let startScreen):
            return startScreen
        case .accountOverBrowser, .loading, .browser:
            return nil
        }
    }

    var coversRuntime: Bool {
        if case .accountOverBrowser = self {
            return true
        }
        return false
    }
}

/// A request to open an instance page that arrived before the bootstrap
/// settled. Only the latest waits: a newer one replaces it.
private enum PendingInstanceOpen {
    case pushTap(PushNotificationTap)
    case selectedInstance(path: String)
    case liveActivity(URL)
}

private struct PendingPushOpened {
    let id: String
    let accountID: String
    let instanceOrigin: String
    let url: String
    let runtimeIdentity: Int
    let createdAt: Date
}

@MainActor
final class AppModel: ObservableObject {
    /// The total automatic budget of one opening attempt, measured in
    /// foreground time. It equals WebKit's own request timeout: the
    /// runtime's first load is a `URLRequest(url:)`, whose default
    /// `timeoutInterval` is 60 seconds, so a slow but healthy first load (a
    /// cold cache on a cellular network) is never cut off before WebKit
    /// itself would give up on it.
    static let runtimeOpenAutomaticBudget: Duration = .seconds(60)
    /// How often a slow runtime open probes `GET <origin>/health` to detect
    /// a database migration (one probe in flight at a time).
    static let runtimeOpenMigrationProbeInterval: Duration = .seconds(3)
    /// Maximum foreground time a runtime open may stay extended while the
    /// instance reports `phase == "database_migrating"`. Past this ceiling,
    /// the open ends with the existing plain timeout behavior.
    static let runtimeOpenMigrationBudgetCeiling: Duration = .seconds(30 * 60)

    private final class PendingSystemSchedule {
        let id: UUID
        let request: SystemScheduleRequest
        let context: SystemScheduleContext
        let continuation: CheckedContinuation<SystemScheduleReceipt, Never>
        var retryContinuations: [(
            requestID: String,
            continuation: CheckedContinuation<SystemScheduleReceipt, Never>
        )] = []
        var expiryTask: Task<Void, Never>?
        var isSubmitting = false
        var isInvalidated = false

        init(
            id: UUID,
            request: SystemScheduleRequest,
            context: SystemScheduleContext,
            continuation: CheckedContinuation<SystemScheduleReceipt, Never>
        ) {
            self.id = id
            self.request = request
            self.context = context
            self.continuation = continuation
        }
    }

    private enum SystemScheduleContextResolution {
        case available(SystemScheduleContext)
        case localStateUnavailable
        case localStateWriteFailed(instanceID: String)
        case invalid
    }

    @Published private(set) var route: AppRoute = .loading {
        // The open instance's held device-channel poll follows (#4510).
        didSet { if deviceRequestsReady { deviceRequests.refresh() } }
    }
    /// Chosen once when the one runtime-preserving sheet opens. Repeated
    /// presentation requests never replace its document or change its mode.
    @Published private(set) var accountSheetStartScreen: MobileOnboardingStartScreen = .sheet
    /// The scheme the instance page on screen reports, or `nil` while it is
    /// unknown. The sheets and confirmation card over it take this appearance,
    /// falling back to the last scheme remembered for that instance until the
    /// page reports one.
    @Published var runtimePageColorScheme: PageColorScheme?
    /// Advances each time a runtime opens, so the root builds a new runtime
    /// controller even when the same instance is selected again.
    @Published private(set) var runtimeIdentity = 0 {
        // A new or retired runtime has reported no scheme yet; native surfaces
        // fall back to the remembered scheme for that instance (or iOS when
        // none is known yet) until the new page reports.
        didSet { runtimePageColorScheme = nil }
    }
    /// The direct listener's recovery in this stay in the foreground
    /// (`DirectPathController.listenerRecovery`) has run past
    /// `listenerRecoveryPatience` without the listener serving again.
    @Published private(set) var listenerRecoveryIsOverdue = false
    /// The one Native-owned opening attempt. It outlives `didFinish` as
    /// `documentLoaded` so callbacks keep their generation fence, but its
    /// automatic budget ends there because legacy pages have no ready signal.
    @Published private(set) var runtimeOpenAttempt: RuntimeOpenAttempt? {
        didSet { signpostRuntimeOpen(from: oldValue, to: runtimeOpenAttempt) }
    }
    /// Recovery shown over the instance list after an automatic timeout.
    @Published private(set) var runtimeOpenNotice: RuntimeOpenNotice?
    /// The instances' last pages, per account and origin, kept with the
    /// account's WebKit store: each store has its own directory, which goes
    /// when the account changes or signs out.
    var runtimePageCache: RuntimePageCache {
        RuntimePageCache(directory: RuntimePageCache.root
            .appendingPathComponent(websiteDataStore.identifier.uuidString, isDirectory: true))
    }
    @Published private(set) var lastRuntimeOpenTermination: RuntimeOpenTermination?
    @Published private(set) var systemScheduleConfirmation: SystemScheduleConfirmation?
    /// Native AI-service disclosure prompt awaiting the user's answer before
    /// an Avibe opens (Guidelines 5.1.1(i) / 5.1.2(i)).
    @Published private(set) var aiConsentPrompt: AIConsentPrompt?
    /// Native Apple Health sheet opened from the Account page's Apple Health row
    /// (Guideline 2.5.1).
    @Published private(set) var accountHealthSheet: HealthAccountSheetForm?
    /// True while creating the self-initiated `health.connect` request from Account:
    /// keeps the sheet visible with a working indicator until the request exists.
    @Published private(set) var isAccountHealthConnecting = false

    let websiteDataStore: AccountWebsiteDataStore
    let aiConsentStore: any AIConsentStoring
    private let aiServiceDiscoveryOverride: (any AIServiceDiscovering)?
    private let healthAccountAPIOverride: (any HealthAccountAPIClient)?
    private let aiConsentFirstDiscoveryTimeout: Duration
    private let aiConsentDiscoveryTimeout: Duration
    private let accountSheetDismissDelay: Duration
    private let onAIConsentGranted: @MainActor (_ accountID: String, _ instanceID: String) async -> Void
    private let healthDataAvailableProvider: () -> Bool
    private var aiConsentTask: Task<Void, Never>?
    private var aiConsentBackgroundRefreshTask: Task<Void, Never>?
    private var aiConsentPendingOpen: (
        runtime: MobileRuntimeContext,
        loadReason: DirectPathUse.PageLoadReason?,
        startURL: URL?,
        result: AIServiceDiscoveryResult,
        speechKeyWasAlreadyAccepted: Bool
    )?
    /// Active Account-initiated Health connect context; kept alive until
    /// `HealthRequestClaimHandler.handle` completes (including across `.claimAgain`),
    /// bounded by the request's deadline, opening another Avibe, or sign-out.
    private var activeAccountHealthConnect: (target: HealthConnectionTarget, requestID: String)?
    private var activeAccountHealthConnectExpiryTask: Task<Void, Never>?
    /// In-memory wanted Health connection when the owner tapped Allow on Account
    /// before this phone had a usable device link to that Avibe. Carried on once
    /// automatically as soon as the Avibe opens and its device link becomes usable;
    /// forgotten on "Not Now", switching to another Avibe, sign-out, or failure.
    private var pendingAccountHealthConnect: HealthConnectionTarget?
    private var accountHealthSheetContinuation: CheckedContinuation<HealthAccountStatus, Never>?
    private lazy var liveAIServiceDiscovery = LiveAIServiceDiscoveryClient(
        controlPlaneURL: controlPlane.baseURL,
        onReleaseBarrier: { [weak self] barrier in
            self?.recordRuntimeReleaseBarrier(barrier)
        }
    )
    /// Where the line for an open that reached an authentication page goes
    /// (`reportAwaitingUser`); tests substitute it.
    var awaitingUserReporting: any AwaitingUserReporting = LiveAwaitingUserReporting()
    /// The counts at the start of the current open attempt, which the line
    /// at an authentication page is measured from.
    private var runtimeOpenRouteBaseline: (attemptID: Int, writes: Int, lateRoutes: Int)?
    /// The next open of this runtime loads live, skipping the cache once
    /// (Retry over a cached page that could not connect).
    private var runtimeLoadsLiveOnce: MobileRuntimeContext?
    /// This device's path choice per account and instance.
    private let directPathPreferences: DirectPathPreferenceStore
    /// Last reported page color scheme per instance ID, used while a runtime's
    /// page has not yet reported (e.g., cold open from a notification).
    private let instancePageColorSchemes: InstancePageColorSchemeStore
    /// Whether the device has a network: without one, an instance that
    /// cannot be reached says nothing about its path.
    private let networkPath: NetworkPathReading
    /// Foreground-only `NWPathMonitor` coordinator backing `network: 1`
    /// (`network.status` and `avibe:native:network.changed`).
    private let networkStatusCoordinator: NetworkStatusCoordinator
    /// Where the next open of this runtime starts: a reopen after this
    /// device's path choice changed, at the page that changed it.
    private var runtimeStartURL: (runtime: MobileRuntimeContext, identity: Int, url: URL)?
    /// Whether this process has started its first runtime open yet (`first`
    /// vs `other` page-load reason).
    private var hasOpenedFirstRuntime = false
    /// The page-load reason for the next newly created `WebViewController`.
    private var runtimeInitialLoadReason: (
        runtime: MobileRuntimeContext,
        identity: Int,
        reason: DirectPathUse.PageLoadReason
    )?

    private let defaults: UserDefaults
    private let controlPlane: MobileControlPlaneConfiguration
    private let runtimeOpenTiming: any RuntimeOpenTiming
    private let runtimeOpenBudget: Duration
    private let runtimeOpenLongWait: Duration
    private let runtimeOpenHealthProbe: any RuntimeOpenHealthProbing
    private let runtimeOpenNotificationCenter: NotificationCenter
    private var runtimeOpenLifecycleObservers: [NSObjectProtocol] = []
    private var runtimeOpenDeadlineTimer: (any RuntimeOpenTimer)?
    private var runtimeOpenLongWaitTimer: (any RuntimeOpenTimer)?
    private var runtimeOpenHealthProbeTimer: (any RuntimeOpenTimer)?
    private var runtimeOpenHealthProbeTask: Task<Void, Never>?
    private var runtimeOpenHealthProbeToken: UUID?
    /// When the App went to the background, on `runtimeOpenTiming`'s clock;
    /// `nil` in the foreground. WebKit is suspended there, so the opening
    /// budget is not charged for that time. It starts `nil`: the App declares
    /// no background modes, and a scene-based launch can still report
    /// `.background` before its scene is active, which would stop the clock
    /// for the whole first session.
    private var runtimeOpenBackgroundedAt: Duration?
    /// The background time already excluded from the opening budget.
    private var runtimeOpenBackgroundTime: Duration = .zero
    /// The direct transport, when this build has one. Without it there is no
    /// path controller: no `direct` capability, no listener, no route write,
    /// no event, and runtimes open exactly as they did before.
    private let directTransport: DirectTransporting?
    /// The App's kept transport keys (`DirectHomeKeys`), when this build has
    /// a direct transport that uses them. Nil in the test host.
    private let directHomeKeys: DirectHomeKeys?
    /// How long a recovery of the listener goes on silently, with the thin
    /// line, before the message with Retry.
    private let listenerRecoveryPatience: Duration
    /// The recovery the patience is counted for (its `since`), the timer for
    /// its end, and the failed attempt a Retry was pressed after: the
    /// message comes back as soon as the attempt it started has failed too.
    private var listenerRecoverySince: ContinuousClock.Instant?
    private var listenerRecoveryTimer: (any RuntimeOpenTimer)?
    private var listenerRetryAfter: ContinuousClock.Instant?
    /// A Retry of an open pressed while something else may hold the
    /// listener's port: nothing could be reloaded then, so the request is
    /// kept for that open and made once the gate opens, with no second
    /// tap. One slot; it belongs to the attempt it was pressed for.
    enum HeldRuntimeRetry: Equatable {
        /// The failure screen's Retry (`retryRuntimeOpen`).
        case open
        /// The row over a cached page whose instance could not be reached.
        case cachedPage
        /// The row over a cached page whose instance is listed offline.
        case offlineCachedPage
    }

    @Published private(set) var heldRuntimeRetry: (kind: HeldRuntimeRetry, attemptID: Int)?
    /// How many times 重试 has been pressed on the failure screen for this
    /// runtime since it last loaded (`retryRuntimeOpen`).
    private var failureRetries: (runtime: MobileRuntimeContext, presses: Int)?
    /// A runtime whose open is held because its host has a route and the
    /// listener does not serve yet. One slot, not a queue: a newer open, a
    /// stop, or a sign-out clears it, and it is settled only for the
    /// identity it was made under.
    private var deferredOpen: (runtime: MobileRuntimeContext, identity: Int)?
    /// 「仅直连和中继」 for the runtime on screen: its revert rules, while
    /// the choice is in effect in this process.
    private var directOnlyWatch: DirectOnlyWatch?
    private var directOnlyCheck: Task<Void, Never>?
    /// The session check that an open is waiting for, because avibe.bot's
    /// last confirmation of the session is past its lifetime
    /// (`confirmSessionThenOpen`). One at a time.
    private var sessionConfirmation: Task<Void, Never>?
    /// The quiet session read that renews an ageing confirmation behind an
    /// open page (`renewSessionConfirmationIfDue`), and whether its read is
    /// in flight (it holds the account meanwhile).
    private var sessionRenewal: Task<Void, Never>?
    private var sessionRenewalIsReading = false
    let healthSync: HealthSyncCoordinator?

    private let pushKeychain: PushKeychainStoring
    private let pushGenerationStore: PushGenerationStoring
    private let pushInstallationMarker: PushInstallationMarkerStoring
    private let pushNotificationCenter: PushNotificationCentering?
    private let pushOpenedNow: () -> Date
    private let pushOpenedLifetime: TimeInterval
    /// The App icon badge: the selected instance's Inbox total, which its Web
    /// UI sets through `badge.set` (and a push sets while the App is away).
    private let systemScheduleCoordinator: SystemScheduleCoordinator
    var systemScheduleDeviceID: String? { systemScheduleCoordinator.installationID }
    /// Health's credential store, read here without side effects (`load()`
    /// makes no id) for `device.describe`'s alias.
    private let healthCredentials: HealthCredentialStoring
    private let systemScheduleNow: () -> Date
    private var pendingSystemSchedule: PendingSystemSchedule?
    private let nativeBadge: NativeBadge
    /// Retires an instance's Session notifications once nothing there is unread.
    private let sessionNotifications: SessionNotificationCleaner
    /// The runtime whose page has sent `notifications.reconcile`: from then
    /// on its unread set, not a zero badge, retires notifications.
    private var reconciledRuntimeIdentity: Int?
    private weak var runtimeController: WebViewController?
    /// Whether this App announces the device channel (#4510). It mirrors
    /// `DeviceChannelRelease.shipsV1`; the bridge takes it from here
    /// (RootView). A test seam, as are `HealthSyncCoordinator(historyEnabled:)`
    /// and `NativeBridge(deviceLinkEnabled:)`: tests inject `false` to run an
    /// App built with the switch off.
    let deviceChannelEnabled: Bool
    private let deviceLinkStore: DeviceLinkStoring
    private let deviceChannelClient: DeviceChannelRequesting
    private let deviceResultStore: DeviceResultStoring
    /// The device channel's links (#4510).
    private lazy var deviceLink = DeviceLinkCoordinator(
        store: deviceLinkStore,
        defaults: defaults,
        client: deviceChannelClient,
        shellVersion: NativeShellMetadata().shellVersion,
        route: { [weak self] origin in
            guard let url = URL(string: origin) else { return .unavailable }
            return self?.directPathController?.nativeRoute(forInstanceURL: url) ?? .normal
        },
        manifestBody: {
            DeviceChannelManifest.body(
                appVersion: NativeShellMetadata().shellVersion,
                osVersion: "\(UIDevice.current.systemName) \(UIDevice.current.systemVersion)",
                timeZone: TimeZone.current.identifier
            )
        },
        adoption: { [weak self] accountID, instanceID, origin in
            guard let self else { return .blocked }
            // Once this App announces the channel, a link adopts Health's
            // device there (#4510 D7).
            if self.deviceChannelEnabled, let healthSync = self.healthSync {
                return healthSync.linkAdoption(accountID: accountID, instanceID: instanceID, origin: origin)
            }
            // With the switch off an instance Health is paired with is not linked,
            // and neither is any while its pairing cannot be read.
            let identity: HealthDeviceIdentity?
            do { identity = try self.healthCredentials.load() } catch { return .blocked }
            return identity?.accountID == accountID && identity?.instanceID == instanceID ? .blocked : .none
        },
        listedOrigin: { [weak self] accountID, instanceID in
            self?.sessionCoordinator.confirmedListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
        },
        isActive: { UIApplication.shared.applicationState == .active }
    )
    /// Requests claimed over the device links (#4510).
    private var deviceRequestsReady = false
    private lazy var deviceRequests = DeviceRequestLoop(
        links: deviceLink,
        client: deviceChannelClient,
        route: { [weak self] origin in
            guard let url = URL(string: origin) else { return .unavailable }
            let route = self?.directPathController?.nativeRoute(forInstanceURL: url) ?? .normal
            // The native route is a foreground one: in the background the
            // listener is closed and its port may be another process's.
            if case .listener = route, UIApplication.shared.applicationState == .background { return .unavailable }
            return route
        },
        results: deviceResultStore,
        accountID: { [weak self] in self?.sessionCoordinator.settledAccountID },
        openInstanceID: { [weak self] in self?.openDeviceInstanceID },
        isActive: { UIApplication.shared.applicationState == .active },
        presentable: { [weak self] instanceID in
            // A decision can be put in front of the person for this
            // instance now: it is open, in front, and nothing else asks.
            guard let self, UIApplication.shared.applicationState == .active else { return false }
            return self.canPresentHealthDecision(instanceID: instanceID)
        },
        exactPresentable: { [weak self] instanceID, operation in
            self?.canPresentExactDecision(instanceID: instanceID, operation: operation) ?? false
        },
        manifestBody: { [weak self] in
            DeviceChannelManifest.body(
                appVersion: NativeShellMetadata().shellVersion,
                osVersion: "\(UIDevice.current.systemName) \(UIDevice.current.systemVersion)",
                timeZone: TimeZone.current.identifier,
                capabilities: self.map {
                    DeviceChannelManifest.capabilities(
                        schedule: $0.systemScheduleCoordinator.capabilities(),
                        healthAvailable: $0.healthSync != nil && HKHealthStore.isHealthDataAvailable()
                    )
                } ?? [:]
            )
        },
        listedOrigin: { [weak self] accountID, instanceID in
            self?.sessionCoordinator.confirmedListedOrigin(accountID: accountID, instanceID: instanceID) ?? .unconfirmed
        }
    )

    /// The instance open in front, for the device channel.
    private var openDeviceInstanceID: String? {
        guard case .browser(let runtime) = route, sessionCoordinator.isSelectedRuntime(runtime) else { return nil }
        return runtime.instance.id
    }
    private var pendingRuntimeReleaseBarriers: [
        WebsiteDataStoreReleaseBarrier
    ] = []
    private var hasCompletedBootstrap = false
    private var pendingInstanceOpen: PendingInstanceOpen?
    /// Advances with each open request after the bootstrap, so a shortcut
    /// that waited for a selection-keeping operation does not open after a
    /// newer request.
    private var instanceOpenRequest = 0
    private var pendingPushOpened: PendingPushOpened?
    private var pendingPushOpenedExpiryTask: Task<Void, Never>?

    private lazy var sessionCoordinator: MobileSessionCoordinator = MobileSessionCoordinator(
        defaults: defaults,
        controlPlane: controlPlane,
        websiteDataStore: websiteDataStore,
        transportFactory: { [deadlines = runtimeOpenTiming.accountTransportDeadlines] url, store, identifier in
            MobileAuthTransport(
                controlPlaneURL: url,
                websiteDataStore: store,
                storeIdentifier: identifier,
                deadlines: deadlines
            )
        },
        onOpenRuntime: { [weak self] runtime in
            _ = self?.openRuntime(runtime)
        },
        onPrepareAccountTransition: { [weak self] in
            self?.prepareForAccountTransition() ?? []
        },
        onDetachActiveOwner: { [weak self] in
            self?.systemScheduleCoordinator.detachActiveOwner() ?? false
        },
        onDetachActiveOwnerForAuthenticatedAccount: { [weak self] accountID in
            self?.systemScheduleCoordinator.detachActiveOwner(
                unlessAccountID: accountID
            ) ?? false
        },
        onAuthenticatedAccount: { [weak self] accountID in
            self?.systemScheduleCoordinator.synchronizeAccount(
                accountID: accountID
            ) ?? false
        },
        onHealthAccountEvent: { [weak self] event in
            self?.healthSync?.accountEvent(event)
            self?.deviceLinkAccountEvent(event)
            // The kept transport keys follow the account too.
            self?.directHomeKeys?.accountEvent(event)
            self?.aiConsentAccountEvent(event)
        },
        onPreparePushLogout: { [weak self] reason in
            // Signing out or another account: the badge counted this
            // account's Inbox. (A session refresh of the same account keeps it.)
            self?.nativeBadge.clear()
            await self?.turnActivities.endAll(reason: reason == .accountChanged ? "account_switch" : "logout")
            await self?.nativePushCoordinator.prepareForLogout(reason: reason)
        },
        onReconcileInstancePush: { [weak self] liveOrigins, accountID in
            // Instances that left the account's list lose only their own
            // registrations; the account keeps the rest.
            await self?.turnActivities.removeInstances(outside: liveOrigins, accountID: accountID)
            await self?.nativePushCoordinator.revokeRegistrations(
                outside: liveOrigins,
                accountID: accountID
            )
            self?.pruneRememberedPageColorSchemes(forAccountID: accountID)
            // And, once two answers a day apart agree, what such an
            // address left in the account's WebKit store.
            await self?.departedInstanceData.reconcile(live: liveOrigins, accountID: accountID)
        },
        onSelectionKeepingOperationEnded: { [weak self] in
            self?.directPathController?.recomputePreference()
        }
    )

    /// The addresses this account opened here, and the removal of what one
    /// left behind once it is no longer the account's.
    private lazy var departedInstanceData = DepartedInstanceData(
        defaults: defaults,
        currentStore: { [weak self] in self?.websiteDataStore.identifier },
        clean: { [weak self] origin, accountID in
            await self?.removeDepartedInstanceData(origin: origin, accountID: accountID) ?? false
        }
    )

    /// Removes what `origin` stored in the account's WebKit store, its
    /// cached page, and this device's path choice for it. Only for an
    /// address the signed-in account does not list and nothing shows.
    private func removeDepartedInstanceData(origin: String, accountID: String) async -> Bool {
        guard let address = WebOrigin.parseConfigured(origin) else {
            return false
        }
        let store = websiteDataStore.identifier
        // Asked now, and again right before each thing is deleted: the
        // removal is prepared across suspensions, and the address may be
        // listed again meanwhile.
        let stillDeparted = { [weak self] () -> Bool in
            guard let self else {
                return false
            }
            // Not during a sign-out, a reset or a change of account: the
            // store is about to go, with everything in it.
            return self.sessionCoordinator.settledAccountID == accountID
                && self.websiteDataStore.identifier == store
                && !self.sessionCoordinator.currentInstances.contains(where: {
                    WebOrigin(url: $0.url)?.serialized == origin
                })
                && self.route.runtime.flatMap({ WebOrigin(url: $0.instance.url)?.serialized }) != origin
        }
        guard stillDeparted() else {
            return false
        }
        // Cookies belong to a host: kept while another address the account
        // lists, or avibe.bot itself, is on that host.
        let hostInUse = sessionCoordinator.controlPlaneURL.host == address.host
            || sessionCoordinator.currentInstances.contains {
                WebOrigin(url: $0.url)?.host == address.host
            }
        guard await InstanceSiteDataCleaner.clean(
            origin: address,
            in: websiteDataStore.dataStore,
            removingCookies: !hostInUse,
            willUse: { [weak self] webView in
                // A store rotation waits for this WebView as for any other
                // of the store.
                self?.recordRuntimeReleaseBarrier(
                    WebsiteDataStoreReleaseBarrier(webViews: [webView])
                )
            },
            stillWanted: stillDeparted
        ), stillDeparted() else {
            return false
        }
        RuntimePageCache(directory: RuntimePageCache.root
            .appendingPathComponent(store.uuidString, isDirectory: true))
            .removePage(accountID: accountID, origin: origin)
        directPathPreferences.set(.automatic, accountID: accountID, origin: origin)
        return true
    }

    private lazy var turnActivities = TurnActivityCoordinator(
        defaults: defaults,
        mayRequest: { [weak self] target in
            self?.sessionVouches(forAccount: target.accountID, origin: target.instanceOrigin) ?? false
        }
    )

    private lazy var nativePushCoordinator = NativePushCoordinator(
        keychain: pushKeychain,
        generationStore: pushGenerationStore,
        managementRequest: { [weak self] request in
            guard let self else {
                throw NativePushError.unavailable
            }
            return try await self.mobileSessionCoordinator.pushManagementRequest(
                request
            )
        },
        accountProvider: { [weak self] in
            self?.mobileSessionCoordinator.currentAccount
        },
        installationMarker: pushInstallationMarker,
        notificationCenter: pushNotificationCenter,
        onTap: { [weak self] tap in
            self?.handlePushTap(tap)
        },
        onTapRecovery: { [weak self] in
            self?.showInstancePicker()
        },
        onDeviceRequestTap: { [weak self] notice in
            self?.handleDeviceRequestTap(notice)
        },
        deviceRequestsEnabled: deviceChannelEnabled
    )

    private lazy var directPathController: DirectPathController? =
        directTransport.map { transport in
            DirectPathController(
                websiteDataStore: websiteDataStore,
                transport: transport,
                // Current, or held only by an operation that keeps the
                // account, its store and the selection: the App asks the
                // control plane about its push registration at every
                // return, and the direct path does not wait for that.
                isCurrentRuntime: { [weak self] runtime in
                    self?.sessionCoordinator.keepsSelectedRuntime(runtime) ?? false
                },
                probationStore: DirectProbationDefaultsStore(defaults: defaults),
                controlPlaneHost: controlPlane.baseURL.host,
                onStatusChanged: { [weak self] in
                    self?.deliverDirectStatus()
                },
                onAvailabilityChanged: { [weak self] in
                    self?.directAvailabilityDidChange()
                },
                isLoadingDocument: { [weak self] runtime in
                    self?.isLoadingDocument(of: runtime) ?? false
                },
                onLoadingPageCut: { [weak self] runtime in
                    self?.reloadPageCutWhileLoading(runtime)
                }
            )
        }

    var mobileSessionCoordinator: MobileSessionCoordinator {
        sessionCoordinator
    }

    /// Answers `network.status` for the selected runtime's WebViews (`network: 1`).
    var networkStatusProvider: NetworkStatusProvider {
        { [weak self] origin in
            guard
                let self,
                let runtime = self.route.runtime,
                self.sessionCoordinator.isSelectedRuntime(runtime),
                WebOrigin(url: runtime.instance.url)?.serialized == origin.serialized
            else {
                return nil
            }
            let identity = self.runtimeIdentity
            let status = await self.networkStatusCoordinator.status()
            guard
                self.runtimeIdentity == identity,
                let afterRuntime = self.route.runtime,
                afterRuntime == runtime,
                self.sessionCoordinator.isSelectedRuntime(afterRuntime),
                WebOrigin(url: afterRuntime.instance.url)?.serialized == origin.serialized
            else {
                return nil
            }
            return status
        }
    }

    /// Answers `direct.status` for the runtime's WebViews; `nil` without a
    /// direct transport, so they offer no `direct` capability.
    var directStatusProvider: DirectStatusProvider? {
        guard directPathController != nil else {
            return nil
        }
        return { [weak self] origin, reply in
            guard let controller = self?.directPathController else {
                reply(nil)
                return
            }
            controller.status(for: origin, reply: reply)
        }
    }

    /// The listener's last few failures, and a first bind confirmed late,
    /// for the rendezvous request.
    var directListenerFailures: [DirectListenerFailure] {
        directPathController?.listenerFailures ?? []
    }

    /// Answers `direct.handover` for the runtime's WebViews; `nil` without a
    /// direct transport.
    var directHandoverProvider: DirectHandoverProvider? {
        guard directPathController != nil else {
            return nil
        }
        return { [weak self] origin, other, reply in
            guard let controller = self?.directPathController else {
                reply(.skipped(.notUsable))
                return
            }
            controller.handover(for: origin, other: other, reply: reply)
        }
    }

    /// Whether the App takes a page's word that it holds its writes, and so
    /// says `direct` 4. Off: a page is told 3 and gives no word, whatever its
    /// instance's version, and no path reads ahead of the yes.
    static let takesPageWord = false

    /// Answers `direct.preference` and `direct.setPreference` for the
    /// runtime's pages; `nil` without a direct transport, when there is
    /// nothing to choose between.
    var directPreferenceProvider: DirectPreferenceProvider? {
        guard directPathController != nil else {
            return nil
        }
        let measure: (@MainActor (WebOrigin) async -> DirectMeasureReply)? =
            directMeasureRunner.map { runner in
                { origin in await runner.measure(forInstanceURL: origin.url) }
            }
        var writesHeld: (@MainActor (WebOrigin, Bool) -> Void)?
        if Self.takesPageWord {
            writesHeld = { [weak self] origin, held in
                self?.directPathController?.pageWrites(held: held, for: origin)
            }
        }
        return DirectPreferenceProvider(
            read: { [weak self] origin in
                guard let self, let runtime = self.runtimeShowing(origin) else { return nil }
                return self.answering(self.directPathPreference(for: runtime), for: runtime)
            },
            write: { [weak self] origin, mode, url in
                self?.setDirectPathPreference(mode, at: origin, reopeningAt: url)
            },
            acceptsDirectOnly: directOnlyControl != nil,
            measure: measure,
            writesHeld: writesHeld
        )
    }

    /// Answers `page.reloadReason` and `page.streamReconnect` for the
    /// runtime's pages; `nil` without a direct transport.
    var directPageDiagnosticsProvider: DirectPageDiagnosticsProvider? {
        guard directPathController != nil else {
            return nil
        }
        return DirectPageDiagnosticsProvider(
            pageReloadReason: { [weak self] origin, reason in
                self?.directPathController?.recordPageReloadReason(reason, for: origin)
            },
            streamReconnect: { [weak self] origin, reason in
                self?.directPathController?.recordStreamReconnect(reason, for: origin)
            }
        )
    }

    /// Records every full WebView load of `runtime`'s instance page in the
    /// same per-minute `DirectPathUse` bucket; `nil` without a direct transport.
    func directPageLoadRecorder(
        for runtime: MobileRuntimeContext
    ) -> ((DirectPathUse.PageLoadReason, Bool) -> Void)? {
        guard directPathController != nil, let origin = WebOrigin(url: runtime.instance.url) else {
            return nil
        }
        return { [weak self] reason, foreground in
            self?.directPathController?.recordPageLoad(reason, foreground: foreground, for: origin)
        }
    }

    /// The path controller's 「仅直连和中继」, once it provides it.
    private var directOnlyControl: DirectOnlyControlling? {
        let controller: AnyObject? = directPathController
        return controller as? DirectOnlyControlling
    }

    /// `direct.measure()`, one at a time and bounded, once the path
    /// controller provides the measurement.
    private lazy var directMeasureRunner: DirectMeasureRunner? = {
        let controller: AnyObject? = self.directPathController
        return (controller as? DirectPathMeasuring).map { DirectMeasureRunner(measuring: $0) }
    }()

    /// Tells the view about each load of the instance it starts; `nil`
    /// without 「仅直连和中继」 in the path controller.
    func directInstanceLoadNote(for runtime: MobileRuntimeContext) -> DirectInstanceLoadNote? {
        guard directOnlyControl != nil else {
            return nil
        }
        let url = runtime.instance.url
        return { [weak self] in
            self?.directOnlyControl?.noteInstanceLoad(forInstanceURL: url)
        }
    }

    var pushCoordinator: NativePushCoordinator {
        nativePushCoordinator
    }

    var runtimeWebsiteDataStore: WKWebsiteDataStore {
        websiteDataStore.dataStore
    }

    init(
        defaults: UserDefaults = .standard,
        controlPlane: MobileControlPlaneConfiguration =
            MobileControlPlaneConfiguration(),
        directTransport: DirectTransporting? = nil,
        directHomeKeys: DirectHomeKeys? = nil,
        listenerRecoveryPatience: Duration = .seconds(10),
        pushKeychain: PushKeychainStoring = PushKeychainStore(),
        pushGenerationStore: PushGenerationStoring =
            SharedPushGenerationStore(),
        pushInstallationMarker: PushInstallationMarkerStoring =
            UserDefaultsPushInstallationMarkerStore(),
        pushNotificationCenter: PushNotificationCentering? = nil,
        pushOpenedNow: @escaping () -> Date = Date.init,
        pushOpenedLifetime: TimeInterval = 120,
        systemSchedulePlatform: SystemSchedulePlatforming? = nil,
        systemScheduleStore: SystemScheduleStoring? = nil,
        systemScheduleNow: @escaping () -> Date = Date.init,
        runtimeOpenTiming: (any RuntimeOpenTiming)? = nil,
        runtimeOpenBudget: Duration = AppModel.runtimeOpenAutomaticBudget,
        runtimeOpenLongWait: Duration = .seconds(8),
        runtimeOpenHealthProbe: (any RuntimeOpenHealthProbing)? = nil,
        runtimeOpenNotificationCenter: NotificationCenter = .default,
        badgeCenter: AppBadgeCentering? = nil,
        healthSync: HealthSyncCoordinator? = nil,
        healthCredentials: HealthCredentialStoring = HealthCredentialStore(),
        networkPath: NetworkPathReading? = nil,
        networkStatusMonitor: (any NetworkPathMonitoring)? = nil,
        deviceLinkStore: DeviceLinkStoring? = nil,
        deviceChannelClient: DeviceChannelRequesting? = nil,
        deviceResultStore: DeviceResultStoring? = nil,
        // Mirrors `DeviceChannelRelease.shipsV1`; tests inject `false`.
        deviceChannelEnabled: Bool = DeviceChannelRelease.shipsV1,
        aiConsentStore: (any AIConsentStoring)? = nil,
        aiServiceDiscovery: (any AIServiceDiscovering)? = nil,
        aiConsentFirstDiscoveryTimeout: Duration = .seconds(6),
        aiConsentDiscoveryTimeout: Duration = .milliseconds(1500),
        accountSheetDismissDelay: Duration = .milliseconds(350),
        onAIConsentGranted: (@MainActor (_ accountID: String, _ instanceID: String) async -> Void)? = nil,
        healthAccountAPI: (any HealthAccountAPIClient)? = nil,
        healthDataAvailable: (() -> Bool)? = nil,
        startsAtLaunch: Bool = true
    ) {
        self.deviceChannelEnabled = deviceChannelEnabled
        self.aiConsentStore = aiConsentStore ?? AIConsentStore(defaults: defaults)
        self.aiServiceDiscoveryOverride = aiServiceDiscovery
        self.aiConsentFirstDiscoveryTimeout = aiConsentFirstDiscoveryTimeout
        self.aiConsentDiscoveryTimeout = aiConsentDiscoveryTimeout
        self.accountSheetDismissDelay = accountSheetDismissDelay
        self.onAIConsentGranted = onAIConsentGranted ?? { accountID, instanceID in
            await VoiceCaptureController.shared.aiConsentGranted(accountID: accountID, instanceID: instanceID)
        }
        self.healthAccountAPIOverride = healthAccountAPI
        self.healthDataAvailableProvider = healthDataAvailable ?? { HKHealthStore.isHealthDataAvailable() }
        self.directHomeKeys = directHomeKeys
        self.deviceLinkStore = deviceLinkStore ?? DeviceLinkKeychainStore()
        self.deviceChannelClient = deviceChannelClient ?? DeviceChannelClient()
        self.deviceResultStore = deviceResultStore
            ?? DeviceResultFileStore.standard().map { $0 as DeviceResultStoring } ?? DeviceResultUnavailableStore()
        self.defaults = defaults
        self.directPathPreferences = DirectPathPreferenceStore(defaults: defaults)
        self.instancePageColorSchemes = InstancePageColorSchemeStore(defaults: defaults)
        self.networkPath = networkPath ?? SystemNetworkPath()
        self.networkStatusCoordinator = NetworkStatusCoordinator(
            monitor: networkStatusMonitor ?? SystemNetworkPathMonitor()
        )
        self.healthSync = healthSync
        self.healthCredentials = healthCredentials
        self.controlPlane = controlPlane
        self.directTransport = directTransport
        self.listenerRecoveryPatience = listenerRecoveryPatience
        // No failure of the listener ends direct for a launch any more, so
        // no launch runs without it: an earlier version's note of a fault
        // is removed unread. Without a transport nothing of it is touched.
        if directTransport != nil {
            defaults.removeObject(forKey: RetiredListenerFaultNote.key)
        }
        self.pushKeychain = pushKeychain
        self.pushGenerationStore = pushGenerationStore
        self.pushInstallationMarker = pushInstallationMarker
        self.pushNotificationCenter = pushNotificationCenter
        self.pushOpenedNow = pushOpenedNow
        self.pushOpenedLifetime = pushOpenedLifetime
        self.systemScheduleNow = systemScheduleNow
        self.systemScheduleCoordinator = SystemScheduleCoordinator(
            platform: systemSchedulePlatform ?? LiveSystemSchedulePlatform(),
            store: systemScheduleStore ?? FileSystemSystemScheduleStore(
                legacyEvidence: SystemScheduleDeviceIdentity.legacyEvidence(defaults: defaults)
            ),
            now: systemScheduleNow
        )
        self.runtimeOpenTiming = runtimeOpenTiming ?? ContinuousRuntimeOpenTiming()
        self.runtimeOpenBudget = runtimeOpenBudget
        self.runtimeOpenLongWait = runtimeOpenLongWait
        self.runtimeOpenHealthProbe = runtimeOpenHealthProbe ?? LiveRuntimeOpenHealthProbe()
        self.runtimeOpenNotificationCenter = runtimeOpenNotificationCenter
        nativeBadge = NativeBadge(center: badgeCenter ?? SystemAppBadgeCenter())
        sessionNotifications = SessionNotificationCleaner(
            center: pushNotificationCenter ?? SystemPushNotificationCenter()
        )
        healthSync?.captureStartupReadiness()
        websiteDataStore = AccountWebsiteDataStore(defaults: defaults)
        healthSync?.websiteDataStoreIDProvider = { [weak self] in self?.websiteDataStore.identifier }
        healthSync?.accountIDProvider = { [weak self] in
            self?.sessionCoordinator.healthAccountID
        }
        healthSync?.targetProvider = { [weak self] in
            guard let self, let accountID = self.sessionCoordinator.healthAccountID else { return nil }
            // When connecting an owned Avibe from Account while a shared Avibe is selected,
            // bind Health's target to that resolved owned Avibe for the operation's lifetime.
            if let active = self.activeAccountHealthConnect, active.target.accountID == accountID {
                return active.target
            }
            guard let instance = self.sessionCoordinator.selectedInstance,
                  let origin = WebOrigin(url: instance.url) else { return nil }
            return HealthConnectionTarget(accountID: accountID, instanceID: instance.id, name: instance.name, origin: origin.serialized)
        }
        // The list avibe.bot answered for the account (`healthAccountID` is
        // set only by its answer in this process); unknown otherwise.
        healthSync?.instancesProvider = { [weak self] in
            guard let self, self.sessionCoordinator.healthAccountID != nil else { return nil }
            var listed: [String: String] = [:]
            for instance in self.sessionCoordinator.currentInstances {
                if let origin = WebOrigin(url: instance.url) { listed[instance.id] = origin.serialized }
            }
            return listed
        }
        // The unit tests' host (`LaunchServices`): nothing of the account,
        // push, the direct path or the App's lifecycle starts, so nothing
        // reads avibe.bot, the keychain or the notification center.
        guard startsAtLaunch else {
            return
        }
        networkStatusCoordinator.onChange = { [weak self] status in
            self?.runtimeController?.deliverNetworkChanged(status)
        }
        if UIApplication.shared.applicationState != .background {
            networkStatusCoordinator.start()
        }
        _ = nativePushCoordinator
        _ = directPathController
        // A request the account's own WebView makes on the current store,
        // in the background: its routes get fail-over back first. A store
        // this model no longer uses has no route of this process.
        DirectAppRequests.begin = { [weak self] storeIdentifier in
            guard let self, storeIdentifier == nil || storeIdentifier == self.websiteDataStore.identifier else {
                return nil
            }
            return self.directPathController?.beginAppRequest()
        }
        runtimeOpenLifecycleObservers = [
            runtimeOpenNotificationCenter.addObserver(
                forName: UIScene.didActivateNotification, object: nil, queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self, self.hasCompletedBootstrap else { return }
                    let target = self.liveActivityTarget
                    self.turnActivities.selectTarget(target)
                    Task { await self.turnActivities.foreground(target: target) }
                }
            },
            runtimeOpenNotificationCenter.addObserver(
                forName: UIScene.willDeactivateNotification, object: nil, queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.liveActivityWillDeactivate() }
            },
            runtimeOpenNotificationCenter.addObserver(
                forName: UIApplication.didEnterBackgroundNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.runtimeOpenDidEnterBackground()
                }
            },
            runtimeOpenNotificationCenter.addObserver(
                forName: UIApplication.willEnterForegroundNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.runtimeOpenWillEnterForeground()
                }
            },
            // Each activation, the first one at launch included: ended
            // device links not yet confirmed withdrawn go out (#4510).
            runtimeOpenNotificationCenter.addObserver(
                forName: UIApplication.didBecomeActiveNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    if !self.networkStatusCoordinator.isRunning {
                        self.networkStatusCoordinator.start()
                    }
                    Task {
                        if self.deviceLink.hasPendingWithdrawal { await self.deviceLink.withdrawPending() }
                        await self.deviceRequests.activated()
                    }
                }
            },
            // The manifest reports the time zone (#4510).
            runtimeOpenNotificationCenter.addObserver(
                forName: .NSSystemTimeZoneDidChange,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    NSTimeZone.resetSystemTimeZone()
                    Task { await self.deviceRequests.manifestChanged() }
                }
            },
            // Leaving the front fences the held poll at once.
            runtimeOpenNotificationCenter.addObserver(
                forName: UIApplication.willResignActiveNotification,
                object: nil,
                queue: nil
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.deviceRequests.refresh() }
            }
        ]

        Task { [weak self] in
            await self?.systemScheduleCoordinator.retryPendingCleanup()
            await self?.bootstrap()
        }
        // Ended device links their instances have not confirmed withdrawn:
        // sent now and whenever the network returns (#4510).
        deviceLink.watchNetwork()
        deviceRequestsReady = true
        // Off, nothing claims, whatever links an earlier build left.
        if deviceChannelEnabled {
            deviceRequests.register(SystemScheduleClaimHandler { [weak self] claim, reporter in
                await self?.carryOutScheduleClaim(claim, reporter: reporter)
            })
            // A request notification that arrives while the App is in front.
            DeviceRequestForeground.shared.present = { [weak self] notice in
                await self?.presentDeviceRequestInFront(notice) ?? false
            }
            deviceRequests.register(HealthRequestClaimHandler(
                health: { [weak self] in self?.healthSync },
                canPresent: { [weak self] instanceID in self?.canPresentHealthDecision(instanceID: instanceID) ?? false },
                isInFront: { UIApplication.shared.applicationState == .active },
                approval: { [weak self] claim, displayID in await self?.askHealthApproval(claim, displayID: displayID) },
                onFinished: { [weak self] requestID in self?.finishAccountHealthClaim(requestID: requestID) },
                onClaimAgain: { [weak self] requestID, deadlineAt in
                    self?.scheduleAccountHealthClaimExpiry(requestID: requestID, deadlineAt: deadlineAt)
                }
            ))
            // Health's device moves onto the link of its instance (#4510 D7):
            // each accepted manifest there names its grant and history.
            deviceRequests.onManifest = { [weak self] instanceID in
                Task {
                    await self?.deliverHealthProjection(instanceID: instanceID)
                    await self?.continuePendingAccountHealthConnectIfReady(instanceID: instanceID)
                }
            }
            healthSync?.onChannelManifestDue = { [weak self] in
                // One manifest for Health's link (in front only): true only
                // when this very reply was accepted and delivered to Health.
                guard let self, let healthSync = self.healthSync, let device = healthSync.linkedDevice,
                      let projection = await self.deviceRequests.refreshedHealth(
                          accountID: device.accountID, instanceID: device.instanceID
                      )
                else {
                    return false
                }
                // True only when Health recorded and applied this reply.
                return await healthSync.channelManifest(
                    accountID: device.accountID, instanceID: device.instanceID, origin: projection.link.origin,
                    link: "\(projection.link.deviceID)#\(projection.link.linkEpoch)",
                    grantID: projection.grantID, history: projection.history
                )
            }
            healthSync?.onGrantRetired = { [weak self] in
                guard let self, let device = self.healthSync?.linkedDevice else { return }
                Task {
                    // Sent only in front (the loop checks as it sends).
                    _ = await self.deviceRequests.refreshedHealth(accountID: device.accountID, instanceID: device.instanceID)
                }
            }
            healthSync?.linkTransport = { [weak self] origin, credential in
                guard let self, let healthSync = self.healthSync, healthSync.isOnLink else { return .legacy }
                guard let device = healthSync.linkedDevice, device.origin == origin, device.credential == credential,
                      let accountID = self.sessionCoordinator.settledAccountID, accountID == device.accountID
                else {
                    return .unavailable
                }
                // Only a link its instance has confirmed (since this launch and
                // any lapse) carries Health's data. One kept but unconfirmed is
                // confirmed first: nothing goes until its manifest is answered.
                guard let link = self.deviceLink.use(accountID: accountID, instanceID: device.instanceID) else {
                    // Confirmed in the foreground only (one sweep at a time);
                    // until then a background upload waits.
                    if UIApplication.shared.applicationState != .background, self.healthLinkConfirmation == nil,
                       self.deviceLink.confirmationUse(accountID: accountID, instanceID: device.instanceID) != nil {
                        self.healthLinkConfirmation = Task { [weak self] in
                            await self?.deviceRequests.manifestChanged()
                            self?.healthLinkConfirmation = nil
                        }
                    }
                    return .unavailable
                }
                // A link's credential goes only to its own address (still
                // confirmed-listed by avibe.bot), and only the link Health
                // accepted (a newer one waits for its own manifest), never one
                // stopped for an update or address change.
                guard link.origin == origin,
                      case .confirmed(let listed) = self.sessionCoordinator.confirmedListedOrigin(
                          accountID: link.accountID, instanceID: link.instanceID
                      ),
                      DeviceRequestLoop.sameOrigin(link.origin, listed),
                      healthSync.adoptedLink == "\(link.deviceID)#\(link.linkEpoch)",
                      !self.deviceRequests.isStopped(device.instanceID)
                else {
                    return .unavailable
                }
                // The public address only in the background (the contract's
                // exception for background uploads); otherwise the instance's
                // own route, for this exact link.
                let foreground = UIApplication.shared.applicationState != .background
                let accepted = "\(link.deviceID)#\(link.linkEpoch)"
                return .link(HealthLinkTransport(
                    bearer: link.bearer, foreground: foreground,
                    authorizes: { [weak self] body in
                        // Health's own authority for this body's frozen grant
                        // (current, not retired, nothing held, owed or
                        // suspended), on this exact link, current, confirmed
                        // at its listed origin, and not stopped.
                        guard let self, let healthSync = self.healthSync, healthSync.isOnLink,
                              let grant = body["grant_id"] as? String,
                              case .confirmed(let currentListed) = self.sessionCoordinator.confirmedListedOrigin(
                                  accountID: link.accountID, instanceID: link.instanceID
                              ),
                              DeviceRequestLoop.sameOrigin(link.origin, currentListed)
                        else {
                            return false
                        }
                        return healthSync.linkAuthorizes(grant: grant) && healthSync.adoptedLink == accepted
                            && self.deviceLink.isCurrent(link) && !self.deviceRequests.isStopped(link.instanceID)
                    },
                    send: { [weak self] body in
                        await self?.deviceRequests.healthDays(link: link, body: body)
                    }
                ))
            }
            healthSync?.onLinkRefused = { [weak self] bearer, updateRequired in
                // A background upload's answer about its exact credential: a
                // typed refusal retires it, a 426 stops it, as the request loop
                // does for its own requests — only while the address is still
                // the confirmed listed one.
                guard let self, let accountID = self.sessionCoordinator.settledAccountID else { return }
                for link in self.deviceLink.confirmationUses(accountID: accountID) where link.bearer == bearer {
                    guard case .confirmed(let listed) = self.sessionCoordinator.confirmedListedOrigin(
                        accountID: link.accountID, instanceID: link.instanceID
                    ), DeviceRequestLoop.sameOrigin(link.origin, listed) else { continue }
                    if updateRequired { self.deviceRequests.updateRequired(link) } else { self.deviceLink.linkRefused(link) }
                }
            }
        }
    }

    /// Whether a Health decision (`health.connect`) can be put in front of the
    /// person for `instanceID` now: that instance is open and in front (its
    /// page is the one asked for the approval), and no other decision or
    /// Health alert is up.
    func canPresentHealthDecision(instanceID: String) -> Bool {
        let onTargetSurface = openDeviceInstanceID == instanceID
            || activeAccountHealthConnect?.target.instanceID == instanceID
        return UIApplication.shared.applicationState == .active && onTargetSurface
            && pendingSystemSchedule == nil && healthSync?.consentInProgress != true
            && healthSync?.notice == nil
    }

    // MARK: Request notifications (#4510)

    /// Whether an exact claim of `operation` may lease new work for
    /// `instanceID`: a notification named the request, so a schedule decision
    /// may come up over whatever instance is open (the root overlay is above
    /// it), but only one at a time, with the ledger readable and no sheet over
    /// the root. Health's decision is the page's: its own gate. A removal is
    /// admitted whatever this says, and a refresh shows nothing.
    private func canPresentExactDecision(instanceID: String, operation: DeviceRequestOperation) -> Bool {
        guard UIApplication.shared.applicationState == .active else { return false }
        switch operation {
        case .alarmCreate, .reminderCreate:
            guard let account = sessionCoordinator.settledAccountID else { return false }
            return pendingSystemSchedule == nil && healthSync?.consentInProgress != true
                && route != .loading && !route.coversRuntime
                && systemScheduleCoordinator.managementOwner(accountID: account) != nil
        case .healthConnect:
            return canPresentHealthDecision(instanceID: instanceID)
        case .alarmCancel, .reminderCancel:
            return false
        case .healthRefresh:
            return true
        }
    }

    /// How long a tap waits for its instance to open before it claims.
    var deviceRequestTapOpenWait: Duration = .seconds(15)

    /// A tap on a request notification: it opens the request's instance, then
    /// claims exactly that request's ID over its link, which shows the native
    /// confirmation (or carries out a removal as a catch-up would). It is a
    /// way back to the pending request, never an action of its own: an old,
    /// duplicate or foreign ID claims nothing.
    ///
    /// A removal's tap performs the removal through the same path as when the
    /// App is already open, with no second confirmation: Product's decision
    /// (2026-11-30 17:09, via the #4510 lead). "A tap is never an OS write"
    /// means the extension and the tap itself write nothing; the App's loop
    /// does, on the claim.
    ///
    /// The claim is made only if the instance did open and no newer open
    /// request (another tap, a shortcut) came meanwhile: a decision must not
    /// appear late over something the person moved on to.
    func handleDeviceRequestTap(_ notice: DeviceRequestNotice) {
        let before = instanceOpenRequest
        handlePushTap(PushNotificationTap(accountID: notice.accountID, instanceOrigin: notice.instanceOrigin, url: "/"))
        let deadline = ContinuousClock.now.advanced(by: deviceRequestTapOpenWait)
        Task { @MainActor [weak self] in
            // This tap's own open is one request; a second one is newer.
            let current: @MainActor () -> Bool = { [weak self] in
                self?.openDeviceInstanceID == notice.instanceID && (self?.instanceOpenRequest ?? Int.max) <= before + 1
            }
            while let self, self.instanceOpenRequest <= before + 1, ContinuousClock.now < deadline {
                if current(), self.deviceLink.use(accountID: notice.accountID, instanceID: notice.instanceID) != nil { break }
                try? await Task.sleep(for: .milliseconds(200))
            }
            guard let self, current(),
                  self.deviceLink.use(accountID: notice.accountID, instanceID: notice.instanceID) != nil else { return }
            // Asked again when the claim is back, right before the handler gets it.
            _ = await self.deviceRequests.claimExact(
                requestID: notice.requestID, instanceID: notice.instanceID, operation: notice.operation,
                target: (notice.accountID, notice.instanceOrigin), stillWanted: current, userInitiated: true
            )
        }
    }

    /// A create's notification in front: its decision is up already (the
    /// open instance's poll took it), or an exact claim puts it up within a
    /// moment. False leaves the banner, whose tap claims it again.
    func presentDeviceRequestInFront(_ notice: DeviceRequestNotice) async -> Bool {
        // The decision up is this notice's: its request, of its instance.
        func shown() -> Bool {
            systemScheduleConfirmation.map {
                $0.request.requestID == notice.requestID && $0.request.instanceID == notice.instanceID
            } ?? false
        }
        guard notice.isCreate else { return false }
        if shown() { return true }
        guard await deviceRequests.claimExact(
            requestID: notice.requestID, instanceID: notice.instanceID, operation: notice.operation,
            target: (notice.accountID, notice.instanceOrigin)
        ) else {
            return shown()
        }
        for _ in 0..<30 where !shown() { try? await Task.sleep(for: .milliseconds(100)) }
        return shown()
    }

    /// How long the page has to give Health's signed approval, at most.
    private static let healthApprovalSeconds: TimeInterval = 20

    /// Health's signed approval of the decision the sheet showed
    /// (`display_id`), from the page of the claim's instance (#4510 D7, part
    /// b): the verified live primary document, the selected instance, the
    /// settled account and the App in front (as the link methods), the same
    /// document and navigation generation again when the answer is back, and a
    /// deadline inside the request's own time. The answer is the page's: only
    /// exactly `{approval, expires_at}` counts, and it goes nowhere but the
    /// consent over the link.
    private func askHealthApproval(_ claim: DeviceRequestClaim, displayID: String) async -> HealthPageAnswer? {
        guard let url = URL(string: claim.link.origin), let origin = WebOrigin(url: url, requiresHTTPS: false),
              let request = HealthRequestClaim.request(from: claim),
              deviceLink.isCurrent(claim.link)
        else {
            return nil
        }
        guard let budget = HealthRequestClaim.approvalBudget(
            now: Date(), claim: claim, limit: Self.healthApprovalSeconds
        ) else {
            return nil
        }
        // When invoked from the Account page's Apple Health sheet (no live
        // primary Workbench WebView mounted for this instance), call the same
        // signed `/api/devices/self/health-approval` endpoint through the
        // signed session client.
        if activeAccountHealthConnect?.target.instanceID == claim.link.instanceID,
           let accountID = sessionCoordinator.settledAccountID,
           accountID == claim.link.accountID
        {
            let target = VoiceCaptureTarget(
                accountID: accountID,
                instanceID: claim.link.instanceID,
                origin: origin,
                storeIdentifier: websiteDataStore.identifier
            )
            let asked = Date()
            let answer = await resolvedHealthAccountAPI().requestSelfHealthApproval(
                target: target,
                id: claim.id,
                metrics: request.metrics,
                displayID: displayID,
                timeout: budget
            )
            guard activeAccountHealthConnect?.target.instanceID == claim.link.instanceID,
                  deviceLink.isCurrent(claim.link)
            else {
                return nil
            }
            let now = Date()
            guard now.timeIntervalSince(asked) <= budget, now < claim.deadlineAt else { return nil }
            return answer
        }
        guard let context = currentDeviceLinkContext(origin: origin),
              context.accountID == claim.link.accountID, context.instanceID == claim.link.instanceID,
              let controller = runtimeController
        else {
            return nil
        }
        // The page's time ends here, on the wall clock, whatever else ran.
        let asked = Date()
        let answer = await controller.askPageForHealthApproval(
            origin: origin, navigationEpoch: context.document.navigationEpoch,
            webViewIdentity: context.document.webViewIdentity, id: claim.id, metrics: request.metrics,
            displayID: displayID, timeout: budget
        )
        guard currentDeviceLinkContext(origin: origin) == context, deviceLink.isCurrent(claim.link) else { return nil }
        let now = Date()
        guard now.timeIntervalSince(asked) <= budget, now < claim.deadlineAt else { return nil }
        return HealthPageAnswer.parse(wire: answer, now: now)
    }

    // MARK: AI-service consent & Account-page Apple Health

    var privacyPolicyControlPlaneURL: URL {
        controlPlane.baseURL
    }

    private func resolvedAIServiceDiscovery() -> any AIServiceDiscovering {
        aiServiceDiscoveryOverride ?? liveAIServiceDiscovery
    }

    private func resolvedHealthAccountAPI() -> any HealthAccountAPIClient {
        healthAccountAPIOverride ?? liveAIServiceDiscovery
    }

    private func aiConsentAccountEvent(_ event: HealthAccountEvent) {
        switch event {
        case .signedOut:
            // Sign-out (by hand, by avibe.bot's word, or account deletion) clears
            // all stored AI-service consent and other people's Avibe source names
            // on the same path that clears the account's cookies.
            if let accountID = sessionCoordinator.currentAccount?.id {
                aiConsentStore.clearAccount(accountID)
            }
            aiConsentStore.clearAll()
        case .authenticated(let accountID, _):
            if let store = aiConsentStore as? AIConsentStore {
                store.retainOnlyAccount(accountID)
            }
        case .authorizationUnavailable:
            break
        }
    }

    /// Waits for any in-flight AI-service discovery started by `session.selectInstance`
    /// so the tapped instance row keeps its working indicator until the consent sheet
    /// appears or the Avibe opens.
    func waitForAIConsentDiscovery() async {
        await aiConsentTask?.value
    }

    /// Answers the native "Before you start" consent sheet (`true` = Agree and Continue,
    /// `false` = Not Now).
    func answerAIConsent(_ accepted: Bool) {
        let pending = aiConsentPendingOpen
        aiConsentTask?.cancel()
        aiConsentTask = nil
        aiConsentPendingOpen = nil
        aiConsentPrompt = nil
        guard let pending else { return }
        if accepted {
            guard sessionCoordinator.keepsSelectedRuntime(pending.runtime) else { return }
            aiConsentStore.recordConsent(
                accountID: pending.runtime.account.id,
                instanceID: pending.runtime.instance.id,
                result: pending.result
            )
            // Reading the consent sheet must not expire a notification, shortcut, or
            // Live Activity tap that opened this Avibe.
            if let existingPush = pendingPushOpened,
               existingPush.accountID == pending.runtime.account.id,
               existingPush.instanceOrigin == WebOrigin(url: pending.runtime.instance.url)?.serialized
            {
                let refreshed = PendingPushOpened(
                    id: existingPush.id,
                    accountID: existingPush.accountID,
                    instanceOrigin: existingPush.instanceOrigin,
                    url: existingPush.url,
                    runtimeIdentity: runtimeIdentity + 1,
                    createdAt: pushOpenedNow()
                )
                pendingPushOpened = refreshed
                pendingPushOpenedExpiryTask?.cancel()
                let lifetime = pushOpenedLifetime
                pendingPushOpenedExpiryTask = Task { [weak self] in
                    try? await Task.sleep(for: .seconds(lifetime))
                    guard !Task.isCancelled else { return }
                    self?.expirePendingPushOpened(id: refreshed.id)
                }
            }
            let accountID = pending.runtime.account.id
            let instanceID = pending.runtime.instance.id
            Task { @MainActor [weak self] in
                guard let self else { return }
                await self.syncVoiceConsentAfterAcceptance(
                    runtime: pending.runtime,
                    voice: pending.result.voice,
                    speechKeyWasAlreadyAccepted: pending.speechKeyWasAlreadyAccepted
                )
                guard self.sessionCoordinator.keepsSelectedRuntime(pending.runtime) else { return }
                // Open the Avibe immediately; never hold the opening behind kept voice takes.
                _ = self.openRuntimeAfterAIConsent(
                    pending.runtime,
                    loadReason: pending.loadReason,
                    startURL: pending.startURL
                )
                Task { @MainActor [weak self] in
                    await self?.onAIConsentGranted(accountID, instanceID)
                }
            }
        } else {
            // Not now: nothing of that Avibe is loaded, nothing is written to the home
            // (other than any OIDC session established to read its services); return to
            // the list and forget any pending Health continuation.
            clearPendingPushOpened()
            pendingAccountHealthConnect = nil
            runtimeOpenNotice = nil
            runtimeOpenAttempt = nil
            cancelRuntimeOpenTimers()
            stopRuntime()
            route = .onboarding(.instances)
        }
    }

    /// Writes `PUT /api/asr/consent` (`{"choice":"granted"}`) once after the user says yes
    /// and before the page loads:
    /// - Sets the pending mark BEFORE the PUT so an app kill mid-PUT retries at next open.
    /// - Writes when `consent: null`, OR when `consent: "declined"` and this sheet's speech
    ///   row was NEW to the account (not previously accepted on this phone).
    /// - Never writes over `"declined"` if the user had already accepted that speech key earlier
    ///   and turned speech off in Settings.
    private func syncVoiceConsentAfterAcceptance(
        runtime: MobileRuntimeContext,
        voice: AIVoiceObservation,
        speechKeyWasAlreadyAccepted: Bool
    ) async {
        let accountID = runtime.account.id
        let instanceID = runtime.instance.id
        guard voice.needsServerGrantWrite(speechKeyWasAlreadyAccepted: speechKeyWasAlreadyAccepted) else {
            if voice.consent == .granted {
                aiConsentStore.markVoiceConsentWritten(accountID: accountID, instanceID: instanceID)
            } else {
                aiConsentStore.clearVoiceConsentPendingWrite(accountID: accountID, instanceID: instanceID)
            }
            return
        }
        guard let origin = WebOrigin(url: runtime.instance.url) else { return }
        // Persist the pending mark BEFORE sending the PUT so an abrupt termination cannot lose it.
        aiConsentStore.markVoiceConsentPendingWrite(accountID: accountID, instanceID: instanceID)
        let wrote = await resolvedAIServiceDiscovery().grantVoiceConsent(
            accountID: accountID,
            instanceID: instanceID,
            origin: origin,
            storeIdentifier: runtime.websiteDataStoreID,
            timeout: .seconds(2)
        )
        if wrote {
            aiConsentStore.markVoiceConsentWritten(accountID: accountID, instanceID: instanceID)
        }
    }

    private func refreshAIServicesInBackground(for runtime: MobileRuntimeContext) {
        guard let origin = WebOrigin(url: runtime.instance.url) else { return }
        aiConsentBackgroundRefreshTask?.cancel()
        let accountID = runtime.account.id
        let instanceID = runtime.instance.id
        let storeID = runtime.websiteDataStoreID
        let discovery = resolvedAIServiceDiscovery()
        aiConsentBackgroundRefreshTask = Task { @MainActor [weak self] in
            let result = await discovery.discover(
                accountID: accountID,
                instanceID: instanceID,
                origin: origin,
                storeIdentifier: storeID,
                allowSessionBootstrap: false,
                prepareRoute: nil,
                timeout: .seconds(5)
            )
            guard !Task.isCancelled, let self else { return }
            var effectiveResult = result
            // Retry a previously failed speech-consent write at most once per opening,
            // and ONLY while the home still says `consent: null`. Never retry over `declined`.
            if self.aiConsentStore.hasPendingVoiceConsentWrite(accountID: accountID, instanceID: instanceID) {
                switch result.voice.consent {
                case .notAsked where result.voice.available:
                    let wrote = await discovery.grantVoiceConsent(
                        accountID: accountID,
                        instanceID: instanceID,
                        origin: origin,
                        storeIdentifier: storeID,
                        timeout: .seconds(2)
                    )
                    if wrote {
                        self.aiConsentStore.markVoiceConsentWritten(accountID: accountID, instanceID: instanceID)
                        // Reflect the successful write so `updateLastKnownServices` does not
                        // mistake this pre-write `consent: null` snapshot for a raised disclosure.
                        effectiveResult = result.withVoiceConsent(.granted)
                    }
                case .granted:
                    self.aiConsentStore.markVoiceConsentWritten(accountID: accountID, instanceID: instanceID)
                case .declined, .olderAvibe:
                    self.aiConsentStore.clearVoiceConsentPendingWrite(accountID: accountID, instanceID: instanceID)
                case .unavailable, .notAsked:
                    break
                }
            }
            self.aiConsentStore.updateLastKnownServices(
                accountID: accountID,
                instanceID: instanceID,
                result: effectiveResult
            )
        }
    }

    /// Read-only Apple Health status for the Account page's Apple Health row.
    func healthAccountStatus() -> HealthAccountStatus {
        resolvedHealthAccountSnapshot().status
    }

    func resolvedHealthAccountSnapshot() -> (status: HealthAccountStatus, form: HealthAccountSheetForm?) {
        let accountID = sessionCoordinator.currentAccount?.id
        let instances = sessionCoordinator.currentInstances
        let selectedID = sessionCoordinator.selectedInstance?.id
        let available = healthDataAvailableProvider()
        if let healthSync {
            return healthSync.accountStatus(
                accountID: accountID,
                instances: instances,
                selectedInstanceID: selectedID,
                healthDataAvailable: available
            )
        }
        return HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: available,
                accountID: accountID,
                instances: instances,
                selectedInstanceID: selectedID,
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )
    }

    /// Presents the native Apple Health sheet from the Account page and resolves
    /// with the refreshed `HealthAccountStatus` once the sheet closes.
    func openHealthFromAccount() async -> HealthAccountStatus {
        let resolved = resolvedHealthAccountSnapshot()
        guard let form = resolved.form else {
            return resolved.status
        }
        if let existing = accountHealthSheetContinuation {
            accountHealthSheetContinuation = nil
            existing.resume(returning: resolved.status)
        }
        return await withCheckedContinuation { continuation in
            accountHealthSheetContinuation = continuation
            accountHealthSheet = form
        }
    }

    func dismissAccountHealthSheet() {
        guard !isAccountHealthConnecting else { return }
        accountHealthSheet = nil
        finishAccountHealthSheet()
    }

    private func finishAccountHealthSheet() {
        guard let continuation = accountHealthSheetContinuation else { return }
        accountHealthSheetContinuation = nil
        continuation.resume(returning: healthAccountStatus())
    }

    private func clearActiveAccountHealthConnect() {
        activeAccountHealthConnectExpiryTask?.cancel()
        activeAccountHealthConnectExpiryTask = nil
        activeAccountHealthConnect = nil
        healthSync?.setAccountPreApprovedRequestID(nil)
    }

    private func finishAccountHealthClaim(requestID: String) {
        guard activeAccountHealthConnect?.requestID == requestID else { return }
        clearActiveAccountHealthConnect()
        finishAccountHealthSheet()
    }

    private func scheduleAccountHealthClaimExpiry(requestID: String, deadlineAt: Date) {
        guard activeAccountHealthConnect?.requestID == requestID else { return }
        activeAccountHealthConnectExpiryTask?.cancel()
        let remaining = max(0, deadlineAt.timeIntervalSinceNow)
        activeAccountHealthConnectExpiryTask = Task { @MainActor [weak self] in
            if remaining > 0 {
                try? await Task.sleep(for: .seconds(remaining))
            }
            guard !Task.isCancelled else { return }
            self?.finishAccountHealthClaim(requestID: requestID)
        }
    }

    /// Called when the owner taps Allow and Continue on `HealthConsentView`
    /// opened from the Account page. Keeps the sheet up with a working button
    /// until the request exists on the home (or falls back to opening the Avibe).
    func confirmAccountHealthConnect() {
        guard !isAccountHealthConnecting,
              case .ownerNotConnected(let target, _) = accountHealthSheet
        else {
            dismissAccountHealthSheet()
            return
        }
        isAccountHealthConnecting = true
        Task { @MainActor [weak self] in
            await self?.runAccountHealthConnect(target: target)
        }
    }

    private func runAccountHealthConnect(target: HealthConnectionTarget) async {
        guard let origin = WebOrigin.parseConfigured(target.origin) else {
            isAccountHealthConnecting = false
            accountHealthSheet = nil
            healthSync?.notice = "health.connection_failed"
            finishAccountHealthSheet()
            return
        }
        let voiceTarget = VoiceCaptureTarget(
            accountID: target.accountID,
            instanceID: target.instanceID,
            origin: origin,
            storeIdentifier: websiteDataStore.identifier
        )
        // A phone only acquires its device link after opening an Avibe at least once.
        // If this phone has no usable device link yet (e.g. sign-in straight to Account
        // > Apple Health > Allow), remember the wanted connection in memory, open that
        // Avibe (with its "Before you start" question first), and automatically carry
        // on with `requestSelfHealthConnect` + claim as soon as its device link is usable.
        if deviceLink.use(accountID: target.accountID, instanceID: target.instanceID) == nil {
            pendingAccountHealthConnect = target
            isAccountHealthConnecting = false
            accountHealthSheet = nil
            finishAccountHealthSheet()
            let opened = openInstance(
                accountID: target.accountID,
                instanceOrigin: target.origin,
                path: "/"
            )
            if !opened {
                pendingAccountHealthConnect = nil
                healthSync?.notice = "health.connection_failed"
            }
            return
        }

        await executeAccountHealthConnect(target: target, voiceTarget: voiceTarget, fromAccountSheet: true)
    }

    private func executeAccountHealthConnect(
        target: HealthConnectionTarget,
        voiceTarget: VoiceCaptureTarget,
        fromAccountSheet: Bool
    ) async {
        let outcome = await resolvedHealthAccountAPI().requestSelfHealthConnect(
            target: voiceTarget,
            timeout: 10
        )
        switch outcome {
        case .request(let requestID):
            if fromAccountSheet {
                isAccountHealthConnecting = false
                accountHealthSheet = nil
            }
            // If Account is presented over a live runtime, dismiss the Account sheet
            // so HealthConsentHost on RootView is never blocked if a second sheet
            // (replacing another phone) or Apple's HealthKit sheet needs to present.
            var dismissedCoveringSheet = false
            if case .accountOverBrowser = route {
                _ = returnToRuntime()
                dismissedCoveringSheet = true
            }
            if fromAccountSheet, accountSheetDismissDelay > .zero {
                try? await Task.sleep(for: dismissedCoveringSheet ? accountSheetDismissDelay : .milliseconds(150))
            }
            // Keep `activeAccountHealthConnect` alive until `HealthRequestClaimHandler.handle`
            // finishes (`finishAccountHealthClaim`), not merely until `claimExact` hands off.
            activeAccountHealthConnect = (target: target, requestID: requestID)
            healthSync?.setAccountPreApprovedRequestID(requestID)
            let opened = await deviceRequests.claimExact(
                requestID: requestID,
                instanceID: target.instanceID,
                operation: .healthConnect,
                target: (target.accountID, target.origin),
                stillWanted: { [weak self] in
                    self?.activeAccountHealthConnect?.requestID == requestID
                },
                userInitiated: true
            )
            if !opened, activeAccountHealthConnect?.requestID == requestID {
                clearActiveAccountHealthConnect()
                if fromAccountSheet {
                    finishAccountHealthSheet()
                }
            }
        case .alreadyConnected:
            if fromAccountSheet {
                isAccountHealthConnecting = false
                accountHealthSheet = nil
                finishAccountHealthSheet()
            }
        case .olderHome:
            // An older home without `/api/devices/self/health-connect` (404/405):
            // stage the connect sentence in the main Bot's composer draft BEFORE
            // opening the main Bot chat so it loads straight into the field.
            _ = await resolvedHealthAccountAPI().stageMainBotHealthDraft(
                target: voiceTarget,
                text: HealthDraftStaging.localizedConnectPrompt(),
                timeout: 8
            )
            if fromAccountSheet {
                isAccountHealthConnecting = false
                accountHealthSheet = nil
                finishAccountHealthSheet()
            }
            _ = openInstance(
                accountID: target.accountID,
                instanceOrigin: target.origin,
                path: OpenMainBotIntent.path
            )
        case .signInRequired:
            if fromAccountSheet {
                // The phone's session at the home has lapsed while its link still exists:
                // remember the wish once, open that Avibe to refresh its session, and carry
                // on automatically once it finishes loading.
                pendingAccountHealthConnect = target
                isAccountHealthConnecting = false
                accountHealthSheet = nil
                finishAccountHealthSheet()
                let opened = openInstance(
                    accountID: target.accountID,
                    instanceOrigin: target.origin,
                    path: "/"
                )
                if !opened {
                    pendingAccountHealthConnect = nil
                    healthSync?.notice = "health.connection_failed"
                }
            } else {
                healthSync?.notice = "health.connection_failed"
            }
        case .forbidden, .unavailable:
            if fromAccountSheet {
                isAccountHealthConnecting = false
                accountHealthSheet = nil
                finishAccountHealthSheet()
            }
            healthSync?.notice = "health.connection_failed"
        }
    }

    /// Continues a pending Account-initiated Health connection once the target Avibe
    /// has opened and its device link has become usable. Runs at most once; forgotten on
    /// "Not Now", switching to another Avibe, sign-out, or failure.
    private func continuePendingAccountHealthConnectIfReady(instanceID: String) async {
        guard let target = pendingAccountHealthConnect,
              target.instanceID == instanceID,
              let accountID = sessionCoordinator.settledAccountID,
              target.accountID == accountID,
              case .browser(let runtime) = route,
              runtime.account.id == accountID,
              runtime.instance.id == instanceID,
              deviceLink.use(accountID: accountID, instanceID: instanceID) != nil,
              let origin = WebOrigin.parseConfigured(target.origin)
        else {
            return
        }
        // Consume once so a failure or subsequent manifest never repeats it.
        pendingAccountHealthConnect = nil
        let voiceTarget = VoiceCaptureTarget(
            accountID: target.accountID,
            instanceID: target.instanceID,
            origin: origin,
            storeIdentifier: websiteDataStore.identifier
        )
        await executeAccountHealthConnect(
            target: target,
            voiceTarget: voiceTarget,
            fromAccountSheet: false
        )
    }

    /// A confirming manifest sweep Health asked for, while it runs.
    private var healthLinkConfirmation: Task<Void, Never>?

    /// The current grant and history frontier of `instanceID`'s link, to
    /// Health, rechecked against the link current when it is delivered.
    private func deliverHealthProjection(instanceID: String) async {
        guard let healthSync, let accountID = sessionCoordinator.settledAccountID,
              let projection = deviceRequests.health(accountID: accountID, instanceID: instanceID)
        else {
            return
        }
        await healthSync.channelManifest(
            accountID: accountID, instanceID: instanceID, origin: projection.link.origin,
            link: "\(projection.link.deviceID)#\(projection.link.linkEpoch)",
            grantID: projection.grantID, history: projection.history
        )
    }

    deinit {
        pendingSystemSchedule?.expiryTask?.cancel()
        for observer in runtimeOpenLifecycleObservers {
            runtimeOpenNotificationCenter.removeObserver(observer)
        }
    }

    func registerRuntimeController(
        _ controller: WebViewController,
        for runtime: MobileRuntimeContext,
        attemptID: Int? = nil
    ) {
        let attemptID = attemptID ?? runtimeIdentity
        // The bridge announces the channel exactly when this App does.
        assert(controller.deviceLinkEnabled == deviceChannelEnabled, "the bridge and the App disagree on the device channel")
        // The view makes its WebView right after the open, while the push
        // update that open started may already be running: that request
        // keeps the selection, so it does not abandon the browser.
        guard
            attemptID == runtimeIdentity,
            runtimeOpenAttempt?.id == attemptID,
            runtimeOpenAttempt?.runtime == runtime,
            route == .browser(runtime),
            sessionCoordinator.keepsSelectedRuntime(runtime)
        else {
            recordRuntimeReleaseBarrier(
                controller.invalidateForAccountTransition()
            )
            if runtimeOpenAttempt?.id == attemptID,
               route == .browser(runtime)
            {
                // This browser is abandoned without `stopRuntime()`, so the
                // direct selection made for it ends here. A WebView that
                // arrives late for an older runtime does not reach this
                // branch and leaves the newer runtime's selection alone.
                retireRuntimeOpenForAccountTransition()
                directPathController?.runtimeDidStop()
                route = .onboarding(.instances)
            }
            return
        }
        runtimeController = controller
    }

    func recordRuntimeReleaseBarrier(
        _ barrier: WebsiteDataStoreReleaseBarrier
    ) {
        pendingRuntimeReleaseBarriers.removeAll(where: \.isReleased)
        guard !barrier.isReleased else {
            return
        }
        pendingRuntimeReleaseBarriers.append(barrier)
    }

    /// Covers the live runtime with the bundled instances sheet. The runtime
    /// remains selected and its document is not released, including when the
    /// runtime currently shows its native load-failure screen.
    func showAccount() {
        showRuntimeSheet(startScreen: .sheet, fallback: .account)
    }

    /// A Google, GitHub or Apple sign-in tapped inside an instance page: that page asked avibe.bot to
    /// sign in, so the App's avibe.bot session has lapsed. Reading it settles that the
    /// explicit way (a `401` signs out and the App shows its own sign-in screen, which offers
    /// Google, GitHub and Apple); a session that still reads signed in shows the instance list.
    func showSignIn() {
        Task { @MainActor [weak self] in
            guard let self else { return }
            let state = try? await self.sessionCoordinator.refresh()
            if case .signedIn = state {
                self.showInstancePicker()
            }
        }
    }

    func showAccountRoot() {
        showRuntimeSheet(startScreen: .sheetAccount, fallback: .account)
    }

    func showInstances() {
        showRuntimeSheet(startScreen: .sheetInstances, fallback: .instances)
    }

    /// App metadata is read by the Runtime on document load. The catalog,
    /// rather than the runtime's creation-time snapshot, owns its display name.
    func connectHealth(requestID: String, pairingCode: String, origin: WebOrigin, options: HealthConnectionOptions) async -> String {
        guard !route.coversRuntime, let healthSync else { return "failed" }
        return await healthSync.connect(requestID: requestID, pairingCode: pairingCode, origin: origin, options: options)
    }

    private var liveActivityTarget: TurnActivityCoordinator.Target? {
        guard let account = sessionCoordinator.currentAccount,
              let instance = sessionCoordinator.selectedInstance,
              let origin = WebOrigin(url: instance.url) else { return nil }
        return .init(
            accountID: account.id,
            instanceOrigin: origin.serialized,
            storeID: websiteDataStore.identifier,
            instanceID: instance.id
        )
    }

    func handleLiveActivity(_ request: NativeBridgeRequest, origin: WebOrigin) async throws -> [String: Any] {
        guard let runtime = route.runtime, sessionCoordinator.isSelectedRuntime(runtime),
              let target = liveActivityTarget, target.instanceOrigin == origin.serialized else {
            throw NativeBridgeError.forbidden
        }
        switch request.method {
        case .liveActivitySetting:
            guard request.params.isEmpty else { throw NativeBridgeError.invalidRequest }
            return turnActivities.setting()
        case .liveActivitySetSetting:
            guard request.params.count == 1,
                  let value = request.params["enabled"] as? NSNumber,
                  CFGetTypeID(value) == CFBooleanGetTypeID() else { throw NativeBridgeError.invalidRequest }
            await turnActivities.setSetting(value.boolValue)
            return turnActivities.setting()
        case .liveActivityObserve:
            if request.params.count == 1, request.params["sessionId"] is NSNull {
                await turnActivities.observe(nil)
            } else {
                let allowedKeys: Set<String> = ["sessionId", "agentName", "sessionTitle", "running", "partner", "avatar"]
                guard (4...6).contains(request.params.count),
                      Set(request.params.keys).isSubset(of: allowedKeys),
                      let sessionID = request.params["sessionId"] as? String, !sessionID.isEmpty, sessionID.count <= 256,
                      let name = request.params["agentName"] as? String, !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                      request.params["sessionTitle"] is String || request.params["sessionTitle"] is NSNull,
                      let running = request.params["running"] as? NSNumber,
                      CFGetTypeID(running) == CFBooleanGetTypeID() else { throw NativeBridgeError.invalidRequest }
                var partner = false
                if let rawPartner = request.params["partner"] {
                    guard let boolVal = rawPartner as? NSNumber,
                          CFGetTypeID(boolVal) == CFBooleanGetTypeID() else { throw NativeBridgeError.invalidRequest }
                    partner = boolVal.boolValue
                }
                let avatar = try Self.parseObservationAvatar(request.params["avatar"])
                await turnActivities.observe(.init(
                    sessionID: sessionID,
                    agentName: name,
                    sessionTitle: request.params["sessionTitle"] as? String,
                    running: running.boolValue,
                    target: target,
                    partner: partner,
                    avatar: partner ? avatar : nil
                ))
            }
            return ["ok": true]
        case .liveActivityOpenSettings:
            guard request.params.isEmpty else { throw NativeBridgeError.invalidRequest }
            await UIApplication.shared.open(URL(string: UIApplication.openSettingsURLString)!)
            return ["ok": true]
        default: throw NativeBridgeError.unsupported
        }
    }

    private static func parseObservationAvatar(_ raw: Any?) throws -> TurnActivityCoordinator.ObservationAvatar? {
        guard let raw, !(raw is NSNull) else { return nil }
        guard let dict = raw as? [String: Any],
              let kind = dict["kind"] as? String else { throw NativeBridgeError.invalidRequest }
        switch kind {
        case "mascot":
            guard dict.count == 1 else { throw NativeBridgeError.invalidRequest }
            return .mascot
        case "emoji":
            guard dict.count == 3,
                  let emoji = dict["emoji"] as? String, !emoji.isEmpty, emoji.utf8.count <= 32,
                  let hueNum = dict["hue"] as? NSNumber,
                  CFGetTypeID(hueNum) != CFBooleanGetTypeID() else { throw NativeBridgeError.invalidRequest }
            return .emoji(emoji, hue: hueNum.intValue)
        case "image":
            guard dict.count == 2,
                  let url = dict["url"] as? String,
                  url.hasPrefix("/"), !url.hasPrefix("//"), url.count <= 512 else { throw NativeBridgeError.invalidRequest }
            return .imageURL(url)
        default:
            throw NativeBridgeError.invalidRequest
        }
    }

    /// This callback must not enqueue a Task before Activity.request.
    private func liveActivityWillDeactivate() {
        guard !route.coversRuntime else { return }
        let target = liveActivityTarget
        let registrationID = target.flatMap {
            nativePushCoordinator.liveActivityRegistrationID(
                accountID: $0.accountID, instanceOrigin: $0.instanceOrigin)
        }
        turnActivities.willDeactivate(
            registrationID: registrationID,
            target: target,
            confirmed: hasCompletedBootstrap)
    }

    func openLiveActivity(_ url: URL) {
        guard TurnActivityAttributes.activityID(from: url) != nil else { return }
        guard !holdsInstanceOpens else { pendingInstanceOpen = .liveActivity(url); return }
        guard let attributes = turnActivities.attributes(for: url) else { return }
        let pathComponent = attributes.sessionID.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? ""
        if let target = liveActivityTarget, target.accountID == attributes.accountID,
           target.instanceOrigin == attributes.instanceOrigin {
            openSelectedInstance(path: "/chat/" + pathComponent)
        } else {
            _ = openInstance(accountID: attributes.accountID, instanceOrigin: attributes.instanceOrigin,
                             path: "/chat/" + pathComponent)
        }
    }

    /// The name the account's list gives the instance `id`.
    func instanceName(id: String) -> String? {
        sessionCoordinator.currentInstances.first { $0.id == id }?.name
    }

    func selectedInstanceName() -> String? {
        guard let runtime = route.runtime,
              sessionCoordinator.isSelectedRuntime(runtime) else { return nil }
        return sessionCoordinator.currentInstances.first {
            $0.id == runtime.instance.id
                && WebOrigin(url: $0.url) == WebOrigin(url: runtime.instance.url)
        }?.name
    }

    func systemScheduleCapabilities(origin: WebOrigin) -> [String: Any]? {
        guard currentSystemScheduleContext(origin: origin) != nil else {
            return nil
        }
        return systemScheduleCoordinator.capabilities().jsonObject
    }

    /// Called synchronously by NativeBridge admission, before its Task exists.
    func captureSystemScheduleAdmission(origin: WebOrigin) -> SystemScheduleAdmission? {
        switch resolveCurrentSystemScheduleContext(origin: origin) {
        case .available(let context): return .authorized(context)
        case .localStateUnavailable: return .localStateUnavailable
        case .localStateWriteFailed(let instanceID):
            // A live request already has an immutable admitted context. Keep
            // it only for cancel control, after checking the same document
            // authority again; create still returns the typed write failure.
            let controlContext = pendingSystemSchedule.flatMap {
                isCurrentSystemScheduleContext($0.context) ? $0.context : nil
            }
            return .localStateWriteFailed(instanceID: instanceID, controlContext: controlContext)
        case .invalid: return nil
        }
    }

    private func isCurrentSystemScheduleContext(_ context: SystemScheduleContext) -> Bool {
        if let link = context.link {
            // Claimed over the device channel: current while that link is,
            // on the same account and management owner, whatever page shows.
            guard deviceLink.isCurrent(link),
                  sessionCoordinator.currentAccount?.id == context.accountID,
                  link.accountID == context.accountID
            else { return false }
            return systemScheduleCoordinator.isActive(owner: context.owner)
        }
        guard let url = URL(string: context.origin),
              let origin = WebOrigin(url: url, requiresHTTPS: false),
              case .browser(let runtime) = route,
              sessionCoordinator.isSelectedRuntime(runtime),
              runtime.account.id == context.accountID,
              sessionCoordinator.currentAccount?.id == context.accountID,
              runtime.instance.id == context.instanceID,
              WebOrigin(url: runtime.instance.url) == origin,
              runtimeIdentity == context.runtimeIdentity,
              runtimeController?.primaryScheduleWebViewIdentity == context.webViewIdentity,
              runtimeController?.trustedPrimaryScheduleNavigationEpoch(origin: origin) == context.navigationEpoch,
              !deviceLink.isMarkedV1(accountID: context.accountID, instanceID: context.instanceID)
        else { return false }
        return systemScheduleCoordinator.isActive(owner: context.owner)
    }

    /// `presented` is called once the confirmation is on screen (a request
    /// claimed over the device channel reports it).
    func requestSystemSchedule(
        _ request: SystemScheduleRequest,
        admission: SystemScheduleAdmission,
        presented: (() -> Void)? = nil
    ) async -> [String: Any] {
        let context: SystemScheduleContext
        switch admission {
        case .authorized(let captured): context = captured
        case .localStateUnavailable:
            return systemScheduleCoordinator.localStateUnavailable(request).jsonObject
        case .localStateWriteFailed:
            return systemScheduleCoordinator.localStateWriteFailed(request).jsonObject
        }
        if let failure = systemScheduleCoordinator.persistenceFailure(request, context: context) {
            return failure.jsonObject
        }
        guard request.instanceID == context.instanceID, isCurrentSystemScheduleContext(context) else {
            return systemScheduleReceipt(
                request,
                state: .staleContext,
                code: "stale_context",
                message: "The request no longer belongs to the selected account, instance, and Runtime."
            ).jsonObject
        }
        Task { @MainActor in
            await systemScheduleCoordinator.retryPendingCleanup(
                excludingOperationID: request.operationID, context: context)
        }
        if let existing = systemScheduleCoordinator.prepare(
            request,
            context: context
        ) {
            return existing.jsonObject
        }
        if let pending = pendingSystemSchedule {
            if pending.request.operationID == request.operationID {
                guard pending.request.hasSameIntent(as: request),
                      pending.context.hasSameOwner(as: context)
                else {
                    return systemScheduleReceipt(
                        request,
                        state: .failed,
                        code: "operation_conflict",
                        message: "This operation ID already belongs to a different system schedule."
                    ).jsonObject
                }
                if pending.isSubmitting {
                    return await systemScheduleCoordinator.schedule(
                        request, context: context,
                        creationFence: { [weak self] in self?.systemScheduleCreationFence(pending) ?? .staleContext },
                        postWriteFence: { [weak self] in self?.systemSchedulePostWriteFence(pending) ?? .staleContext }
                    ).jsonObject
                }
                if systemScheduleConfirmation?.id == pending.id {
                    presented?()
                }
                let receipt = await withCheckedContinuation {
                    (continuation: CheckedContinuation<SystemScheduleReceipt, Never>) in
                    pending.retryContinuations.append(
                        (requestID: request.requestID, continuation: continuation)
                    )
                }
                return receipt.jsonObject
            }
            return systemScheduleReceipt(
                request,
                state: .failed,
                code: "confirmation_in_progress",
                message: "Confirm or cancel the system schedule already shown on this iPhone."
            ).jsonObject
        }
        if systemScheduleCoordinator.requiresRecovery(request, context: context) {
            return await recoverSystemSchedule(request, context: context).jsonObject
        }
        // One decision at a time: not while a Health one is up (the channel's).
        if deviceChannelEnabled, healthSync?.consentInProgress == true {
            return systemScheduleReceipt(
                request,
                state: .failed,
                code: "confirmation_in_progress",
                message: "Answer the Health request already shown on this iPhone."
            ).jsonObject
        }
        let now = systemScheduleNow()
        guard request.expiresAt > now else {
            return systemScheduleCoordinator.finishWithoutEffect(
                request,
                context: context,
                state: .expired,
                code: "expired",
                message: "The system schedule request expired before confirmation."
            ).jsonObject
        }
        guard request.fireAt > now else {
            return systemScheduleCoordinator.finishWithoutEffect(
                request,
                context: context,
                state: .failed,
                code: "fire_time_in_past",
                message: "The requested time has already passed."
            ).jsonObject
        }

        let receipt = await withCheckedContinuation {
            (continuation: CheckedContinuation<SystemScheduleReceipt, Never>) in
            let id = UUID()
            let pending = PendingSystemSchedule(
                id: id,
                request: request,
                context: context,
                continuation: continuation
            )
            pendingSystemSchedule = pending
            systemScheduleConfirmation = SystemScheduleConfirmation(
                id: id,
                request: request,
                instanceName: context.link == nil
                    ? selectedInstanceName() ?? request.instanceID
                    : instanceName(id: request.instanceID) ?? request.instanceID,
                isSubmitting: false,
                canDefer: context.link != nil
            )
            presented?()
            let delay = max(0, request.expiresAt.timeIntervalSince(now))
            pending.expiryTask = Task { @MainActor [weak self, weak pending] in
                try? await Task.sleep(for: .seconds(delay))
                guard !Task.isCancelled,
                      let self,
                      let pending,
                      self.pendingSystemSchedule === pending
                else {
                    return
                }
                if pending.isSubmitting {
                    return
                }
                self.finishSystemSchedule(
                    pending,
                    receipt: self.systemScheduleCoordinator.finishWithoutEffect(
                        pending.request,
                        context: pending.context,
                        state: .expired,
                        code: "expired",
                        message: "The system schedule request expired before it was created."
                    )
                )
            }
        }
        return receipt.jsonObject
    }

    private func recoverSystemSchedule(
        _ request: SystemScheduleRequest,
        context: SystemScheduleContext
    ) async -> SystemScheduleReceipt {
        await withCheckedContinuation {
            (continuation: CheckedContinuation<SystemScheduleReceipt, Never>) in
            let pending = PendingSystemSchedule(
                id: UUID(),
                request: request,
                context: context,
                continuation: continuation
            )
            pending.isSubmitting = true
            pendingSystemSchedule = pending
            Task { @MainActor [weak self, weak pending] in
                guard let self, let pending else { return }
                let receipt = await self.systemScheduleCoordinator.schedule(
                    pending.request,
                    context: pending.context,
                    creationFence: { [weak self, weak pending] in
                        guard let self, let pending else { return .staleContext }
                        return self.systemScheduleCreationFence(pending)
                    },
                    postWriteFence: { [weak self, weak pending] in
                        guard let self, let pending else { return .staleContext }
                        return self.systemSchedulePostWriteFence(pending)
                    }
                )
                guard self.pendingSystemSchedule === pending else {
                    return
                }
                self.finishSystemSchedule(pending, receipt: receipt)
            }
        }
    }

    /// The old bridge's D1 gate, on the live runtime controller.
    private lazy var legacyBridgeGate = LegacyBridgeGate(
        isMarked: { [weak self] accountID, instanceID in
            self?.deviceLink.isMarkedV1(accountID: accountID, instanceID: instanceID) ?? true
        },
        isVerified: { [weak self] context in
            guard let controller = self?.runtimeController, let webView = context.webViewIdentity else { return false }
            return controller.primaryScheduleWebViewIdentity == webView
                && controller.verifiedDocumentEpoch == context.navigationEpoch
        },
        readEvidence: { [weak self] _ in await self?.runtimeController?.legacyVersionEvidence() },
        isCurrent: { [weak self] context in self?.isCurrentSystemScheduleContext(context) == true }
    )

    /// Whether the old page-driven bridge may act for `context`'s document:
    /// as it always was until this App announces the device channel.
    private func pageBridgeMayAct(_ context: SystemScheduleContext) async -> Bool {
        guard deviceChannelEnabled else { return true }
        return await legacyBridgeGate.mayAct(context)
    }

    /// The old bridge's `systemSchedule.request`; nil refuses it.
    func requestPageSystemSchedule(
        _ request: SystemScheduleRequest, admission: SystemScheduleAdmission
    ) async -> [String: Any]? {
        if case .authorized(let context) = admission, !(await pageBridgeMayAct(context)) { return nil }
        return await requestSystemSchedule(request, admission: admission)
    }

    /// The old bridge's `systemSchedule.cancel`; nil refuses it.
    func cancelPageSystemSchedule(
        _ request: SystemScheduleCancelRequest, admission: SystemScheduleAdmission
    ) async -> [String: Any]? {
        switch admission {
        case .authorized(let context), .localStateWriteFailed(_, controlContext: .some(let context)):
            guard await pageBridgeMayAct(context) else { return nil }
        case .localStateUnavailable, .localStateWriteFailed:
            break
        }
        return await cancelSystemSchedule(request, admission: admission)
    }

    /// A schedule request claimed over the device channel (#4510): the
    /// same confirmation, ledger and receipt as the page's, bound to the
    /// link. The ledger's management owner is the account's, not the
    /// link's, so an item set over an earlier link of this iPhone and
    /// account stays cancellable over a new one.
    private func carryOutScheduleClaim(_ claim: DeviceRequestClaim, reporter: DeviceRequestReporter) async {
        guard let owner = systemScheduleCoordinator.managementOwner(accountID: claim.link.accountID) else {
            // The local ledger cannot be read: left to its lease.
            return
        }
        let context = SystemScheduleContext(owner: owner, link: claim.link)
        let receipt: [String: Any]?
        if let request = SystemScheduleClaim.request(from: claim) {
            receipt = await requestSystemSchedule(
                request, admission: .authorized(context),
                presented: {
                    reporter.didPresent(claim)
                    Task { await reporter.presented(claim) }
                }
            )
            if (receipt?["error"] as? [String: Any])?["code"] as? String == "deferred" {
                reporter.deferLease(claim)
                return
            }
        } else if let cancel = SystemScheduleClaim.cancel(from: claim) {
            receipt = await cancelSystemSchedule(cancel, admission: .authorized(context), deadline: claim.deadlineAt)
        } else {
            return
        }
        guard let receipt, SystemScheduleClaim.settles(receipt) else { return }
        await reporter.settle(claim, receipt: receipt)
    }

    func cancelSystemSchedule(
        _ request: SystemScheduleCancelRequest,
        admission: SystemScheduleAdmission,
        deadline: Date? = nil
    ) async -> [String: Any]? {
        let context: SystemScheduleContext
        switch admission {
        case .authorized(let captured): context = captured
        case .localStateUnavailable:
            return systemScheduleCoordinator.localStateUnavailable(request).jsonObject
        case .localStateWriteFailed(let instanceID, let controlContext):
            guard let controlContext else {
                return systemScheduleCoordinator.localStateWriteFailed(request, instanceID: instanceID).jsonObject
            }
            context = controlContext
        }
        guard isCurrentSystemScheduleContext(context) else {
            // A rejected caller never sends control to a slot. Preserve an
            // already unresolved write outcome without treating it as success.
            return systemScheduleCoordinator.persistenceFailure(request, context: context)?.jsonObject
        }
        let pending = pendingSystemSchedule.flatMap { candidate in
            candidate.request.operationID == request.operationID
                && candidate.request.kind == request.kind
                && candidate.context.hasSameOwner(as: context) ? candidate : nil
        }
        // Presentation revocation is immediate once the cancel is admitted:
        // a page's at once, a claimed one only when the coordinator has
        // durably admitted it in time (one decision with its deadline).
        // Execution/commit settlement is owned by the coordinator, including
        // each cancel request's waiter.
        var revoked = false
        let revoke: @MainActor () -> Void = { [weak self] in
            guard let pending, !revoked else { return }
            revoked = true
            pending.isInvalidated = true
            pending.expiryTask?.cancel()
            pending.expiryTask = nil
            self?.systemScheduleConfirmation = nil
        }
        if deadline == nil { revoke() }
        Task { @MainActor in
            await systemScheduleCoordinator.retryPendingCleanup(
                excludingOperationID: request.operationID, context: context)
        }
        let receipt = await systemScheduleCoordinator.cancel(
            request,
            context: context,
            deadline: deadline,
            onAdmitted: revoke,
            stillCurrent: { [weak self] in self?.isCurrentSystemScheduleContext(context) == true }
        )
        if let pending, revoked, !pending.isSubmitting {
            finishSystemSchedule(pending, receipt: receipt.replacingRequestID(pending.request.requestID))
        }
        return receipt.jsonObject
    }

    func confirmSystemSchedule(id: UUID) {
        guard let pending = pendingSystemSchedule,
              pending.id == id,
              !pending.isSubmitting
        else {
            return
        }
        guard systemScheduleStillCurrent(pending) else {
            finishSystemSchedule(
                pending,
                receipt: systemScheduleCoordinator.finishWithoutEffect(
                    pending.request,
                    context: pending.context,
                    state: .staleContext,
                    code: "stale_context",
                    message: "The account, instance, or Runtime changed before confirmation."
                )
            )
            return
        }
        let now = systemScheduleNow()
        guard pending.request.expiresAt > now else {
            finishSystemSchedule(
                pending,
                receipt: systemScheduleCoordinator.finishWithoutEffect(
                    pending.request,
                    context: pending.context,
                    state: .expired,
                    code: "expired",
                    message: "The system schedule request expired before it was created."
                )
            )
            return
        }
        guard pending.request.fireAt > now else {
            finishSystemSchedule(
                pending,
                receipt: systemScheduleCoordinator.finishWithoutEffect(
                    pending.request,
                    context: pending.context,
                    state: .failed,
                    code: "fire_time_in_past",
                    message: "The requested time has already passed."
                )
            )
            return
        }
        pending.expiryTask?.cancel()
        pending.expiryTask = nil
        pending.isSubmitting = true
        systemScheduleConfirmation = SystemScheduleConfirmation(
            id: pending.id,
            request: pending.request,
            instanceName: systemScheduleConfirmation?.instanceName
                ?? pending.request.instanceID,
            isSubmitting: true,
            canDefer: pending.context.link != nil
        )
        Task { @MainActor [weak self, weak pending] in
            guard let self, let pending else { return }
            let receipt = await self.systemScheduleCoordinator.schedule(
                pending.request,
                context: pending.context,
                creationFence: { [weak self, weak pending] in
                    guard let self, let pending else { return .staleContext }
                    return self.systemScheduleCreationFence(pending)
                },
                postWriteFence: { [weak self, weak pending] in
                    guard let self, let pending else { return .staleContext }
                    return self.systemSchedulePostWriteFence(pending)
                }
            )
            guard self.pendingSystemSchedule === pending else {
                return
            }
            self.finishSystemSchedule(pending, receipt: receipt)
        }
    }

    func denySystemSchedule(id: UUID) {
        guard let pending = pendingSystemSchedule,
              pending.id == id,
              !pending.isSubmitting
        else {
            return
        }
        finishSystemSchedule(
            pending,
            receipt: systemScheduleCoordinator.finishWithoutEffect(
                pending.request,
                context: pending.context,
                state: .userDenied,
                code: "user_denied",
                message: "The user did not approve this system schedule."
            )
        )
    }

    var currentSystemScheduleDate: Date {
        systemScheduleNow()
    }

    func deferSystemSchedule(id: UUID) {
        guard let pending = pendingSystemSchedule,
              pending.id == id,
              !pending.isSubmitting,
              pending.context.link != nil
        else {
            return
        }
        finishSystemSchedule(
            pending,
            receipt: systemScheduleCoordinator.finishWithoutEffect(
                pending.request,
                context: pending.context,
                state: .staleContext,
                code: "deferred",
                message: "The user deferred this system schedule confirmation."
            )
        )
    }

    private func currentSystemScheduleContext(
        origin: WebOrigin,
        instanceID: String? = nil
    ) -> SystemScheduleContext? {
        guard case .available(let context) = resolveCurrentSystemScheduleContext(
            origin: origin,
            instanceID: instanceID
        ) else {
            return nil
        }
        return context
    }

    private func resolveCurrentSystemScheduleContext(
        origin: WebOrigin,
        instanceID: String? = nil
    ) -> SystemScheduleContextResolution {
        guard
            case .browser(let runtime) = route,
            sessionCoordinator.isSelectedRuntime(runtime),
            instanceID == nil || runtime.instance.id == instanceID,
            WebOrigin(url: runtime.instance.url)?.serialized == origin.serialized,
            let navigationEpoch = runtimeController?
                .trustedPrimaryScheduleNavigationEpoch(origin: origin),
            sessionCoordinator.currentAccount?.id == runtime.account.id,
            // A binding that has shown device channel v1 never uses the old
            // bridge again, whatever page asks (#4510 D1).
            !deviceLink.isMarkedV1(accountID: runtime.account.id, instanceID: runtime.instance.id)
        else {
            return .invalid
        }
        guard let owner = systemScheduleCoordinator.managementOwner(
            accountID: runtime.account.id
        ) else {
            if systemScheduleCoordinator.persistenceState == .writeFailed {
                return .localStateWriteFailed(instanceID: runtime.instance.id)
            }
            return .localStateUnavailable
        }
        return .available(
            SystemScheduleContext(
                owner: owner,
                instanceID: runtime.instance.id,
                origin: origin.serialized,
                runtimeIdentity: runtimeIdentity,
                navigationEpoch: navigationEpoch,
                webViewIdentity: runtimeController?.primaryScheduleWebViewIdentity
            )
        )
    }

    private func systemScheduleStillCurrent(
        _ pending: PendingSystemSchedule
    ) -> Bool {
        pendingSystemSchedule === pending && !pending.isInvalidated
            && isCurrentSystemScheduleContext(pending.context)
    }

    private func systemScheduleCreationFence(
        _ pending: PendingSystemSchedule
    ) -> SystemScheduleFenceFailure? {
        guard systemScheduleStillCurrent(pending) else {
            return .staleContext
        }
        let now = systemScheduleNow()
        guard pending.request.expiresAt > now else { return .expired }
        guard pending.request.fireAt > now else { return .fireTimeInPast }
        return nil
    }

    private func systemSchedulePostWriteFence(
        _ pending: PendingSystemSchedule
    ) -> SystemScheduleFenceFailure? {
        return systemScheduleStillCurrent(pending) ? nil : .staleContext
    }

    private func systemScheduleReceipt(
        _ request: SystemScheduleRequest,
        state: SystemScheduleState,
        code: String?,
        message: String?
    ) -> SystemScheduleReceipt {
        let capabilities = systemScheduleCoordinator.capabilities()
        let authorization = request.kind == .alarm
            ? capabilities.alarmAuthorization
            : capabilities.remindersAuthorization
        return SystemScheduleReceipt.terminal(
            request: request,
            state: state,
            authorization: authorization,
            code: code,
            message: message
        )
    }

    /// A page's confirmation ends with any runtime change; one for a request
    /// claimed over the device channel is shown over the whole App and ends
    /// only with an account change (its link's own currency covers the rest).
    private func invalidatePendingSystemSchedule(includingClaims: Bool = false) {
        guard let pending = pendingSystemSchedule else { return }
        guard includingClaims || pending.context.link == nil else { return }
        if pending.isSubmitting {
            pending.expiryTask?.cancel()
            pending.expiryTask = nil
            pending.isInvalidated = true
            systemScheduleConfirmation = nil
            return
        }
        finishSystemSchedule(
            pending,
            receipt: systemScheduleCoordinator.finishWithoutEffect(
                pending.request,
                context: pending.context,
                state: .staleContext,
                code: "stale_context",
                message: "The account, instance, or Runtime changed before the system schedule was created."
            )
        )
    }

    private func finishSystemSchedule(
        _ pending: PendingSystemSchedule,
        receipt: SystemScheduleReceipt
    ) {
        guard pendingSystemSchedule === pending else { return }
        pending.expiryTask?.cancel()
        pending.expiryTask = nil
        pendingSystemSchedule = nil
        systemScheduleConfirmation = nil
        pending.continuation.resume(returning: receipt)
        for retry in pending.retryContinuations {
            retry.continuation.resume(
                returning: receipt.replacingRequestID(retry.requestID)
            )
        }
        pending.retryContinuations.removeAll()
    }

    private func showRuntimeSheet(
        startScreen: MobileOnboardingStartScreen,
        fallback: MobileOnboardingStartScreen
    ) {
        invalidatePendingSystemSchedule()
        switch route {
        case .accountOverBrowser:
            return
        case .browser(let runtime)
            where sessionCoordinator.isSelectedRuntime(runtime):
            runtimeController?.prepareForAccountCover()
            accountSheetStartScreen = startScreen
            route = .accountOverBrowser(runtime)
        default:
            retireRuntimeOpenForAccountTransition()
            stopRuntime()
            route = .onboarding(fallback)
        }
    }

    /// Shows the runtime the account/instances surface covers again, unchanged.
    /// A failed runtime may not have a controller, but it is still a valid
    /// selected route and must return to its failure screen.
    func returnToRuntime() -> Bool {
        guard
            case .accountOverBrowser(let runtime) = route,
            sessionCoordinator.isSelectedRuntime(runtime)
        else {
            return false
        }
        sessionCoordinator.leaveAccountSurface()
        route = .browser(runtime)
        // Back in front: an instance that became not clean under the
        // account's screen is opened anew now.
        openPageAnewIfNotClean(account: runtime.account.id, instance: runtime.instance.id)
        return true
    }

    func showInstancePicker() {
        clearPendingPushOpened()
        if case .browser(let runtime) = route,
           sessionCoordinator.isSelectedRuntime(runtime) {
            showAccount()
            return
        }
        if case .accountOverBrowser = route {
            return
        }
        retireRuntimeOpenForAccountTransition()
        stopRuntime()
        route = .onboarding(.instances)
    }

    /// Cold start timing in Instruments (os_signpost, category ColdStart):
    /// the bootstrap and its session restore, and each runtime open from its
    /// attempt to its first document, with an event per stage.
    private static let coldStartSignposter = OSSignposter(
        subsystem: Bundle.main.bundleIdentifier ?? "bot.avibe.ios",
        category: "ColdStart"
    )
    private var runtimeOpenSignpost: OSSignpostIntervalState?

    private func signpostRuntimeOpen(
        from old: RuntimeOpenAttempt?,
        to new: RuntimeOpenAttempt?
    ) {
        let signposter = Self.coldStartSignposter
        if old?.id != new?.id, let state = runtimeOpenSignpost {
            signposter.endInterval("runtime open", state, "ended")
            runtimeOpenSignpost = nil
        }
        if let old, old.id != new?.id {
            // An attempt ended or was replaced (`ColdStartTimings`).
            ColdStartTimings.shared.openEnded(attemptID: old.id)
        }
        guard let new else {
            return
        }
        if old?.id != new.id {
            runtimeOpenSignpost = signposter.beginInterval("runtime open")
        }
        if old?.id != new.id || old?.phase != new.phase {
            signposter.emitEvent("runtime open stage", "\(String(describing: new.phase), privacy: .public)")
            // The first frame that uncovers the instance (`ColdStartTimings`):
            // its cached page, shown uncovered (live to touch, or with the
            // offline or unreachable row, which can come straight from under
            // the cover), or connected from under its cover (straight to
            // `.documentLoaded`); or its live document.
            let fromCache: [RuntimeOpenPhase] = [.showingCached, .showingCachedLive, .cachedUnreachable, .cachedOffline]
            if [.showingCachedLive, .cachedOffline, .cachedUnreachable].contains(new.phase) {
                ColdStartTimings.shared.firstVisible(.cached, attemptID: new.id)
            } else if new.phase == .documentLoaded {
                let cached = old?.id == new.id && old.map { fromCache.contains($0.phase) } == true
                ColdStartTimings.shared.firstVisible(cached ? .cached : .live, attemptID: new.id)
            }
        }
        if new.phase == .documentLoaded, failureRetries?.runtime == new.runtime {
            // Loaded: the next failure starts 重试's ladder again.
            failureRetries = nil
        }
        if new.phase == .documentLoaded || new.phase == .failed,
           let state = runtimeOpenSignpost {
            signposter.endInterval("runtime open", state, "\(String(describing: new.phase), privacy: .public)")
            runtimeOpenSignpost = nil
        }
    }

    private func bootstrap() async {
        let launch = Self.coldStartSignposter.beginInterval("bootstrap")
        defer { Self.coldStartSignposter.endInterval("bootstrap", launch) }
        // Retire earlier-build cards locally before any account cleanup can send.
        if !turnActivities.deviceEnabled { await turnActivities.endAllLocally() }
        // Open first: with the last session avibe.bot confirmed and its
        // selected instance on this device, open that instance now and check
        // the session behind it. The check's answer decides as a refresh
        // does (another account, a signed-out session, or the instance gone
        // closes the runtime; a failed check keeps it).
        // A launch from a notification tap or a shortcut opens what it
        // names, against a session checked first, as before.
        if
            pendingInstanceOpen == nil,
            let restored = sessionCoordinator.restoreLastGoodSession(
                opensOffline: hasUsableCachedPage(for:)
            ),
            let runtime = sessionCoordinator.restorableRuntime(
                from: restored,
                opensOffline: hasUsableCachedPage(for:)
            )
        {
            Self.coldStartSignposter.emitEvent("opened before the session check")
            openRuntime(runtime)
            if let attempt = runtimeOpenAttempt, attempt.runtime == runtime {
                ColdStartTimings.shared.openedRestoredInstance(attemptID: attempt.id)
            }
            let check = Self.coldStartSignposter.beginInterval("session check")
            let checked = try? await sessionCoordinator.refresh()
            Self.coldStartSignposter.endInterval("session check", check)
            settleOpenFirst(runtime, checked: checked)
            // A tap or shortcut that arrived meanwhile waited for the
            // check, so it opens against the answered session.
            await completeBootstrap()
            // Then the stores left behind are removed, started and not waited
            // for: WebKit answers a removal only once the store's own web
            // process has exited, and the open (open-first included) has
            // started its own WebView by now. Sweeps run one after another,
            // and none removes a store a view still holds (one the bootstrap
            // rotated away from while its page lived).
            websiteDataStore.startSweep(canSweep: { [weak self] in
                self?.sessionCoordinator.canSweepStores ?? false
            })
            return
        }
        sessionCoordinator.activateAccountSurface()
        do {
            let restore = Self.coldStartSignposter.beginInterval("session restore")
            let state: MobileSessionState
            do {
                defer { Self.coldStartSignposter.endInterval("session restore", restore) }
                state = try await sessionCoordinator.bootstrap()
            }
            if let runtime = sessionCoordinator.restorableRuntime(
                from: state,
                opensOffline: hasUsableCachedPage(for:)
            ) {
                sessionCoordinator.deactivateAccountSurface()
                openRuntime(runtime)
                // A launch from a tap or a shortcut is no restored open.
                if pendingInstanceOpen == nil, let attempt = runtimeOpenAttempt, attempt.runtime == runtime {
                    ColdStartTimings.shared.openedRestoredInstance(attemptID: attempt.id)
                }
                // Opened although listed offline (only for its cached page):
                // the confirmed listing applies as after an open-first.
                settleListedAvailability(runtime, checked: state)
            } else {
                route = .onboarding(.instances)
            }
        } catch {
            // Bootstrap failure is not authenticated sign-out evidence. Keep
            // the persisted schedule owner unchanged until a later bootstrap
            // confirms signed-out or a different account.
            route = .onboarding(.instances)
        }
        await completeBootstrap()
        // Then the stores left behind are removed, started and not waited
        // for: WebKit answers a removal only once the store's own web
        // process has exited, and the open (open-first included) has
        // started its own WebView by now. Sweeps run one after another,
        // and none removes a store a view still holds (one the bootstrap
        // rotated away from while its page lived).
        websiteDataStore.startSweep(canSweep: { [weak self] in
            self?.sessionCoordinator.canSweepStores ?? false
        })
    }

    /// After an open-first's session check: push work the open started was
    /// held off by the check (the account was busy), so it resumes now; and
    /// a confirmed list that shows the instance offline is applied to the
    /// open (`settleListedAvailability`).
    private func settleOpenFirst(
        _ runtime: MobileRuntimeContext,
        checked: MobileSessionState?
    ) {
        guard sessionCoordinator.isCurrentRuntime(runtime) else {
            return
        }
        nativePushCoordinator.resumeAfterAccountActivation()
        settleListedAvailability(runtime, checked: checked)
    }

    /// A session read listed the instance being opened offline. The same
    /// situation always ends the same way, whenever the answer arrives: the
    /// open stays only for a cached page that keeps its shell offline
    /// (marked, declaring a replayed shell, not at setup, this account,
    /// store and origin, within a day), shown uncovered with the offline
    /// row; an open that may still show one waits for it; anything else
    /// ends at the instance list, as before.
    private func settleListedAvailability(
        _ runtime: MobileRuntimeContext,
        checked: MobileSessionState?
    ) {
        guard
            case .signedIn(let snapshot, _) = checked,
            let listed = snapshot.instances.first(where: { $0.id == runtime.instance.id }),
            !listed.available,
            var attempt = runtimeOpenAttempt,
            attempt.runtime == runtime,
            // Not the route: an open preparing its direct route shows the
            // loading screen, and is settled the same way.
            sessionCoordinator.isSelectedRuntime(runtime),
            attempt.phase != .documentLoaded,
            attempt.phase != .cachedOffline
        else {
            return
        }
        if attempt.phase == .showingCachedLive || attempt.phase == .cachedUnreachable {
            showCachedPageOffline(attemptID: attempt.id)
        } else if isWaitingForCachedPage(attempt), hasUsableCachedPage(for: runtime) {
            // The cached page is still to show, or to say whether it keeps
            // its shell: the open waits for that (`handleRuntimeNavigation`,
            // `runtimeCachedPageKeepsShell`).
            attempt.listedOffline = true
            runtimeOpenAttempt = attempt
        } else {
            cancelRuntimeOpen(attemptID: attempt.id)
        }
    }

    /// Nothing live has started, and no cached page has shown or declined:
    /// the open may still show one.
    private func isWaitingForCachedPage(_ attempt: RuntimeOpenAttempt) -> Bool {
        !attempt.startedLive
            && [.preparingRoute, .connecting, .showingCached].contains(attempt.phase)
    }

    /// Whether the cache holds a page for `runtime` that may be shown
    /// uncovered: marked as keeping its shell offline, at most a day old,
    /// and not skipped for this open. Whether its Web UI replays an outcome
    /// is known only once it has loaded.
    private func hasUsableCachedPage(for runtime: MobileRuntimeContext) -> Bool {
        guard
            runtimeLoadsLiveOnce != runtime,
            let origin = WebOrigin(url: runtime.instance.url)?.serialized
        else {
            return false
        }
        guard pageSignIns.kept(
            PageSignIns.name(account: runtime.account.id, instance: runtime.instance.id)
        ) != PageSignIns.notClean else {
            // Not clean (`cleanPage`): its stored copy is not shown.
            return false
        }
        let cache = RuntimePageCache(directory: RuntimePageCache.root
            .appendingPathComponent(runtime.websiteDataStoreID.uuidString, isDirectory: true))
        guard let page = cache.page(accountID: runtime.account.id, origin: origin) else {
            return false
        }
        let age = Date().timeIntervalSince(page.capturedAt)
        return page.keepsShell && age >= 0 && age < RuntimePageCache.maximumAge
    }

    private func showCachedPageOffline(attemptID: Int) {
        guard var attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return
        }
        attempt.listedOffline = true
        runtimeOpenAttempt = attempt
        // No timeout: the page stays until the instance answers it, or the
        // user retries or switches.
        finishRuntimeOpenAutomaticBudget(phase: .cachedOffline, attemptID: attemptID)
    }

    private func completeBootstrap() async {
        hasCompletedBootstrap = true
        // Navigation requested before bootstrap is delivered before Health
        // restoration, which may wait on the network and HealthKit.
        deliverPendingInstanceOpen()
        if !AvibeAppDelegate.isRunningTests { turnActivities.observeAuthorization() }
        turnActivities.selectTarget(liveActivityTarget)
        await turnActivities.reconcile(target: liveActivityTarget)
        await healthSync?.resume(foreground: UIApplication.shared.applicationState != .background)
    }

    /// A notification tap, a shortcut or a Live Activity open waits while
    /// the bootstrap or a session check an open depends on is under way:
    /// it opens against the answered session. Only the latest waits.
    private var holdsInstanceOpens: Bool {
        !hasCompletedBootstrap || sessionConfirmation != nil || sessionRenewalIsReading
    }

    /// Delivers the request that waited, once nothing holds it any more.
    private func deliverPendingInstanceOpen() {
        guard !holdsInstanceOpens, let pending = pendingInstanceOpen else {
            return
        }
        pendingInstanceOpen = nil
        switch pending {
        case .pushTap(let tap):
            handlePushTap(tap)
        case .selectedInstance(let path):
            openSelectedInstance(path: path)
        case .liveActivity(let url):
            openLiveActivity(url)
        }
    }

    private func stopRuntime() {
        deferredOpen = nil
        directPathController?.runtimeDidStop()
        if let runtimeController {
            recordRuntimeReleaseBarrier(
                runtimeController.invalidateForAccountTransition()
            )
        }
        runtimeController = nil
    }

    private func retireRuntimeOpenForAccountTransition() {
        runtimeOpenNotice = nil
        invalidatePendingSystemSchedule()
        guard let attempt = runtimeOpenAttempt else {
            return
        }
        lastRuntimeOpenTermination = RuntimeOpenTermination(
            attemptID: attempt.id,
            instanceName: attempt.runtime.instance.name,
            lastPhase: attempt.phase,
            reason: .accountTransition
        )
        runtimeOpenAttempt = nil
        cancelRuntimeOpenTimers()
        runtimeIdentity += 1
    }

    private func cancelRuntimeOpenTimers() {
        runtimeOpenDeadlineTimer?.cancel()
        runtimeOpenDeadlineTimer = nil
        runtimeOpenLongWaitTimer?.cancel()
        runtimeOpenLongWaitTimer = nil
        cancelRuntimeOpenHealthProbe()
    }

    private func cancelRuntimeOpenHealthProbe() {
        runtimeOpenHealthProbeTimer?.cancel()
        runtimeOpenHealthProbeTimer = nil
        runtimeOpenHealthProbeToken = nil
        runtimeOpenHealthProbeTask?.cancel()
        runtimeOpenHealthProbeTask = nil
    }

    /// The clock every opening budget is measured on: `runtimeOpenTiming`'s
    /// time with the App's background intervals left out, so it stands
    /// still while the App is in the background. An attempt's
    /// `automaticStartedAt` and `deadline` are on this clock.
    private var runtimeOpenNow: Duration {
        (runtimeOpenBackgroundedAt ?? runtimeOpenTiming.now)
            - runtimeOpenBackgroundTime
    }

    private func automaticRemaining(
        for attempt: RuntimeOpenAttempt,
        at now: Duration
    ) -> Duration {
        guard let automaticStartedAt = attempt.automaticStartedAt else {
            return attempt.remainingAutomaticBudget
        }
        return max(
            .zero,
            attempt.remainingAutomaticBudget - (now - automaticStartedAt)
        )
    }

    private func migrationRemainingCeiling(
        for attempt: RuntimeOpenAttempt,
        at now: Duration
    ) -> Duration {
        let activeSpan: Duration
        if attempt.isDatabaseMigrating,
           let startedAt = attempt.migrationExtensionStartedAt
        {
            activeSpan = max(.zero, now - startedAt)
        } else {
            activeSpan = .zero
        }
        return max(
            .zero,
            Self.runtimeOpenMigrationBudgetCeiling
                - (attempt.migrationExtensionElapsed + activeSpan)
        )
    }

    private func canProbeRuntimeOpenMigration(
        for attempt: RuntimeOpenAttempt
    ) -> Bool {
        guard runtimeOpenBackgroundedAt == nil, attempt.isTakingLong else {
            return false
        }
        switch attempt.phase {
        case .preparingRoute, .connecting, .loadingPage, .showingCached, .showingCachedLive:
            break
        case .authenticating, .awaitingUser, .cachedUnreachable, .cachedOffline,
             .documentLoaded, .failed:
            return false
        }
        return attempt.automaticStartedAt != nil || attempt.isDatabaseMigrating
    }

    private func scheduleRuntimeOpenTimers(
        attemptID: Int,
        probeNowIfTakingLong: Bool = false
    ) {
        runtimeOpenDeadlineTimer?.cancel()
        runtimeOpenDeadlineTimer = nil
        runtimeOpenLongWaitTimer?.cancel()
        runtimeOpenLongWaitTimer = nil
        guard
            // The budget clock stands still in the background; the return
            // to the foreground schedules the remainder.
            runtimeOpenBackgroundedAt == nil,
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID
        else {
            cancelRuntimeOpenHealthProbe()
            return
        }
        if attempt.isDatabaseMigrating {
            let remainingCeiling = migrationRemainingCeiling(
                for: attempt,
                at: runtimeOpenNow
            )
            guard remainingCeiling > .zero else {
                expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
                return
            }
            runtimeOpenDeadlineTimer = runtimeOpenTiming.schedule(
                after: remainingCeiling
            ) { [weak self] in
                self?.expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
            }
            if canProbeRuntimeOpenMigration(for: attempt) {
                if probeNowIfTakingLong {
                    startRuntimeOpenHealthProbeNow(attemptID: attemptID)
                } else {
                    scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
                }
            } else {
                cancelRuntimeOpenHealthProbe()
            }
            return
        }
        guard attempt.automaticStartedAt != nil else {
            cancelRuntimeOpenHealthProbe()
            return
        }
        let remaining = automaticRemaining(
            for: attempt,
            at: runtimeOpenNow
        )
        guard remaining > .zero else {
            // As the deadline timer would (a page shown uncovered stays).
            expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
            return
        }
        runtimeOpenDeadlineTimer = runtimeOpenTiming.schedule(after: remaining) {
            [weak self] in
            self?.expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
        }

        guard !attempt.isTakingLong else {
            if canProbeRuntimeOpenMigration(for: attempt) {
                if probeNowIfTakingLong {
                    startRuntimeOpenHealthProbeNow(attemptID: attemptID)
                } else {
                    scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
                }
            } else {
                cancelRuntimeOpenHealthProbe()
            }
            return
        }
        let elapsed = runtimeOpenBudget - remaining
        let untilLongWait = runtimeOpenLongWait - elapsed
        if untilLongWait <= .zero {
            markRuntimeOpenAsTakingLong(attemptID: attemptID)
        } else if untilLongWait < remaining {
            runtimeOpenLongWaitTimer = runtimeOpenTiming.schedule(
                after: untilLongWait
            ) { [weak self] in
                self?.markRuntimeOpenAsTakingLong(attemptID: attemptID)
            }
        }
    }

    private func markRuntimeOpenAsTakingLong(attemptID: Int) {
        guard
            !expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID),
            var attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            attempt.automaticStartedAt != nil,
            !attempt.isTakingLong
        else {
            return
        }
        attempt.isTakingLong = true
        runtimeOpenAttempt = attempt
        startRuntimeOpenHealthProbeNow(attemptID: attemptID)
    }

    private func scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: Int) {
        guard
            runtimeOpenHealthProbeTask == nil,
            runtimeOpenHealthProbeTimer == nil,
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            canProbeRuntimeOpenMigration(for: attempt)
        else {
            return
        }
        runtimeOpenHealthProbeTimer = runtimeOpenTiming.schedule(
            after: Self.runtimeOpenMigrationProbeInterval
        ) { [weak self] in
            self?.runtimeOpenHealthProbeTimer = nil
            self?.startRuntimeOpenHealthProbeNow(attemptID: attemptID)
        }
    }

    private func startRuntimeOpenHealthProbeNow(attemptID: Int) {
        guard
            runtimeOpenHealthProbeTask == nil,
            runtimeIdentity == attemptID,
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            canProbeRuntimeOpenMigration(for: attempt),
            let origin = WebOrigin(
                url: attempt.runtime.instance.url,
                requiresHTTPS: false
            )
        else {
            return
        }
        runtimeOpenHealthProbeTimer?.cancel()
        runtimeOpenHealthProbeTimer = nil
        let url = attempt.runtime.instance.url
        let route = directPathController?.nativeRoute(forInstanceURL: url) ?? .normal
        guard route != .unavailable else {
            // The route is held or its port may be foreign: send nothing, keep
            // the current migrating state, and try again on the next period.
            scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
            return
        }
        let probe = runtimeOpenHealthProbe
        let token = UUID()
        runtimeOpenHealthProbeToken = token
        runtimeOpenHealthProbeTask = Task { @MainActor [weak self] in
            let result = await probe.probe(instanceURL: url, route: route)
            guard
                let self,
                !Task.isCancelled,
                self.runtimeOpenHealthProbeToken == token
            else {
                return
            }
            self.runtimeOpenHealthProbeTask = nil
            self.runtimeOpenHealthProbeToken = nil
            self.applyRuntimeOpenHealthProbeResult(
                result,
                attemptID: attemptID,
                instanceOrigin: origin
            )
        }
    }

    private func applyRuntimeOpenHealthProbeResult(
        _ result: RuntimeOpenHealthProbeResult,
        attemptID: Int,
        instanceOrigin: WebOrigin
    ) {
        guard
            !expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID),
            runtimeIdentity == attemptID,
            var attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            WebOrigin(url: attempt.runtime.instance.url, requiresHTTPS: false) == instanceOrigin,
            sessionCoordinator.keepsSelectedRuntime(attempt.runtime),
            canProbeRuntimeOpenMigration(for: attempt)
        else {
            return
        }
        let now = runtimeOpenNow
        switch result {
        case .migrating:
            if !attempt.isDatabaseMigrating {
                let remainingCeiling = migrationRemainingCeiling(for: attempt, at: now)
                guard remainingCeiling > .zero else {
                    scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
                    return
                }
                let remainingBudget = automaticRemaining(for: attempt, at: now)
                guard remainingBudget > .zero else {
                    expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
                    return
                }
                attempt.remainingAutomaticBudget = remainingBudget
                attempt.automaticStartedAt = nil
                attempt.isDatabaseMigrating = true
                attempt.migrationExtensionStartedAt = now
                attempt.deadline = now + remainingCeiling
                runtimeOpenAttempt = attempt
                scheduleRuntimeOpenTimers(attemptID: attemptID)
            } else {
                scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
            }
        case .notMigrating:
            if attempt.isDatabaseMigrating {
                if let startedAt = attempt.migrationExtensionStartedAt {
                    attempt.migrationExtensionElapsed += max(.zero, now - startedAt)
                }
                attempt.migrationExtensionStartedAt = nil
                attempt.isDatabaseMigrating = false
                let needsLiveReopen = attempt.liveNavigationFailedWhileMigrating
                attempt.liveNavigationFailedWhileMigrating = false
                if needsLiveReopen {
                    runtimeOpenAttempt = attempt
                    if openRuntime(attempt.runtime) {
                        return
                    }
                    guard let current = runtimeOpenAttempt, current.id == attemptID else {
                        return
                    }
                    attempt = current
                }
                guard attempt.remainingAutomaticBudget > .zero else {
                    attempt.automaticStartedAt = now
                    attempt.deadline = now
                    runtimeOpenAttempt = attempt
                    expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
                    return
                }
                attempt.automaticStartedAt = now
                attempt.deadline = now + attempt.remainingAutomaticBudget
                runtimeOpenAttempt = attempt
                scheduleRuntimeOpenTimers(attemptID: attemptID)
            } else {
                scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
            }
        case .unknown:
            // Transient transport/tunnel/timeout failure (no parsed JSON HTTP
            // answer from the origin): keep the current state (stay migrating
            // without reopening, or stay non-migrating with the existing 60 s
            // budget) and schedule the next probe.
            scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
        }
    }

    private func endRuntimeOpenMigrationExtensionForAuth(attemptID: Int) {
        cancelRuntimeOpenHealthProbe()
        guard var attempt = runtimeOpenAttempt,
              attempt.id == attemptID,
              attempt.isDatabaseMigrating
        else {
            return
        }
        let now = runtimeOpenNow
        if let startedAt = attempt.migrationExtensionStartedAt {
            attempt.migrationExtensionElapsed += max(.zero, now - startedAt)
        }
        attempt.migrationExtensionStartedAt = nil
        attempt.isDatabaseMigrating = false
        attempt.liveNavigationFailedWhileMigrating = false
        attempt.automaticStartedAt = now
        attempt.deadline = now + attempt.remainingAutomaticBudget
        runtimeOpenAttempt = attempt
        scheduleRuntimeOpenTimers(attemptID: attemptID)
    }

    @discardableResult
    private func expireRuntimeOpenAttemptIfNeeded(attemptID: Int) -> Bool {
        guard
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID
        else {
            return false
        }
        let expiredByMigrationCeiling: Bool
        if attempt.isDatabaseMigrating {
            guard migrationRemainingCeiling(for: attempt, at: runtimeOpenNow) <= .zero else {
                return false
            }
            expiredByMigrationCeiling = true
        } else {
            guard attempt.automaticStartedAt != nil,
                  automaticRemaining(for: attempt, at: runtimeOpenNow) <= .zero
            else {
                return false
            }
            expiredByMigrationCeiling = false
        }
        if !expiredByMigrationCeiling,
           revertTunnelOnlyIfUnreachable(attemptID: attemptID)
            || revertDirectOnlyIfListenerDown(attemptID: attemptID)
            || fallBackFromListener(attemptID: attemptID, reason: .openTimedOut)
        {
            // Opened again, automatic: this attempt is replaced.
            openRuntime(attempt.runtime)
            return true
        }
        if attempt.phase == .showingCachedLive {
            // The page stays; a banner says the instance is not reachable,
            // with Retry. A later live navigation is covered as any open.
            finishRuntimeOpenAutomaticBudget(phase: .cachedUnreachable, attemptID: attemptID)
            return true
        }
        terminateRuntimeOpen(
            attemptID: attemptID,
            reason: .timedOut,
            showsNotice: true
        )
        return true
    }

    private func beginRuntimeOpenAttempt(
        for runtime: MobileRuntimeContext,
        phase: RuntimeOpenPhase
    ) -> Int {
        invalidatePendingSystemSchedule()
        cancelRuntimeOpenTimers()
        runtimeOpenNotice = nil
        runtimeIdentity += 1
        let now = runtimeOpenNow
        let attempt = RuntimeOpenAttempt(
            id: runtimeIdentity,
            runtime: runtime,
            startedAt: now,
            phase: phase,
            remainingAutomaticBudget: runtimeOpenBudget,
            automaticStartedAt: now,
            deadline: now + runtimeOpenBudget,
            canResumeAutomaticBudget: true,
            isTakingLong: false
        )
        runtimeOpenAttempt = attempt
        runtimeOpenRouteBaseline = (
            attempt.id,
            directPathController?.routeOwner.writeCount(store: runtime.websiteDataStoreID) ?? 0,
            directPathController?.lateRouteConfirmations ?? 0
        )
        scheduleRuntimeOpenTimers(attemptID: attempt.id)
        return attempt.id
    }

    /// One log line when an open attempt switches to `.awaitingUser`, to say
    /// why the instance's view reached an authentication page: whether the
    /// store held the sign-in cookies (names and domains only, never values)
    /// and what the direct path did to the store during the open. It changes
    /// no state; the cookie read runs after the switch and the line is
    /// dropped if the attempt has moved on by then.
    private func reportAwaitingUser(attemptID: Int, runtime: MobileRuntimeContext) {
        let store = runtime.websiteDataStoreID
        let storeCurrent = store == websiteDataStore.identifier
        let baseline = runtimeOpenRouteBaseline?.attemptID == attemptID ? runtimeOpenRouteBaseline : nil
        let writes = max(
            0,
            (directPathController?.routeOwner.writeCount(store: store) ?? 0) - (baseline?.writes ?? 0)
        )
        let lateRoute = (directPathController?.lateRouteConfirmations ?? 0) - (baseline?.lateRoutes ?? 0) > 0
        let controlPlaneHost = controlPlane.baseURL.host
        let authenticationHosts = Set(
            NavigationPolicy.productionAuthenticationOrigins.map(\.host) + [controlPlaneHost].compactMap { $0 }
        )
        let reporting = awaitingUserReporting
        Task { @MainActor [weak self] in
            // The account's store is taken only for the read and let go of
            // after it: the task holds no reference to it before or after,
            // so a sign-out's removal of the store is not kept waiting. A
            // store that is no longer the account's is not read at all.
            var cookies: [HTTPCookie] = []
            if storeCurrent {
                guard let self,
                      self.runtimeOpenAttempt?.id == attemptID,
                      self.runtimeOpenAttempt?.phase == .awaitingUser,
                      self.websiteDataStore.identifier == store
                else {
                    return
                }
                cookies = await reporting.cookies(in: self.websiteDataStore.dataStore)
            }
            guard let self,
                  self.runtimeIdentity == attemptID,
                  self.runtimeOpenAttempt?.id == attemptID,
                  self.runtimeOpenAttempt?.phase == .awaitingUser
            else {
                return
            }
            reporting.emit(AwaitingUserLine(
                storeCurrent: storeCurrent,
                hasAvibeSession: AwaitingUserCookieCheck.hasAvibeSession(
                    cookies, controlPlaneHost: controlPlaneHost
                ),
                hasSupabaseAuth: AwaitingUserCookieCheck.hasSupabaseAuth(
                    cookies, authenticationHosts: authenticationHosts
                ),
                routeWritesDuringOpen: writes,
                lateRoute: lateRoute
            ))
        }
    }

    private func setRuntimeOpenPhase(
        _ phase: RuntimeOpenPhase,
        attemptID: Int
    ) {
        guard var attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return
        }
        attempt.phase = phase
        runtimeOpenAttempt = attempt
        if phase == .authenticating {
            endRuntimeOpenMigrationExtensionForAuth(attemptID: attemptID)
        } else if canProbeRuntimeOpenMigration(for: attempt) {
            scheduleNextRuntimeOpenHealthProbeIfIdle(attemptID: attemptID)
        }
    }

    private func pauseRuntimeOpenBudget(
        phase: RuntimeOpenPhase,
        canResume: Bool,
        attemptID: Int
    ) {
        guard var attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return
        }
        let now = runtimeOpenNow
        if attempt.isDatabaseMigrating {
            if let startedAt = attempt.migrationExtensionStartedAt {
                attempt.migrationExtensionElapsed += max(.zero, now - startedAt)
            }
            attempt.migrationExtensionStartedAt = nil
            attempt.isDatabaseMigrating = false
            attempt.liveNavigationFailedWhileMigrating = false
        } else {
            attempt.remainingAutomaticBudget = automaticRemaining(
                for: attempt,
                at: now
            )
        }
        attempt.automaticStartedAt = nil
        attempt.deadline = nil
        attempt.canResumeAutomaticBudget = canResume
        attempt.phase = phase
        runtimeOpenAttempt = attempt
        cancelRuntimeOpenTimers()
    }

    @discardableResult
    private func resumeRuntimeOpenBudget(attemptID: Int) -> Bool {
        guard var attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return false
        }
        guard attempt.canResumeAutomaticBudget else {
            return false
        }
        guard !attempt.isDatabaseMigrating else {
            return true
        }
        guard attempt.automaticStartedAt == nil else {
            return true
        }
        guard attempt.remainingAutomaticBudget > .zero else {
            terminateRuntimeOpen(
                attemptID: attemptID,
                reason: .timedOut,
                showsNotice: true
            )
            return false
        }
        let now = runtimeOpenNow
        attempt.automaticStartedAt = now
        attempt.deadline = now + attempt.remainingAutomaticBudget
        runtimeOpenAttempt = attempt
        scheduleRuntimeOpenTimers(attemptID: attemptID)
        return true
    }

    private func finishRuntimeOpenAutomaticBudget(
        phase: RuntimeOpenPhase,
        attemptID: Int
    ) {
        pauseRuntimeOpenBudget(
            phase: phase,
            canResume: false,
            attemptID: attemptID
        )
    }

    private func terminateRuntimeOpen(
        attemptID: Int,
        reason: RuntimeOpenTerminationReason,
        showsNotice: Bool
    ) {
        guard let attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return
        }
        let termination = RuntimeOpenTermination(
            attemptID: attempt.id,
            instanceName: attempt.runtime.instance.name,
            lastPhase: attempt.phase,
            reason: reason
        )
        lastRuntimeOpenTermination = termination
        if showsNotice {
            runtimeOpenNotice = RuntimeOpenNotice(
                instanceID: attempt.runtime.instance.id,
                instanceName: attempt.runtime.instance.name,
                lastPhase: attempt.phase
            )
        }
        runtimeOpenAttempt = nil
        cancelRuntimeOpenTimers()
        invalidatePendingSystemSchedule()
        // Retire the generation before controller teardown, so a callback
        // already queued on the main actor cannot regain authority.
        runtimeIdentity += 1
        clearPendingPushOpened()
        stopRuntime()
        route = .onboarding(.instances)
    }

    func cancelRuntimeOpen(attemptID: Int) {
        terminateRuntimeOpen(
            attemptID: attemptID,
            reason: .cancelled,
            showsNotice: false
        )
    }

    @discardableResult
    func retryRuntimeOpen(attemptID: Int) -> Bool {
        guard
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            attempt.phase == .failed,
            route.runtime == attempt.runtime,
            sessionCoordinator.isSelectedRuntime(attempt.runtime)
        else {
            return false
        }
        // This press replaces a request kept from an earlier one, before
        // anything is asked: hearing a recorded failure can announce a gate
        // change in this same turn, which must not make the kept one too.
        heldRuntimeRetry = nil
        // 重试 tries every way in (Product, 11-28), one more each press:
        // the first goes back to automatic for 「仅直连和中继」, or through
        // the listener again; the second and later go by WebKit's own path
        // for this host, without the listener, as Safari does. A press that
        // changed the way opens at once: the open waits in its own slot for
        // a gate held by the change (the host's route being rewritten).
        let presses = (failureRetries?.runtime == attempt.runtime ? failureRetries?.presses ?? 0 : 0) + 1
        failureRetries = (attempt.runtime, presses)
        var changed = false
        if directPathPreference(for: attempt.runtime).mode == .direct {
            changed = revertDirectOnlyToOpenAgain(attempt.runtime)
        }
        if presses >= 2,
           directPathController?.bypassListener(forInstanceURL: attempt.runtime.instance.url, force: true) == true
        {
            DirectRouteFallbacks.shared.record(.retry)
            changed = true
        }
        if changed {
            return openRuntime(attempt.runtime, loadReason: .user)
        }
        return retryRuntimeOpenAsBefore(attempt)
    }

    /// A Retry with the way in unchanged: through the gate, and kept while
    /// something else may hold the listener's port. A kept one is made
    /// again here, without counting as another press.
    @discardableResult
    private func retryRuntimeOpenAsBefore(_ attempt: RuntimeOpenAttempt) -> Bool {
        guard authorizeReload(of: attempt.runtime) else {
            holdRetryWhilePortMayBeForeign(.open, of: attempt)
            return false
        }
        return openRuntime(attempt.runtime, loadReason: .user)
    }

    func dismissRuntimeOpenNotice() {
        runtimeOpenNotice = nil
    }

    /// A page shown from the cache reached its instance (the instance
    /// answered a request from that page's origin): the open is done.
    func runtimeCachedPageConnected(attemptID: Int, runtime: MobileRuntimeContext) {
        guard
            runtimeIdentity == attemptID,
            route.runtime == runtime,
            sessionCoordinator.isSelectedRuntime(runtime)
        else {
            return
        }
        guard
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            attempt.runtime == runtime,
            [.showingCached, .showingCachedLive, .cachedUnreachable, .cachedOffline]
                .contains(attempt.phase)
        else {
            return
        }
        if var connected = runtimeOpenAttempt, connected.id == attemptID {
            // It answered: whatever avibe.bot listed, it is online.
            connected.listedOffline = false
            runtimeOpenAttempt = connected
        }
        finishRuntimeOpenAutomaticBudget(phase: .documentLoaded, attemptID: attemptID)
        didFinishRuntimeLoading()
    }

    /// Retry from the banner over a cached page whose instance could not be
    /// reached: the instance opens again, live, skipping the cache once.
    @discardableResult
    func retryRuntimeCachedPage() -> Bool {
        guard
            let attempt = runtimeOpenAttempt,
            attempt.phase == .cachedUnreachable,
            route.runtime == attempt.runtime,
            sessionCoordinator.isSelectedRuntime(attempt.runtime)
        else {
            return false
        }
        // This press replaces a request kept from an earlier one, before
        // anything is asked: hearing a recorded failure can announce a gate
        // change in this same turn, which must not make the kept one too.
        heldRuntimeRetry = nil
        guard authorizeReload(of: attempt.runtime) else {
            holdRetryWhilePortMayBeForeign(.cachedPage, of: attempt)
            return false
        }
        runtimeLoadsLiveOnce = attempt.runtime
        return openRuntime(attempt.runtime, loadReason: .user)
    }

    /// Retry from the offline row: the instance opens again (its cached page
    /// first, as any open), and avibe.bot is asked again whether it is
    /// listed online; the answer applies as at launch.
    @discardableResult
    func retryOfflineCachedPage() -> Bool {
        guard
            let attempt = runtimeOpenAttempt,
            attempt.phase == .cachedOffline,
            route.runtime == attempt.runtime,
            sessionCoordinator.isSelectedRuntime(attempt.runtime)
        else {
            return false
        }
        // This press replaces a request kept from an earlier one, before
        // anything is asked: hearing a recorded failure can announce a gate
        // change in this same turn, which must not make the kept one too.
        heldRuntimeRetry = nil
        guard authorizeReload(of: attempt.runtime) else {
            holdRetryWhilePortMayBeForeign(.offlineCachedPage, of: attempt)
            return false
        }
        guard openRuntime(attempt.runtime, loadReason: .user) else {
            return false
        }
        let runtime = attempt.runtime
        Task { @MainActor [weak self] in
            guard let self else { return }
            let checked = try? await self.sessionCoordinator.refresh()
            self.settleListedAvailability(runtime, checked: checked)
        }
        return true
    }

    /// The page shown from the cache said it keeps its shell while its
    /// instance cannot be reached (`RuntimeCachedPage.keepsShell`, and the
    /// Web UI behind a replayable outcome): it is uncovered, live to touch.
    func runtimeCachedPageKeepsShell(attemptID: Int, runtime: MobileRuntimeContext) {
        guard
            runtimeIdentity == attemptID,
            route.runtime == runtime,
            sessionCoordinator.isSelectedRuntime(runtime),
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            attempt.runtime == runtime,
            attempt.phase == .showingCached,
            !expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID)
        else {
            return
        }
        if attempt.listedOffline {
            showCachedPageOffline(attemptID: attemptID)
            return
        }
        setRuntimeOpenPhase(.showingCachedLive, attemptID: attemptID)
    }

    /// A live document replaced a page shown uncovered from the cache (or
    /// its process ended): a full budget from now, as a new open has.
    private func restartRuntimeOpenBudget(attemptID: Int) {
        guard var attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return
        }
        let now = runtimeOpenNow
        attempt.remainingAutomaticBudget = runtimeOpenBudget
        attempt.canResumeAutomaticBudget = true
        attempt.isTakingLong = false
        attempt.isDatabaseMigrating = false
        attempt.migrationExtensionElapsed = .zero
        attempt.migrationExtensionStartedAt = nil
        attempt.liveNavigationFailedWhileMigrating = false
        attempt.automaticStartedAt = now
        attempt.deadline = now + runtimeOpenBudget
        runtimeOpenAttempt = attempt
        cancelRuntimeOpenHealthProbe()
        scheduleRuntimeOpenTimers(attemptID: attemptID)
    }

    /// The cache as the runtime controller for `runtime` uses it: its page
    /// for this account and origin, and storing a new one while `runtime`
    /// is still the account's selected instance.
    /// How often stored pages were removed for what they may hold
    /// (`RuntimePageCacheAccess.epoch`).
    private var pageCleanings = 0

    func runtimePageCacheAccess(for runtime: MobileRuntimeContext) -> RuntimePageCacheAccess? {
        guard let origin = WebOrigin(url: runtime.instance.url)?.serialized else {
            return nil
        }
        let accountID = runtime.account.id
        // The runtime's own store's pages, whatever store is current later.
        let cache = RuntimePageCache(directory: RuntimePageCache.root
            .appendingPathComponent(runtime.websiteDataStoreID.uuidString, isDirectory: true))
        return RuntimePageCacheAccess(
            load: { [weak self] in
                if let self, self.runtimeLoadsLiveOnce == runtime {
                    self.runtimeLoadsLiveOnce = nil
                    return nil
                }
                if let self, self.pageSignIns.kept(
                    PageSignIns.name(account: accountID, instance: runtime.instance.id)
                ) == PageSignIns.notClean {
                    // Not clean (`cleanPage`): the stored copy is not shown.
                    cache.removePage(accountID: accountID, origin: origin)
                    return nil
                }
                guard let page = cache.page(accountID: accountID, origin: origin) else {
                    return nil
                }
                // At most a day old: then a live load recaptures it (a new
                // build, new headers) and renews the instance's cookie as a
                // top-level load does.
                let age = Date().timeIntervalSince(page.capturedAt)
                guard age >= 0, age < RuntimePageCache.maximumAge else {
                    cache.removePage(accountID: accountID, origin: origin)
                    return nil
                }
                return page
            },
            store: { [weak self] page in
                guard let self, self.sessionCoordinator.isSelectedRuntime(runtime) else { return }
                cache.store(page, accountID: accountID, origin: origin)
            },
            remove: {
                cache.removePage(accountID: accountID, origin: origin)
            },
            epoch: { [weak self] in self?.pageCleanings ?? 0 }
        )
    }

    func handleRuntimeNavigation(
        _ event: RuntimeNavigationEvent,
        attemptID: Int,
        runtime: MobileRuntimeContext
    ) {
        if event.stage == .started,
           runtimeIdentity == attemptID,
           route.runtime == runtime,
           sessionCoordinator.isSelectedRuntime(runtime)
        {
            invalidatePendingSystemSchedule()
        }
        directOnlyDidNavigate(event, attemptID: attemptID, runtime: runtime)
        guard
            runtimeIdentity == attemptID,
            runtimeOpenAttempt?.id == attemptID,
            runtimeOpenAttempt?.runtime == runtime,
            route.runtime == runtime,
            sessionCoordinator.isSelectedRuntime(runtime)
        else {
            return
        }
        // Out of time: the open ends, unless a page shown uncovered stays
        // (`.cachedUnreachable`), which still takes this event (a live
        // document replacing it must not leave the banner over it).
        if expireRuntimeOpenAttemptIfNeeded(attemptID: attemptID),
           runtimeOpenAttempt?.phase != .cachedUnreachable {
            return
        }
        guard var attempt = runtimeOpenAttempt, attempt.id == attemptID else {
            return
        }

        let showsCachedPageUncovered = attempt.phase == .showingCachedLive
            || attempt.phase == .cachedUnreachable
            || attempt.phase == .cachedOffline
        if !event.fromCache, event.stage == .started {
            if attempt.listedOffline, isWaitingForCachedPage(attempt) {
                // Listed offline, and the instance loads live instead of a
                // cached page that keeps its shell (none, it declined, or
                // it fell to setup): as without a cache.
                cancelRuntimeOpen(attemptID: attemptID)
                return
            }
            attempt.startedLive = true
            runtimeOpenAttempt = attempt
        }
        switch event.stage {
        case .started:
            guard attempt.phase != .documentLoaded,
                  attempt.phase != .failed,
                  // A live navigation from a page shown uncovered: the page
                  // stays until a document replaces it (committed).
                  !showsCachedPageUncovered
            else {
                return
            }
            if attempt.automaticStartedAt == nil,
               attempt.canResumeAutomaticBudget,
               !resumeRuntimeOpenBudget(attemptID: attemptID)
            {
                return
            }
            setRuntimeOpenPhase(
                isAuthenticationDestination(event.destination)
                    ? .authenticating
                    : event.fromCache ? .showingCached : .connecting,
                attemptID: attemptID
            )
        case .committed:
            guard attempt.phase != .failed else {
                return
            }
            if leavesSignInInFront(event, phase: attempt.phase) {
                enterAwaitingUser(attempt)
                return
            }
            guard attempt.phase != .documentLoaded else {
                return
            }
            if showsCachedPageUncovered {
                // A live document replaced the page shown uncovered: from
                // here it opens as any open does, with a fresh budget. The
                // instance served it, so it is not offline.
                attempt.listedOffline = false
                runtimeOpenAttempt = attempt
                restartRuntimeOpenBudget(attemptID: attemptID)
            }
            // A cached document stays covered from its start: never the
            // uncovered `.loadingPage`.
            setRuntimeOpenPhase(
                isAuthenticationDestination(event.destination)
                    ? .authenticating
                    : event.fromCache ? .showingCached : .loadingPage,
                attemptID: attemptID
            )
        case .finished:
            guard attempt.phase != .failed else {
                return
            }
            if leavesSignInInFront(event, phase: attempt.phase) {
                enterAwaitingUser(attempt)
                return
            }
            guard attempt.phase != .documentLoaded else {
                return
            }
            if event.fromCache {
                // Loaded but covered until the instance answers for this
                // session (`runtimeCachedPageConnected`): the Web UI cannot
                // yet show content without its instance (it would fall back
                // to setup). The budget keeps running; out of time, the open
                // ends as any open does.
                setRuntimeOpenPhase(.showingCached, attemptID: attemptID)
                return
            }
            finishRuntimeOpenAutomaticBudget(
                phase: .documentLoaded,
                attemptID: attemptID
            )
            didFinishRuntimeLoading()
            Task { @MainActor [weak self] in
                await self?.continuePendingAccountHealthConnectIfReady(instanceID: runtime.instance.id)
            }
        case .handedOff:
            guard attempt.phase != .documentLoaded,
                  attempt.phase != .failed,
                  attempt.phase != .cachedUnreachable,
                  attempt.phase != .cachedOffline
            else {
                return
            }
            if attempt.phase == .showingCachedLive {
                // A link handed off from the page on screen: it stays, and
                // the open keeps waiting for the instance, budget running.
                return
            }
            pauseRuntimeOpenBudget(
                phase: attempt.phase,
                canResume: false,
                attemptID: attemptID
            )
        case .cancelled:
            // Nothing moved; a page on screen (live, or uncovered from the
            // cache) stays as it is.
            guard attempt.phase != .documentLoaded,
                  attempt.phase != .failed,
                  attempt.phase != .showingCachedLive,
                  attempt.phase != .cachedUnreachable,
                  attempt.phase != .cachedOffline
            else {
                return
            }
            if attempt.listedOffline {
                // Waiting for a cached page while listed offline: none can
                // show now, so as without one.
                cancelRuntimeOpen(attemptID: attemptID)
                return
            }
            finishRuntimeOpenAutomaticBudget(
                phase: .failed,
                attemptID: attemptID
            )
        case .restarting:
            guard attempt.phase != .documentLoaded,
                  attempt.phase != .failed
            else {
                return
            }
            if showsCachedPageUncovered {
                // The page shown uncovered is gone with its process; the
                // instance loads live, as any open.
                restartRuntimeOpenBudget(attemptID: attemptID)
            } else if attempt.automaticStartedAt == nil,
               attempt.canResumeAutomaticBudget,
               !resumeRuntimeOpenBudget(attemptID: attemptID)
            {
                return
            }
            setRuntimeOpenPhase(.connecting, attemptID: attemptID)
        case .failed:
            // A live navigation from a page shown uncovered failed before
            // replacing it: the page stays.
            guard attempt.phase != .failed, !showsCachedPageUncovered else {
                return
            }
            if attempt.listedOffline, attempt.phase != .documentLoaded {
                cancelRuntimeOpen(attemptID: attemptID)
                return
            }
            if attempt.phase == .documentLoaded {
                setRuntimeOpenPhase(.failed, attemptID: attemptID)
            } else {
                let revertible = !isAuthenticationDestination(event.destination)
                    && attempt.phase != .authenticating
                    && attempt.phase != .awaitingUser
                if attempt.isDatabaseMigrating, revertible {
                    // WKWebView's own 60 s request timeout can fire while the
                    // instance is still migrating. Keep the migrating open
                    // alive up to the ceiling and reopen through `openRuntime`
                    // once `/health` stops reporting `database_migrating`.
                    attempt.liveNavigationFailedWhileMigrating = true
                    runtimeOpenAttempt = attempt
                    return
                }
                finishRuntimeOpenAutomaticBudget(
                    phase: .failed,
                    attemptID: attemptID
                )
                if revertible, !event.receivedHTTPResponse,
                   revertTunnelOnlyIfUnreachable(attemptID: attemptID)
                    || fallBackFromListener(attemptID: attemptID, reason: .openFailed)
                {
                    // Opened again, automatic, once this callback has
                    // returned; the failed attempt waits for nothing else.
                    let runtime = attempt.runtime
                    Task { @MainActor [weak self] in
                        guard
                            let self,
                            self.runtimeIdentity == attemptID,
                            self.runtimeOpenAttempt?.id == attemptID,
                            self.runtimeOpenAttempt?.phase == .failed
                        else {
                            return
                        }
                        self.openRuntime(runtime)
                    }
                }
            }
        }
    }

    // MARK: This device's path choice

    private func preferenceOrigin(_ runtime: MobileRuntimeContext) -> String? {
        WebOrigin(url: runtime.instance.url)?.serialized
    }

    func directPathPreference(for runtime: MobileRuntimeContext) -> DirectPathPreference {
        guard let origin = preferenceOrigin(runtime) else {
            return .automatic
        }
        return directPathPreferences.preference(accountID: runtime.account.id, origin: origin)
    }

    /// Whether opens of `runtime` may use the direct path: automatic, and
    /// 「仅直连和中继」.
    private func allowsDirect(_ runtime: MobileRuntimeContext) -> Bool {
        directPathPreference(for: runtime).mode != .tunnel
    }

    /// The choice as the page reads it: with `pendingRelaunch` when
    /// 「仅直连和中继」 waits for the next launch.
    private func answering(
        _ preference: DirectPathPreference,
        for runtime: MobileRuntimeContext
    ) -> DirectPathPreference {
        var answer = preference
        answer.pendingRelaunch = preference.mode == .direct
            && directOnlyControl?.directOnlyNeedsRelaunch(forInstanceURL: runtime.instance.url) == true
        return answer
    }

    /// The runtime on screen, if it is `origin`'s and still selected.
    private func runtimeShowing(_ origin: WebOrigin) -> MobileRuntimeContext? {
        guard
            let runtime = route.runtime,
            WebOrigin(url: runtime.instance.url) == origin,
            sessionCoordinator.isSelectedRuntime(runtime)
        else {
            return nil
        }
        return runtime
    }

    /// The page chose a path for its instance. Kept, any earlier automatic
    /// reversion cleared; a change of mode reopens the instance at `url`
    /// after this answer, so every connection starts again on the new path.
    private func setDirectPathPreference(
        _ mode: DirectPathPreference.Mode,
        at origin: WebOrigin,
        reopeningAt url: URL
    ) -> DirectPathPreference? {
        guard
            let runtime = runtimeShowing(origin),
            let key = preferenceOrigin(runtime)
        else {
            return nil
        }
        let previous = directPathPreference(for: runtime)
        let next = DirectPathPreference(mode: mode, reverted: nil)
        directPathPreferences.set(next, accountID: runtime.account.id, origin: key)
        guard previous.mode != mode else {
            return answering(next, for: runtime)
        }
        directOnlyControl?.setDirectOnly(mode == .direct, forInstanceURL: runtime.instance.url)
        let answer = answering(next, for: runtime)
        guard !answer.pendingRelaunch else {
            // Recorded for the next launch: this process has nothing to
            // move over, so the page stays as it is.
            endDirectOnlyWatch()
            return answer
        }
        reopenRuntime(runtime, at: url)
        return answer
    }

    /// Opens `runtime` again at `url` once the current call has returned:
    /// every connection starts again on the path now chosen.
    private func reopenRuntime(_ runtime: MobileRuntimeContext, at url: URL?) {
        let identity = runtimeIdentity
        Task { @MainActor [weak self] in
            guard
                let self,
                self.runtimeIdentity == identity,
                self.route.runtime == runtime || self.runtimeOpenAttempt?.runtime == runtime,
                self.sessionCoordinator.isSelectedRuntime(runtime)
            else {
                return
            }
            // Pass `url` into `openRuntime` so `runtimeStartURL` is bound to
            // the attempt's real identity even if the AI-consent gate pauses first.
            _ = self.openRuntime(runtime, startURL: url)
        }
    }

    /// The page-load reason for the newly created controller of `runtime`, once.
    func takeRuntimeInitialLoadReason(
        for runtime: MobileRuntimeContext
    ) -> DirectPathUse.PageLoadReason {
        guard
            let pending = runtimeInitialLoadReason,
            pending.runtime == runtime,
            pending.identity == runtimeIdentity
        else {
            return .other
        }
        runtimeInitialLoadReason = nil
        return pending.reason
    }

    /// The URL the new controller of `runtime` starts at, once.
    func takeRuntimeStartURL(for runtime: MobileRuntimeContext) -> URL? {
        guard
            let start = runtimeStartURL,
            start.runtime == runtime,
            start.identity == runtimeIdentity
        else {
            return nil
        }
        runtimeStartURL = nil
        return start.url
    }

    /// "Cloudflare tunnel only", and this open of the instance ran out of
    /// time or its document failed to load, while the device has a network
    /// and avibe.bot lists the instance online: the path is what fails, so
    /// the choice goes back to automatic (once; it stays automatic until
    /// chosen again), and the page is told. The caller opens it again.
    /// Not while a sign-in page is in front (its host is not the tunnel),
    /// nor over a cached page shown uncovered (it stays, with its banner).
    private func revertTunnelOnlyIfUnreachable(attemptID: Int) -> Bool {
        guard
            let directPathController,
            // While the listener is being bound again, the path says
            // nothing yet about this device's choice.
            directPathController.listenerRecovery == nil,
            runtimeIdentity == attemptID,
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            ![.authenticating, .awaitingUser, .showingCachedLive].contains(attempt.phase),
            route.runtime == attempt.runtime,
            // As the reopen requires.
            sessionCoordinator.keepsSelectedRuntime(attempt.runtime),
            networkPath.isSatisfied,
            sessionCoordinator.currentInstances
                .first(where: { $0.id == attempt.runtime.instance.id })?.available == true,
            directPathPreference(for: attempt.runtime).mode == .tunnel,
            let origin = preferenceOrigin(attempt.runtime)
        else {
            return false
        }
        storeReversion(of: attempt.runtime, origin: origin, from: .tunnel)
        return true
    }

    /// Never locked out by a connection choice (Product, 2026-11-28): this
    /// open failed, or ran out of time, before its first load.
    /// - 「仅直连和中继」 goes back to automatic, with the dated line (B): a
    ///   strict open that cannot reach its instance never strands the user.
    /// - An automatic host the listener carried nothing for, every
    ///   connection of it given up, leaves the listener for the rest of the
    ///   process and loads by WebKit's own path (C), as Safari's pages do:
    ///   whatever stopped both of the listener's legs (a VPN whose addresses
    ///   it refuses, such as an IPv6 fake prefix; a network that drops its connections) is behind
    ///   WebKit's path for this host from now on.
    /// The caller opens again. Each can happen once per host per launch: a
    /// reverted host is automatic, and a bypassed one has no route.
    /// `reason` is what a fallback that takes the host off the route is
    /// counted as (`route_fallbacks`).
    private func fallBackFromListener(attemptID: Int, reason: DirectRouteFallbacks.Reason) -> Bool {
        guard
            let directPathController,
            runtimeIdentity == attemptID,
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            ![.authenticating, .awaitingUser, .showingCachedLive].contains(attempt.phase),
            // As the reopen requires.
            sessionCoordinator.keepsSelectedRuntime(attempt.runtime),
            // With no network at all, nothing would open by any path.
            networkPath.isSatisfied
        else {
            return false
        }
        let runtime = attempt.runtime
        if directPathPreference(for: runtime).mode == .direct {
            return revertDirectOnlyToOpenAgain(runtime)
        }
        guard directPathController.listenerCannotCarry(forInstanceURL: runtime.instance.url) else {
            return false
        }
        guard directPathController.bypassListener(forInstanceURL: runtime.instance.url) else {
            return false
        }
        DirectRouteFallbacks.shared.record(reason)
        return true
    }

    /// Whether `runtime`'s document is being loaded: the view's own
    /// main-frame navigation of the instance's page has started and not
    /// finished (the first load, or any later one: a restart, a reload
    /// after the web content process ended), or the open under way has its
    /// cached page still covered, waiting for the instance
    /// (`.showingCached`: that navigation has finished, the page has not
    /// yet read what it needs). A script, stylesheet or first read cut
    /// there is not made again by WebKit or the page.
    private func isLoadingDocument(of runtime: MobileRuntimeContext) -> Bool {
        guard showsOrOpens(runtime) else {
            return false
        }
        if runtimeController?.isLoadingInstanceDocument == true {
            return true
        }
        guard let attempt = runtimeOpenAttempt, attempt.runtime == runtime else {
            return false
        }
        return attempt.phase == .showingCached
    }

    /// A change of connection choice closed connections of `runtime`'s page
    /// while its document was still loading (`DirectPathController.cutover`:
    /// the link of 「仅直连和中继」 arriving on a slow network): the page is
    /// loaded again, where it is, on the policy now in force.
    private func reloadPageCutWhileLoading(_ runtime: MobileRuntimeContext) {
        guard showsOrOpens(runtime) else {
            return
        }
        runtimeController?.reloadInstancePage()
    }

    /// `runtime` is the one shown or being opened, and still selected: the
    /// view (`runtimeController`) is its view.
    private func showsOrOpens(_ runtime: MobileRuntimeContext) -> Bool {
        (route.runtime == runtime || runtimeOpenAttempt?.runtime == runtime)
            && sessionCoordinator.isSelectedRuntime(runtime)
    }

    /// 「仅直连和中继」 back to automatic for an open that is about to be
    /// made again (B): recorded with its dated line, the page told, and the
    /// controller's host automatic before that open prepares its route.
    @discardableResult
    private func revertDirectOnlyToOpenAgain(_ runtime: MobileRuntimeContext) -> Bool {
        guard let origin = preferenceOrigin(runtime) else {
            return false
        }
        if directOnlyWatch?.runtime == runtime {
            endDirectOnlyWatch()
        }
        storeReversion(of: runtime, origin: origin, from: .direct)
        directOnlyControl?.setDirectOnly(false, forInstanceURL: runtime.instance.url)
        return true
    }

    /// 「仅直连和中继」, and this open ran out of time while rule c's clock
    /// ran (the listener failing past its first attempt): rule c is applied
    /// here rather than let the open end first and take the watch with it,
    /// which would leave the choice held for good. The caller opens again.
    private func revertDirectOnlyIfListenerDown(attemptID: Int) -> Bool {
        guard
            let attempt = runtimeOpenAttempt,
            attempt.id == attemptID,
            ![.authenticating, .awaitingUser, .showingCachedLive].contains(attempt.phase),
            let watch = directOnlyWatch,
            watch.runtime == attempt.runtime,
            watch.listenerClock.downSince != nil,
            directPathPreference(for: attempt.runtime).mode == .direct,
            sessionCoordinator.keepsSelectedRuntime(attempt.runtime),
            let origin = preferenceOrigin(attempt.runtime)
        else {
            return false
        }
        endDirectOnlyWatch()
        storeReversion(of: attempt.runtime, origin: origin, from: .direct)
        // The controller hears it when the caller opens again
        // (`applyDirectOnly`), after this attempt has been replaced: told
        // here, its availability change would end this attempt as timed out.
        return true
    }

    /// The choice goes back to automatic, recording from what, and the page
    /// is told. Without `notes` (rule b: three drops) nothing is recorded:
    /// the page shows automatic and no line.
    private func storeReversion(
        of runtime: MobileRuntimeContext,
        origin: String,
        from mode: DirectPathPreference.Mode,
        notes: Bool = true
    ) {
        let reverted = notes
            ? DirectPathPreference(
                mode: .automatic,
                reverted: .init(at: Date(), reason: .unreachable, from: mode)
            )
            : DirectPathPreference.automatic
        directPathPreferences.set(reverted, accountID: runtime.account.id, origin: origin)
        runtimeController?.deliverDirectPreferenceChanged(reverted)
    }

    // MARK: 「仅直连和中继」

    /// Revert-rule state for one runtime (`DirectOnlyRevertRules`).
    private struct DirectOnlyWatch {
        let runtime: MobileRuntimeContext
        var rules = DirectOnlyRevertRules()
        /// Rule c's clock (`DirectOnlyListenerClock`).
        var listenerClock = DirectOnlyListenerClock()
        /// The view's last committed document is a sign-in page, not the
        /// instance's. Nothing replaces that page: a reopen waits, a revert
        /// is made without one, and a2's time does not run.
        var awayFromInstance = false
        /// The link dropped while a sign-in page was in front: the reopen
        /// waits for the view to come back to the instance.
        var reopenOnInstancePage = false
        /// The controller's drop count last seen.
        var strictFailures: UInt64?
    }

    /// The controller hears this device's choice for `runtime`'s host:
    /// before its route is prepared at each open (selection and restore
    /// included). Idempotent.
    private func applyDirectOnly(for runtime: MobileRuntimeContext) {
        directOnlyControl?.setDirectOnly(
            directPathPreference(for: runtime).mode == .direct,
            forInstanceURL: runtime.instance.url
        )
    }

    /// A new bootstrap of `runtime` (an open, a return to the foreground):
    /// the revert rules run while 「仅直连和中继」 is in effect in this
    /// process, and not at all while it waits for the next launch.
    private func beginDirectOnlyBootstrap(for runtime: MobileRuntimeContext, opening: Bool = false) {
        let url = runtime.instance.url
        guard
            let control = directOnlyControl,
            directPathPreference(for: runtime).mode == .direct,
            !control.directOnlyNeedsRelaunch(forInstanceURL: url)
        else {
            endDirectOnlyWatch()
            return
        }
        var watch = directOnlyWatch.flatMap { $0.runtime == runtime ? $0 : nil }
            ?? DirectOnlyWatch(runtime: runtime)
        if opening {
            // A new view: whatever page the last one showed is gone. The
            // drops counted so far (rule b) stay.
            watch.awayFromInstance = false
            watch.reopenOnInstancePage = false
        }
        watch.rules.beginBootstrap(
            unlinkedRendezvous: control.unlinkedRendezvousCount(forInstanceURL: url),
            linked: control.isDirectOnlyLinked(forInstanceURL: url)
        )
        directOnlyWatch = watch
        checkDirectOnly()
    }

    private func endDirectOnlyWatch() {
        directOnlyWatch = nil
        directOnlyCheck?.cancel()
        directOnlyCheck = nil
    }

    /// The view's navigations, for the rules: a live document of the
    /// instance committed (the instance answered: rule a2's evidence); the
    /// view left for a sign-in page, or came back from one.
    private func directOnlyDidNavigate(
        _ event: RuntimeNavigationEvent,
        attemptID: Int,
        runtime: MobileRuntimeContext
    ) {
        // The current view's only: an earlier one's late event says nothing
        // of the page in front.
        guard directOnlyWatch?.runtime == runtime, runtimeIdentity == attemptID else {
            return
        }
        if event.stage == .committed, isAuthenticationDestination(event.destination) {
            directOnlyWatch?.awayFromInstance = true
            directOnlyWatch?.rules.noteLeftInstancePage()
            checkDirectOnly()
            return
        }
        guard event.destination == .instance else {
            return
        }
        switch event.stage {
        case .committed:
            directOnlyWatch?.awayFromInstance = false
            if directOnlyWatch?.reopenOnInstancePage == true {
                // Back on the instance after a sign-in that a drop waited for.
                directOnlyWatch?.reopenOnInstancePage = false
                reopenRuntime(runtime, at: runtimeController?.instancePageURL)
                return
            }
            guard !event.fromCache else {
                return
            }
            directOnlyWatch?.rules.noteFreshPage(at: .now)
            checkDirectOnly()
        case .failed:
            // The way back from the sign-in page failed (the link it would
            // need is the one that dropped): the waiting reopen is made now.
            guard directOnlyWatch?.reopenOnInstancePage == true else {
                return
            }
            directOnlyWatch?.awayFromInstance = false
            directOnlyWatch?.reopenOnInstancePage = false
            reopenRuntime(runtime, at: nil)
        case .started, .finished, .handedOff, .cancelled, .restarting:
            break
        }
    }

    /// Reads the controller and applies the rules: on a change of
    /// availability, a fresh page, a bootstrap, and when a rule's time is
    /// due. Nothing in the background.
    private func checkDirectOnly() {
        directOnlyCheck?.cancel()
        directOnlyCheck = nil
        guard var watch = directOnlyWatch, let control = directOnlyControl else {
            return
        }
        let runtime = watch.runtime
        let url = runtime.instance.url
        guard
            // Shown, or being opened (its route is prepared on the loading
            // screen, and rendezvous are answered meanwhile).
            route.runtime == runtime || runtimeOpenAttempt?.runtime == runtime,
            sessionCoordinator.isSelectedRuntime(runtime),
            directPathPreference(for: runtime).mode == .direct,
            !control.directOnlyNeedsRelaunch(forInstanceURL: url)
        else {
            endDirectOnlyWatch()
            return
        }
        guard runtimeOpenBackgroundedAt == nil else {
            watch.listenerClock.reset()
            directOnlyWatch = watch
            return
        }
        let recovery = directPathController?.listenerRecovery
        let listenerDownSince = watch.listenerClock.observe(
            recovery: recovery.map {
                (since: $0.since, failureAt: $0.lastFailure?.at, waiting: $0.lastFailure?.step == .waiting)
            }
        )
        let strictFailures = control.strictFailureCount(forInstanceURL: url)
        let dropped = watch.strictFailures.map { strictFailures > $0 } ?? false
        watch.strictFailures = strictFailures
        let decision = watch.rules.observe(
            DirectOnlyRevertRules.Observation(
                now: .now,
                linked: control.isDirectOnlyLinked(forInstanceURL: url),
                strictFailures: strictFailures,
                unlinkedRendezvous: control.unlinkedRendezvousCount(forInstanceURL: url),
                listenerDownSince: listenerDownSince
            )
        )
        directOnlyWatch = watch
        switch decision {
        case .revert:
            revertDirectOnly(runtime, notes: true)
        case .revertWithoutNotice:
            revertDirectOnly(runtime, notes: false)
        case .keep(let nextCheck):
            if dropped {
                // The link dropped: the controller only says so (it is not a
                // fallback). Re-establishing it takes one full reopen (stop,
                // prepare the route, open), as for a fresh open; a reload of
                // the same WebView would not reach the tunnel again. Not
                // over a sign-in page in front: that waits for the
                // instance's page to come back.
                if watch.awayFromInstance {
                    watch.reopenOnInstancePage = true
                    directOnlyWatch = watch
                    return
                }
                reopenRuntime(runtime, at: runtimeController?.instancePageURL)
                return
            }
            guard let nextCheck else {
                return
            }
            directOnlyCheck = Task { @MainActor [weak self] in
                try? await Task.sleep(until: nextCheck, clock: .continuous)
                guard !Task.isCancelled else {
                    return
                }
                self?.checkDirectOnly()
            }
        }
    }

    /// The rules found that 「仅直连和中继」 cannot reach the instance: back
    /// to automatic (`reverted.from` direct), the page told, and the
    /// instance opened again where it was.
    private func revertDirectOnly(_ runtime: MobileRuntimeContext, notes: Bool) {
        let signInInFront = directOnlyWatch?.awayFromInstance == true
        endDirectOnlyWatch()
        guard let origin = preferenceOrigin(runtime) else {
            return
        }
        storeReversion(of: runtime, origin: origin, from: .direct, notes: notes)
        directOnlyControl?.setDirectOnly(false, forInstanceURL: runtime.instance.url)
        // A sign-in page in front is not replaced: the host is automatic
        // from here (the controller has moved its route), and the instance
        // loads that way when the sign-in returns to it.
        guard !signInInFront else {
            return
        }
        reopenRuntime(runtime, at: runtimeController?.instancePageURL)
    }

    /// Whether a navigation event leaves avibe.bot's sign-in in front of the
    /// person, the one place the open decides it. A sign-in document that
    /// finished does, whatever the open had reached. Once the instance's
    /// page has loaded, one that committed does too: the page's script can
    /// send the view there after the open settled (the shell is served
    /// without a session), and a link tapped before that document finishes
    /// takes its finish. During the open a committed sign-in stays covered
    /// until it finishes. A third-party sign-in the App declined leaves the
    /// view where it was: the sign-in page during the open (or once one
    /// committed after the load), the instance's page once loaded.
    private func leavesSignInInFront(
        _ event: RuntimeNavigationEvent,
        phase: RuntimeOpenPhase
    ) -> Bool {
        switch (event.stage, event.destination) {
        case (.finished, .authentication):
            return true
        case (.committed, .authentication):
            return phase == .documentLoaded
        case (.finished, .thirdPartySignIn):
            return phase != .documentLoaded
        default:
            return false
        }
    }

    /// The open waits for the person at avibe.bot's sign-in: the banner
    /// with Cancel, the budget paused, one line, once per landing (a later
    /// navigation leaves it). From a page that had loaded, the way back to
    /// the instance is timed as a new open's: its budget starts whole when
    /// the sign-in returns.
    private func enterAwaitingUser(_ attempt: RuntimeOpenAttempt) {
        guard attempt.phase != .awaitingUser else {
            return
        }
        var attempt = attempt
        if attempt.phase == .documentLoaded {
            attempt.remainingAutomaticBudget = runtimeOpenBudget
            attempt.canResumeAutomaticBudget = true
            attempt.isTakingLong = false
            runtimeOpenAttempt = attempt
        }
        pauseRuntimeOpenBudget(
            phase: .awaitingUser,
            canResume: attempt.canResumeAutomaticBudget,
            attemptID: attempt.id
        )
        reportAwaitingUser(attemptID: attempt.id, runtime: attempt.runtime)
    }

    private func isAuthenticationDestination(
        _ destination: NavigationDestination?
    ) -> Bool {
        switch destination {
        case .authentication, .thirdPartySignIn:
            return true
        case .instance, .external, .browserInternal, nil:
            return false
        }
    }

    /// WebKit is suspended in the background, so a slow open there is
    /// paused, not failing: the budget clock stops here and its timers are
    /// cancelled. Resigning active alone (Control Center, an alert) keeps
    /// WebKit running and keeps charging the budget.
    private func runtimeOpenDidEnterBackground() {
        healthSync?.setBackground()
        networkStatusCoordinator.stop()
        guard runtimeOpenBackgroundedAt == nil else {
            return
        }
        runtimeOpenBackgroundedAt = runtimeOpenTiming.now
        cancelRuntimeOpenTimers()
        directOnlyCheck?.cancel()
        directOnlyCheck = nil
        // Rule c counts the foreground only.
        directOnlyWatch?.listenerClock.reset()
    }

    /// Restarts the budget clock and schedules only the running attempt's
    /// remainder. A timer that could not fire on time (no background
    /// interval was reported) ends its attempt here.
    private func runtimeOpenWillEnterForeground() {
        networkStatusCoordinator.start()
        Task { await healthSync?.resume(foreground: true) }
        Task { [weak self] in
            await self?.systemScheduleCoordinator.retryPendingCleanup()
        }
        if let backgroundedAt = runtimeOpenBackgroundedAt {
            runtimeOpenBackgroundTime += runtimeOpenTiming.now - backgroundedAt
            runtimeOpenBackgroundedAt = nil
        }
        if route.runtime != nil || runtimeOpenAttempt != nil,
           !sessionCoordinator.sessionConfirmationIsCurrent
        {
            // The App stayed alive past the confirmation's lifetime: as a
            // cold start would, the page is closed and avibe.bot asked
            // before anything of the instance is loaded again.
            confirmSessionThenOpen(atTheReturn: true)
            return
        }
        renewSessionConfirmationIfDue()
        if let runtime = route.runtime {
            // Back from the background the view of before lives on: an
            // instance that is not clean is opened anew, without waiting
            // for an answer.
            openPageAnewIfNotClean(account: runtime.account.id, instance: runtime.instance.id)
            beginDirectOnlyBootstrap(for: runtime)
        } else {
            // An open still held on the loading screen: its rules look again.
            checkDirectOnly()
        }
        guard let attemptID = runtimeOpenAttempt?.id else {
            return
        }
        scheduleRuntimeOpenTimers(
            attemptID: attemptID,
            probeNowIfTakingLong: true
        )
    }

    /// How long after a return the quiet read starts: what brought the App
    /// back (a notification tap, a shortcut) is handled first.
    static let sessionRenewalDelay: Duration = .seconds(2)

    /// An App that keeps running reads its session only at launch, so its
    /// confirmation would run out after `MobileSessionConfirmation.lifetime`
    /// and the page be closed for a check. From `renewalAge` on, a return to
    /// the foreground with an instance open reads the session quietly
    /// behind the page instead. Its answer acts as any session read's does
    /// (a signed-out or changed account, or an instance gone from the list,
    /// closes the page); no answer changes nothing.
    private func renewSessionConfirmationIfDue() {
        guard
            hasCompletedBootstrap,
            sessionRenewal == nil,
            sessionConfirmation == nil,
            route.runtime != nil,
            sessionCoordinator.sessionConfirmationIsDueForRenewal
        else {
            return
        }
        sessionRenewal = Task { [weak self] in
            try? await Task.sleep(for: Self.sessionRenewalDelay)
            guard let self else {
                return
            }
            defer { self.sessionRenewal = nil }
            await self.sessionCoordinator.waitForSelectionKeepingOperations(
                atMost: Self.selectionKeepingWait
            )
            guard
                self.sessionConfirmation == nil,
                self.sessionCoordinator.sessionConfirmationIsDueForRenewal
            else {
                return
            }
            self.sessionRenewalIsReading = true
            _ = try? await self.sessionCoordinator.refresh()
            self.sessionRenewalIsReading = false
            // Push work the read held off (the account was busy), while
            // the answer left the account and its open instance in place.
            if let runtime = self.route.runtime,
               self.sessionCoordinator.isCurrentRuntime(runtime)
            {
                self.nativePushCoordinator.resumeAfterAccountActivation()
            }
            // A tap or shortcut that arrived during the read.
            self.deliverPendingInstanceOpen()
        }
    }

    /// Whether work that reaches an instance without its page (a Live
    /// Activity's requests) may go to `origin` for `accountID`: the session
    /// lists that address for that account, and avibe.bot confirmed the
    /// session within its lifetime.
    private func sessionVouches(forAccount accountID: String, origin: String) -> Bool {
        sessionCoordinator.sessionConfirmationIsCurrent
            && sessionCoordinator.currentAccount?.id == accountID
            && sessionCoordinator.currentInstances.contains {
                WebOrigin(url: $0.url)?.serialized == origin
            }
    }

    /// avibe.bot's last confirmation of the session is past its lifetime
    /// (`MobileSessionConfirmation.lifetime`), and an
    /// instance is to open or is open: whatever is open is closed, avibe.bot
    /// is asked, and then the account's selected instance opens, if it still
    /// lists it. With no answer (offline, a failed read) the App stops at
    /// the instance list; a signed-out or changed account, or an instance
    /// that left the list, is handled as after any session read.
    /// `atTheReturn`: nothing asked for an open (the App came back to the
    /// foreground); under the account page only the runtime goes then.
    private func confirmSessionThenOpen(atTheReturn: Bool = false) {
        runtimeOpenNotice = nil
        invalidatePendingSystemSchedule()
        if let previous = runtimeOpenAttempt {
            lastRuntimeOpenTermination = RuntimeOpenTermination(
                attemptID: previous.id,
                instanceName: previous.runtime.instance.name,
                lastPhase: previous.phase,
                reason: .replaced
            )
        }
        runtimeOpenAttempt = nil
        cancelRuntimeOpenTimers()
        stopRuntime()
        if atTheReturn, case .accountOverBrowser = route {
            // The account page stays; only the runtime under it goes. An
            // instance chosen there opens through this check.
            route = .onboarding(.account)
            return
        }
        route = .loading
        guard sessionConfirmation == nil else {
            // The check under way opens what is selected when it answers.
            return
        }
        sessionConfirmation = Task { [weak self] in
            guard let self else {
                return
            }
            await self.sessionCoordinator.waitForSelectionKeepingOperations(
                atMost: Self.selectionKeepingWait
            )
            let checked = try? await self.sessionCoordinator.refresh()
            self.sessionConfirmation = nil
            guard self.route == .loading, self.runtimeOpenAttempt == nil else {
                // Something else took the screen meanwhile (an account
                // transition from the answer itself, the instance list). A
                // tap or shortcut that waited is delivered against it, as
                // after a bootstrap.
                self.deliverPendingInstanceOpen()
                return
            }
            guard
                let checked,
                self.sessionCoordinator.sessionConfirmationIsCurrent,
                let runtime = self.sessionCoordinator.restorableRuntime(
                    from: checked,
                    opensOffline: self.hasUsableCachedPage(for:)
                )
            else {
                // No answer, or nothing to open: what waited is dropped
                // with it (it could only ask again).
                if self.hasCompletedBootstrap {
                    self.pendingInstanceOpen = nil
                }
                self.clearPendingPushOpened()
                self.route = .onboarding(.instances)
                return
            }
            // A tap or shortcut that waited opens what it names, against
            // the answered session; otherwise the selected instance opens.
            self.deliverPendingInstanceOpen()
            if self.route == .loading,
               self.runtimeOpenAttempt == nil,
               self.sessionConfirmation == nil
            {
                self.openRuntime(runtime, loadReason: atTheReturn ? .return : nil)
                self.settleListedAvailability(runtime, checked: checked)
            }
        }
    }

    @discardableResult
    private func openRuntime(
        _ runtime: MobileRuntimeContext,
        loadReason: DirectPathUse.PageLoadReason? = nil,
        startURL: URL? = nil
    ) -> Bool {
        // The open path asks `keepsSelectedRuntime`: a push update the open
        // itself starts (or any selection-keeping request) does not end it;
        // a reset, a sign-out, an account change, or any other operation
        // does. Direct authorization asks the same (the controller's
        // closure, and the page for the rendezvous request).
        guard sessionCoordinator.keepsSelectedRuntime(runtime) else {
            return false
        }
        if let wanted = pendingAccountHealthConnect,
           wanted.accountID != runtime.account.id || wanted.instanceID != runtime.instance.id
        {
            pendingAccountHealthConnect = nil
        }
        if let active = activeAccountHealthConnect,
           active.target.accountID != runtime.account.id || active.target.instanceID != runtime.instance.id
        {
            clearActiveAccountHealthConnect()
            finishAccountHealthSheet()
        }
        if let pendingPushOpened,
           pendingPushOpened.instanceOrigin
                != WebOrigin(url: runtime.instance.url)?.serialized
        {
            clearPendingPushOpened()
        }
        // Nothing of an instance is loaded on a session avibe.bot has not
        // confirmed within its lifetime: its address may no longer lead to
        // that instance. The check comes first, then the open.
        guard sessionCoordinator.sessionConfirmationIsCurrent else {
            confirmSessionThenOpen()
            return true
        }
        // AI-service disclosure gate (Guidelines 5.1.1(i) / 5.1.2(i)):
        // Fast path: when every service this Avibe named last time already has
        // consent under this account, open immediately at zero latency and
        // refresh the service list quietly in the background for next time.
        if aiConsentStore.hasCachedConsent(
            accountID: runtime.account.id,
            instanceID: runtime.instance.id
        ) {
            aiConsentTask?.cancel()
            aiConsentTask = nil
            aiConsentPendingOpen = nil
            aiConsentPrompt = nil
            let opened = openRuntimeAfterAIConsent(
                runtime,
                loadReason: loadReason,
                startURL: startURL
            )
            if opened {
                refreshAIServicesInBackground(for: runtime)
            }
            return opened
        }
        // Gate path: fetch this Avibe's AI & speech service names without showing
        // an empty page over the list. Fail closed if the URL has no valid origin.
        aiConsentTask?.cancel()
        aiConsentPendingOpen = nil
        aiConsentPrompt = nil
        guard let origin = WebOrigin(url: runtime.instance.url) else {
            clearPendingPushOpened()
            stopRuntime()
            route = .onboarding(.instances)
            return false
        }
        let discovery = resolvedAIServiceDiscovery()
        let accountID = runtime.account.id
        let instanceID = runtime.instance.id
        let instanceName = runtime.instance.name
        let storeID = runtime.websiteDataStoreID
        let timeout = aiConsentStore.lastKnownServices(accountID: accountID, instanceID: instanceID) == nil
            ? aiConsentFirstDiscoveryTimeout
            : aiConsentDiscoveryTimeout
        let prepareRouteClosure: (@MainActor () async -> Void)? = directPathController.map { controller in
            { [weak self] in
                guard let self, self.sessionCoordinator.keepsSelectedRuntime(runtime) else { return }
                await controller.prepareRoute(for: runtime, stillWanted: { [weak self] in
                    self?.sessionCoordinator.keepsSelectedRuntime(runtime) ?? false
                })
            }
        }
        aiConsentTask = Task { @MainActor [weak self] in
            let rawResult = await discovery.discover(
                accountID: accountID,
                instanceID: instanceID,
                origin: origin,
                storeIdentifier: storeID,
                allowSessionBootstrap: true,
                prepareRoute: prepareRouteClosure,
                timeout: timeout
            )
            guard !Task.isCancelled, let self,
                  self.sessionCoordinator.keepsSelectedRuntime(runtime)
            else {
                return
            }
            self.aiConsentTask = nil
            let acceptedBefore = self.aiConsentStore.acceptedKeys(forAccount: accountID)
            let result = rawResult.resolvedForAccount(acceptedKeys: acceptedBefore, instanceID: instanceID)
            let speechKeyAlreadyAccepted = result.voice.speechServiceKey(instanceID: instanceID)
                .map { acceptedBefore.contains($0) } ?? false
            if !self.aiConsentStore.needsConsent(
                accountID: accountID,
                instanceID: instanceID,
                result: result
            ) {
                self.aiConsentStore.noteAlreadyConsented(
                    accountID: accountID,
                    instanceID: instanceID,
                    result: result
                )
                // If this account already accepted the speech service on another Avibe
                // (or a previous write failed) and this home reports `consent: null`,
                // write the grant once before loading the page.
                if result.voice.isServerNotAsked
                    && !self.aiConsentStore.wasVoiceConsentWritten(accountID: accountID, instanceID: instanceID)
                {
                    await self.syncVoiceConsentAfterAcceptance(
                        runtime: runtime,
                        voice: result.voice,
                        speechKeyWasAlreadyAccepted: speechKeyAlreadyAccepted
                    )
                    guard !Task.isCancelled, self.sessionCoordinator.keepsSelectedRuntime(runtime) else {
                        return
                    }
                } else if result.voice.consent == .declined {
                    self.aiConsentStore.clearVoiceConsentPendingWrite(accountID: accountID, instanceID: instanceID)
                }
                _ = self.openRuntimeAfterAIConsent(
                    runtime,
                    loadReason: loadReason,
                    startURL: startURL
                )
                Task { @MainActor [weak self] in
                    await self?.onAIConsentGranted(accountID, instanceID)
                }
                return
            }
            // Keep the list behind the sheet rather than a blank loading view.
            if self.route == .loading {
                self.route = .onboarding(.instances)
            }
            self.aiConsentPendingOpen = (
                runtime: runtime,
                loadReason: loadReason,
                startURL: startURL,
                result: result,
                speechKeyWasAlreadyAccepted: speechKeyAlreadyAccepted
            )
            self.aiConsentPrompt = AIConsentPrompt(
                id: UUID(),
                accountID: accountID,
                instanceID: instanceID,
                instanceName: instanceName,
                result: result
            )
        }
        return true
    }

    @discardableResult
    private func openRuntimeAfterAIConsent(
        _ runtime: MobileRuntimeContext,
        loadReason: DirectPathUse.PageLoadReason? = nil,
        startURL: URL? = nil
    ) -> Bool {
        guard sessionCoordinator.keepsSelectedRuntime(runtime) else {
            return false
        }
        guard sessionCoordinator.sessionConfirmationIsCurrent else {
            confirmSessionThenOpen()
            return true
        }
        if let origin = WebOrigin(url: runtime.instance.url)?.serialized {
            departedInstanceData.noteOpened(
                accountID: runtime.account.id,
                origin: origin,
                store: runtime.websiteDataStoreID
            )
        }
        let turnTarget = liveActivityTarget
        turnActivities.selectTarget(turnTarget)
        Task { await turnActivities.reconcile(target: turnTarget) }
        nativePushCoordinator.resumeAfterAccountActivation()
        if let previous = runtimeOpenAttempt {
            lastRuntimeOpenTermination = RuntimeOpenTermination(
                attemptID: previous.id,
                instanceName: previous.runtime.instance.name,
                lastPhase: previous.phase,
                reason: .replaced
            )
        }
        runtimeOpenAttempt = nil
        cancelRuntimeOpenTimers()
        stopRuntime()
        let identity = beginRuntimeOpenAttempt(
            for: runtime,
            phase: directPathController == nil ? .connecting : .preparingRoute
        )
        if let startURL {
            runtimeStartURL = (runtime, identity, startURL)
        }
        let resolvedLoadReason: DirectPathUse.PageLoadReason
        if !hasOpenedFirstRuntime {
            hasOpenedFirstRuntime = true
            resolvedLoadReason = loadReason ?? .first
        } else {
            resolvedLoadReason = loadReason ?? .other
        }
        runtimeInitialLoadReason = (runtime, identity, resolvedLoadReason)
        guard let directPathController else {
            guard pageSignIns.isNotClean(
                PageSignIns.name(account: runtime.account.id, instance: runtime.instance.id)
            ) else {
                route = .browser(runtime)
                return true
            }
            // Not clean: its stores first, then the view.
            route = .loading
            Task { [weak self] in
                await self?.removeWhatHoldsCodeIfNotClean(for: runtime, identity: identity)
                guard let self, self.runtimeIdentity == identity, self.route == .loading else {
                    return
                }
                self.route = .browser(runtime)
            }
            return true
        }
        // The route is prepared whatever this device's path choice: a host
        // loaded once without one keeps WebKit's pooled public connections
        // on this store, so a later Automatic could never take effect
        // (remote-direct-ios.md section 2). Under "Cloudflare tunnel only"
        // nothing is selected (`settleOpen`): the transport never dials and
        // every plan has only the public candidate.
        // The route for the instance's host must be in place before the
        // runtime's first load (docs/plans/remote-direct-ios.md section 5).
        // Its wait consumes the same fixed attempt budget as Web navigation.
        // 「仅直连和中继」 is set for the host before its route is.
        applyDirectOnly(for: runtime)
        beginDirectOnlyBootstrap(for: runtime, opening: true)
        route = .loading
        let stillWanted = { [weak self] () -> Bool in
            guard let self else {
                return false
            }
            return self.runtimeIdentity == identity
                && self.runtimeOpenAttempt?.id == identity
                && self.route == .loading
                && self.sessionCoordinator.keepsSelectedRuntime(runtime)
        }
        Task { [weak self] in
            // The view of before is closed: an instance that is not clean
            // has its stores cleaned before anything of it is loaded.
            await self?.removeWhatHoldsCodeIfNotClean(for: runtime, identity: identity)
            await directPathController.prepareRoute(
                for: runtime,
                stillWanted: stillWanted
            )
            #if DEBUG
            self?.cookieProbeBeforeFirstLoad(attemptID: identity, runtime: runtime)
            #endif
            guard let self,
                  self.runtimeIdentity == identity,
                  self.runtimeOpenAttempt?.id == identity,
                  self.route == .loading,
                  !self.expireRuntimeOpenAttemptIfNeeded(attemptID: identity)
            else {
                // Something newer took the route, or the total budget ended.
                return
            }
            guard self.sessionCoordinator.keepsSelectedRuntime(runtime) else {
                self.terminateRuntimeOpen(
                    attemptID: identity,
                    reason: .accountTransition,
                    showsNotice: false
                )
                return
            }
            self.settleOpen(of: runtime, identity: identity)
        }
        return true
    }

    /// The creation boundary of a runtime's WebView, decided synchronously
    /// from the load gate. Open: the browser. Held (the host has a route
    /// and the listener is closed or being bound again): the loading route
    /// stays and the open waits in its slot for the return to settle.
    /// Fault (something else may hold the listener's port): it waits in the
    /// same slot, until an attempt has made the port the App's again.
    private func settleOpen(of runtime: MobileRuntimeContext, identity: Int) {
        guard let directPathController else {
            return
        }
        // An open held across the end of the confirmation's lifetime (in
        // the background): no WebView before avibe.bot has answered.
        guard sessionCoordinator.sessionConfirmationIsCurrent else {
            confirmSessionThenOpen()
            return
        }
        // About to act on the gate: a failure already recorded is heard
        // first.
        directPathController.settleRecordedFault()
        switch directPathController.loadGate(for: runtime) {
        case .open:
            deferredOpen = nil
            setRuntimeOpenPhase(.connecting, attemptID: identity)
            route = .browser(runtime)
            // "Cloudflare tunnel only": routed, never selected.
            if allowsDirect(runtime) {
                directPathController.runtimeDidOpen(runtime)
            }
        case .held, .fault:
            // No WebView is made against a port the App does not hold. The
            // open's own line, long-wait row and budget apply meanwhile.
            deferredOpen = (runtime, identity)
        }
    }

    /// A load gate or the listener's recovery may have changed: the
    /// listener was closed for the background, a return was settled, or an
    /// attempt to bind its port again failed or succeeded. Nothing is
    /// replayed from an earlier decision: the root reads the gate again, a
    /// held open is decided again for its own identity, and the live
    /// runtime's WebView is told, for an automatic load it is holding.
    private func directAvailabilityDidChange() {
        objectWillChange.send()
        updateListenerRecovery()
        if let deferred = deferredOpen {
            if runtimeIdentity != deferred.identity
                || runtimeOpenAttempt?.id != deferred.identity
                || route != .loading
            {
                deferredOpen = nil
            } else if expireRuntimeOpenAttemptIfNeeded(
                attemptID: deferred.identity
            ) {
                deferredOpen = nil
            } else if !sessionCoordinator.keepsSelectedRuntime(deferred.runtime) {
                // The selection ended underneath; do not leave the spinner
                // or its attempt alive. A push update in flight (one the open
                // or the return to the foreground started) keeps it.
                deferredOpen = nil
                retireRuntimeOpenForAccountTransition()
                stopRuntime()
                route = .onboarding(.instances)
            } else {
                settleOpen(of: deferred.runtime, identity: deferred.identity)
            }
        }
        runtimeController?.directAvailabilityDidChange()
        makeHeldRuntimeRetryIfTheGateOpened()
        checkDirectOnly()
    }

    /// Keeps a Retry that could not reload because something else may hold
    /// the listener's port. Any other refusal (a return's first attempt,
    /// where Retry is not offered) keeps nothing.
    private func holdRetryWhilePortMayBeForeign(
        _ kind: HeldRuntimeRetry,
        of attempt: RuntimeOpenAttempt
    ) {
        guard directLoadGate(for: attempt.runtime) == .fault else {
            return
        }
        heldRuntimeRetry = (kind, attempt.id)
    }

    /// Makes the kept Retry once its runtime's gate is open, for the open
    /// it was pressed for and no other: a newer open, another runtime on
    /// screen, or a selection that ended drops it. While the gate is not
    /// open (the port still someone else's, the background, a return's
    /// first attempt) it stays kept.
    private func makeHeldRuntimeRetryIfTheGateOpened() {
        guard let held = heldRuntimeRetry else {
            return
        }
        guard
            let attempt = runtimeOpenAttempt,
            attempt.id == held.attemptID,
            runtimeIdentity == held.attemptID,
            route.runtime == attempt.runtime,
            sessionCoordinator.isSelectedRuntime(attempt.runtime)
        else {
            heldRuntimeRetry = nil
            return
        }
        guard directLoadGate(for: attempt.runtime) == .open else {
            return
        }
        // Cleared first: the retry asks the gate itself, and decides alone.
        heldRuntimeRetry = nil
        switch held.kind {
        case .open:
            // The press it was kept for has been counted (`failureRetries`).
            if attempt.phase == .failed {
                retryRuntimeOpenAsBefore(attempt)
            }
        case .cachedPage:
            retryRuntimeCachedPage()
        case .offlineCachedPage:
            retryOfflineCachedPage()
        }
    }

    /// Whether a Retry pressed for this open is kept until the listener's
    /// port is the App's again: the line shows meanwhile.
    func holdsRetry(forAttempt attemptID: Int) -> Bool {
        heldRuntimeRetry?.attemptID == attemptID
            && runtimeOpenAttempt?.id == attemptID
    }

    /// Whether the shell may create or reload `runtime`'s WebView now
    /// (`DirectPathController.loadGate`). Always open without a transport.
    func directLoadGate(for runtime: MobileRuntimeContext) -> DirectLoadGate {
        directPathController?.loadGate(for: runtime) ?? .open
    }

    /// The load gate for `runtime`'s WebView controller, which asks it at
    /// every load of its own; `nil` without a direct transport, so the
    /// controller loads exactly as it did before.
    func directLoadGateProvider(
        for runtime: MobileRuntimeContext
    ) -> DirectLoadGateProvider? {
        guard directPathController != nil else {
            return nil
        }
        return { [weak self] in
            // Asked where a load is about to be made, never in a view
            // update: a failure already recorded is delivered first.
            self?.directPathController?.settleRecordedFault()
            return self?.directLoadGate(for: runtime) ?? .open
        }
    }

    /// The WebView the direct transport's rendezvous request runs in: the
    /// primary WebView of the runtime the path controller selected for the
    /// transport, and only while all of this holds: `selection` is the
    /// controller's current target, the account's data store is the
    /// target's, the target's runtime is the account's current one, and it
    /// is the runtime shown (or covered by Account). Otherwise `nil`, which
    /// the transport takes as a page that is not ready yet. Always `nil`
    /// without a transport.
    func directRendezvousWebView(for selection: DirectIrohSelection) -> WKWebView? {
        guard
            let target = directPathController?.selectedTarget,
            DirectIrohSelection(target) == selection,
            target.storeIdentifier == websiteDataStore.identifier,
            route.runtime == target.runtime,
            sessionCoordinator.keepsSelectedRuntime(target.runtime),
            let runtimeController
        else {
            return nil
        }
        return runtimeController.livePrimaryWebView
    }

    // MARK: The page's stores are clean under one sign-in

    /// Which sign-in the page's stores of each instance are clean under
    /// (`PageSignIns`).
    private lazy var pageSignIns = PageSignIns(defaults: defaults)
    /// The removals of this process, and those WebKit has confirmed.
    private var pageRemovals = 0
    private var confirmedPageRemovals: Set<Int> = []
    /// The opening anew that waits for a voice take to be written down.
    private var pageOpeningWaits: Task<Void, Never>?

    /// The public name named the sign-in of `selection`'s session
    /// (`DirectIrohMemory.publicSignIn`).
    func publicNameNamedSignIn(_ tag: String?, for selection: DirectIrohSelection) {
        pageSignIns.named(tag, for: PageSignIns.name(account: selection.accountID, instance: selection.instanceID))
        openPageAnewIfNotClean(account: selection.accountID, instance: selection.instanceID)
    }

    /// The public name asked for a sign-in (`DirectIrohMemory.signInAsked`).
    func publicNameAskedSignIn(for selection: DirectIrohSelection) {
        pageSignIns.asked(for: PageSignIns.name(account: selection.accountID, instance: selection.instanceID))
        openPageAnewIfNotClean(account: selection.accountID, instance: selection.instanceID)
    }

    /// Whether the page's stores of `selection` are clean under a sign-in
    /// the public name gave (`DirectIrohMemory.clean`): a path reads ahead
    /// of the yes only then.
    func pageStoresAreClean(for selection: DirectIrohSelection) -> Bool {
        let name = PageSignIns.name(account: selection.accountID, instance: selection.instanceID)
        return pageSignIns.kept(name) != nil && !pageSignIns.isNotClean(name)
    }

    /// The public name said no for an endpoint a path of `selection` had
    /// carried to (`DirectIrohMemory.notHome`). The path is closed already.
    func reloadPageAfterFormerEndpoint(for selection: DirectIrohSelection) {
        pageSignIns.no(for: PageSignIns.name(account: selection.accountID, instance: selection.instanceID))
        openPageAnewIfNotClean(account: selection.accountID, instance: selection.instanceID)
    }

    /// The runtime whose page is in front, if it is that account's instance
    /// on the store that is current. Another screen over the page (the
    /// account's) is not the page in front.
    private func runtimeInFront(account: String, instance: String) -> MobileRuntimeContext? {
        guard
            case .browser(let runtime) = route,
            runtime.account.id == account, runtime.instance.id == instance,
            runtime.websiteDataStoreID == websiteDataStore.identifier,
            sessionCoordinator.keepsSelectedRuntime(runtime)
        else {
            return nil
        }
        return runtime
    }

    /// An instance that is not clean and whose page is in front is opened
    /// anew, once: the open closes the view that is there, and removes what
    /// can hold code before its first load
    /// (`removeWhatHoldsCodeIfNotClean`). What he wrote stays: local storage
    /// and databases are not touched, and the Web UI keeps a message half
    /// written there. Not while a voice take is under way on the page, nor
    /// in the ten seconds after one: the opening waits until the take is
    /// written down. Not in front: its next open cleans it, or its return
    /// to the front opens it anew.
    private func openPageAnewIfNotClean(account: String, instance: String) {
        let name = PageSignIns.name(account: account, instance: instance)
        guard pageSignIns.isNotClean(name) else {
            return
        }
        let runtime = runtimeInFront(account: account, instance: instance)
        // Ten seconds more after a take has ended, and again if he speaks
        // again within them: the page has no signal for "written down".
        let taking = NativeHoldCapture.shared.tookWithin(seconds: 10)
        guard pageSignIns.opensAnew(name, inFront: runtime != nil, taking: taking), let runtime else {
            if runtime != nil, taking {
                pageOpeningWaits?.cancel()
                pageOpeningWaits = Task { @MainActor [weak self] in
                    try? await Task.sleep(nanoseconds: 500_000_000)
                    guard !Task.isCancelled else {
                        return
                    }
                    self?.openPageAnewIfNotClean(account: account, instance: instance)
                }
            }
            return
        }
        reopenRuntime(runtime, at: runtimeController?.instancePageURL)
    }

    /// Before the first load of every open, after the view of before has
    /// been closed by that open: if the instance is not clean, everything in
    /// its page's store that can hold code goes (the HTTP caches, fetch
    /// caches, service workers), and the App's own stored copy of the page.
    /// Clean again only when WebKit has confirmed the removal, within two
    /// seconds, while no view of the instance was open. Otherwise the page
    /// is opened all the same, the removal goes on, and the instance stays
    /// not clean: the next open does this again.
    private func removeWhatHoldsCodeIfNotClean(for runtime: MobileRuntimeContext, identity: Int) async {
        let name = PageSignIns.name(account: runtime.account.id, instance: runtime.instance.id)
        guard pageSignIns.isNotClean(name), runtime.websiteDataStoreID == websiteDataStore.identifier else {
            return
        }
        // A capture that is under way is fenced, so that it cannot bring
        // back the stored copy that is removed here.
        pageCleanings += 1
        let pages = runtimePageCacheAccess(for: runtime)
        pages?.remove()
        // The runtime's own store, taken before anything is waited for: an
        // account change meanwhile may put another store in its place.
        let store = websiteDataStore.dataStore
        let stillOpen = await WebsiteDataStoreReleaseBarrier.waitForRelease(of: pendingRuntimeReleaseBarriers)
        guard runtimeIdentity == identity, runtime.websiteDataStoreID == websiteDataStore.identifier else {
            // No longer this open, or no longer this store: nothing is
            // removed for it, and the instance stays not clean.
            return
        }
        pageRemovals += 1
        let removal = pageRemovals
        Task { @MainActor [weak self] in
            await store.removeData(ofTypes: AppModel.codeHoldingWebsiteData, modifiedSince: .distantPast)
            self?.confirmedPageRemovals.insert(removal)
        }
        var looks = 0
        while !confirmedPageRemovals.contains(removal), looks < 40 {
            try? await Task.sleep(nanoseconds: 50_000_000)
            looks += 1
        }
        pageCleanings += 1
        pages?.remove()
        guard confirmedPageRemovals.contains(removal), stillOpen.isEmpty, runtimeIdentity == identity else {
            return
        }
        pageSignIns.cleaned(name)
    }

    /// The kinds of website data that can hold code or answers of the
    /// instance's origin; never the page's own storage.
    static let codeHoldingWebsiteData: Set<String> = [
        WKWebsiteDataTypeDiskCache,
        WKWebsiteDataTypeMemoryCache,
        WKWebsiteDataTypeFetchCache,
        WKWebsiteDataTypeOfflineWebApplicationCache,
        WKWebsiteDataTypeServiceWorkerRegistrations,
    ]

    /// Whether the shell's own reload of `runtime` (Retry) may be offered
    /// now. Synchronous and without side effects, for the view: only when
    /// the host is on WebKit's normal path or its route points at a serving
    /// listener, or at one whose port is closed (WebKit then leaves it by
    /// itself). Never while the listener is closed for the background or
    /// on its return's first attempt (held), nor while something else may
    /// hold its port (fault). Always `true` without a transport.
    func mayReload(_ runtime: MobileRuntimeContext) -> Bool {
        directLoadGate(for: runtime) == .open
    }

    /// The Retry tap itself: decides again, now, whether the reload may be
    /// made, and hears a failure already recorded first. While something
    /// else may hold the listener's port nothing is reloaded, but the tap
    /// is not lost: the port is bound again now, as the recovery's own
    /// Retry does, and the caller keeps the request, which is made as soon
    /// as the port is the App's (`makeHeldRuntimeRetryIfTheGateOpened`).
    func authorizeReload(of runtime: MobileRuntimeContext) -> Bool {
        directPathController?.settleRecordedFault()
        if directLoadGate(for: runtime) == .fault {
            directPathController?.retryListenerNow()
        }
        return mayReload(runtime)
    }

    /// Whether Retry is offered for `runtime`: when the reload may be made,
    /// and also while something else may hold the listener's port, where
    /// the tap binds the port again.
    func offersRetry(for runtime: MobileRuntimeContext) -> Bool {
        switch directLoadGate(for: runtime) {
        case .open, .fault:
            return true
        case .held:
            return false
        }
    }

    // MARK: The listener's recovery

    /// What the listener's recovery shows over a runtime's page.
    enum ListenerRecoveryPresentation: Equatable {
        /// Nothing: the listener serves, or this runtime's loads do not
        /// wait for it (its host has no route, or the port is closed and
        /// WebKit leaves it by itself for the public origin).
        case none
        /// Its loads wait for the listener, which is being bound again
        /// after an attempt that failed, or while something else may hold
        /// its port: the page stays, with the thin line.
        case connecting
        /// They still wait past the patience: the message with Retry.
        /// The attempts go on underneath.
        case unreachable
    }

    /// What to show over `runtime` for the listener's recovery. Read from
    /// the controller each time; only a runtime whose loads the gate does
    /// not let through is covered, so an unrouted one never is. An
    /// ordinary return's first attempt (no attempt has failed, and the
    /// port was the App's) shows nothing: it is over in well under a
    /// second, and a line on every return would only flicker.
    func listenerRecoveryPresentation(
        for runtime: MobileRuntimeContext
    ) -> ListenerRecoveryPresentation {
        guard
            let directPathController,
            let recovery = directPathController.listenerRecovery
        else {
            return .none
        }
        switch directPathController.loadGate(for: runtime) {
        case .open:
            return .none
        case .held, .fault:
            if listenerRecoveryIsOverdue {
                return .unreachable
            }
            return recovery.lastFailure != nil || recovery.portMayBeForeign
                ? .connecting
                : .none
        }
    }

    /// The live runtime's WebView has nothing on screen and holds its load
    /// for the gate (its web content process ended while the listener did
    /// not serve): the recovery covers it, so no blank page shows.
    var runtimeHoldsItsAutomaticLoad: Bool {
        runtimeController?.isHoldingAutomaticLoad ?? false
    }

    /// Retry, under the recovery's message: an attempt to bind the
    /// listener's port now, in place. The line shows again until that
    /// attempt has ended; if it failed too, the message is back at once.
    func retryListenerRecovery() {
        guard let directPathController else {
            return
        }
        // A failure already recorded is heard first, so that it is not
        // taken for the failure of the attempt this press starts.
        directPathController.settleRecordedFault()
        if let recovery = directPathController.listenerRecovery {
            listenerRetryAfter = recovery.lastFailure?.at ?? recovery.since
            listenerRecoveryIsOverdue = false
            scheduleListenerRecoveryPatience(listenerRecoveryPatience, since: recovery.since)
        }
        directPathController.retryListenerNow()
    }

    /// Follows the controller's recovery: a new one (each return to the
    /// foreground starts one) gets its own patience, counted from when it
    /// began; one that ended clears everything.
    private func updateListenerRecovery() {
        guard let recovery = directPathController?.listenerRecovery else {
            listenerRecoverySince = nil
            listenerRetryAfter = nil
            listenerRecoveryTimer?.cancel()
            listenerRecoveryTimer = nil
            if listenerRecoveryIsOverdue {
                listenerRecoveryIsOverdue = false
            }
            return
        }
        if listenerRecoverySince != recovery.since {
            listenerRecoverySince = recovery.since
            listenerRetryAfter = nil
            listenerRecoveryIsOverdue = false
            let waited = recovery.since.duration(to: ContinuousClock.now)
            scheduleListenerRecoveryPatience(
                listenerRecoveryPatience - waited,
                since: recovery.since
            )
        } else if let pressedAfter = listenerRetryAfter,
                  let failure = recovery.lastFailure,
                  failure.at != pressedAfter
        {
            // The attempt Retry started has failed as well.
            listenerRetryAfter = nil
            listenerRecoveryTimer?.cancel()
            listenerRecoveryTimer = nil
            listenerRecoveryIsOverdue = true
        }
    }

    private func scheduleListenerRecoveryPatience(
        _ remaining: Duration,
        since: ContinuousClock.Instant
    ) {
        listenerRecoveryTimer?.cancel()
        listenerRecoveryTimer = nil
        guard remaining > .zero else {
            listenerRecoveryIsOverdue = true
            return
        }
        listenerRecoveryTimer = runtimeOpenTiming.schedule(after: remaining) { [weak self] in
            guard let self, self.listenerRecoverySince == since else {
                return
            }
            self.listenerRecoveryTimer = nil
            self.listenerRetryAfter = nil
            // Still recovering: a recovery that ended cleared `since`.
            self.listenerRecoveryIsOverdue = true
        }
    }

    /// Sends the current `direct` state to the runtime's documents.
    private func deliverDirectStatus() {
        guard let directPathController else {
            return
        }
        runtimeController?.deliverDirectTransportChanged(
            statusFor: directPathController.currentStatus(for:)
        )
    }

    func didFinishRuntimeLoading() {
        guard
            let pendingPushOpened,
            let runtimeController
        else {
            return
        }
        guard pendingPushOpened.createdAt.addingTimeInterval(
            pushOpenedLifetime
        ) > pushOpenedNow(),
              pendingPushOpened.runtimeIdentity == runtimeIdentity,
              sessionCoordinator.currentAccount?.id == pendingPushOpened.accountID,
              sessionCoordinator.currentInstances.contains(where: {
                  $0.available
                      && WebOrigin(url: $0.url)?.serialized
                          == pendingPushOpened.instanceOrigin
              })
        else {
            clearPendingPushOpened()
            return
        }
        runtimeController.deliverPushOpened(
            id: pendingPushOpened.id,
            path: pendingPushOpened.url
        )
    }

    /// `device.describe` for the selected instance's page: nil for any
    /// other instance, or when no account is signed in. Health's id is an
    /// alias only for the instance Health is paired with, on this account.
    /// A restored account counts before its check confirms it (a cold start
    /// opens the instance first); nothing is answered while the account is
    /// signing out, resetting or changing.
    func describeDevice(instanceID: String) -> [String: Any]? {
        guard
            let accountID = sessionCoordinator.settledAccountID,
            sessionCoordinator.selectedInstance?.id == instanceID
        else {
            return nil
        }
        let health = (try? healthCredentials.load()).flatMap {
            $0.accountID == accountID && $0.instanceID == instanceID ? $0.installationID : nil
        }
        return NativeDeviceDescription.body(
            displayName: NativeDeviceDescription.modelName(
                identifier: NativeDeviceDescription.hardwareIdentifier
            ),
            installationID: nativePushCoordinator.deviceIdentifier(forInstanceID: instanceID),
            healthInstallationID: health,
            scheduleDeviceID: systemScheduleDeviceID,
            appVersion: NativeShellMetadata().shellVersion,
            systemVersion: "\(UIDevice.current.systemName) \(UIDevice.current.systemVersion)"
        )
    }

    /// Admits `device.linkChallenge` and `device.linkRedeem` from `origin`'s
    /// page (the bridge has already checked it is the live primary
    /// document): only for the selected instance, on the settled account,
    /// in front. What it admits is checked again after every wait.
    func captureDeviceLinkAdmission(origin: WebOrigin) -> DeviceLinkAdmission? {
        guard let context = currentDeviceLinkContext(origin: origin) else { return nil }
        let isCurrent: @MainActor () -> Bool = { [weak self] in
            self?.currentDeviceLinkContext(origin: origin) == context
        }
        return DeviceLinkAdmission(
            challenge: { [weak self] in
                guard let self else { return .forbidden }
                let outcome = await self.deviceLink.challenge(context, isCurrent: isCurrent)
                // A link confirmed or recovered on the way: its poll follows.
                if case .answer(let answer) = outcome, answer["state"] as? String == "linked" {
                    Task { await self.deviceRequests.linked(instanceID: context.instanceID) }
                }
                return outcome
            },
            redeem: { [weak self] attempt, code in
                guard let self else { return .forbidden }
                let outcome = await self.deviceLink.redeem(context, attempt: attempt, code: code, isCurrent: isCurrent)
                if case .answer(let answer) = outcome, answer["state"] as? String == "linked" {
                    Task { await self.deviceRequests.linked(instanceID: context.instanceID) }
                }
                return outcome
            },
            openRequest: { [weak self] requestID in
                guard let self else { return .notOpened(.linkUnavailable) }
                if self.route.coversRuntime || self.route == .loading {
                    return .notOpened(.covered)
                }
                guard isCurrent() else { return .notOpened(.linkUnavailable) }
                if self.systemScheduleConfirmation?.request.requestID == requestID,
                   self.systemScheduleConfirmation?.request.instanceID == context.instanceID
                {
                    return .opened
                }
                if self.pendingSystemSchedule != nil || self.healthSync?.consentInProgress == true {
                    return .notOpened(.busy)
                }
                guard self.systemScheduleCoordinator.managementOwner(accountID: context.accountID) != nil else {
                    return .notOpened(.linkUnavailable)
                }
                let outcome = await self.deviceRequests.claimExactDetailed(
                    requestID: requestID,
                    instanceID: context.instanceID,
                    allowedOperations: [.alarmCreate, .reminderCreate],
                    target: (context.accountID, context.origin),
                    stillWanted: isCurrent,
                    awaitPresentation: true,
                    throttled: true,
                    userInitiated: true
                )
                if case .notOpened(.retryLater) = outcome {
                    if self.route.coversRuntime || self.route == .loading {
                        return .notOpened(.covered)
                    }
                    if !isCurrent() {
                        return .notOpened(.linkUnavailable)
                    }
                    if self.systemScheduleConfirmation?.request.requestID == requestID,
                       self.systemScheduleConfirmation?.request.instanceID == context.instanceID
                    {
                        return .opened
                    }
                    if self.pendingSystemSchedule != nil || self.healthSync?.consentInProgress == true {
                        return .notOpened(.busy)
                    }
                }
                return outcome
            }
        )
    }

    private func currentDeviceLinkContext(origin: WebOrigin) -> DeviceLinkContext? {
        guard
            deviceChannelEnabled,
            UIApplication.shared.applicationState == .active,
            case .browser(let runtime) = route,
            sessionCoordinator.isSelectedRuntime(runtime),
            WebOrigin(url: runtime.instance.url)?.serialized == origin.serialized,
            let accountID = sessionCoordinator.settledAccountID,
            accountID == runtime.account.id,
            sessionCoordinator.currentAccount?.id == accountID,
            let controller = runtimeController,
            controller.hasLivePrimaryDocument,
            let navigationEpoch = controller.trustedPrimaryScheduleNavigationEpoch(origin: origin),
            let webViewIdentity = controller.primaryScheduleWebViewIdentity
        else {
            return nil
        }
        return DeviceLinkContext(
            accountID: accountID,
            instanceID: runtime.instance.id,
            origin: origin.serialized,
            installationID: nativePushCoordinator.deviceIdentifier(forInstanceID: runtime.instance.id),
            document: DeviceLinkDocument(
                runtimeIdentity: runtimeIdentity,
                webViewIdentity: webViewIdentity,
                navigationEpoch: navigationEpoch
            )
        )
    }

    /// Links follow the account: the person signing out ends them all;
    /// a lapsed or unknown account session only stops their use until
    /// avibe.bot confirms the same account, whose answer also ends another
    /// account's links and those of instances it no longer lists.
    private func deviceLinkAccountEvent(_ event: HealthAccountEvent) {
        switch event {
        case .signedOut(explicit: true):
            deviceLink.signedOut()
        case .signedOut(explicit: false), .authorizationUnavailable:
            deviceLink.suspend()
        case .authenticated(let accountID, let instanceIDs):
            deviceLink.authenticated(accountID: accountID, instanceIDs: instanceIDs)
            // The account and its listed origins are confirmed now: reconcile
            // address-changed links, send pending manifests, start the poll, and
            // flush queued receipts.
            Task { await deviceRequests.listConfirmed() }
            return
        }
        deviceRequests.refresh()
    }

    /// A one-use Health binding ticket for the selected instance's page
    /// (`device.describe` with `health_binding`): only in front, on the
    /// settled account, and only from the pairing Health has with that
    /// instance on that account. nil otherwise, and if any of that changed
    /// while the ticket was on its way.
    func healthBindingTicket(instanceID: String) async -> String? {
        guard
            UIApplication.shared.applicationState == .active,
            let healthSync,
            let accountID = sessionCoordinator.settledAccountID,
            let instance = sessionCoordinator.selectedInstance,
            instance.id == instanceID,
            let origin = WebOrigin(url: instance.url)
        else {
            return nil
        }
        let ticket = await healthSync.bindingTicket(
            accountID: accountID, instanceID: instanceID, origin: origin.serialized
        )
        guard
            let ticket,
            UIApplication.shared.applicationState == .active,
            sessionCoordinator.settledAccountID == accountID,
            sessionCoordinator.selectedInstance?.id == instanceID,
            sessionCoordinator.selectedInstance?.url == instance.url
        else {
            return nil
        }
        return ticket
    }

    @discardableResult
    func acknowledgePushOpened(id: String, origin: WebOrigin) -> Bool {
        guard
            let pendingPushOpened,
            pendingPushOpened.id == id,
            pendingPushOpened.instanceOrigin == origin.serialized,
            pendingPushOpened.runtimeIdentity == runtimeIdentity,
            pendingPushOpened.createdAt.addingTimeInterval(
                pushOpenedLifetime
            ) > pushOpenedNow(),
            sessionCoordinator.currentAccount?.id == pendingPushOpened.accountID,
            let runtime = route.runtime,
            WebOrigin(url: runtime.instance.url)?.serialized == origin.serialized
        else {
            if pendingPushOpened?.id == id {
                clearPendingPushOpened()
            }
            return false
        }
        clearPendingPushOpened()
        return true
    }

    /// `badge.set` from a runtime page: only the selected instance's page
    /// sets the badge, the rule `push.*` follows. A push-management request
    /// in flight changes neither, so it does not hold the badge back.
    @discardableResult
    func setBadgeCount(_ count: Int, origin: WebOrigin) -> Bool {
        guard
            let runtime = route.runtime,
            sessionCoordinator.isSelectedRuntime(runtime),
            WebOrigin(url: runtime.instance.url)?.serialized == origin.serialized
        else {
            return false
        }
        nativeBadge.set(count)
        // Once this runtime's page names its unread Sessions, that set
        // retires notifications; the total is preference-filtered and has no
        // snapshot time.
        if count == 0,
           reconciledRuntimeIdentity != runtimeIdentity,
           let account = sessionCoordinator.currentAccount
        {
            // Nothing notified on this instance is unread. The zero was
            // computed before this call arrived, so only what was delivered
            // by now is covered by it; anything later stays.
            sessionNotifications.clearAllSessions(
                instanceOrigin: origin.serialized,
                accountID: account.id,
                readAt: Date()
            )
        }
        return true
    }

    /// `notifications.reconcile` from a runtime page: only the selected
    /// instance's page retires its notifications, the rule `badge.set`
    /// follows, and only this account's.
    @discardableResult
    func reconcileNotifications(
        _ reconcile: NotificationReconcile,
        origin: WebOrigin
    ) -> Bool {
        guard
            let runtime = route.runtime,
            sessionCoordinator.isSelectedRuntime(runtime),
            WebOrigin(url: runtime.instance.url)?.serialized == origin.serialized,
            let account = sessionCoordinator.currentAccount
        else {
            return false
        }
        reconciledRuntimeIdentity = runtimeIdentity
        sessionNotifications.reconcile(
            reconcile,
            instanceOrigin: origin.serialized,
            accountID: account.id
        )
        return true
    }

    /// A push update or a refresh the App runs on its own (as when the tap
    /// brings it to the foreground) keeps the selection but holds the
    /// account. The tap waits for it, as a shortcut does, up to
    /// `selectionKeepingWait`, then opens once, unless meanwhile a newer open
    /// was requested or the screen or the runtime changed.
    private func handlePushTap(_ tap: PushNotificationTap) {
        guard !holdsInstanceOpens else {
            pendingInstanceOpen = .pushTap(tap)
            return
        }
        instanceOpenRequest += 1
        guard sessionCoordinator.isHeldBySelectionKeepingOperation else {
            openTappedInstance(tap)
            return
        }
        let request = instanceOpenRequest
        let route = route
        let identity = runtimeIdentity
        Task { [weak self] in
            await self?.sessionCoordinator.waitForSelectionKeepingOperations(
                atMost: Self.selectionKeepingWait
            )
            guard
                let self,
                self.instanceOpenRequest == request,
                self.route == route,
                self.runtimeIdentity == identity
            else {
                return
            }
            guard !self.holdsInstanceOpens else {
                // An open held meanwhile is newer: it stays the one that waits.
                if self.pendingInstanceOpen == nil {
                    self.pendingInstanceOpen = .pushTap(tap)
                }
                return
            }
            self.openTappedInstance(tap)
        }
    }

    private func openTappedInstance(_ tap: PushNotificationTap) {
        guard openInstance(
            accountID: tap.accountID,
            instanceOrigin: tap.instanceOrigin,
            path: tap.url
        ) else {
            showInstancePicker()
            return
        }
    }

    /// Opens the selected instance at `path` (a same-origin path, query,
    /// and fragment) the way a notification tap opens a chat: the instance
    /// opens again and its page receives `push.opened` once it has loaded.
    /// App Shortcuts use it. Signed out, with no instance selected, with the
    /// selected instance unavailable, or while the account may not leave the
    /// account page (account deletion), nothing changes: the App keeps the
    /// screen it shows, with no prompt.
    ///
    /// A refresh or push-management request the App runs on its own (as on
    /// a return to the foreground, which is when a shortcut arrives) keeps
    /// the selection but holds the account. The open waits for it, up to
    /// `selectionKeepingWait`, then opens once, unless meanwhile a newer
    /// open was requested or the screen, the runtime, the account, or the
    /// selection changed: the user has moved on.
    func openSelectedInstance(path: String) {
        guard !holdsInstanceOpens else {
            pendingInstanceOpen = .selectedInstance(path: path)
            return
        }
        instanceOpenRequest += 1
        guard sessionCoordinator.isHeldBySelectionKeepingOperation else {
            openSelectedInstanceNow(path: path)
            return
        }
        let request = instanceOpenRequest
        let route = route
        let identity = runtimeIdentity
        let accountID = sessionCoordinator.currentAccount?.id
        let selected = sessionCoordinator.selectedInstance
        Task { [weak self] in
            await self?.sessionCoordinator.waitForSelectionKeepingOperations(
                atMost: Self.selectionKeepingWait
            )
            guard
                let self,
                self.instanceOpenRequest == request,
                self.route == route,
                self.runtimeIdentity == identity,
                self.sessionCoordinator.currentAccount?.id == accountID,
                self.sessionCoordinator.selectedInstance == selected
            else {
                return
            }
            self.openSelectedInstanceNow(path: path)
        }
    }

    /// How long a shortcut waits for a selection-keeping operation. Someone
    /// who pressed a button expects it to act within a few seconds; a
    /// session read or push update normally ends well within this.
    static let selectionKeepingWait: Duration = .seconds(5)

    private func openSelectedInstanceNow(path: String) {
        guard
            let account = sessionCoordinator.currentAccount,
            let instance = sessionCoordinator.selectedInstance,
            let origin = WebOrigin(url: instance.url)
        else {
            return
        }
        openInstance(
            accountID: account.id,
            instanceOrigin: origin.serialized,
            path: path
        )
    }

    /// Selects the instance at `instanceOrigin` for `accountID` and keeps
    /// `path` for its page. `false` when it is not this account's available
    /// instance, the path is not a same-origin path, or the selection is
    /// refused; the screen is then unchanged.
    @discardableResult
    private func openInstance(
        accountID: String,
        instanceOrigin: String,
        path: String
    ) -> Bool {
        guard
            let account = sessionCoordinator.currentAccount,
            account.id == accountID,
            let instance = sessionCoordinator.currentInstances.first(where: {
                $0.available
                    && WebOrigin(url: $0.url)?.serialized == instanceOrigin
            }),
            Self.isSafeInstancePath(path)
        else {
            return false
        }
        let pending = PendingPushOpened(
            id: UUID().uuidString,
            accountID: accountID,
            instanceOrigin: instanceOrigin,
            url: path,
            runtimeIdentity: runtimeIdentity + 1,
            createdAt: pushOpenedNow()
        )
        pendingPushOpened = pending
        pendingPushOpenedExpiryTask?.cancel()
        let lifetime = pushOpenedLifetime
        pendingPushOpenedExpiryTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(lifetime))
            guard !Task.isCancelled else {
                return
            }
            self?.expirePendingPushOpened(id: pending.id)
        }
        do {
            _ = try sessionCoordinator.selectInstance(id: instance.id)
        } catch {
            clearPendingPushOpened()
            return false
        }
        return true
    }

    private func expirePendingPushOpened(id: String) {
        guard pendingPushOpened?.id == id else {
            return
        }
        clearPendingPushOpened()
    }

    private func clearPendingPushOpened() {
        pendingPushOpenedExpiryTask?.cancel()
        pendingPushOpenedExpiryTask = nil
        pendingPushOpened = nil
    }

    private static func isSafeInstancePath(_ value: String) -> Bool {
        guard
            !value.isEmpty,
            value.first == "/",
            !value.contains("\\"),
            !value.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains),
            let components = URLComponents(string: value),
            components.scheme == nil,
            components.host == nil,
            components.user == nil,
            components.password == nil
        else {
            return false
        }
        return true
    }

    /// Records the color scheme reported by `runtime`'s primary page. A non-nil
    /// report also updates the per-instance remembered scheme; a `nil` report
    /// clears only the live runtime scheme without erasing the remembered value.
    func recordRuntimePageColorScheme(
        _ scheme: PageColorScheme?,
        for runtime: MobileRuntimeContext,
        runtimeIdentity: Int
    ) {
        guard route.runtime == runtime, self.runtimeIdentity == runtimeIdentity else {
            return
        }
        runtimePageColorScheme = scheme
        instancePageColorSchemes.record(scheme, forInstanceID: runtime.instance.id)
    }

    /// The Avibe color scheme for native surfaces belonging to `instanceID`:
    /// the live page's report when that instance is open and has reported one,
    /// otherwise the last non-nil scheme remembered for `instanceID`, or `nil`
    /// (follow iOS) when none is known yet.
    func effectivePageColorScheme(
        forInstanceID instanceID: String
    ) -> PageColorScheme? {
        if route.runtime?.instance.id == instanceID, let runtimePageColorScheme {
            return runtimePageColorScheme
        }
        return instancePageColorSchemes.scheme(forInstanceID: instanceID)
    }

    /// The Avibe color scheme for native sheets over the open runtime: the
    /// live page's report, or the last remembered scheme for that instance
    /// while the page has not yet reported.
    var effectiveRuntimePageColorScheme: PageColorScheme? {
        guard let instanceID = route.runtime?.instance.id else {
            return runtimePageColorScheme
        }
        return effectivePageColorScheme(forInstanceID: instanceID)
    }

    private func pruneRememberedPageColorSchemes(forAccountID accountID: String) {
        guard sessionCoordinator.settledAccountID == accountID else {
            return
        }
        var liveInstanceIDs = Set(sessionCoordinator.currentInstances.map(\.id))
        if let openInstanceID = route.runtime?.instance.id {
            liveInstanceIDs.insert(openInstanceID)
        }
        instancePageColorSchemes.prune(keeping: liveInstanceIDs)
    }

    private func prepareForAccountTransition() -> [
        WebsiteDataStoreReleaseBarrier
    ] {
        aiConsentTask?.cancel()
        aiConsentTask = nil
        aiConsentBackgroundRefreshTask?.cancel()
        aiConsentBackgroundRefreshTask = nil
        aiConsentPendingOpen = nil
        aiConsentPrompt = nil
        clearActiveAccountHealthConnect()
        pendingAccountHealthConnect = nil
        isAccountHealthConnecting = false
        accountHealthSheet = nil
        finishAccountHealthSheet()
        // An account change ends a claimed confirmation too.
        invalidatePendingSystemSchedule(includingClaims: true)
        clearPendingPushOpened()
        // An account's pages go with it (each account's data is kept
        // separately and removed when it signs out or changes).
        runtimePageCache.removeAll()
        instancePageColorSchemes.removeAll()
        runtimeLoadsLiveOnce = nil
        runtimeStartURL = nil
        runtimeInitialLoadReason = nil
        // Any account invalidation ends a route-prepare or held open; neither
        // may leave the Native loading surface behind without an attempt.
        retireRuntimeOpenForAccountTransition()
        stopRuntime()
        switch route {
        case .browser:
            route = .onboarding(.instances)
        case .accountOverBrowser:
            // The account page stays where it is; only the runtime goes.
            route = .onboarding(.account)
        case .loading:
            route = .onboarding(.instances)
        case .onboarding:
            break
        }
        // A background voice take belongs to the account that is going.
        let barriers = pendingRuntimeReleaseBarriers
            + turnActivities.invalidateRequests()
            + VoiceCaptureController.shared.cancelForAccountTransition()
        pendingRuntimeReleaseBarriers.removeAll()
        return barriers
    }
}

// The path controller's side of the seams (`DirectPathSeams.swift`). Here,
// not beside the protocols: the sheet fixture compiles those without the
// controller.
// The path controller enforces 「仅直连和中继」.
extension DirectPathController: DirectOnlyControlling {}

// It measures (`DirectPathController.measure(forInstanceURL:)`, #4297); its
// answer is mapped to the bridge's, milliseconds rounded to whole ones.
extension DirectPathController: DirectPathMeasuring {
    func measurePaths(forInstanceURL url: URL) async -> DirectMeasureResult {
        switch await measure(forInstanceURL: url) {
        case .busy:
            return .busy
        case .measured(let measurement):
            return .measured(
                DirectMeasurement(
                    measuredAt: measurement.measuredAt,
                    current: measurement.current.map(DirectMeasureLeg.init),
                    tunnel: measurement.tunnel.map(DirectMeasureLeg.init)
                )
            )
        }
    }
}

extension DirectMeasureLeg {
    init(_ leg: DirectMeasure.Leg) {
        self.init(
            kind: Kind(rawValue: leg.kind.rawValue) ?? .tunnel,
            scope: leg.scope.flatMap { Scope(rawValue: $0.rawValue) },
            relayRegion: leg.relayRegion,
            ok: leg.ok,
            medianMs: leg.medianMs.flatMap { $0.isFinite ? Int($0.rounded()) : nil },
            maxMs: leg.maxMs.flatMap { $0.isFinite ? Int($0.rounded()) : nil },
            error: leg.error.flatMap { Failure(rawValue: $0.rawValue) }
        )
    }
}

/// Remembers the last non-nil page color scheme reported per instance ID so
/// native surfaces shown before the page loads (such as a schedule confirmation
/// card opened from a notification) start in the instance's Avibe theme rather
/// than iOS's appearance. Stores only the closed `"light"` / `"dark"` values.
final class InstancePageColorSchemeStore {
    static let key = "avibe.appearance.instancePageColorSchemes.v1"

    private let defaults: UserDefaults

    init(defaults: UserDefaults) {
        self.defaults = defaults
    }

    func scheme(forInstanceID instanceID: String) -> PageColorScheme? {
        guard !instanceID.isEmpty,
              let raw = stored()[instanceID]
        else {
            return nil
        }
        return PageColorScheme(rawValue: raw)
    }

    func record(_ scheme: PageColorScheme?, forInstanceID instanceID: String) {
        guard let scheme, !instanceID.isEmpty else {
            return
        }
        var entries = stored()
        guard entries[instanceID] != scheme.rawValue else {
            return
        }
        entries[instanceID] = scheme.rawValue
        save(entries)
    }

    func prune(keeping liveInstanceIDs: Set<String>) {
        let entries = stored()
        let kept = entries.filter { liveInstanceIDs.contains($0.key) }
        guard kept != entries else {
            return
        }
        save(kept)
    }

    func removeAll() {
        defaults.removeObject(forKey: Self.key)
    }

    private func stored() -> [String: String] {
        guard let raw = defaults.dictionary(forKey: Self.key) else {
            return [:]
        }
        var valid: [String: String] = [:]
        for (instanceID, value) in raw {
            guard !instanceID.isEmpty,
                  let string = value as? String,
                  let parsed = PageColorScheme(rawValue: string)
            else {
                continue
            }
            valid[instanceID] = parsed.rawValue
        }
        return valid
    }

    private func save(_ entries: [String: String]) {
        if entries.isEmpty {
            defaults.removeObject(forKey: Self.key)
        } else {
            defaults.set(entries, forKey: Self.key)
        }
    }
}

#if DEBUG
/// The cookie probes' first-load point (`CookieProbes`, off unless `-AvibeCookieProbes 1`).
extension AppModel {
    /// After the route is prepared, before the instance's view is made.
    fileprivate func cookieProbeBeforeFirstLoad(attemptID: Int, runtime: MobileRuntimeContext) {
        let store = runtime.websiteDataStoreID
        CookieProbes.probe(.beforeFirstLoad, controlPlaneHost: controlPlane.baseURL.host) { [weak self] in
            guard let self, self.runtimeOpenAttempt?.id == attemptID, self.websiteDataStore.identifier == store else {
                return nil
            }
            return self.websiteDataStore.dataStore
        }
    }
}
#endif
