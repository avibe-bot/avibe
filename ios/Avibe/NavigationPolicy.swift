import Foundation

/// A sign-in with another company's account. The App signs in only with
/// avibe.bot's own account system (email code, password, passkey), so these
/// are intercepted with an explanation that points at the email code.
enum ThirdPartySignIn: Equatable {
    /// Google also rejects sign-in inside embedded browsers.
    case google
    case github
    /// Sign in with Apple on avibe.bot's web login card (owner, 2026-11-18).
    case apple
}

/// Voice input's consent marker. An instance page that asks each account before
/// speech goes to a third-party AI service carries
/// `<meta name="avibe-voice-consent" content="1">` (ui/index.html). A Workbench
/// page without it predates that question, so the App gives it no microphone and
/// says to update the instance (App Store guideline 5.1.2(i)). A marked page
/// asks for itself, and the App adds no question of its own.
enum VoiceConsentMarker: Equatable {
    /// The Workbench that asks before voice input sends anything.
    case marked
    /// A Workbench from before that question: the instance needs an update.
    case unmarkedWorkbench
    /// Any other page (a Show Page opened on its own, a page mid-navigation):
    /// no microphone, and nothing to say about updating.
    case other

    /// Evaluated in the page's main frame when it asks for the microphone. The
    /// Workbench is recognized by what every 3.x build serves: its React root and
    /// the Web app manifest, outside the Show Page paths.
    static let script = #"""
    (() => {
      if (/^\/(show|p)(\/|$)/.test(location.pathname)) return "other";
      if (document.querySelector('meta[name="avibe-voice-consent"]')?.content === "1") return "marked";
      const workbench = document.getElementById("root") !== null
        && document.querySelector('link[rel="manifest"][href="/manifest.webmanifest"]') !== null;
      return workbench ? "unmarkedWorkbench" : "other";
    })()
    """#

    /// What the script's result says. An error, or a page that is gone, reads
    /// as `other`: denied, without telling anyone to update.
    init(result: Any?) {
        switch result as? String {
        case "marked": self = .marked
        case "unmarkedWorkbench": self = .unmarkedWorkbench
        default: self = .other
        }
    }
}

enum NavigationDestination: Equatable {
    case instance
    case authentication
    /// The page whose passkey lets in a new device
    /// (docs/plans/new-device-sign-in.md). It goes back to the instance by
    /// itself. No sign-in of avibe.bot and no part of the instance: nothing
    /// that is trusted on those grounds includes it.
    case deviceConfirmation
    case thirdPartySignIn(ThirdPartySignIn)
    case external
    case browserInternal
}

enum NavigationContext: Equatable {
    case primaryMainFrame
    case popupMainFrame
}

enum NavigationDisposition: Equatable {
    case allow
    case thirdPartySignIn(ThirdPartySignIn)
    case external
    case externalApplication
}

enum SubframeNavigationDisposition: Equatable {
    case allow
    case cancel
}

enum NewWindowDisposition: Equatable {
    case childWebView
    case externalApplication
    case thirdPartySignIn(ThirdPartySignIn)
}

enum DownloadDisposition: Equatable {
    case download
    case externalBrowser
    case blocked
}

enum NavigationResponseDisposition: Equatable {
    case allow
    case download
    case fail
}

struct NavigationPolicy {
    static let productionAuthenticationOrigins: Set<WebOrigin> = [
        WebOrigin.parseConfigured("https://avibe.bot"),
        WebOrigin.parseConfigured("https://mctppyrqmrjotgkrwdse.supabase.co"),
        // Supabase custom domain for the same project. It serves Auth on our
        // hostname for networks that reset `*.supabase.co`; the default
        // domain stays valid during and after the switch.
        WebOrigin.parseConfigured("https://auth.avibe.bot"),
    ].compactMap { $0 }.reduce(into: []) { result, origin in
        result.insert(origin)
    }

    private static let deviceConfirmationOrigin = WebOrigin.parseConfigured("https://confirm.avibe.bot")

    private static let googleAuthenticationOrigins: Set<WebOrigin> = [
        WebOrigin.parseConfigured("https://accounts.google.com"),
        WebOrigin.parseConfigured("https://accounts.googleusercontent.com"),
    ].compactMap { $0 }.reduce(into: []) { result, origin in
        result.insert(origin)
    }

    /// GitHub's OAuth authorization endpoints, intercepted only for
    /// avibe.bot's own sign-in. The rest of github.com is an ordinary
    /// external site, including the device-code page (`/login/device`) that
    /// an instance's Copilot sign-in opens.
    private static let githubOrigin = WebOrigin.parseConfigured("https://github.com")
    private static let githubAuthorizationPathPrefix = "/login/oauth/"
    /// Sign in with Apple's web authorization, intercepted only for avibe.bot's own sign-in.
    private static let appleOrigin = WebOrigin.parseConfigured("https://appleid.apple.com")
    private static let appleAuthorizationPath = "/auth/authorize"

    let instanceOrigins: Set<WebOrigin>
    let authenticationOrigins: Set<WebOrigin>
    let googleOrigins: Set<WebOrigin>

    init(
        instanceOrigins: Set<WebOrigin>,
        authenticationOrigins: Set<WebOrigin> = Self.productionAuthenticationOrigins,
        googleOrigins: Set<WebOrigin> = Self.googleAuthenticationOrigins
    ) {
        self.instanceOrigins = instanceOrigins
        self.authenticationOrigins = authenticationOrigins
        self.googleOrigins = googleOrigins
    }

    func destination(for url: URL) -> NavigationDestination {
        guard let origin = WebOrigin(url: url, requiresHTTPS: false) else {
            return .browserInternal
        }
        if instanceOrigins.contains(origin) {
            return .instance
        }
        if authenticationOrigins.contains(origin) {
            return .authentication
        }
        if origin == Self.deviceConfirmationOrigin {
            return .deviceConfirmation
        }
        if googleOrigins.contains(origin) {
            return .thirdPartySignIn(.google)
        }
        if origin == Self.githubOrigin, isAvibeGitHubAuthorization(url) {
            return .thirdPartySignIn(.github)
        }
        if
            origin == Self.appleOrigin,
            URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedPath.lowercased()
                == Self.appleAuthorizationPath,
            returnsToAuthenticationOrigin(url)
        {
            return .thirdPartySignIn(.apple)
        }
        return origin.scheme == "http" || origin.scheme == "https"
            ? .external
            : .browserInternal
    }

    func disposition(for url: URL, context: NavigationContext) -> NavigationDisposition {
        if isExternalApplicationURL(url) {
            return .externalApplication
        }
        switch destination(for: url) {
        case .thirdPartySignIn(let provider):
            return .thirdPartySignIn(provider)
        case .external:
            return context == .primaryMainFrame ? .external : .allow
        case .instance, .authentication, .deviceConfirmation, .browserInternal:
            return .allow
        }
    }

    func allowsBackForwardNavigation(
        to url: URL,
        context: NavigationContext
    ) -> Bool {
        context != .primaryMainFrame || destination(for: url) == .instance
    }

    func subframeDisposition(for url: URL) -> SubframeNavigationDisposition {
        isExternalApplicationURL(url) ? .cancel : .allow
    }

    func newWindowDisposition(for url: URL) -> NewWindowDisposition {
        if isExternalApplicationURL(url) {
            return .externalApplication
        }
        switch destination(for: url) {
        case .thirdPartySignIn(let provider):
            return .thirdPartySignIn(provider)
        case .instance, .authentication, .deviceConfirmation, .external, .browserInternal:
            return .childWebView
        }
    }

    func downloadDisposition(
        for url: URL,
        sourceOrigin: WebOrigin?,
        trustedMainFrame: Bool
    ) -> DownloadDisposition {
        guard trustedMainFrame else {
            return .blocked
        }

        switch url.scheme?.lowercased() {
        case "https":
            return WebOrigin(url: url, requiresHTTPS: false).map(instanceOrigins.contains) == true
                ? .download
                : .externalBrowser
        case "http":
            return .externalBrowser
        case "blob":
            guard
                let embeddedURL = URL(string: String(url.absoluteString.dropFirst("blob:".count))),
                let embeddedOrigin = WebOrigin(url: embeddedURL, requiresHTTPS: false),
                instanceOrigins.contains(embeddedOrigin)
            else {
                return .blocked
            }
            return .download
        case "data":
            return sourceOrigin.map(instanceOrigins.contains) == true ? .download : .blocked
        default:
            return .blocked
        }
    }

    /// Whether a navigation response should be rendered, handed to downloads,
    /// or rejected as a page-load failure. An HTTP error (400 and above) that
    /// is not marked as an attachment and cannot be displayed by WebKit never
    /// becomes a download.
    static func responseDisposition(
        httpStatusCode: Int?,
        isAttachment: Bool,
        canShowMIMEType: Bool
    ) -> NavigationResponseDisposition {
        if isAttachment {
            return .download
        }
        if canShowMIMEType {
            return .allow
        }
        if let httpStatusCode, httpStatusCode >= 400 {
            return .fail
        }
        return .download
    }

    /// GitHub authorization for avibe.bot's own sign-in: it returns to an
    /// authentication origin (Supabase's `/auth/v1/callback`). GitHub sign-in
    /// for anything else, such as an MCP server an instance connects to, is
    /// an ordinary external page.
    private func isAvibeGitHubAuthorization(_ url: URL) -> Bool {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return false
        }
        let path = components.percentEncodedPath.lowercased()
        guard path == "/login/oauth" || path.hasPrefix(Self.githubAuthorizationPathPrefix) else {
            return false
        }
        return returnsToAuthenticationOrigin(url)
    }

    /// Whether an authorization request's `redirect_uri` is one of avibe.bot's own sign-in
    /// origins (Supabase's `/auth/v1/callback`).
    private func returnsToAuthenticationOrigin(_ url: URL) -> Bool {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
            return false
        }
        return components.queryItems?.contains { item in
            guard
                item.name == "redirect_uri",
                let value = item.value,
                let redirect = URL(string: value),
                let redirectOrigin = WebOrigin(url: redirect, requiresHTTPS: false)
            else {
                return false
            }
            return authenticationOrigins.contains(redirectOrigin)
        } == true
    }

    private func isExternalApplicationURL(_ url: URL) -> Bool {
        guard let scheme = url.scheme?.lowercased(), !scheme.isEmpty else {
            return false
        }
        return ![
            "http",
            "https",
            "about",
            "blob",
            "data",
            "javascript",
            "file",
        ].contains(scheme)
    }
}
