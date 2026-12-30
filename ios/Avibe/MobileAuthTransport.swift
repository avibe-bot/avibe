import Foundation
import OSLog
import WebKit

enum MobileAuthTransportOperation: CaseIterable, Equatable {
    case requestOTP
    case verifyOTP
    case signInWithPassword
    case fetchSession
    case passkeyChallenge
    case verifySecondFactor
    case logout
    case pushManagement
    case providerStart
    case providerExchange
    /// Passkey sign-in with no email first: options, verify (then the session read), cancel.
    case primaryPasskey
}

enum MobileAuthTransportStage: String, CaseIterable, Equatable {
    case request
    case verify
    /// Supabase's password grant, `POST /auth/v1/token?grant_type=password`.
    case token
    case callback
    case session
    case challenge
    case secondFactor = "second_factor"
    case logout
    /// `POST /api/mobile/auth/start`.
    case start
    /// `POST /api/mobile/auth/exchange`.
    case exchange
    /// `POST /api/passkey-primary/options`.
    case passkeyOptions = "passkey_options"
    /// `POST /api/passkey-primary/verify`.
    case passkeyVerify = "passkey_verify"
}

struct MobileAuthTransportDeadlines: Equatable {
    let readinessMilliseconds: Int
    let requestMilliseconds: Int
    let logoutMilliseconds: Int

    static let standard = MobileAuthTransportDeadlines(
        readinessMilliseconds: 30_000,
        requestMilliseconds: 15_000,
        logoutMilliseconds: 5_000
    )

    static func testing(_ milliseconds: Int) -> MobileAuthTransportDeadlines {
        MobileAuthTransportDeadlines(
            readinessMilliseconds: milliseconds,
            requestMilliseconds: milliseconds,
            logoutMilliseconds: milliseconds
        )
    }
}

@MainActor
final class MobileAuthTransport: NSObject, MobileAuthTransporting {
    private enum LoadState {
        case idle
        case loading
        case ready
        case failed
    }

    /// Log-only markers for the hidden auth document and its JS calls. A line
    /// carries fixed text, the operation case name, milliseconds, and an error
    /// domain/code only: never a URL, header, cookie, token, argument, result,
    /// or `localizedDescription`.
    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "auth-transport")

    private let controlPlaneURL: URL
    let storeIdentifier: UUID
    private let deadlines: MobileAuthTransportDeadlines
    private var webView: WKWebView?
    private var loadStartedAt: ContinuousClock.Instant?
    private var loadState: LoadState = .idle
    private var loadContinuations: [CheckedContinuation<Void, Error>] = []
    private var loadDeadlineTask: Task<Void, Never>?

    init(
        controlPlaneURL: URL,
        websiteDataStore: WKWebsiteDataStore,
        storeIdentifier: UUID,
        deadlines: MobileAuthTransportDeadlines = .standard
    ) {
        self.controlPlaneURL = controlPlaneURL
        self.storeIdentifier = storeIdentifier
        self.deadlines = deadlines
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = websiteDataStore
        #if DEBUG
        DebugLockdownMode.apply(to: configuration)
        #endif
        let webView = WKWebView(frame: .zero, configuration: configuration)
        self.webView = webView
        super.init()
        // Not registered with `DirectWebViewRegistry`: this WebView only ever
        // holds avibe.bot (its navigation policy below refuses any other
        // origin), so it is never another document of an instance. Counted,
        // it refused every direct hand-over from its creation until its
        // first request, while it had no address to tell by.
        webView.navigationDelegate = self
    }

    func requestOTP(email: String) async throws -> Int {
        let response = try await evaluateJSON(
            Self.requestOTPScript,
            operation: .requestOTP,
            arguments: ["email": email]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .requestOTP, response: response)
        }
        return response.integer("retryAfter") ?? 0
    }

    func verifyOTP(
        email: String,
        code: String
    ) async throws -> MobileOTPVerificationDiscovery {
        let response = try await evaluateJSON(
            Self.verifyOTPScript,
            operation: .verifyOTP,
            arguments: [
                "email": email,
                "code": code,
            ]
        )
        guard response.boolean("ok") else {
            throw Self.signInError(for: .verifyOTP, response: response)
        }
        return MobileOTPVerificationDiscovery(
            discovery: try decodeSignInDiscovery(response, operation: .verifyOTP),
            accountCreated: response.boolean("accountCreated")
        )
    }

    func signInWithPassword(
        email: String,
        password: String
    ) async throws -> MobilePasswordSignInDiscovery {
        let response = try await evaluateJSON(
            Self.passwordSignInScript,
            operation: .signInWithPassword,
            arguments: [
                "email": email,
                "password": password,
            ]
        )
        guard response.boolean("ok") else {
            throw Self.signInError(for: .signInWithPassword, response: response)
        }
        return MobilePasswordSignInDiscovery(
            discovery: try decodeSignInDiscovery(response, operation: .signInWithPassword),
            weakPasswordReasons: Self.decodeWeakPasswordReasons(
                response["weakPassword"]
            )
        )
    }

    func fetchSession() async throws -> MobileSessionDiscovery? {
        let response = try await evaluateJSON(
            Self.fetchSessionScript,
            operation: .fetchSession,
            arguments: [:]
        )
        if response.integer("status") == 401 {
            return nil
        }
        guard response.boolean("ok") else {
            throw MobileAccountError.network
        }
        return try decodeDiscovery(response)
    }

    func passkeyChallenge() async throws -> MobilePasskeyChallenge {
        let response = try await evaluateJSON(
            Self.passkeyChallengeScript,
            operation: .passkeyChallenge,
            arguments: [:]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .passkeyChallenge, response: response)
        }
        guard
            let payload = response["challenge"] as? [String: Any],
            let token = payload["token"] as? String,
            !token.isEmpty,
            let options = payload["options"] as? [String: Any]
        else {
            throw MobileAccountError.network
        }
        return MobilePasskeyChallenge(
            request: try MobilePasskeyRequest(options: options),
            token: token
        )
    }

    func verifySecondFactor(
        _ proof: MobileSecondFactorProof
    ) async throws -> MobileSessionDiscovery {
        let response = try await evaluateJSON(
            Self.verifySecondFactorScript,
            operation: .verifySecondFactor,
            arguments: ["proof": proof.jsonObject]
        )
        guard response.boolean("ok") else {
            throw Self.signInError(for: .verifySecondFactor, response: response)
        }
        return try decodeSignInDiscovery(response, operation: .verifySecondFactor)
    }

    func signInMethods() async -> MobileSignInMethods? {
        guard
            let response = try? await evaluateJSON(
                Self.signInMethodsScript,
                operation: .fetchSession,
                arguments: [:]
            ),
            response.boolean("ok")
        else {
            return nil
        }
        // The server answered: a missing or malformed list means none.
        let names = response["providers"] as? [Any] ?? []
        // Known names, once each, in the App's own order.
        let advertised = Set(names.compactMap { ($0 as? String).flatMap(MobileSignInProvider.init(rawValue:)) })
        return MobileSignInMethods(
            providers: MobileSignInProvider.allCases.filter(advertised.contains),
            passkey: response.boolean("passkey")
        )
    }

    func providerStart(
        provider: MobileSignInProvider,
        challenge: String,
        state: String
    ) async throws -> MobileProviderStart {
        let response = try await evaluateJSON(
            Self.providerStartScript,
            operation: .providerStart,
            arguments: [
                "provider": provider.rawValue,
                "codeChallenge": challenge,
                "state": state,
            ]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .providerStart, response: response)
        }
        guard
            let transactionID = response.string("transactionID"),
            MobileProviderRoute.isCanonicalToken(transactionID)
        else {
            throw MobileAccountError.network
        }
        switch provider {
        case .google, .github:
            guard
                response["nonce"] == nil || response["nonce"] is NSNull,
                let rawBrowserURL = response.string("browserURL"),
                let browserURL = URL(string: rawBrowserURL)
            else {
                throw MobileAccountError.network
            }
            return .browser(transactionID: transactionID, url: browserURL)
        case .apple:
            guard
                response["browserURL"] == nil || response["browserURL"] is NSNull,
                let nonce = response.string("nonce"),
                MobileProviderRoute.isCanonicalToken(nonce)
            else {
                throw MobileAccountError.network
            }
            return .apple(transactionID: transactionID, nonce: nonce)
        }
    }

    func providerExchange(
        transactionID: String,
        code: String,
        verifier: String
    ) async throws -> MobileProviderExchange {
        let response = try await evaluateJSON(
            Self.providerExchangeScript,
            operation: .providerExchange,
            arguments: [
                "path": "/api/mobile/auth/exchange",
                "payload": [
                    "transaction_id": transactionID,
                    "code": code,
                    "code_verifier": verifier,
                ],
            ]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .providerExchange, response: response)
        }
        return MobileProviderExchange(
            discovery: try decodeDiscovery(response),
            accountCreated: response.boolean("accountCreated")
        )
    }

    func appleExchange(
        transactionID: String,
        identityToken: String,
        authorizationCode: String,
        verifier: String
    ) async throws -> MobileProviderExchange {
        let response = try await evaluateJSON(
            Self.providerExchangeScript,
            operation: .providerExchange,
            arguments: [
                "path": "/api/mobile/auth/apple",
                "payload": [
                    "transaction_id": transactionID,
                    "identity_token": identityToken,
                    "authorization_code": authorizationCode,
                    "code_verifier": verifier,
                ],
            ]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .providerExchange, response: response)
        }
        return MobileProviderExchange(
            discovery: try decodeDiscovery(response),
            accountCreated: response.boolean("accountCreated")
        )
    }

    func primaryPasskeyStart() async throws -> MobilePrimaryPasskeyStart {
        let response = try await evaluateJSON(
            Self.primaryPasskeyOptionsScript,
            operation: .primaryPasskey,
            arguments: [:]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .primaryPasskey, response: response)
        }
        guard
            let flow = response.string("flow"),
            !flow.isEmpty,
            flow.utf8.count <= 256,
            var options = response["options"] as? [String: Any]
        else {
            throw MobileAccountError.network
        }
        // Discoverable: the person picks the account in the system sheet.
        options.removeValue(forKey: "allowCredentials")
        return MobilePrimaryPasskeyStart(
            flow: flow,
            request: try MobilePasskeyRequest(options: options)
        )
    }

    func primaryPasskeyVerify(
        flow: String,
        response assertion: [String: Any]
    ) async throws {
        let response = try await evaluateJSON(
            Self.primaryPasskeyVerifyScript,
            operation: .primaryPasskey,
            arguments: [
                "flow": flow,
                "assertion": assertion,
            ]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .primaryPasskey, response: response)
        }
    }

    func primaryPasskeyCancel(flow: String) async {
        _ = try? await evaluateJSON(
            Self.primaryPasskeyCancelScript,
            operation: .primaryPasskey,
            arguments: ["flow": flow]
        )
    }

    func logout() async throws {
        let response = try await evaluateJSON(
            Self.logoutScript,
            operation: .logout,
            arguments: [:]
        )
        guard response.boolean("ok") else {
            throw Self.mappedError(for: .logout, response: response)
        }
    }

    func pushManagementRequest(
        _ request: PushManagementRequest
    ) async throws -> PushManagementResponse {
        let response = try await evaluateJSON(
            Self.pushManagementScript,
            operation: .pushManagement,
            arguments: [
                "method": request.method,
                "path": request.path,
                "headers": request.headers,
                "body": request.body.map { String(decoding: $0, as: UTF8.self) } ?? NSNull(),
            ]
        )
        guard
            let statusCode = response.integer("status"),
            let rawBody = response["body"] as? String
        else {
            throw MobileAccountError.network
        }
        let body: [String: Any]
        if rawBody.isEmpty {
            body = [:]
        } else {
            guard
                let data = rawBody.data(using: .utf8),
                let object = try? JSONSerialization.jsonObject(with: data),
                let dictionary = object as? [String: Any]
            else {
                throw MobileAccountError.network
            }
            body = dictionary
        }
        return PushManagementResponse(statusCode: statusCode, body: body)
    }

    func cancelAll() async {
        _ = try? await webView?.callAsyncJavaScript(
            """
            (() => {
              const controllers = window.__avibeMobileControllers;
              if (!controllers) return;
              for (const controller of controllers) controller.abort();
              controllers.clear();
            })()
            """,
            arguments: [:],
            in: nil,
            contentWorld: .defaultClient
        )
    }

    func invalidate() -> WebsiteDataStoreReleaseBarrier? {
        loadDeadlineTask?.cancel()
        loadDeadlineTask = nil
        let releaseBarrier = webView.map {
            WebsiteDataStoreReleaseBarrier(webViews: [$0])
        }
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView = nil
        loadContinuations.forEach {
            $0.resume(throwing: MobileAccountError.network)
        }
        loadContinuations.removeAll()
        loadState = .failed
        return releaseBarrier
    }

    private func ensureReady() async throws {
        switch loadState {
        case .ready:
            return
        case .failed:
            loadState = .idle
        case .idle, .loading:
            break
        }

        try await withCheckedThrowingContinuation { continuation in
            loadContinuations.append(continuation)
            guard loadState == .idle else {
                return
            }
            loadState = .loading
            guard let webView else {
                loadState = .failed
                loadContinuations.removeAll()
                continuation.resume(throwing: MobileAccountError.network)
                return
            }
            let configURL = controlPlaneURL.appending(path: "api/config/auth")
            loadStartedAt = ContinuousClock.now
            Self.logger.info(
                "auth document load started, budget \(self.deadlines.readinessMilliseconds, privacy: .public) ms"
            )
            webView.load(
                URLRequest(
                    url: configURL,
                    cachePolicy: .reloadIgnoringLocalCacheData
                )
            )
            startReadinessDeadline()
        }
    }

    private func evaluateJSON(
        _ body: String,
        operation: MobileAuthTransportOperation,
        arguments: [String: Any]
    ) async throws -> [String: Any] {
        // The App's own request, on the account's store: in the background
        // its routes have no fail-over until it says so, and it says when
        // it has ended (`DirectAppRequests`; avibe.bot is sent to an
        // instance's route when it is that instance's parent domain).
        let ended = DirectAppRequests.begin?(webView?.configuration.websiteDataStore.identifier)
        defer { ended?() }
        do {
            try await ensureReady()
            guard
                let webView,
                let currentURL = webView.url,
                Self.sameOrigin(currentURL, controlPlaneURL)
            else {
                throw MobileAccountError.network
            }
            var boundedArguments = arguments
            boundedArguments["deadlineMilliseconds"] = deadlineMilliseconds(
                for: operation
            )
            let callName = String(describing: operation)
            let callStartedAt = ContinuousClock.now
            Self.logger.info("auth call started: \(callName, privacy: .public)")
            let result: Any?
            do {
                result = try await webView.callAsyncJavaScript(
                    body,
                    arguments: boundedArguments,
                    in: nil,
                    contentWorld: .defaultClient
                )
            } catch {
                let elapsed = Self.elapsedMilliseconds(since: callStartedAt)
                let failure = Self.errorSummary(error)
                Self.logger.info(
                    "auth call ended: \(callName, privacy: .public) error \(failure, privacy: .public) after \(elapsed, privacy: .public) ms"
                )
                throw error
            }
            let elapsed = Self.elapsedMilliseconds(since: callStartedAt)
            Self.logger.info(
                "auth call ended: \(callName, privacy: .public) ok after \(elapsed, privacy: .public) ms"
            )
            guard
                let string = result as? String,
                let data = string.data(using: .utf8),
                let object = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            else {
                throw MobileAccountError.network
            }
            return object
        } catch let error as MobileAccountError {
            throw error
        } catch {
            throw MobileAccountError.network
        }
    }

    private func deadlineMilliseconds(
        for operation: MobileAuthTransportOperation
    ) -> Int {
        switch operation {
        case .logout:
            return deadlines.logoutMilliseconds
        case .requestOTP,
             .verifyOTP,
             .signInWithPassword,
             .fetchSession,
             .passkeyChallenge,
             .verifySecondFactor,
             .providerStart,
             .providerExchange,
             .primaryPasskey:
            return deadlines.requestMilliseconds
        case .pushManagement:
            return deadlines.requestMilliseconds
        }
    }

    private func startReadinessDeadline() {
        loadDeadlineTask?.cancel()
        let milliseconds = deadlines.readinessMilliseconds
        loadDeadlineTask = Task { @MainActor [weak self] in
            try? await Task.sleep(
                nanoseconds: UInt64(max(1, milliseconds)) * 1_000_000
            )
            guard !Task.isCancelled, let self, self.loadState == .loading else {
                return
            }
            Self.logger.info("auth document readiness deadline fired")
            self.webView?.stopLoading()
            self.finishLoading(with: .failure(MobileAccountError.network))
        }
    }

    private static func elapsedMilliseconds(since start: ContinuousClock.Instant) -> Int {
        let components = start.duration(to: .now).components
        return Int(components.seconds) * 1_000 + Int(components.attoseconds / 1_000_000_000_000_000)
    }

    /// An error's domain and code, the only parts of it that are logged.
    private static func errorSummary(_ error: Error) -> String {
        let nsError = error as NSError
        return "\(nsError.domain)/\(nsError.code)"
    }

    private func decodeDiscovery(
        _ response: [String: Any]
    ) throws -> MobileSessionDiscovery {
        if let requirement = response["twoFactor"] as? [String: Any] {
            return .secondFactorRequired(
                try Self.decodeSecondFactorRequirement(requirement)
            )
        }
        guard let payload = response["session"] as? [String: Any] else {
            throw MobileAccountError.network
        }
        return .signedIn(try decodeSnapshot(payload))
    }

    /// Reads `403 {"error":"two_factor_required", ...}`. Method kinds this
    /// app does not know are skipped rather than failing the sign-in.
    static func decodeSecondFactorRequirement(
        _ object: [String: Any]
    ) throws -> MobileSecondFactorRequirement {
        guard
            object.string("error") == "two_factor_required",
            let rawGate = object.string("gate"),
            let gate = MobileSecondFactorGate(rawValue: rawGate)
        else {
            throw MobileAccountError.network
        }
        var methods: [MobileSecondFactorMethod] = []
        for case let rawMethod as String in object["methods"] as? [Any] ?? [] {
            if
                let method = MobileSecondFactorMethod(rawValue: rawMethod),
                !methods.contains(method)
            {
                methods.append(method)
            }
        }
        let email = object.string("email")?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return MobileSecondFactorRequirement(
            email: email?.isEmpty == false ? email : nil,
            gate: gate,
            methods: methods
        )
    }

    /// Reads Supabase's `weak_password` as the script passed it on: `nil` when
    /// absent; reasons this app does not know are skipped.
    static func decodeWeakPasswordReasons(
        _ value: Any?
    ) -> [MobileWeakPasswordReason]? {
        guard let object = value as? [String: Any] else {
            return nil
        }
        var reasons: [MobileWeakPasswordReason] = []
        for case let rawReason as String in object["reasons"] as? [Any] ?? [] {
            if
                let reason = MobileWeakPasswordReason(rawValue: rawReason),
                !reasons.contains(reason)
            {
                reasons.append(reason)
            }
        }
        return reasons
    }

    private func decodeSnapshot(
        _ object: [String: Any]
    ) throws -> MobileSessionSnapshot {
        let data = try JSONSerialization.data(withJSONObject: object)
        do {
            return try JSONDecoder().decode(MobileSessionSnapshot.self, from: data)
        } catch {
            throw MobileAccountError.network
        }
    }

    private func decodeSignInDiscovery(
        _ response: [String: Any], operation: MobileAuthTransportOperation
    ) throws -> MobileSessionDiscovery {
        do {
            return try decodeDiscovery(response)
        } catch {
            throw Self.signInError(for: operation, response: response, error: .network)
        }
    }

    private static func signInError(
        for operation: MobileAuthTransportOperation,
        response: [String: Any],
        error: MobileAccountError? = nil
    ) -> MobileAccountError {
        let mapped = error ?? mappedError(for: operation, response: response)
        let accepted = response.string("stage") == MobileAuthTransportStage.session.rawValue
        let created = response.boolean("accountCreated")
        let weakPassword = decodeWeakPasswordReasons(response["weakPassword"])
        guard accepted || created || weakPassword != nil else { return mapped }
        return MobileAccountError(
            code: mapped.code, message: mapped.message, retryAfterSeconds: mapped.retryAfterSeconds,
            signInEvidence: MobileSignInEvidence(accepted: accepted, accountCreated: created, weakPasswordReasons: weakPassword)
        )
    }

    static func mappedError(
        for operation: MobileAuthTransportOperation,
        response: [String: Any]
    ) -> MobileAccountError {
        let status = response.integer("status")
        let retryAfter = response.integer("retryAfter")
        let stage = response.string("stage")
        let failure = response.string("failure")

        if failure != nil || status == nil || status == 0 {
            return .network
        }

        if
            status == 429,
            operation == .requestOTP
                || operation == .verifyOTP && stage == MobileAuthTransportStage.verify.rawValue
                || operation == .signInWithPassword
                    && stage == MobileAuthTransportStage.token.rawValue
                || operation == .verifySecondFactor
                    && stage == MobileAuthTransportStage.secondFactor.rawValue
                || operation == .providerStart
                    && stage == MobileAuthTransportStage.start.rawValue
                || operation == .providerExchange
                    && stage == MobileAuthTransportStage.exchange.rawValue
                || operation == .primaryPasskey
                    && (stage == MobileAuthTransportStage.passkeyOptions.rawValue
                        || stage == MobileAuthTransportStage.passkeyVerify.rawValue)
        {
            return MobileAccountError(
                code: "rate_limited",
                message: response.string("message") ?? "Please wait before trying again.",
                retryAfterSeconds: retryAfter
            )
        }

        switch operation {
        case .requestOTP:
            guard let status, (400..<500).contains(status) else {
                return .network
            }
            return MobileAccountError(
                code: response.string("code") ?? "otp_rejected",
                message: response.string("message")
                    ?? "The verification email could not be sent.",
                retryAfterSeconds: retryAfter
            )
        case .verifyOTP:
            guard
                stage == MobileAuthTransportStage.verify.rawValue,
                let status,
                (400..<500).contains(status)
            else {
                return .network
            }
            return MobileAccountError(
                code: "invalid_or_expired",
                message: response.string("message")
                    ?? "The verification code is invalid or expired.",
                retryAfterSeconds: retryAfter
            )
        case .signInWithPassword:
            // Fixed messages only: nothing from this exchange is echoed.
            if status == 401, stage == MobileAuthTransportStage.session.rawValue {
                return .signedOut
            }
            guard
                stage == MobileAuthTransportStage.token.rawValue,
                let status,
                (400..<500).contains(status)
            else {
                return .network
            }
            if
                status == 400,
                response.string("code") == MobileAccountError.emailNotConfirmed.code
            {
                return .emailNotConfirmed
            }
            return .invalidCredentials
        case .passkeyChallenge:
            guard stage == MobileAuthTransportStage.challenge.rawValue else {
                return .network
            }
            switch status {
            case 401:
                return .signedOut
            case 404:
                return .passkeyUnavailable
            default:
                return .network
            }
        case .verifySecondFactor:
            if
                status == 401,
                stage == MobileAuthTransportStage.secondFactor.rawValue
                    || stage == MobileAuthTransportStage.session.rawValue
            {
                return .signedOut
            }
            guard
                stage == MobileAuthTransportStage.secondFactor.rawValue,
                status == 400
            else {
                return .network
            }
            return .secondFactorInvalid
        case .providerStart:
            // Only the agreed answers mean anything; the rest is `network`.
            if
                status == 404,
                stage == MobileAuthTransportStage.start.rawValue,
                response.string("code") == MobileAccountError.providerUnavailable.code
            {
                return .providerUnavailable
            }
            return .network
        case .providerExchange:
            if status == 401, stage == MobileAuthTransportStage.session.rawValue {
                return .invalidOrExpired
            }
            guard stage == MobileAuthTransportStage.exchange.rawValue else {
                return .network
            }
            switch (status, response.string("code")) {
            case (400, MobileAccountError.invalidOrExpired.code):
                return .invalidOrExpired
            case (403, MobileAccountError.providerEmailUnverified.code):
                return .providerEmailUnverified
            default:
                return .network
            }
        case .primaryPasskey:
            // avibe.bot's primary passkey answers (`lib/passkey-primary/http.ts`); the rest is
            // `network`.
            guard
                stage == MobileAuthTransportStage.passkeyOptions.rawValue
                    || stage == MobileAuthTransportStage.passkeyVerify.rawValue
            else {
                return .network
            }
            switch (status, response.string("code")) {
            case (503, _):
                // Off. A 403 is the HTTP boundary refusing the request, not an audience answer
                // (that one is verify's `verification_failed`): it stays `network`.
                return .providerUnavailable
            case (400, "verification_failed"):
                return .passkeyRejected
            case (409, "flow_cancelled"), (410, "flow_expired"):
                return .passkeyCancelled
            default:
                return .network
            }
        case .fetchSession, .logout, .pushManagement:
            return .network
        }
    }
}

extension MobileAuthTransport: WKNavigationDelegate {
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard
            let url = navigationAction.request.url,
            Self.sameOrigin(url, controlPlaneURL)
        else {
            decisionHandler(.cancel)
            finishLoading(with: .failure(MobileAccountError.network))
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        guard
            let url = navigationResponse.response.url,
            Self.sameOrigin(url, controlPlaneURL)
        else {
            decisionHandler(.cancel)
            finishLoading(with: .failure(MobileAccountError.network))
            return
        }
        decisionHandler(.allow)
    }

    func webView(
        _ webView: WKWebView,
        didFinish navigation: WKNavigation?
    ) {
        guard
            let url = webView.url,
            Self.sameOrigin(url, controlPlaneURL)
        else {
            finishLoading(with: .failure(MobileAccountError.network))
            return
        }
        finishLoading(with: .success(()))
    }

    func webView(
        _ webView: WKWebView,
        didFail navigation: WKNavigation?,
        withError error: Error
    ) {
        finishLoading(with: .failure(error))
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation?,
        withError error: Error
    ) {
        finishLoading(with: .failure(error))
    }

    private func finishLoading(with result: Result<Void, Error>) {
        guard loadState == .loading else {
            return
        }
        loadDeadlineTask?.cancel()
        loadDeadlineTask = nil
        let elapsed = loadStartedAt.map(Self.elapsedMilliseconds(since:)) ?? 0
        loadStartedAt = nil
        switch result {
        case .success:
            loadState = .ready
            Self.logger.info("auth document ready after \(elapsed, privacy: .public) ms")
            loadContinuations.forEach { $0.resume() }
        case .failure(let error):
            loadState = .failed
            let failure = Self.errorSummary(error)
            Self.logger.info(
                "auth document failed: \(failure, privacy: .public) after \(elapsed, privacy: .public) ms"
            )
            loadContinuations.forEach { $0.resume(throwing: error) }
        }
        loadContinuations.removeAll()
    }

    private static func sameOrigin(_ lhs: URL, _ rhs: URL) -> Bool {
        guard
            let lhsComponents = URLComponents(
                url: lhs,
                resolvingAgainstBaseURL: false
            ),
            let rhsComponents = URLComponents(
                url: rhs,
                resolvingAgainstBaseURL: false
            )
        else {
            return false
        }
        return lhsComponents.scheme?.lowercased() == rhsComponents.scheme?.lowercased()
            && lhsComponents.host?.lowercased() == rhsComponents.host?.lowercased()
            && effectivePort(lhsComponents) == effectivePort(rhsComponents)
    }

    private static func effectivePort(_ components: URLComponents) -> Int? {
        if let port = components.port {
            return port
        }
        switch components.scheme?.lowercased() {
        case "http":
            return 80
        case "https":
            return 443
        default:
            return nil
        }
    }

    private static func boundedScript(
        initialStage: MobileAuthTransportStage,
        body: String
    ) -> String {
        """
        const controllers = window.__avibeMobileControllers ??= new Set();
        const controller = new AbortController();
        controllers.add(controller);
        const timeoutMilliseconds = Math.max(1, Number(deadlineMilliseconds) || 1);
        let timedOut = false;
        let stage = "\(initialStage.rawValue)";
        let signInEvidence = {};
        const timeout = window.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMilliseconds);
        const boundedFetch = (input, init = {}) => fetch(input, {
          ...init,
          signal: controller.signal,
          redirect: "error"
        });
        const failed = (
          failure,
          status = 0,
          message = null,
          code = null,
          retryAfter = null
        ) => JSON.stringify({
          ok: false,
          stage,
          status,
          failure,
          code,
          retryAfter,
          message,
          ...signInEvidence
        });
        try {
        \(body)
        } catch (error) {
          return failed(
            timedOut
              ? "timeout"
              : error?.name === "AbortError"
                ? "abort"
                : "exception",
            0,
            timedOut ? "Request timed out." : "Network unavailable."
          );
        } finally {
          window.clearTimeout(timeout);
          controllers.delete(controller);
        }
        """
    }

    private static let requestOTPScript = boundedScript(
        initialStage: .request,
        body: """
          let config;
          try {
            config = JSON.parse(document.body.textContent || "{}");
          } catch {
            return failed("invalid_response", 0, "Authentication configuration is invalid.");
          }
          if (!config.supabase_url || !config.supabase_anon_key) {
            return failed("configuration", 503, "Authentication is unavailable.");
          }
          const endpoint = new URL("/auth/v1/otp", config.supabase_url);
          // The Supabase email templates send the app a code-only email for
          // exactly this redirect (https://avibe.bot/auth/callback?source=ios-app):
          // a sign-in link opened in Safari would consume the code the app awaits.
          endpoint.searchParams.set(
            "redirect_to",
            new URL("/auth/callback?source=ios-app", window.location.origin).toString()
          );
          const response = await boundedFetch(endpoint, {
            method: "POST",
            credentials: "omit",
            headers: {
              "apikey": config.supabase_anon_key,
              "Authorization": `Bearer ${config.supabase_anon_key}`,
              "Content-Type": "application/json"
            },
            body: JSON.stringify({email, create_user: true})
          });
          let payload;
          try {
            payload = await response.json();
          } catch {
            return failed(
              "invalid_response",
              response.status,
              "Authentication returned an invalid response."
            );
          }
          return JSON.stringify({
            ok: response.ok,
            stage,
            status: response.status,
            code: payload.code || payload.error_code || payload.error || null,
            retryAfter: Number(response.headers.get("retry-after")) || null,
            message: payload.message || payload.msg || payload.error_description || null
          });
        """
    )

    private static let verifyOTPScript = boundedScript(
        initialStage: .verify,
        body: """
          let config;
          try {
            config = JSON.parse(document.body.textContent || "{}");
          } catch {
            return failed("invalid_response", 0, "Authentication configuration is invalid.");
          }
          if (!config.supabase_url || !config.supabase_anon_key) {
            return failed("configuration", 503, "Authentication is unavailable.");
          }
          const verifyResponse = await boundedFetch(new URL("/auth/v1/verify", config.supabase_url), {
            method: "POST",
            credentials: "omit",
            headers: {
              "apikey": config.supabase_anon_key,
              "Authorization": `Bearer ${config.supabase_anon_key}`,
              "Content-Type": "application/json"
            },
            body: JSON.stringify({email, token: code, type: "email"})
          });
          let verified;
          try {
            verified = await verifyResponse.json();
          } catch {
            return failed(
              "invalid_response",
              verifyResponse.status,
              "Verification returned an invalid response."
            );
          }
          if (!verifyResponse.ok) {
            return JSON.stringify({
              ok: false,
              stage,
              status: verifyResponse.status,
              code: verified.code || verified.error_code || verified.error || null,
              retryAfter: Number(verifyResponse.headers.get("retry-after")) || null,
              message: verified.message || verified.msg || verified.error_description || null
            });
          }
          if (!verified.access_token || !verified.refresh_token) {
            return failed(
              "invalid_response",
              verifyResponse.status,
              "Verification did not return a session."
            );
          }
          // Supabase stamps `created_at` when `/auth/v1/otp` creates the unconfirmed
          // user, then stamps `email_confirmed_at` and `last_sign_in_at` together on
          // the first `/auth/v1/verify`. Anchoring on `email_confirmed_at` (falling
          // back to `created_at` only when absent) keeps the check independent of
          // email-delivery and code-entry latency.
          const rawAnchor = verified.user?.email_confirmed_at ?? verified.user?.created_at;
          const anchorAt = typeof rawAnchor === "string"
            ? Date.parse(rawAnchor)
            : NaN;
          const lastSignInAt = typeof verified.user?.last_sign_in_at === "string"
            ? Date.parse(verified.user.last_sign_in_at)
            : NaN;
          const signInDeltaMs = lastSignInAt - anchorAt;
          const accountCreated = Number.isFinite(anchorAt)
            && Number.isFinite(lastSignInAt)
            && signInDeltaMs >= -5000
            && signInDeltaMs <= 60000;
          signInEvidence = {accountCreated};

        \(callbackBody(tokens: "verified"))

          const discover = async () => {
        \(sessionDiscoveryBody)
          };
          return JSON.stringify({...JSON.parse(await discover()), ...signInEvidence});
        """
    )

    // Supabase's password grant, modeled on the OTP verify script. The
    // password is a script argument sent only in the grant's body; the result
    // carries neither it nor any provider message, and no stage logs.
    private static let passwordSignInScript = boundedScript(
        initialStage: .token,
        body: """
          let config;
          try {
            config = JSON.parse(document.body.textContent || "{}");
          } catch {
            return failed("invalid_response", 0, "Authentication configuration is invalid.");
          }
          if (!config.supabase_url || !config.supabase_anon_key) {
            return failed("configuration", 503, "Authentication is unavailable.");
          }
          const tokenEndpoint = new URL("/auth/v1/token", config.supabase_url);
          tokenEndpoint.searchParams.set("grant_type", "password");
          const tokenResponse = await boundedFetch(tokenEndpoint, {
            method: "POST",
            credentials: "omit",
            headers: {
              "apikey": config.supabase_anon_key,
              "Authorization": `Bearer ${config.supabase_anon_key}`,
              "Content-Type": "application/json"
            },
            body: JSON.stringify({email, password})
          });
          const granted = await tokenResponse.json().catch(() => null);
          if (!tokenResponse.ok) {
            // Supabase names the error `code` (API version 2024-01-01) or
            // `error_code` beside a numeric `code` (older responses).
            const errorCode = [granted?.error_code, granted?.code, granted?.error]
              .find((value) => typeof value === "string") ?? null;
            return JSON.stringify({
              ok: false,
              stage,
              status: tokenResponse.status,
              code: errorCode,
              retryAfter: Number(tokenResponse.headers.get("retry-after")) || null
            });
          }
          if (!granted?.access_token || !granted?.refresh_token) {
            return failed(
              "invalid_response",
              tokenResponse.status,
              "Sign-in did not return a session."
            );
          }
          const weakPassword = granted.weak_password && typeof granted.weak_password === "object"
            ? {
                reasons: Array.isArray(granted.weak_password.reasons)
                  ? granted.weak_password.reasons.filter((reason) => typeof reason === "string")
                  : []
              }
            : null;
          signInEvidence = {weakPassword};

        \(callbackBody(tokens: "granted"))

          const discover = async () => {
        \(sessionDiscoveryBody)
          };
          return JSON.stringify({...JSON.parse(await discover()), ...signInEvidence});
        """
    )

    // Posts a Supabase session's access/refresh pair to the control plane's
    // `/auth/callback`, which issues the account cookies. `tokens` names the
    // script variable holding the provider's session answer.
    private static func callbackBody(tokens: String) -> String {
        """
          stage = "callback";
          const callbackResponse = await boundedFetch(new URL("/auth/callback", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({
              access_token: \(tokens).access_token,
              refresh_token: \(tokens).refresh_token
            })
          });
          if (!callbackResponse.ok) {
            let callbackPayload;
            try {
              callbackPayload = await callbackResponse.json();
            } catch {
              return failed(
                "invalid_response",
                callbackResponse.status,
                "Session callback returned an invalid response."
              );
            }
            return JSON.stringify({
              ok: false,
              stage,
              status: callbackResponse.status,
              code: callbackPayload.code || callbackPayload.error || null,
              message: callbackPayload.message || callbackPayload.error || "Session callback failed.",
              ...signInEvidence
            });
          }
        """
    }

    // Reads the account session. `401` is signed out; `403
    // two_factor_required` is a signed-in session that still owes the second
    // factor, reported as `twoFactor` with an `ok` result.
    private static let sessionDiscoveryBody = """
          stage = "session";
          const sessionResponse = await boundedFetch(new URL("/api/mobile/session", window.location.origin), {
            credentials: "same-origin",
            cache: "no-store"
          });
          if (sessionResponse.status === 401) {
            return JSON.stringify({ok: false, stage, status: 401});
          }
          let session;
          try {
            session = await sessionResponse.json();
          } catch {
            return failed(
              "invalid_response",
              sessionResponse.status,
              "Session discovery returned an invalid response."
            );
          }
          if (sessionResponse.status === 403 && session?.error === "two_factor_required") {
            return JSON.stringify({ok: true, stage, status: 403, twoFactor: session});
          }
          return JSON.stringify({
            ok: sessionResponse.ok,
            stage,
            status: sessionResponse.status,
            session
          });
        """

    private static let fetchSessionScript = boundedScript(
        initialStage: .session,
        body: sessionDiscoveryBody
    )

    private static let passkeyChallengeScript = boundedScript(
        initialStage: .challenge,
        body: """
          const response = await boundedFetch(new URL("/api/two-factor/passkey-challenge", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json"},
            body: "{}"
          });
          const payload = await response.json().catch(() => null);
          if (!response.ok) {
            return JSON.stringify({
              ok: false,
              stage,
              status: response.status,
              code: payload?.error || null
            });
          }
          if (!payload) {
            return failed(
              "invalid_response",
              response.status,
              "Passkey options returned an invalid response."
            );
          }
          return JSON.stringify({ok: true, stage, status: response.status, challenge: payload});
        """
    )

    private static let verifySecondFactorScript = boundedScript(
        initialStage: .secondFactor,
        body: """
          const verifyResponse = await boundedFetch(new URL("/api/two-factor/verify", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify(proof)
          });
          const verified = await verifyResponse.json().catch(() => null);
          if (!verifyResponse.ok) {
            return JSON.stringify({
              ok: false,
              stage,
              status: verifyResponse.status,
              code: verified?.error || null,
              retryAfter: Number(verifyResponse.headers.get("retry-after")) || null
            });
          }
          if (verified?.ok !== true) {
            return failed(
              "invalid_response",
              verifyResponse.status,
              "Verification returned an invalid response."
            );
          }
        \(sessionDiscoveryBody)
        """
    )

    // Reads which providers the mobile broker accepts now (`mobile_providers` in the auth
    // config) and passkey sign-in's switch, fresh each time, so a way in appears as soon as
    // avibe.bot enables it.
    private static let signInMethodsScript = boundedScript(
        initialStage: .session,
        body: """
          const response = await boundedFetch(new URL("/api/config/auth", window.location.origin), {
            credentials: "omit",
            cache: "no-store"
          });
          const config = await response.json().catch(() => null);
          const providers = Array.isArray(config?.mobile_providers)
            ? config.mobile_providers.filter((name) => typeof name === "string")
            : [];
          const passkey = config?.passkey_login_enabled === true;
          return JSON.stringify({ok: response.ok, stage, status: response.status, providers, passkey});
        """
    )

    // The provider sign-in's start (contract: `_tmp/ios-login/contract-backend.md`). The App
    // checks the browser address natively; the script only relays what the backend answered.
    private static let providerStartScript = boundedScript(
        initialStage: .start,
        body: """
          const response = await boundedFetch(new URL("/api/mobile/auth/start", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({provider, code_challenge: codeChallenge, state})
          });
          const payload = await response.json().catch(() => null);
          if (!response.ok) {
            return JSON.stringify({
              ok: false,
              stage,
              status: response.status,
              code: typeof payload?.error === "string" ? payload.error : null,
              retryAfter: Number(response.headers.get("retry-after")) || null
            });
          }
          if (response.status !== 200 || typeof payload?.transaction_id !== "string") {
            return failed("invalid_response", response.status, "Sign-in start returned an invalid response.");
          }
          return JSON.stringify({
            ok: true,
            stage,
            status: response.status,
            transactionID: payload.transaction_id,
            browserURL: typeof payload.browser_url === "string" ? payload.browser_url : null,
            nonce: typeof payload.nonce === "string" ? payload.nonce : null
          });
        """
    )

    // Redeems the Google/GitHub one-time code (`/api/mobile/auth/exchange`) or Apple's token and
    // code (`/api/mobile/auth/apple`) into this store's cookies (204), then reads the session as
    // the other sign-ins do. `path` is one of those two fixed routes, set natively. `Avibe-Account-Created: 1` is the backend's attestation that this
    // exchange created the account; it is relayed as one bit and decides nothing.
    private static let providerExchangeScript = boundedScript(
        initialStage: .exchange,
        body: """
          const exchangeResponse = await boundedFetch(new URL(path, window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify(payload)
          });
          if (exchangeResponse.status !== 204) {
            const answer = await exchangeResponse.json().catch(() => null);
            return JSON.stringify({
              ok: false,
              stage,
              status: exchangeResponse.status,
              code: typeof answer?.error === "string" ? answer.error : null,
              retryAfter: Number(exchangeResponse.headers.get("retry-after")) || null
            });
          }
          const accountCreated = exchangeResponse.headers.get("avibe-account-created") === "1";
          const discover = async () => {
        \(sessionDiscoveryBody)
          };
          const discovered = JSON.parse(await discover());
          if (discovered.ok) discovered.accountCreated = accountCreated;
          return JSON.stringify(discovered);
        """
    )

    /// The context avibe.bot's primary passkey flow binds: none of the web's continuation, next
    /// page or language.
    private static let primaryPasskeyContext = "{continuation: null, next: null, lang: null}"

    // Passkey sign-in's start. `Accept` is exactly what the boundary requires; the binding
    // cookie stays in this store for verify.
    private static let primaryPasskeyOptionsScript = boundedScript(
        initialStage: .passkeyOptions,
        body: """
          const response = await boundedFetch(new URL("/api/passkey-primary/options", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json", "Accept": "application/json"},
            body: JSON.stringify({context: \(primaryPasskeyContext)})
          });
          const payload = await response.json().catch(() => null);
          if (!response.ok) {
            return JSON.stringify({
              ok: false,
              stage,
              status: response.status,
              code: typeof payload?.error === "string" ? payload.error : null,
              retryAfter: Number(response.headers.get("retry-after")) || null
            });
          }
          if (payload?.ok !== true || typeof payload.flow !== "string" || !payload.options) {
            return failed("invalid_response", response.status, "Passkey sign-in returned an invalid response.");
          }
          return JSON.stringify({ok: true, stage, status: response.status, flow: payload.flow, options: payload.options});
        """
    )

    // Passkey sign-in's verify: the assertion for this flow. A 200 sets the session cookies in
    // this store; the session is read separately, with its own deadline.
    private static let primaryPasskeyVerifyScript = boundedScript(
        initialStage: .passkeyVerify,
        body: """
          const response = await boundedFetch(new URL("/api/passkey-primary/verify", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json", "Accept": "application/json"},
            body: JSON.stringify({flow, response: assertion, context: \(primaryPasskeyContext)})
          });
          if (!response.ok) {
            const answer = await response.json().catch(() => null);
            return JSON.stringify({
              ok: false,
              stage,
              status: response.status,
              code: typeof answer?.error === "string" ? answer.error : null,
              retryAfter: Number(response.headers.get("retry-after")) || null
            });
          }
          return JSON.stringify({ok: true, stage, status: response.status});
        """
    )

    // Ends an abandoned passkey sign-in flow; its answer is not read.
    private static let primaryPasskeyCancelScript = boundedScript(
        initialStage: .passkeyOptions,
        body: """
          await boundedFetch(new URL("/api/passkey-primary/cancel", window.location.origin), {
            method: "POST",
            credentials: "same-origin",
            cache: "no-store",
            headers: {"Content-Type": "application/json", "Accept": "application/json"},
            body: JSON.stringify({flow})
          }).catch(() => null);
          return JSON.stringify({ok: true, stage, status: 200});
        """
    )

    private static let logoutScript = boundedScript(
        initialStage: .logout,
        body: """
          const response = await boundedFetch(new URL("/api/mobile/session", window.location.origin), {
            method: "DELETE",
            credentials: "same-origin",
            cache: "no-store"
          });
          let payload;
          try {
            payload = await response.json();
          } catch {
            return failed(
              "invalid_response",
              response.status,
              "Logout returned an invalid response."
            );
          }
          return JSON.stringify({
            ok: response.ok,
            stage,
            status: response.status,
            code: payload.code || payload.error || null,
            message: payload.message || payload.error || null
          });
        """
    )

    private static let pushManagementScript = boundedScript(
        initialStage: .request,
        body: """
          const response = await boundedFetch(new URL(path, window.location.origin), {
            method,
            credentials: "same-origin",
            cache: "no-store",
            headers,
            body: body === null ? undefined : body
          });
          const text = await response.text();
          return JSON.stringify({
            status: response.status,
            body: text
          });
        """
    )
}

private extension Dictionary where Key == String, Value == Any {
    func boolean(_ key: String) -> Bool {
        self[key] as? Bool == true
    }

    func integer(_ key: String) -> Int? {
        if let value = self[key] as? Int {
            return value
        }
        if let value = self[key] as? NSNumber {
            return value.intValue
        }
        return nil
    }

    func string(_ key: String) -> String? {
        self[key] as? String
    }
}
