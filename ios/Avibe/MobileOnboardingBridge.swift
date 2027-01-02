import UIKit
import WebKit

final class MobileBundleSchemeHandler: NSObject, WKURLSchemeHandler {
    static let scheme = "avibe-app"
    static let host = "bundle"

    let rootDirectoryURL: URL

    init(rootDirectoryURL: URL) {
        self.rootDirectoryURL = rootDirectoryURL.standardizedFileURL
    }

    func webView(
        _ webView: WKWebView,
        start urlSchemeTask: WKURLSchemeTask
    ) {
        do {
            guard let requestURL = urlSchemeTask.request.url else {
                throw URLError(.unsupportedURL)
            }
            let resourceURL = try resolveResourceURL(requestURL)
            let data = try Data(contentsOf: resourceURL)
            let response = URLResponse(
                url: requestURL,
                mimeType: Self.mimeType(for: resourceURL),
                expectedContentLength: data.count,
                textEncodingName: Self.textEncodingName(for: resourceURL)
            )
            urlSchemeTask.didReceive(response)
            urlSchemeTask.didReceive(data)
            urlSchemeTask.didFinish()
        } catch {
            urlSchemeTask.didFailWithError(error)
        }
    }

    func webView(
        _ webView: WKWebView,
        stop urlSchemeTask: WKURLSchemeTask
    ) {}

    static func isTrustedBundleURL(_ url: URL?) -> Bool {
        guard
            let url,
            let components = URLComponents(
                url: url,
                resolvingAgainstBaseURL: false
            )
        else {
            return false
        }
        return components.scheme?.lowercased() == scheme
            && components.host?.lowercased() == host
            && components.user == nil
            && components.password == nil
            && components.port == nil
    }

    func resolveResourceURL(_ requestURL: URL) throws -> URL {
        guard
            Self.isTrustedBundleURL(requestURL),
            let decodedPath = requestURL.path.removingPercentEncoding,
            !decodedPath.isEmpty
        else {
            throw URLError(.unsupportedURL)
        }

        let components = decodedPath.split(separator: "/", omittingEmptySubsequences: true)
        guard !components.contains("..") else {
            throw URLError(.noPermissionsToReadFile)
        }

        let resourceURL = components.reduce(rootDirectoryURL) {
            $0.appendingPathComponent(String($1), isDirectory: false)
        }.standardizedFileURL
        let rootPath = rootDirectoryURL.path.hasSuffix("/")
            ? rootDirectoryURL.path
            : rootDirectoryURL.path + "/"
        guard resourceURL.path.hasPrefix(rootPath) else {
            throw URLError(.noPermissionsToReadFile)
        }
        return resourceURL
    }

    private static func mimeType(for url: URL) -> String {
        switch url.pathExtension.lowercased() {
        case "css":
            return "text/css"
        case "html":
            return "text/html"
        case "js":
            return "text/javascript"
        case "json":
            return "application/json"
        case "png":
            return "image/png"
        case "svg":
            return "image/svg+xml"
        case "webp":
            return "image/webp"
        default:
            return "application/octet-stream"
        }
    }

    private static func textEncodingName(for url: URL) -> String? {
        switch url.pathExtension.lowercased() {
        case "css", "html", "js", "json", "svg":
            return "utf-8"
        default:
            return nil
        }
    }
}

enum MobileBridgeMethod: String, CaseIterable {
    case sessionBootstrap = "session.bootstrap"
    case authRequestOTP = "auth.requestOtp"
    case authVerifyOTP = "auth.verifyOtp"
    case authSignInWithPassword = "auth.signInWithPassword"
    case authVerifySecondFactor = "auth.verifySecondFactor"
    case authResume = "auth.resume"
    case authVerifyPasskey = "auth.verifyPasskey"
    case authSignInWithProvider = "auth.signInWithProvider"
    /// Passkey sign-in with no email first; not the second-factor `auth.verifyPasskey`.
    case authSignInWithPasskey = "auth.signInWithPasskey"
    case authProviders = "auth.providers"
    case sessionRefresh = "session.refresh"
    case sessionSelectInstance = "session.selectInstance"
    case sessionLogout = "session.logout"
    case appOpenExternal = "app.openExternal"
    case appDismiss = "app.dismiss"
    case appReturnToInstance = "app.returnToInstance"
    case appOpenPage = "app.openPage"
    case healthStatus = "health.status"
    case healthOpen = "health.open"
}

struct MobileBridgeRequest {
    let method: MobileBridgeMethod
    let params: [String: Any]

    static func parse(_ body: Any) throws -> MobileBridgeRequest {
        guard
            let object = body as? [String: Any],
            let rawMethod = object["method"] as? String,
            let method = MobileBridgeMethod(rawValue: rawMethod)
        else {
            throw MobileAccountError.invalidRequest
        }
        let rawParams = object["params"]
        guard
            rawParams == nil
                || rawParams is NSNull
                || rawParams is [String: Any]
        else {
            throw MobileAccountError.invalidRequest
        }
        return MobileBridgeRequest(
            method: method,
            params: rawParams as? [String: Any] ?? [:]
        )
    }
}

extension MobileBridgeRequest {
    func signInAttemptID() throws -> UUID? {
        guard let raw = params["attemptId"] else { return nil }
        guard let value = raw as? String, let id = UUID(uuidString: value) else {
            throw MobileAccountError.invalidRequest
        }
        return id
    }

    func signInFormEmail() throws -> String? {
        let raw = params["email"]
        if raw is NSNull { return nil }
        guard let value = raw as? String else { throw MobileAccountError.invalidRequest }
        return value
    }
}

// A request may carry a password or a code, so its descriptions, dumps, and any
// log line built from it name the parameters and never their values.
extension MobileBridgeRequest: CustomStringConvertible,
    CustomDebugStringConvertible,
    CustomReflectable
{
    var description: String {
        "MobileBridgeRequest(method: \(method.rawValue), params: [\(parameterNames.joined(separator: ", "))])"
    }

    var debugDescription: String {
        description
    }

    var customMirror: Mirror {
        Mirror(
            self,
            children: [
                "method": method.rawValue,
                "params": parameterNames,
            ],
            displayStyle: .struct
        )
    }

    private var parameterNames: [String] {
        params.keys.sorted()
    }
}

enum MobileBridgeConfiguration {
    static let messageHandlerName = "avibeMobile"

    static func make(
        handler: WKScriptMessageHandlerWithReply,
        schemeHandler: WKURLSchemeHandler
    ) -> WKWebViewConfiguration {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        #if DEBUG
        DebugLockdownMode.apply(to: configuration)
        #endif
        configuration.setURLSchemeHandler(
            schemeHandler,
            forURLScheme: MobileBundleSchemeHandler.scheme
        )
        let controller = WKUserContentController()
        controller.addScriptMessageHandler(
            handler,
            contentWorld: .page,
            name: messageHandlerName
        )
        controller.addUserScript(
            WKUserScript(
                source: scriptSource,
                injectionTime: .atDocumentStart,
                forMainFrameOnly: true,
                in: .page
            )
        )
        configuration.userContentController = controller
        return configuration
    }

    // Custom-scheme documents still expose about:blank at document start.
    // Install the page API eagerly; the native handler owns the origin boundary.
    static let scriptSource = """
    (() => {
      "use strict";
      if (Object.prototype.hasOwnProperty.call(window, "avibeMobile")) return;
      // The bundled custom scheme need not expose secure-context APIs.
      const crypto = window.crypto;
      if (typeof crypto.randomUUID !== "function") {
        Object.defineProperty(crypto, "randomUUID", {value: () => {
          const bytes = crypto.getRandomValues(new Uint8Array(16));
          bytes[6] = (bytes[6] & 15) | 64;
          bytes[8] = (bytes[8] & 63) | 128;
          const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
          return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
        }});
      }
      const signInMethods = new Set(["auth.verifyOtp", "auth.signInWithPassword", "auth.verifySecondFactor", "auth.resume"]);
      const call = (method, params = {}) => {
        const handler = window.webkit?.messageHandlers?.avibeMobile;
        if (!handler || typeof handler.postMessage !== "function") {
          return Promise.reject({
            code: "unavailable",
            message: "The mobile account bridge is unavailable."
          });
        }
        const post = Promise.resolve().then(() => handler.postMessage({method, params}));
        let response = post;
        if (typeof params.attemptId === "string" && signInMethods.has(method)) {
          const uncertain = {
            code: "result_uncertain",
            message: "The sign-in result could not be confirmed. Check the session again."
          };
          // Let the native deadlines settle first. A missing reply still leaves the
          // same attempt ID available to the form for a read-only retry.
          response = new Promise((resolve, reject) => {
            const timer = window.setTimeout(() => reject(uncertain), 60_000);
            post.then(resolve, () => reject(uncertain)).finally(() => window.clearTimeout(timer));
          });
        }
        return response.then((reply) => {
          if (reply?.ok === true) return reply.result;
          return Promise.reject(reply?.error ?? {
            code: "failed",
            message: "The mobile account operation failed."
          });
        });
      };
      Object.defineProperty(window, "avibeMobile", {
        configurable: false,
        enumerable: false,
        writable: false,
        value: Object.freeze({contract: 1, authResume: true, call})
      });
    })();
    """
}

private final class MobileBridgeHandler: NSObject, WKScriptMessageHandlerWithReply {
    weak var trustedWebView: WKWebView?
    private let coordinator: MobileSessionCoordinator
    private let returnToRuntime: () -> Bool
    private let dismissSurface: () -> Bool
    private let healthStatus: () -> HealthAccountStatus
    private let openHealth: () async -> HealthAccountStatus
    private let waitForOpenSettlement: () async -> Void
    private let sheetMethodsOnly: Bool
    /// Set by the view controller once it exists; it presents the page.
    var presentPage: ((AvibePage) async throws -> Bool)?

    init(
        coordinator: MobileSessionCoordinator,
        returnToRuntime: @escaping () -> Bool,
        dismissSurface: @escaping () -> Bool,
        healthStatus: @escaping () -> HealthAccountStatus = {
            HealthAccountStatus(
                available: false,
                connected: false,
                syncedInstanceID: nil,
                syncedInstanceName: nil,
                canConnect: false
            )
        },
        openHealth: @escaping () async -> HealthAccountStatus = {
            HealthAccountStatus(
                available: false,
                connected: false,
                syncedInstanceID: nil,
                syncedInstanceName: nil,
                canConnect: false
            )
        },
        waitForOpenSettlement: @escaping () async -> Void = {},
        sheetMethodsOnly: Bool
    ) {
        self.coordinator = coordinator
        self.returnToRuntime = returnToRuntime
        self.dismissSurface = dismissSurface
        self.healthStatus = healthStatus
        self.openHealth = openHealth
        self.waitForOpenSettlement = waitForOpenSettlement
        self.sheetMethodsOnly = sheetMethodsOnly
    }

    func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        guard
            message.webView === trustedWebView,
            message.frameInfo.isMainFrame,
            MobileBundleSchemeHandler.isTrustedBundleURL(
                message.frameInfo.request.url
            ),
            message.frameInfo.securityOrigin.protocol
                == MobileBundleSchemeHandler.scheme,
            message.frameInfo.securityOrigin.host
                == MobileBundleSchemeHandler.host
        else {
            reply(replyHandler, error: .forbidden)
            return
        }

        let request: MobileBridgeRequest
        do {
            request = try MobileBridgeRequest.parse(message.body)
        } catch let error as MobileAccountError {
            reply(replyHandler, error: error)
            return
        } catch {
            reply(replyHandler, error: .invalidRequest)
            return
        }

        Task { @MainActor [weak self] in
            guard let self else {
                replyHandler(
                    [
                        "ok": false,
                        "error": MobileAccountError.forbidden.jsonObject,
                    ],
                    nil
                )
                return
            }
            do {
                if sheetMethodsOnly {
                    switch request.method {
                    case .authRequestOTP,
                         .authVerifyOTP,
                         .authSignInWithPassword,
                         .authVerifySecondFactor,
                         .authResume,
                         .authVerifyPasskey,
                         .authSignInWithProvider,
                         .authSignInWithPasskey,
                         .authProviders:
                        throw MobileAccountError.forbidden
                    default:
                        break
                    }
                }
                switch request.method {
                case .sessionBootstrap:
                    let state = try await coordinator.bootstrap()
                    reply(replyHandler, result: await self.sessionResult(state))
                case .authRequestOTP:
                    guard let email = request.params["email"] as? String else {
                        throw MobileAccountError.invalidRequest
                    }
                    let cooldown = try await coordinator.requestOTP(email: email)
                    reply(
                        replyHandler,
                        result: ["cooldown_seconds": cooldown]
                    )
                case .authVerifyOTP:
                    guard
                        let email = request.params["email"] as? String,
                        let code = request.params["code"] as? String
                    else {
                        throw MobileAccountError.invalidRequest
                    }
                    let state = try await coordinator.verifyOTP(
                        email: email,
                        code: code,
                        attemptID: try request.signInAttemptID()
                    )
                    reply(replyHandler, result: await self.sessionResult(state))
                case .authSignInWithPassword:
                    guard
                        let email = request.params["email"] as? String,
                        let password = request.params["password"] as? String
                    else {
                        throw MobileAccountError.invalidRequest
                    }
                    let result = try await coordinator.signInWithPassword(
                        email: email,
                        password: password,
                        attemptID: try request.signInAttemptID()
                    )
                    reply(replyHandler, result: result.jsonObject)
                case .authVerifySecondFactor:
                    guard
                        let rawMethod = request.params["method"] as? String,
                        let method = MobileSecondFactorCodeMethod(rawValue: rawMethod),
                        let code = request.params["code"] as? String
                    else {
                        throw MobileAccountError.invalidRequest
                    }
                    let attemptID = try request.signInAttemptID()
                    let state = try await coordinator.verifySecondFactor(
                        method: method,
                        code: code,
                        attemptID: attemptID,
                        email: attemptID == nil ? nil : try request.signInFormEmail()
                    )
                    reply(replyHandler, result: await self.sessionResult(state))
                case .authResume:
                    guard request.params.count == 2, let id = try request.signInAttemptID() else {
                        throw MobileAccountError.invalidRequest
                    }
                    let result = try await coordinator.resumeSignIn(id: id, email: try request.signInFormEmail())
                    reply(replyHandler, result: await self.sessionResult(result.state, weakPassword: result.weakPasswordReasons))
                case .authProviders:
                    guard request.params.isEmpty else {
                        throw MobileAccountError.invalidRequest
                    }
                    // Welcome asks when it appears and when the App returns to
                    // the foreground on it; the answer updates its row in place.
                    var result: [String: Any] = [:]
                    if let methods = await coordinator.signInMethods(within: 10) {
                        result["providers"] = methods.providers.map(\.rawValue)
                        result["passkey"] = methods.passkey
                    }
                    reply(replyHandler, result: result)
                case .authSignInWithProvider:
                    guard
                        request.params.count == 1,
                        let rawProvider = request.params["provider"] as? String,
                        let provider = MobileSignInProvider(rawValue: rawProvider)
                    else {
                        throw MobileAccountError(
                            code: "invalid_argument",
                            message: "The sign-in provider is not google, github or apple."
                        )
                    }
                    guard let window = trustedWebView?.window else {
                        throw MobileAccountError.network
                    }
                    let state = try await coordinator.signInWithProvider(
                        provider,
                        presentationAnchor: window
                    )
                    reply(replyHandler, result: await self.sessionResult(state))
                case .authSignInWithPasskey:
                    // Closed: the page names no account, credential, origin or relying party.
                    guard request.params.isEmpty else {
                        throw MobileAccountError(
                            code: "invalid_argument",
                            message: "Passkey sign-in takes no arguments."
                        )
                    }
                    guard let window = trustedWebView?.window else {
                        throw MobileAccountError.passkeyUnavailable
                    }
                    let state = try await coordinator.signInWithPasskey(
                        presentationAnchor: window
                    )
                    reply(replyHandler, result: await self.sessionResult(state))
                case .authVerifyPasskey:
                    guard let window = trustedWebView?.window else {
                        throw MobileAccountError.passkeyUnavailable
                    }
                    let state = try await coordinator.verifyPasskey(
                        presentationAnchor: window
                    )
                    reply(replyHandler, result: await self.sessionResult(state))
                case .sessionRefresh:
                    let state = try await coordinator.refresh()
                    reply(replyHandler, result: await self.sessionResult(state))
                case .sessionSelectInstance:
                    guard let id = request.params["id"] as? String else {
                        throw MobileAccountError.invalidRequest
                    }
                    let instance = try await coordinator
                        .selectInstanceAfterSelectionKeepingOperation(id: id)
                    // Keep the tapped row showing "Opening" while the pre-open AI-service
                    // discovery runs (up to 6 s on a first open), then settle cleanly.
                    await waitForOpenSettlement()
                    reply(
                        replyHandler,
                        result: ["instance": instance.jsonObject]
                    )
                case .sessionLogout:
                    let state = try await coordinator.logout()
                    reply(replyHandler, result: await self.sessionResult(state))
                case .appOpenExternal:
                    guard
                        let rawURL = request.params["url"] as? String,
                        let url = URL(string: rawURL),
                        MobileExternalURLPolicy.allows(url)
                    else {
                        throw MobileAccountError(
                            code: "invalid_argument",
                            message: "The external URL is not in the mobile app allowlist."
                        )
                    }
                    let opened = await UIApplication.shared.open(
                        url,
                        options: [:]
                    )
                    reply(replyHandler, result: ["opened": opened])
                case .appDismiss:
                    guard request.params.isEmpty else {
                        throw MobileAccountError.invalidRequest
                    }
                    guard dismissSurface() else {
                        throw MobileAccountError.runtimeUnavailable
                    }
                    reply(replyHandler, result: NSNull())
                case .appReturnToInstance:
                    guard returnToRuntime() else {
                        throw MobileAccountError.runtimeUnavailable
                    }
                    reply(replyHandler, result: NSNull())
                case .appOpenPage:
                    guard
                        request.params.count == 1,
                        let rawPage = request.params["page"] as? String,
                        let page = AvibePage(rawValue: rawPage)
                    else {
                        throw MobileAccountError(
                            code: "invalid_argument",
                            message: "The page is not one the App shows."
                        )
                    }
                    guard let presentPage else {
                        throw MobileAccountError.forbidden
                    }
                    let completed = try await presentPage(page)
                    reply(replyHandler, result: ["completed": completed])
                case .healthStatus:
                    guard request.params.isEmpty else {
                        throw MobileAccountError.invalidRequest
                    }
                    reply(replyHandler, result: healthStatus().jsonObject)
                case .healthOpen:
                    guard request.params.isEmpty else {
                        throw MobileAccountError.invalidRequest
                    }
                    let status = await openHealth()
                    reply(replyHandler, result: status.jsonObject)
                }
            } catch let error as MobileAccountError {
                reply(replyHandler, error: error)
            } catch {
                reply(replyHandler, error: .network)
            }
        }
    }

    /// A session answer for the page. A signed-in account that this generation's sign-in
    /// created carries `new_account: true`, a hint for the empty state only. A
    /// signed-out answer carries `providers` and `passkey`, the ways in avibe.bot offers the App:
    /// read now when that answers within 2 s, otherwise the last ones it advertised; Welcome
    /// shows only those.
    private func sessionResult(
        _ state: MobileSessionState, weakPassword: [MobileWeakPasswordReason]? = nil
    ) async -> Any {
        var object = MobilePasswordSignInResult(state: state, weakPasswordReasons: weakPassword).jsonObject
        switch state {
        case .signedIn where coordinator.accountWasJustCreated:
            object["new_account"] = true
        case .signedOut:
            // What the server answered in time, otherwise the last it advertised.
            if let methods = await coordinator.signInMethods(within: 2) {
                object["providers"] = methods.providers.map(\.rawValue)
                object["passkey"] = methods.passkey
            }
        default:
            break
        }
        return object
    }

    private func reply(
        _ replyHandler: @escaping (Any?, String?) -> Void,
        result: Any
    ) {
        replyHandler(
            [
                "ok": true,
                "result": result,
            ],
            nil
        )
    }

    private func reply(
        _ replyHandler: @escaping (Any?, String?) -> Void,
        error: MobileAccountError
    ) {
        replyHandler(
            [
                "ok": false,
                "error": error.jsonObject,
            ],
            nil
        )
    }
}

final class MobileOnboardingViewController: UIViewController, WKNavigationDelegate,
    UIGestureRecognizerDelegate
{
    private let coordinator: MobileSessionCoordinator
    private let startScreen: MobileOnboardingStartScreen
    /// Full-page account surfaces and the runtime-preserving sheet activate
    /// the hidden account transport when they appear. The legacy runtime
    /// account page starts after its caller has prepared the transition.
    private let startsAccountSurfaceOnAppear: Bool
    private let resourceURL: URL
    private let schemeHandler: MobileBundleSchemeHandler
    private let handler: MobileBridgeHandler
    private let webView: WKWebView
    private var hasLoadedBundledPage = false
    private weak var presentedAvibePage: UINavigationController?
    private var keyboardViewportLayoutController:
        KeyboardViewportLayoutController?

    init(
        coordinator: MobileSessionCoordinator,
        startScreen: MobileOnboardingStartScreen = .instances,
        resourceURL: URL? = nil,
        returnToRuntime: @escaping () -> Bool = { false },
        dismissSurface: @escaping () -> Bool = { false },
        healthStatus: @escaping () -> HealthAccountStatus = {
            HealthAccountStatus(
                available: false,
                connected: false,
                syncedInstanceID: nil,
                syncedInstanceName: nil,
                canConnect: false
            )
        },
        openHealth: @escaping () async -> HealthAccountStatus = {
            HealthAccountStatus(
                available: false,
                connected: false,
                syncedInstanceID: nil,
                syncedInstanceName: nil,
                canConnect: false
            )
        },
        waitForOpenSettlement: @escaping () async -> Void = {}
    ) {
        let resourceDirectoryURL = resourceURL?.deletingLastPathComponent()
            ?? Bundle.main.resourceURL!.appendingPathComponent(
                "MobileApp",
                isDirectory: true
            )
        let schemeHandler = MobileBundleSchemeHandler(
            rootDirectoryURL: resourceDirectoryURL
        )
        var components = URLComponents()
        components.scheme = MobileBundleSchemeHandler.scheme
        components.host = MobileBundleSchemeHandler.host
        components.path = "/mobile.html"
        components.fragment = startScreen.rawValue
        let resolvedResourceURL = components.url!
        self.coordinator = coordinator
        self.startScreen = startScreen
        startsAccountSurfaceOnAppear = startScreen != .runtimeAccount
        self.resourceURL = resolvedResourceURL
        self.schemeHandler = schemeHandler
        handler = MobileBridgeHandler(
            coordinator: coordinator,
            returnToRuntime: returnToRuntime,
            dismissSurface: dismissSurface,
            healthStatus: healthStatus,
            openHealth: openHealth,
            waitForOpenSettlement: waitForOpenSettlement,
            sheetMethodsOnly: startScreen.isSheet
        )
        webView = WKWebView(
            frame: .zero,
            configuration: MobileBridgeConfiguration.make(
                handler: handler,
                schemeHandler: schemeHandler
            )
        )
        super.init(nibName: nil, bundle: nil)
        handler.trustedWebView = webView
        handler.presentPage = { [weak self] page in
            guard let self else {
                throw MobileAccountError.forbidden
            }
            return try await self.presentAvibePage(page)
        }
        webView.navigationDelegate = self
        webView.translatesAutoresizingMaskIntoConstraints = false
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    /// A sheet over an instance takes that page's scheme; `nil` follows the
    /// system. WebKit gives the page the matching `prefers-color-scheme`.
    var pageColorScheme: PageColorScheme? {
        didSet {
            guard pageColorScheme != oldValue else { return }
            applyColorScheme()
        }
    }

    /// The bundled pages' own `--background` (ui/src/index.css), so the
    /// view shows the page's colour before its first paint instead of
    /// WebKit's white.
    static let pageBackground = UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 8 / 255, green: 8 / 255, blue: 18 / 255, alpha: 1)
            : UIColor(red: 244 / 255, green: 246 / 255, blue: 251 / 255, alpha: 1)
    }

    private func applyColorScheme() {
        let style: UIUserInterfaceStyle
        switch pageColorScheme {
        case .light: style = .light
        case .dark: style = .dark
        case nil: style = .unspecified
        }
        overrideUserInterfaceStyle = style
        // In a sheet the grabber and corners belong to the presented
        // controller, so it takes the same appearance; until this page is in
        // the hierarchy there is no presentation to ask.
        guard startScreen.isSheet, parent != nil || presentingViewController != nil else {
            return
        }
        if let presented = presentationController?.presentedViewController
            ?? parent?.presentationController?.presentedViewController
        {
            presented.overrideUserInterfaceStyle = style
        }
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = Self.pageBackground
        // Transparent until the page paints, so the sheet slides in with the
        // page's colour rather than WebKit's white.
        webView.isOpaque = false
        webView.backgroundColor = .clear
        webView.scrollView.backgroundColor = .clear
        applyColorScheme()
        view.addSubview(webView)
        // The pages change screens in place, not in the WebView's history,
        // so WebKit's own back swipe has nothing to go back to. A swipe in
        // from the left edge presses the page's Back button instead, where
        // one is shown; it starts only at the edge, so the pages' own
        // horizontal scrolling keeps its touches.
        let backSwipe = UIScreenEdgePanGestureRecognizer(
            target: self,
            action: #selector(handleBackSwipe(_:))
        )
        backSwipe.edges = .left
        backSwipe.delegate = self
        view.addGestureRecognizer(backSwipe)
        let keyboardViewportLayoutController =
            KeyboardViewportLayoutController(
                contentView: webView,
                containerView: view,
                bottomEdge: .container
            )
        self.keyboardViewportLayoutController =
            keyboardViewportLayoutController
        NSLayoutConstraint.activate([
            webView.topAnchor.constraint(equalTo: view.topAnchor),
            webView.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            webView.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            keyboardViewportLayoutController.bottomConstraint,
        ])
        keyboardViewportLayoutController.refreshForContainerGeometryChange()
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        keyboardViewportLayoutController?
            .refreshForContainerGeometryChange()
    }

    override func viewSafeAreaInsetsDidChange() {
        super.viewSafeAreaInsetsDidChange()
        keyboardViewportLayoutController?
            .refreshForContainerGeometryChange()
    }

    override func viewWillAppear(_ animated: Bool) {
        super.viewWillAppear(animated)
        // The presentation exists now; the sheet's chrome takes the scheme
        // before it slides in.
        applyColorScheme()
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        configureSheetPresentation()
        if startsAccountSurfaceOnAppear {
            coordinator.activateAccountSurface()
        }
        guard !hasLoadedBundledPage else {
            return
        }
        hasLoadedBundledPage = true
        webView.load(URLRequest(url: resourceURL))
    }

    /// Shows one of the fixed avibe.bot pages over this page and returns
    /// once it closes: `true` when the deletion page reported the account
    /// deleted. The bundled page then reads the session to learn the rest.
    private func presentAvibePage(_ page: AvibePage) async throws -> Bool {
        guard presentedViewController == nil, viewIfLoaded?.window != nil else {
            throw MobileAccountError.busy
        }
        let dataStore = page.usesAccountSignIn
            ? try coordinator.accountWebPageDataStore()
            : WKWebsiteDataStore.nonPersistent()
        let controlPlane = coordinator.controlPlaneURL
        var pageWebView: WKWebView?
        let completed = await withCheckedContinuation { continuation in
            let controller = AvibePageViewController(
                page: page,
                controlPlane: controlPlane,
                websiteDataStore: dataStore,
                onFinish: { continuation.resume(returning: $0) }
            )
            if page.usesAccountSignIn {
                pageWebView = controller.webView
                coordinator.beginAccountWebPage(controller.webView)
            }
            let presentation = controller.makePresentation()
            presentedAvibePage = presentation
            present(presentation, animated: true)
            controller.finishUnlessPresented()
        }
        if let pageWebView {
            coordinator.endAccountWebPage(pageWebView)
        }
        return completed
    }

    /// SwiftUI removed this page (the App changed route). A page it
    /// presented goes with it, so none outlives the page that awaits it.
    override func didMove(toParent parent: UIViewController?) {
        super.didMove(toParent: parent)
        if parent == nil, let presentedAvibePage, presentedAvibePage.presentingViewController != nil {
            presentedAvibePage.dismiss(animated: false)
        }
    }

    private func configureSheetPresentation() {
        guard
            startScreen.isSheet,
            let sheet = (presentationController ?? parent?.presentationController)
                as? UISheetPresentationController
        else {
            return
        }
        sheet.detents = [.large()]
        sheet.prefersScrollingExpandsWhenScrolledToEdge = false
        sheet.prefersGrabberVisible = true
        let contentOwner = parent ?? self
        contentOwner.setContentScrollView(webView.scrollView, for: .all)
        contentOwner.view.accessibilityViewIsModal = true
    }

    @objc
    private func handleBackSwipe(_ gesture: UIScreenEdgePanGestureRecognizer) {
        guard gesture.state == .ended else {
            return
        }
        let travel = gesture.translation(in: view).x
        let speed = gesture.velocity(in: view).x
        guard travel > Self.backSwipeDistance || speed > Self.backSwipeSpeed else {
            return
        }
        pressPageBackFromSwipe()
    }

    /// How far, or how fast, a swipe from the left edge must go to mean Back.
    static let backSwipeDistance: CGFloat = 60
    static let backSwipeSpeed: CGFloat = 500

    /// Presses the page's Back button if it shows an enabled one; otherwise
    /// does nothing. Reports whether there was one.
    @discardableResult
    func pressPageBack() async -> Bool {
        let pressed = try? await webView.evaluateJavaScript(Self.pressBackScript)
        return pressed as? Bool == true
    }

    private func pressPageBackFromSwipe() {
        Task { @MainActor [weak self] in
            await self?.pressPageBack()
        }
    }

    static let pressBackScript = """
        (() => {
          const back = document.querySelector("[data-mobile-back]");
          if (!(back instanceof HTMLButtonElement) || back.disabled) return false;
          back.click();
          return true;
        })()
        """

    func gestureRecognizer(
        _ gestureRecognizer: UIGestureRecognizer,
        shouldRecognizeSimultaneouslyWith otherGestureRecognizer: UIGestureRecognizer
    ) -> Bool {
        true
    }

    deinit {
        webView.configuration.userContentController.removeScriptMessageHandler(
            forName: MobileBridgeConfiguration.messageHandlerName,
            contentWorld: .page
        )
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url else {
            decisionHandler(.cancel)
            return
        }
        if MobileBundleSchemeHandler.isTrustedBundleURL(url) {
            decisionHandler(.allow)
        } else {
            decisionHandler(.cancel)
        }
    }
}
