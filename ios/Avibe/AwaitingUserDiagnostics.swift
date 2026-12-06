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

#if DEBUG
/// DEBUG builds only, for the cookie experiment of `ios-first-open-rounds.yml`:
/// where between the sign-in and the instance's first load the account's
/// store loses avibe.bot's cookies, and whether writing the cookies to disk
/// first keeps them. Every line is closed (a point name, 0/1, integers):
/// cookie names and domains are read, values never. None of this, its
/// launch arguments or WebKit's private selector is in a Release build.
@MainActor
enum CookieExperiment {
    enum Point: String {
        case signin
        case tap
        case beforeFirstLoad = "before_first_load"
    }

    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "CookieExperiment")

    /// `-AvibeCookieFlushBeforeSignedIn 1` flushes before the sign-in is
    /// published; `2` also at the tap and before the first load.
    static func flushes(at point: Point) -> Bool {
        switch UserDefaults.standard.integer(forKey: "AvibeCookieFlushBeforeSignedIn") {
        case 1: return point == .signin
        case 2: return true
        default: return false
        }
    }

    /// `-AvibeSessionProbe 1`: read avibe.bot's session once from the
    /// account's store when an open reaches an authentication page.
    static var probesSession: Bool {
        UserDefaults.standard.integer(forKey: "AvibeSessionProbe") == 1
    }

    /// One `Cookie probe:` line from the store's cookie names and domains.
    /// The read is asked for at the point itself, so it is ordered before
    /// whatever the caller does next (the hidden sign-in view's teardown),
    /// and answered later: the caller is never kept waiting. `store` answers
    /// the store only while the point's account or attempt is current; it is
    /// asked at the point and again before the line, which is dropped when
    /// either answer is `nil`.
    static func probe(
        _ point: Point,
        controlPlaneHost: String?,
        store: @escaping @MainActor () -> WKWebsiteDataStore?
    ) {
        guard let cookieStore = store()?.httpCookieStore else {
            return
        }
        let host = controlPlaneHost?.lowercased()
        let authenticationHosts = Set(
            NavigationPolicy.productionAuthenticationOrigins.map(\.host) + [host].compactMap { $0 }
        )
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

    /// Asks WebKit (private SPI, DEBUG only) to write the store's cookies to
    /// disk and waits for its answer, at most 3 s; one `Cookie flush:` line.
    static func flush(_ point: Point, store: WKWebsiteDataStore) async {
        await startFlush(point, store: store)?.wait()
    }

    /// Sends the flush request now, before the caller's next step, and
    /// returns what to wait on (`nil` when WebKit does not answer to the
    /// selector). The line is written when the answer or the 3 s bound comes,
    /// whether or not anyone waits.
    static func startFlush(_ point: Point, store: WKWebsiteDataStore) -> CookieFlush? {
        let cookieStore = store.httpCookieStore
        let selector = NSSelectorFromString("_flushCookiesToDiskWithCompletionHandler:")
        guard cookieStore.responds(to: selector) else {
            logger.notice("Cookie flush: point=\(point.rawValue, privacy: .public) unavailable")
            return nil
        }
        let flush = CookieFlush(point: point)
        let completion: @convention(block) () -> Void = {
            Task { @MainActor in flush.finish(done: true) }
        }
        _ = cookieStore.perform(selector, with: unsafeBitCast(completion, to: AnyObject.self))
        Task { @MainActor in
            try? await Task.sleep(for: .seconds(3))
            flush.finish(done: false)
        }
        return flush
    }

    /// One flush request: its answer or its timeout, whichever comes first.
    @MainActor
    final class CookieFlush {
        private let point: Point
        private let started = ContinuousClock.now
        private var finished = false
        private var waiters: [CheckedContinuation<Void, Never>] = []

        init(point: Point) {
            self.point = point
        }

        func finish(done: Bool) {
            guard !finished else {
                return
            }
            finished = true
            if done {
                let ms = CookieExperiment.milliseconds(since: started)
                logger.notice("Cookie flush: point=\(self.point.rawValue, privacy: .public) done ms=\(ms, privacy: .public)")
            } else {
                logger.notice("Cookie flush: point=\(self.point.rawValue, privacy: .public) timeout")
            }
            waiters.forEach { $0.resume() }
            waiters.removeAll()
        }

        func wait() async {
            guard !finished else {
                return
            }
            await withCheckedContinuation { waiters.append($0) }
        }
    }

    /// One `Session probe:` line: 200 (a signed-in session), 401 (signed
    /// out) or other (anything else, the second factor included).
    static func sessionProbe(status: String, since started: ContinuousClock.Instant) {
        let ms = milliseconds(since: started)
        logger.notice("Session probe: status=\(status, privacy: .public) ms=\(ms, privacy: .public)")
    }

    static func milliseconds(since started: ContinuousClock.Instant) -> Int {
        let (seconds, attoseconds) = started.duration(to: .now).components
        return min(max(0, Int(clamping: seconds) &* 1_000 &+ Int(attoseconds / 1_000_000_000_000_000)), 999_999)
    }
}
#endif
