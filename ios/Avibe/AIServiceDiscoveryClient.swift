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
        let remaining = ContinuousClock.now.duration(to: deadline)
        let remainingSeconds = Self.remainingSeconds(until: deadline)
        guard remaining > .milliseconds(100), remainingSeconds > 0.1 else { return .failed }

        let client = VoiceCaptureInstanceClient(target: target)
        // Strictly enforce the discovery deadline by closing the underlying
        // WebView client (which immediately cancels any pending load continuation
        // and stops navigation rather than waiting for WebKit's 10 s timeout).
        let deadlineTimer = Task { @MainActor in
            try? await Task.sleep(for: remaining)
            guard !Task.isCancelled else { return }
            client.close()
        }
        defer {
            deadlineTimer.cancel()
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }

        // Run all four read-only GETs concurrently; VoiceCaptureInstanceClient
        // coalesces `ensureReady` and session-cookie copy across overlapping calls.
        async let sourcesTask = try? client.request("GET", "/api/models/sources", deadline: remainingSeconds)
        async let agentsTask = try? client.request("GET", "/api/models/agents", deadline: remainingSeconds)
        async let asrTask = try? client.request("GET", "/api/asr/status", deadline: remainingSeconds)
        async let sessionTask = try? client.request("GET", "/api/session", deadline: remainingSeconds)

        let (sourcesResponse, agentsResponse, asrResponse, sessionResponse) = await (
            sourcesTask, agentsTask, asrTask, sessionTask
        )

        let sawSignInRequired = [sourcesResponse, agentsResponse, asrResponse, sessionResponse]
            .compactMap { $0 }
            .contains { $0.redirected || $0.status == 401 }

        let sourcesData = Self.jsonData(from: sourcesResponse)
        let agentsData = Self.jsonData(from: agentsResponse)
        let asrData = Self.jsonData(from: asrResponse)
        let sessionData = Self.jsonData(from: sessionResponse)

        if sourcesData == nil && agentsData == nil && asrData == nil {
            return sawSignInRequired ? .needsSession : .failed
        }
        let voice = AIServiceDiscoveryParser.parseVoiceObservation(
            asrStatusData: asrData,
            sessionData: sessionData
        )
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
        let remaining = ContinuousClock.now.duration(to: deadline)
        let remainingSeconds = Self.remainingSeconds(until: deadline)
        guard remaining > .milliseconds(100), remainingSeconds > 0.1 else { return false }
        let client = VoiceCaptureInstanceClient(target: target)
        let deadlineTimer = Task { @MainActor in
            try? await Task.sleep(for: remaining)
            guard !Task.isCancelled else { return }
            client.close()
        }
        defer {
            deadlineTimer.cancel()
            if let barrier = client.releaseBarrier {
                onReleaseBarrier(barrier)
            }
            client.close()
        }
        guard let response = try? await client.request(
            "PUT",
            "/api/asr/consent",
            json: ["choice": "granted"],
            deadline: remainingSeconds
        ) else {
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

        var existingDraft: String?
        var expectedUpdatedAt: String?
        if let draft = try? await client.request("GET", "/api/sessions/\(sessionID)/draft", deadline: timeout),
           (200..<300).contains(draft.status)
        {
            let parsed = Self.extractDraftState(from: draft.json)
            existingDraft = parsed.text
            expectedUpdatedAt = parsed.updatedAt
        }

        for attempt in 0..<2 {
            let merged = HealthDraftStaging.mergedDraft(existing: existingDraft, prompt: text)
            let payload: [String: Any] = [
                "text": merged,
                "expected_updated_at": expectedUpdatedAt ?? NSNull(),
            ]
            guard let put = try? await client.request(
                "PUT",
                "/api/sessions/\(sessionID)/draft",
                json: payload,
                deadline: timeout
            ) else {
                return false
            }
            if !put.redirected, (200..<300).contains(put.status) {
                return true
            }
            // Retry once on CAS draft_conflict using the server's latest draft revision
            // so newer user edits are never overwritten.
            if attempt == 0, put.status == 409,
               (put.json?["code"] as? String) == "draft_conflict"
            {
                let latest = Self.extractDraftState(from: put.json)
                existingDraft = latest.text
                expectedUpdatedAt = latest.updatedAt
                continue
            }
            return false
        }
        return false
    }

    static func extractDraftState(from body: [String: Any]?) -> (text: String?, updatedAt: String?) {
        guard let body else { return (nil, nil) }
        let draftObject = (body["draft"] as? [String: Any]) ?? body
        let text = draftObject["text"] as? String
        let updatedAt = draftObject["updated_at"] as? String
        return (text, updatedAt)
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
