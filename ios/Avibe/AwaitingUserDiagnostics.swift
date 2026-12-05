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
