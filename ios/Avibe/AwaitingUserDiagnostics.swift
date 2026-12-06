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
                let session = AwaitingUserCookieCheck.hasAvibeSession(cookies, controlPlaneHost: host) ? 1 : 0
                let supabase = AwaitingUserCookieCheck.hasSupabaseAuth(
                    cookies, authenticationHosts: authenticationHosts
                ) ? 1 : 0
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
            }
        }
    }
}
#endif
