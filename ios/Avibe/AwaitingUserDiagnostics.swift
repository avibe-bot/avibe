import Foundation
import os
import WebKit

/// The one log line written when an open attempt switches to
/// `.awaitingUser` (the instance's view reached an authentication page).
/// Closed fields only: booleans and a count. It never holds a cookie value,
/// a URL, an address, a host or free text, so it can be public in the log.
struct AwaitingUserLine: Equatable, Sendable {
    /// The runtime's website data store is the account's current store.
    let storeCurrent: Bool
    /// The store holds a cookie named `avibe_session` on the control plane's
    /// host. Read by name and domain only.
    let hasAvibeSession: Bool
    /// The store holds a cookie named `sb-*-auth-token*` on one of the
    /// authentication hosts. Read by name and domain only.
    let hasSupabaseAuth: Bool
    /// How many times the direct path wrote a route onto this store between
    /// the open's start and this switch.
    let routeWritesDuringOpen: Int
    /// The listener's first bind was confirmed after the first load had gone
    /// ahead, during this open.
    let lateRoute: Bool

    var text: String {
        "Runtime open: awaiting the user: store_current=\(storeCurrent) "
            + "b_has_avibe_session=\(hasAvibeSession) b_has_sb_auth=\(hasSupabaseAuth) "
            + "route_writes_during_open=\(routeWritesDuringOpen) late_route=\(lateRoute)"
    }
}

/// Reads cookie names and domains and nothing else.
enum AwaitingUserCookieCheck {
    static let sessionCookieName = "avibe_session"

    static func hasAvibeSession(_ cookies: [HTTPCookie], controlPlaneHost: String?) -> Bool {
        guard let controlPlaneHost = controlPlaneHost?.lowercased() else {
            return false
        }
        return cookies.contains {
            $0.name == sessionCookieName && domain(of: $0) == controlPlaneHost
        }
    }

    static func hasSupabaseAuth(_ cookies: [HTTPCookie], authenticationHosts: Set<String>) -> Bool {
        cookies.contains {
            $0.name.hasPrefix("sb-") && $0.name.contains("-auth-token")
                && authenticationHosts.contains(domain(of: $0))
        }
    }

    /// A domain cookie's leading dot is not part of the host.
    private static func domain(of cookie: HTTPCookie) -> String {
        var domain = cookie.domain.lowercased()
        if domain.hasPrefix(".") {
            domain.removeFirst()
        }
        return domain
    }
}

/// Where the line goes and how the store's cookies are read: the App's
/// logger and WebKit's cookie store; tests substitute both.
@MainActor
protocol AwaitingUserReporting: AnyObject {
    /// The store's cookies, read without changing the store.
    func cookies(in store: WKWebsiteDataStore) async -> [HTTPCookie]
    func emit(_ line: AwaitingUserLine)
}

@MainActor
final class LiveAwaitingUserReporting: AwaitingUserReporting {
    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "RuntimeOpen")

    func cookies(in store: WKWebsiteDataStore) async -> [HTTPCookie] {
        await withCheckedContinuation { continuation in
            store.httpCookieStore.getAllCookies { continuation.resume(returning: $0) }
        }
    }

    func emit(_ line: AwaitingUserLine) {
        // `text` is built from the closed fields above only.
        Self.logger.notice("\(line.text, privacy: .public)")
    }
}

/// The sign-in guard's read and its one log line. Before a sign-in is published as signed in, the
/// account's current store must hold avibe.bot's session (`avibe_session` on the control plane's
/// host and Supabase's `sb-*-auth-token*`, read by name and domain only, never a value), and the
/// transport that signed in must be bound to that store (`MobileSessionCoordinator`).
enum SignInGuard {
    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "SignInGuard")

    /// The read's bound. It is a deadline, not a wait: the read answers in milliseconds from a store
    /// whose page is loaded, which the transport that just signed in guarantees. A store that has not
    /// answered by then fails closed.
    static let readBound: Duration = .seconds(2)

    /// The hosts whose `sb-*-auth-token*` cookies count, as for the awaiting-the-user line.
    static func authenticationHosts(controlPlaneHost: String?) -> Set<String> {
        Set(NavigationPolicy.productionAuthenticationOrigins.map(\.host) + [controlPlaneHost?.lowercased()].compactMap { $0 })
    }

    /// Whether `cookies` hold avibe.bot's session: both cookies, by name and domain.
    static func holdsSession(_ cookies: [HTTPCookie], controlPlaneHost: String?) -> Bool {
        AwaitingUserCookieCheck.hasAvibeSession(cookies, controlPlaneHost: controlPlaneHost)
            && AwaitingUserCookieCheck.hasSupabaseAuth(
                cookies, authenticationHosts: authenticationHosts(controlPlaneHost: controlPlaneHost)
            )
    }

    /// The store's cookies through WebKit's public cookie store, or `nil` when it has not answered
    /// within `readBound`. Nothing is kept: the caller reads names and domains and lets them go.
    @MainActor
    static func liveCookies(in store: WKWebsiteDataStore) async -> [HTTPCookie]? {
        final class Once { var settled = false }
        let once = Once()
        let cookieStore = store.httpCookieStore
        return await withCheckedContinuation { continuation in
            let deadline = Task { @MainActor in
                try? await Task.sleep(for: readBound)
                guard !Task.isCancelled, !once.settled else { return }
                once.settled = true
                continuation.resume(returning: nil)
            }
            Task { @MainActor in
                let cookies: [HTTPCookie] = await withCheckedContinuation { read in
                    cookieStore.getAllCookies { read.resume(returning: $0) }
                }
                guard !once.settled else { return }
                once.settled = true
                deadline.cancel()
                continuation.resume(returning: cookies)
            }
        }
    }

    /// `Sign-in guard: verified=<bool> repeated=<bool> ms=<0...9999>`: closed fields only, so it can
    /// be public in the log (Release builds included). `ms` is the time of the read-backs alone.
    static func line(verified: Bool, repeated: Bool, took: Duration) -> String {
        let ms = milliseconds(took)
        return "Sign-in guard: verified=\(verified) repeated=\(repeated) ms=\(ms)"
    }

    static func emit(verified: Bool, repeated: Bool, took: Duration) {
        let text = line(verified: verified, repeated: repeated, took: took)
        logger.notice("\(text, privacy: .public)")
    }

    static func milliseconds(_ took: Duration) -> Int {
        let (seconds, attoseconds) = took.components
        return min(max(0, Int(clamping: seconds) &* 1_000 &+ Int(attoseconds / 1_000_000_000_000_000)), 9_999)
    }
}

#if DEBUG
/// DEBUG builds only, and only under `-AvibeCookieProbes 1` (off by default): where between the
/// sign-in and the instance's first load the account's store holds avibe.bot's cookies, for
/// `ios-first-open-rounds.yml`. Every line is closed (a point name, 0/1, an integer): cookie names
/// and domains are read, values never. Neither this nor its launch argument is in a Release build.
@MainActor
enum CookieProbes {
    enum Point: String {
        case signin
        case tap
        case beforeFirstLoad = "before_first_load"
    }

    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "CookieProbes")

    /// `-AvibeCookieProbes 1`.
    static var enabled: Bool {
        UserDefaults.standard.integer(forKey: "AvibeCookieProbes") == 1
    }

    /// One `Cookie probe:` line from the store's cookie names and domains, when `enabled`.
    /// The read is asked for at the point itself, so it is ordered before whatever the caller does
    /// next (the hidden sign-in view's teardown), and answered later: the caller is never kept
    /// waiting. `store` answers the store only while the point's account or attempt is current; it
    /// is asked at the point and again before the line, which is dropped when either answer is
    /// `nil`.
    static func probe(
        _ point: Point,
        controlPlaneHost: String?,
        onResult: (@MainActor (_ hasAvibeSession: Bool, _ hasSupabaseAuth: Bool) -> Void)? = nil,
        store: @escaping @MainActor () -> WKWebsiteDataStore?
    ) {
        guard enabled, let cookieStore = store()?.httpCookieStore else {
            return
        }
        let host = controlPlaneHost?.lowercased()
        let authenticationHosts = SignInGuard.authenticationHosts(controlPlaneHost: host)
        cookieStore.getAllCookies { cookies in
            Task { @MainActor in
                guard store() != nil else {
                    return
                }
                let hasAvibeSession = AwaitingUserCookieCheck.hasAvibeSession(cookies, controlPlaneHost: host)
                let hasSupabaseAuth = AwaitingUserCookieCheck.hasSupabaseAuth(
                    cookies, authenticationHosts: authenticationHosts
                )
                let session = hasAvibeSession ? 1 : 0
                let supabase = hasSupabaseAuth ? 1 : 0
                let onControlPlane = min(cookies.filter { cookie in
                    var domain = cookie.domain.lowercased()
                    if domain.hasPrefix(".") {
                        domain.removeFirst()
                    }
                    return host != nil && domain == host
                }.count, 99)
                logger.notice(
                    "Cookie probe: point=\(point.rawValue, privacy: .public) b_has_avibe_session=\(session, privacy: .public) b_has_sb_auth=\(supabase, privacy: .public) cp_cookies=\(onControlPlane, privacy: .public)"
                )
                onResult?(hasAvibeSession, hasSupabaseAuth)
            }
        }
    }
}
#endif

#if DEBUG
/// DEBUG builds only, and only under `-AvibeRehearsalStageProbe 1` (off by default):
/// closed stage snapshots for the first explicit instance open after a verified password
/// sign-in. Emits only on state changes and stops at `seq=99`. Never logs URLs, hosts,
/// queries, store identifiers, timestamps, app IDs, or cookie names/domains/values/counts.
@MainActor
enum RehearsalStageProbe {
    enum TriState: String {
        case `true`
        case `false`
        case unknown
    }

    enum DocStage: String {
        case none
        case started
        case committed
        case failed
        case unknown
    }

    private struct Snapshot: Equatable {
        var storeSame: TriState = .unknown
        var routeOpen: TriState = .unknown
        var doc: DocStage = .unknown
        var authNavSeen: TriState = .unknown
        var cookiePresent: TriState = .unknown
    }

    private struct SignInCommit {
        let generation: Int
        let storeIdentifier: UUID
    }

    private struct PendingSelection {
        let generation: Int
        let storeIdentifier: UUID
    }

    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "RehearsalStageProbe")
    private static let maxSeq = 99
    private static let productionAuthAuthorizeOrigin = WebOrigin.parseConfigured("https://avibe.bot")
    private static let productionAuthAuthorizePath = "/oauth/authorize"

    private static var lastPasswordSignIn: SignInCommit?
    private static var pendingSelection: PendingSelection?
    private static var firstExplicitSelectionSeen = false
    private static var claimedAttemptID: Int?
    private static var claimedStoreID: UUID?
    private static weak var boundController: AnyObject?
    private static var hasClaimedDocNavigation = false
    private static weak var trackedDocNavigation: WKNavigation?
    private static var state = Snapshot()
    private static var lastEmitted: Snapshot?
    private static var seq = 0

    /// `-AvibeRehearsalStageProbe 1`.
    static var enabled: Bool {
        UserDefaults.standard.integer(forKey: "AvibeRehearsalStageProbe") == 1
    }

    static func recordPasswordSignInCommitted(generation: Int, storeIdentifier: UUID) {
        guard enabled, !firstExplicitSelectionSeen else {
            return
        }
        lastPasswordSignIn = SignInCommit(generation: generation, storeIdentifier: storeIdentifier)
    }

    static func beginExplicitSelection(generation: Int, storeIdentifier: UUID) {
        guard enabled, !firstExplicitSelectionSeen else {
            return
        }
        firstExplicitSelectionSeen = true
        pendingSelection = PendingSelection(generation: generation, storeIdentifier: storeIdentifier)
    }

    static func endExplicitSelection() {
        pendingSelection = nil
    }

    static func claimFirstExplicitOpenIfPending(
        attemptID: Int,
        runtimeStoreID: UUID,
        currentStoreID: UUID
    ) {
        guard enabled, claimedAttemptID == nil, let pending = pendingSelection else {
            return
        }
        pendingSelection = nil
        claimedAttemptID = attemptID
        claimedStoreID = runtimeStoreID
        if let signIn = lastPasswordSignIn {
            let matches = signIn.generation == pending.generation
                && signIn.storeIdentifier == pending.storeIdentifier
                && signIn.storeIdentifier == runtimeStoreID
                && signIn.storeIdentifier == currentStoreID
            state.storeSame = matches ? .true : .false
        } else {
            state.storeSame = .unknown
        }
        state.doc = .none
        emitIfChanged()
    }

    static func recordLoadGate(attemptID: Int, isOpen: Bool) {
        guard enabled, attemptID == claimedAttemptID else {
            return
        }
        if isOpen {
            state.routeOpen = .true
        } else if state.routeOpen != .true {
            state.routeOpen = .false
        }
        emitIfChanged()
    }

    static func recordBeforeFirstLoadCookies(
        attemptID: Int,
        storeID: UUID,
        bothPresent: Bool
    ) {
        guard enabled,
              attemptID == claimedAttemptID,
              storeID == claimedStoreID,
              state.cookiePresent == .unknown else {
            return
        }
        state.cookiePresent = bothPresent ? .true : .false
        emitIfChanged()
    }

    static func attachRuntimeController(
        _ controller: AnyObject,
        attemptID: Int,
        runtimeStoreID: UUID
    ) {
        guard enabled,
              attemptID == claimedAttemptID,
              runtimeStoreID == claimedStoreID,
              boundController == nil else {
            return
        }
        boundController = controller
        if state.authNavSeen == .unknown {
            state.authNavSeen = .false
        }
        emitIfChanged()
    }

    static func recordPrimaryMainFrameNavigation(
        controller: AnyObject,
        url: URL
    ) {
        guard enabled,
              let boundController,
              boundController === controller,
              state.authNavSeen != .true else {
            return
        }
        if isProductionOAuthAuthorize(url) {
            state.authNavSeen = .true
            emitIfChanged()
        }
    }

    static func recordPrimaryNavigationStarted(
        controller: AnyObject,
        navigation: WKNavigation?,
        isInstanceDestination: Bool,
        fromCache: Bool
    ) {
        guard enabled,
              let boundController,
              boundController === controller,
              !hasClaimedDocNavigation,
              !fromCache,
              isInstanceDestination else {
            return
        }
        hasClaimedDocNavigation = true
        guard let navigation else {
            trackedDocNavigation = nil
            state.doc = .unknown
            emitIfChanged()
            return
        }
        trackedDocNavigation = navigation
        state.doc = .started
        emitIfChanged()
    }

    static func recordPrimaryNavigationCommitted(
        controller: AnyObject,
        navigation: WKNavigation?,
        isInstanceOrigin: Bool
    ) {
        guard enabled,
              let boundController,
              boundController === controller,
              let navigation,
              let trackedDocNavigation,
              navigation === trackedDocNavigation,
              isInstanceOrigin,
              state.doc == .started else {
            return
        }
        state.doc = .committed
        emitIfChanged()
    }

    static func recordPrimaryNavigationFailed(
        controller: AnyObject,
        navigation: WKNavigation?
    ) {
        guard enabled,
              let boundController,
              boundController === controller,
              let navigation,
              let trackedDocNavigation,
              navigation === trackedDocNavigation,
              state.doc == .started else {
            return
        }
        state.doc = .failed
        emitIfChanged()
    }

    private static func isProductionOAuthAuthorize(_ url: URL) -> Bool {
        guard let expectedOrigin = productionAuthAuthorizeOrigin,
              WebOrigin(url: url, requiresHTTPS: true) == expectedOrigin,
              let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return false
        }
        return components.percentEncodedPath == productionAuthAuthorizePath
    }

    private static func emitIfChanged() {
        guard enabled, claimedAttemptID != nil, seq < maxSeq, state != lastEmitted else {
            return
        }
        seq += 1
        lastEmitted = state
        logger.notice(
            "Review stage: seq=\(seq, privacy: .public) store_same=\(state.storeSame.rawValue, privacy: .public) route_open=\(state.routeOpen.rawValue, privacy: .public) doc=\(state.doc.rawValue, privacy: .public) auth_nav_seen=\(state.authNavSeen.rawValue, privacy: .public) cookie_present=\(state.cookiePresent.rawValue, privacy: .public)"
        )
    }
}
#endif
