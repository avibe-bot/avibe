import Foundation
import WebKit

/// Fetches which AI & speech services an Avibe instance uses without loading the Workbench UI,
/// and records the account's one-time speech-consent grant when the user accepts the sheet.
@MainActor
protocol AIServiceDiscovering: AnyObject {
    func discover(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        allowSessionBootstrap: Bool,
        prepareRoute: (@MainActor () async -> Void)?,
        timeout: Duration
    ) async -> AIServiceDiscoveryResult

    func grantVoiceConsent(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        timeout: Duration
    ) async -> Bool
}

/// Result of asking an Avibe instance for a self-initiated `health.connect` request
/// (`POST /api/devices/self/health-connect`).
enum SelfHealthConnectOutcome: Equatable, Sendable {
    /// The instance created (or reused) an open `health.connect` request for this phone.
    case request(id: String)
    /// This phone is already connected for all supported Health metrics.
    case alreadyConnected
    /// The instance predates `POST /api/devices/self/health-connect` (HTTP 404/405).
    case olderHome
    /// The instance session needs sign-in (HTTP 401 or login redirect).
    case signInRequired
    /// The signed-in user is not eligible (HTTP 403, e.g. member or non-owner).
    case forbidden
    /// The instance or this phone's device link is currently unavailable.
    case unavailable(code: String?)
}

/// Signed instance API calls used by the Account page's Apple Health flow.
@MainActor
protocol HealthAccountAPIClient: AnyObject {
    func requestSelfHealthConnect(
        target: VoiceCaptureTarget,
        timeout: TimeInterval
    ) async -> SelfHealthConnectOutcome

    func requestSelfHealthApproval(
        target: VoiceCaptureTarget,
        id: String,
        metrics: [String],
        displayID: String,
        timeout: TimeInterval
    ) async -> HealthPageAnswer?

    func stageMainBotHealthDraft(
        target: VoiceCaptureTarget,
        text: String,
        timeout: TimeInterval
    ) async -> Bool
}

/// Pure helper that appends a staged Health prompt line into an existing composer draft
/// without overwriting unsent user text or duplicating an identical line.
enum HealthDraftStaging {
    static func mergedDraft(existing: String?, prompt: String) -> String {
        let trimmedPrompt = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedPrompt.isEmpty else { return existing ?? "" }
        guard let existing, !existing.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return trimmedPrompt
        }
        let lines = existing
            .components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespaces) }
        if lines.contains(trimmedPrompt) {
            return existing
        }
        return existing.hasSuffix("\n") ? existing + trimmedPrompt : existing + "\n" + trimmedPrompt
    }

    static func localizedConnectPrompt(
        language: String = Bundle.main.preferredLocalizations.first ?? "en"
    ) -> String {
        if language.hasPrefix("zh") {
            return "帮我连接 Apple 健康"
        }
        return "Connect Apple Health"
    }
}

/// Live implementation of `AIServiceDiscovering` and `HealthAccountAPIClient` backed by
/// `VoiceCaptureInstanceClient` (in-memory WebKit store + `InstanceSessionCopy`).
///
/// When `allowSessionBootstrap` is true and no `__Host-vibe_remote_session` cookie exists yet
/// for the instance (a brand-new install before the first open), it runs a bounded silent
/// OIDC round-trip to `<origin>/auth/login?next=/api/csrf-token` on the account store (after
/// `prepareRoute` if provided, so Direct Path's connection pool is never poisoned) and never
/// loads `/` or the Workbench UI.
@MainActor
final class LiveAIServiceDiscoveryClient: AIServiceDiscovering, HealthAccountAPIClient {
    private let controlPlaneOrigin: WebOrigin?
    private let onReleaseBarrier: (WebsiteDataStoreReleaseBarrier) -> Void

    init(
        controlPlaneURL: URL,
        onReleaseBarrier: @escaping (WebsiteDataStoreReleaseBarrier) -> Void = { _ in }
    ) {
        self.controlPlaneOrigin = WebOrigin(url: controlPlaneURL, requiresHTTPS: false)
        self.onReleaseBarrier = onReleaseBarrier
    }

    func discover(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        allowSessionBootstrap: Bool,
        prepareRoute: (@MainActor () async -> Void)?,
        timeout: Duration
    ) async -> AIServiceDiscoveryResult {
        let target = VoiceCaptureTarget(
            accountID: accountID,
            instanceID: instanceID,
            origin: origin,
            storeIdentifier: storeIdentifier
        )
        let deadline = ContinuousClock.now.advanced(by: timeout)
        let first = await fetchServices(target: target, deadline: deadline)
        switch first {
        case .answered(let result):
            return result
        case .needsSession where allowSessionBootstrap:
            let remaining = ContinuousClock.now.duration(to: deadline)
            guard remaining > .milliseconds(150) else {
                return AIServiceDiscoveryParser.fallback(instanceID: instanceID)
            }
            if let prepareRoute {
                await prepareRoute()
            }
            let afterPrepare = ContinuousClock.now.duration(to: deadline)
            guard afterPrepare > .milliseconds(150) else {
                return AIServiceDiscoveryParser.fallback(instanceID: instanceID)
            }
            let established = await bootstrapInstanceSession(
                origin: origin,
                storeIdentifier: storeIdentifier,
                timeout: afterPrepare
            )
            guard established else {
                return AIServiceDiscoveryParser.fallback(instanceID: instanceID)
            }
            let retry = await fetchServices(target: target, deadline: deadline)
            if case .answered(let result) = retry {
                return result
            }
            return AIServiceDiscoveryParser.fallback(instanceID: instanceID)
        case .needsSession, .failed:
            return AIServiceDiscoveryParser.fallback(instanceID: instanceID)
        }
    }

    private enum FetchAttempt {
        case answered(AIServiceDiscoveryResult)
        case needsSession
        case failed
    }

    private func fetchServices(
        target: VoiceCaptureTarget,
        deadline: ContinuousClock.Instant
    ) async -> FetchAttempt {
        let remainingSeconds = Self.remainingSeconds(until: deadline)
        guard remainingSeconds > 0.1 else { return .failed }

        let client = VoiceCaptureInstanceClient(target: target)
        defer {
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }

        let sourcesResponse = try? await Self.withDeadline(deadline) {
            try await client.request("GET", "/api/models/sources", deadline: remainingSeconds)
        }
        if let sourcesResponse, sourcesResponse.redirected || sourcesResponse.status == 401 {
            return .needsSession
        }

        let agentsRemaining = Self.remainingSeconds(until: deadline)
        let agentsResponse: VoiceCaptureInstanceClient.Response?
        if agentsRemaining > 0.1 {
            agentsResponse = try? await Self.withDeadline(deadline) {
                try await client.request("GET", "/api/models/agents", deadline: agentsRemaining)
            }
        } else {
            agentsResponse = nil
        }

        if sourcesResponse == nil, let agentsResponse,
           agentsResponse.redirected || agentsResponse.status == 401
        {
            return .needsSession
        }

        let asrRemaining = Self.remainingSeconds(until: deadline)
        let asrResponse: VoiceCaptureInstanceClient.Response?
        if asrRemaining > 0.1 {
            asrResponse = try? await Self.withDeadline(deadline) {
                try await client.request("GET", "/api/asr/status", deadline: asrRemaining)
            }
        } else {
            asrResponse = nil
        }

        let sessionRemaining = Self.remainingSeconds(until: deadline)
        let sessionResponse: VoiceCaptureInstanceClient.Response?
        if sessionRemaining > 0.1 {
            sessionResponse = try? await Self.withDeadline(deadline) {
                try await client.request("GET", "/api/session", deadline: sessionRemaining)
            }
        } else {
            sessionResponse = nil
        }

        let sourcesData = Self.jsonData(from: sourcesResponse)
        let agentsData = Self.jsonData(from: agentsResponse)
        let asrData = Self.jsonData(from: asrResponse)
        let sessionData = Self.jsonData(from: sessionResponse)
        let voice = AIServiceDiscoveryParser.parseVoiceObservation(
            asrStatusData: asrData,
            sessionData: sessionData
        )
        guard sourcesData != nil || agentsData != nil || asrData != nil else {
            return .failed
        }
        return .answered(
            AIServiceDiscoveryParser.parse(
                sourcesData: sourcesData,
                agentsData: agentsData,
                instanceID: target.instanceID,
                voice: voice
            )
        )
    }

    func grantVoiceConsent(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        timeout: Duration
    ) async -> Bool {
        let target = VoiceCaptureTarget(
            accountID: accountID,
            instanceID: instanceID,
            origin: origin,
            storeIdentifier: storeIdentifier
        )
        let deadline = ContinuousClock.now.advanced(by: timeout)
        let remainingSeconds = Self.remainingSeconds(until: deadline)
        guard remainingSeconds > 0.1 else { return false }
        let client = VoiceCaptureInstanceClient(target: target)
        defer {
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }
        guard let response = try? await Self.withDeadline(deadline, operation: {
            try await client.request(
                "PUT",
                "/api/asr/consent",
                json: ["choice": "granted"],
                deadline: remainingSeconds
            )
        }) else {
            return false
        }
        return !response.redirected && (200..<300).contains(response.status)
    }

    /// Silently establishes `__Host-vibe_remote_session` on `origin` by navigating to
    /// `<origin>/auth/login?next=/api/csrf-token` on the account's `WKWebsiteDataStore`.
    /// Never loads `/` or the Workbench UI, and cancels on any unexpected origin or timeout.
    private func bootstrapInstanceSession(
        origin: WebOrigin,
        storeIdentifier: UUID,
        timeout: Duration
    ) async -> Bool {
        var components = URLComponents(url: origin.url, resolvingAgainstBaseURL: false)
        components?.path = "/auth/login"
        components?.queryItems = [URLQueryItem(name: "next", value: "/api/csrf-token")]
        guard let loginURL = components?.url else { return false }

        let store = WKWebsiteDataStore(forIdentifier: storeIdentifier)
        let runner = SilentOIDCBootstrap(
            instanceOrigin: origin,
            controlPlaneOrigin: controlPlaneOrigin,
            websiteDataStore: store
        )
        defer {
            if let barrier = runner.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            runner.close()
        }
        return await runner.run(loginURL: loginURL, timeout: timeout)
    }

    // MARK: HealthAccountAPIClient

    func requestSelfHealthConnect(
        target: VoiceCaptureTarget,
        timeout: TimeInterval
    ) async -> SelfHealthConnectOutcome {
        let client = VoiceCaptureInstanceClient(target: target)
        defer {
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }
        let response: VoiceCaptureInstanceClient.Response
        do {
            response = try await client.request(
                "POST",
                "/api/devices/self/health-connect",
                json: [:],
                deadline: timeout
            )
        } catch {
            return .unavailable(code: nil)
        }
        return Self.classifySelfHealthConnect(response)
    }

    static func classifySelfHealthConnect(
        _ response: VoiceCaptureInstanceClient.Response
    ) -> SelfHealthConnectOutcome {
        if response.redirected || response.status == 401 {
            return .signInRequired
        }
        switch response.status {
        case 200..<300:
            if response.json?["already_connected"] as? Bool == true {
                return .alreadyConnected
            }
            if let req = response.json?["request"] as? [String: Any],
               let id = req["id"] as? String,
               !id.isEmpty
            {
                return .request(id: id)
            }
            return .unavailable(code: response.json?["code"] as? String ?? response.errorCode)
        case 404, 405:
            return .olderHome
        case 403:
            return .forbidden
        default:
            return .unavailable(code: response.json?["code"] as? String ?? response.errorCode)
        }
    }

    func requestSelfHealthApproval(
        target: VoiceCaptureTarget,
        id: String,
        metrics: [String],
        displayID: String,
        timeout: TimeInterval
    ) async -> HealthPageAnswer? {
        let client = VoiceCaptureInstanceClient(target: target)
        defer {
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }
        let response: VoiceCaptureInstanceClient.Response
        do {
            response = try await client.request(
                "POST",
                "/api/devices/self/health-approval",
                json: [
                    "id": id,
                    "metrics": metrics,
                    "display_id": displayID,
                ],
                deadline: timeout
            )
        } catch {
            return nil
        }
        if response.status == 409,
           (response.json?["code"] as? String ?? response.errorCode) == "source_changed"
        {
            return .sourceChanged
        }
        guard (200..<300).contains(response.status), let body = response.json else {
            return nil
        }
        return HealthPageAnswer.parse(body, now: Date())
    }

    func stageMainBotHealthDraft(
        target: VoiceCaptureTarget,
        text: String,
        timeout: TimeInterval
    ) async -> Bool {
        let client = VoiceCaptureInstanceClient(target: target)
        defer {
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }
        let sessionID: String
        if let main = try? await client.request("GET", "/api/sessions/main", deadline: timeout),
           (200..<300).contains(main.status),
           let id = main.json?["session_id"] as? String ?? main.json?["id"] as? String,
           !id.isEmpty,
           id.range(of: #"^[A-Za-z0-9_-]{1,128}$"#, options: .regularExpression) != nil
        {
            sessionID = id
        } else {
            sessionID = VoiceCaptureInstanceClient.mainSessionID
        }

        let existingDraft: String?
        if let draft = try? await client.request("GET", "/api/sessions/\(sessionID)/draft", deadline: timeout),
           (200..<300).contains(draft.status)
        {
            existingDraft = draft.json?["text"] as? String
        } else {
            existingDraft = nil
        }

        let merged = HealthDraftStaging.mergedDraft(existing: existingDraft, prompt: text)
        guard let put = try? await client.request(
            "PUT",
            "/api/sessions/\(sessionID)/draft",
            json: ["text": merged],
            deadline: timeout
        ) else {
            return false
        }
        return (200..<300).contains(put.status)
    }

    private static func jsonData(from response: VoiceCaptureInstanceClient.Response?) -> Data? {
        guard let response,
              !response.redirected,
              (200..<300).contains(response.status),
              let json = response.json
        else {
            return nil
        }
        return try? JSONSerialization.data(withJSONObject: json)
    }

    private static func remainingSeconds(until deadline: ContinuousClock.Instant) -> TimeInterval {
        let duration = ContinuousClock.now.duration(to: deadline)
        let (seconds, attoseconds) = duration.components
        return max(0, Double(seconds) + Double(attoseconds) / 1e18)
    }

    private static func withDeadline<T: Sendable>(
        _ deadline: ContinuousClock.Instant,
        operation: @escaping @MainActor () async throws -> T
    ) async throws -> T? {
        let remaining = ContinuousClock.now.duration(to: deadline)
        guard remaining > .zero else { return nil }
        return try await withThrowingTaskGroup(of: T?.self) { group in
            group.addTask { @MainActor in
                try await operation()
            }
            group.addTask {
                try await Task.sleep(for: remaining)
                return nil
            }
            let first = try await group.next() ?? nil
            group.cancelAll()
            return first
        }
    }
}

/// Runs one silent OIDC redirect to `<instance>/auth/login?next=/api/csrf-token` on the
/// account's `WKWebsiteDataStore` so the instance sets `__Host-vibe_remote_session` without
/// ever loading the Workbench HTML/JS.
@MainActor
private final class SilentOIDCBootstrap: NSObject, WKNavigationDelegate {
    private let instanceOrigin: WebOrigin
    private let controlPlaneOrigin: WebOrigin?
    private var webView: WKWebView?
    private var continuation: CheckedContinuation<Bool, Never>?
    private var timeoutTask: Task<Void, Never>?

    init(
        instanceOrigin: WebOrigin,
        controlPlaneOrigin: WebOrigin?,
        websiteDataStore: WKWebsiteDataStore
    ) {
        self.instanceOrigin = instanceOrigin
        self.controlPlaneOrigin = controlPlaneOrigin
        super.init()
        let config = WKWebViewConfiguration()
        config.websiteDataStore = websiteDataStore
        config.applicationNameForUserAgent = NativeShellMetadata().userAgentSuffix
        #if DEBUG
        DebugLockdownMode.apply(to: config)
        #endif
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        self.webView = view
    }

    var releaseBarrier: WebsiteDataStoreReleaseBarrier? {
        webView.map { WebsiteDataStoreReleaseBarrier(webViews: [$0]) }
    }

    func run(loginURL: URL, timeout: Duration) async -> Bool {
        guard let webView else { return false }
        return await withCheckedContinuation { continuation in
            self.continuation = continuation
            timeoutTask = Task { @MainActor [weak self] in
                try? await Task.sleep(for: timeout)
                self?.finish(false)
            }
            webView.load(URLRequest(
                url: loginURL,
                cachePolicy: .reloadIgnoringLocalCacheData,
                timeoutInterval: 10
            ))
        }
    }

    func close() {
        timeoutTask?.cancel()
        timeoutTask = nil
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView = nil
        finish(false)
    }

    private func finish(_ ok: Bool) {
        timeoutTask?.cancel()
        timeoutTask = nil
        guard let continuation else { return }
        self.continuation = nil
        continuation.resume(returning: ok)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url,
              let origin = WebOrigin(url: url, requiresHTTPS: false)
        else {
            decisionHandler(.cancel)
            finish(false)
            return
        }
        // Only allow the instance's auth/csrf endpoints and the control plane's OIDC authorize
        // endpoint; never follow into the Workbench `/` or third-party login pages.
        let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.path ?? ""
        if origin == instanceOrigin {
            let allowed = path == "/auth/login" || path == "/auth/callback" || path == "/api/csrf-token"
            decisionHandler(allowed ? .allow : .cancel)
            if !allowed {
                finish(false)
            }
            return
        }
        if let controlPlaneOrigin, origin == controlPlaneOrigin {
            let isSignInForm = path == "/login" || path == "/sign-in" || path.hasPrefix("/auth/")
            if isSignInForm {
                decisionHandler(.cancel)
                finish(false)
                return
            }
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
        finish(false)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard let url = webView.url,
              let origin = WebOrigin(url: url, requiresHTTPS: false),
              origin == self.instanceOrigin
        else {
            return
        }
        let path = URLComponents(url: url, resolvingAgainstBaseURL: false)?.path ?? ""
        if path == "/api/csrf-token" {
            finish(true)
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        finish(false)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        finish(false)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        finish(false)
    }
}
