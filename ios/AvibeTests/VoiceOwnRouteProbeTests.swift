import Foundation
import IrohLib
import Network
import Security
import WebKit
import XCTest
@testable import Avibe

/// Simulator probe: voice over the App's own route.
///
/// Verifies on the hosted simulator:
/// 1. `WKWebsiteDataStore.nonPersistent()` with `proxyConfigurations` (`allowFailover = false`)
///    carries a hidden WebView's loads, `InstanceSessionCopy`, and `fetch` calls through an
///    ephemeral loopback CONNECT port backed by a real loopback `IrohLib` connection.
/// 2. With the port closed (`ECONNREFUSED`) or refusing (`503`), `allowFailover = false`
///    fails closed with zero requests reaching the origin (contrasted with an `allowFailover = true`
///    control on the same closed port).
/// 3. Running a hidden voice client on its own `nonPersistent()` store and ephemeral port while
///    the foreground page's listener is closed for the background leaves the account store's
///    connection pool untouched when the page's listener re-binds the same port on return.
/// 4. `SecItemAdd` status codes for a `kSecAttrSynchronizable = true` Keychain item with
///    `kSecAttrAccessControl` (`.userPresence`, `.biometryAny`, `.biometryCurrentSet`) vs a
///    matching item without access control and matching local (`kSecAttrSynchronizable = false`)
///    controls.
@MainActor
final class VoiceOwnRouteProbeTests: XCTestCase {
    private static let alpn = Data("avibe-direct/1".utf8)
    private static let sessionValue = "probe-session"

    // MARK: - Probe 1: nonPersistent() route, fail-closed, and pool isolation

    func testVoiceNonPersistentRouteFailClosedAndPoolIsolation() async throws {
        let env = ProcessInfo.processInfo.environment
        guard
            let host = env["TEST_RUNNER_VOICE_ROUTE_PROBE_HOST"] ?? env["VOICE_ROUTE_PROBE_HOST"],
            let tlsPortRaw = env["TEST_RUNNER_VOICE_ROUTE_PROBE_TLS_PORT"] ?? env["VOICE_ROUTE_PROBE_TLS_PORT"],
            let ctrlPortRaw = env["TEST_RUNNER_VOICE_ROUTE_PROBE_CTRL_PORT"] ?? env["VOICE_ROUTE_PROBE_CTRL_PORT"],
            let tlsPort = UInt16(tlsPortRaw),
            let ctrlPort = UInt16(ctrlPortRaw)
        else {
            throw XCTSkip("Voice route probe fixture environment not set")
        }

        let originURL = try XCTUnwrap(URL(string: "https://\(host)"))
        let accountStoreID = UUID()
        let outcome = try await runVoiceRouteProbeScenario(
            host: host,
            originURL: originURL,
            accountStoreID: accountStoreID,
            tlsPort: tlsPort,
            ctrlPort: ctrlPort
        )
        print(outcome.summary)
        let attachment = XCTAttachment(string: outcome.summary)
        attachment.name = "voice-route-probe-summary"
        attachment.lifetime = .keepAlways
        add(attachment)

        // Remove the named fixture store only after the helper scope holding all
        // WKWebsiteDataStore / WKWebView / WKWebViewConfiguration locals has exited.
        let removalFailure = await FixtureStoreRemoval.remove(accountStoreID, ownersAlive: outcome.pageAlive)
        XCTAssertNil(removalFailure, String(describing: removalFailure))

        XCTAssertNotEqual(
            Self.describe(outcome.b1Error),
            Self.describe(outcome.b3Error),
            "Closed-port allowFailover=false (\(Self.describe(outcome.b1Error))) and allowFailover=true (\(Self.describe(outcome.b3Error))) produced identical errors; fail-closed distinction inconclusive"
        )
    }

    private func runVoiceRouteProbeScenario(
        host: String,
        originURL: URL,
        accountStoreID: UUID,
        tlsPort: UInt16,
        ctrlPort: UInt16
    ) async throws -> (summary: String, b1Error: Error?, b3Error: Error?, pageAlive: @MainActor () -> Bool) {
        let accountStore = WKWebsiteDataStore(forIdentifier: accountStoreID)
        var pageWebView: WKWebView?
        var voiceWebView: WKWebView?
        var failClosedWebView: WKWebView?
        var refuseWebView: WKWebView?
        var controlWebView: WKWebView?
        var portP: ProbeConnectPort?
        var portQ: ProbeConnectPort?
        var irohBridge: LoopbackIrohTLSBridge?

        defer {
            voiceWebView?.stopLoading()
            voiceWebView?.navigationDelegate = nil
            failClosedWebView?.stopLoading()
            failClosedWebView?.navigationDelegate = nil
            refuseWebView?.stopLoading()
            refuseWebView?.navigationDelegate = nil
            controlWebView?.stopLoading()
            controlWebView?.navigationDelegate = nil
            pageWebView?.stopLoading()
            pageWebView?.navigationDelegate = nil
            let stopP = portP
            let stopQ = portQ
            let stopBridge = irohBridge
            Task {
                await stopP?.stop()
                await stopQ?.stop()
                await stopBridge?.close()
            }
        }

        // Start real in-process loopback IrohLib client <-> server bridging to the fixture HTTPS port.
        let bridge = try await LoopbackIrohTLSBridge.start(tlsPort: tlsPort, alpn: Self.alpn)
        irohBridge = bridge

        // Start foreground listener Port P (direct TCP to fixture HTTPS server) and configure account store.
        let listenerP = ProbeConnectPort(host: host) {
            try await Self.openLoopbackTCP(port: tlsPort)
        }
        portP = listenerP
        let boundP = try await listenerP.bind(port: nil)
        accountStore.proxyConfigurations = [Self.proxyRoute(port: boundP, host: host, allowsFailover: true)]

        // Seed the account store's session cookie after a real load on the account store.
        let pageConfig = WKWebViewConfiguration()
        pageConfig.websiteDataStore = accountStore
        pageWebView = WKWebView(frame: .zero, configuration: pageConfig)
        try await Self.loadPage(try XCTUnwrap(pageWebView), url: originURL.appending(path: "page"))
        let sessionCookie = try Self.makeSessionCookie(host: host, value: Self.sessionValue)
        let _: Void = try await WebKitReadiness.answer("setting probe session cookie") { done in
            accountStore.httpCookieStore.setCookie(sessionCookie) { done(()) }
        }

        // Foreground page makes 3 pings before backgrounding; all must pass through Port P.
        for index in 1...3 {
            let status = try await Self.fetchStatus(in: try XCTUnwrap(pageWebView), path: "/api/ping?before=\(index)")
            XCTAssertEqual(status, 200, "pre-background ping \(index) must succeed")
        }
        let portPConnectsBefore = await listenerP.connectCount
        XCTAssertGreaterThanOrEqual(portPConnectsBefore, 1, "Port P must carry foreground page before background")

        // --- Part C (setup): Simulate B2 background close of Port P ---
        accountStore.proxyConfigurations = [Self.proxyRoute(port: boundP, host: host, allowsFailover: false)]
        try await Task.sleep(for: .milliseconds(60))
        await listenerP.closeForBackground()

        // --- Part A: While Port P is closed, run hidden voice WebView on nonPersistent() + Port Q over IrohLib ---
        let listenerQ = ProbeConnectPort(host: host) {
            try await bridge.openStream()
        }
        portQ = listenerQ
        let boundQ = try await listenerQ.bind(port: nil)

        var voiceStore: WKWebsiteDataStore? = WKWebsiteDataStore.nonPersistent()
        voiceStore?.proxyConfigurations = [Self.proxyRoute(port: boundQ, host: host, allowsFailover: false)]
        let voiceConfig = WKWebViewConfiguration()
        voiceConfig.websiteDataStore = try XCTUnwrap(voiceStore)
        voiceWebView = WKWebView(frame: .zero, configuration: voiceConfig)

        // Load /api/csrf-token first (matching VoiceCaptureInstanceClient order), then copy session cookie.
        try await Self.loadPage(try XCTUnwrap(voiceWebView), url: originURL.appending(path: "api/csrf-token"))
        let copyOutcome = await InstanceSessionCopy.copy(
            from: accountStore, to: try XCTUnwrap(voiceStore), host: host
        )
        XCTAssertEqual(copyOutcome, .copied, "InstanceSessionCopy must copy session cookie into nonPersistent store")

        let asrStatus = try await Self.fetchJSON(
            in: try XCTUnwrap(voiceWebView), method: "GET", path: "/api/asr/status", body: nil
        )
        XCTAssertEqual(asrStatus.status, 200, "GET /api/asr/status over nonPersistent+PortQ+Iroh must be 200")
        XCTAssertEqual(asrStatus.json?["consent"] as? String, "granted")

        let transcribe = try await Self.fetchJSON(
            in: try XCTUnwrap(voiceWebView),
            method: "POST",
            path: "/api/asr/transcribe",
            body: #"{"data":"AA==","name":"voice.m4a","mime":"audio/mp4","dictation_id":"probe-1"}"#
        )
        XCTAssertEqual(transcribe.status, 200, "POST /api/asr/transcribe over nonPersistent+PortQ+Iroh must be 200")
        XCTAssertEqual(transcribe.json?["text"] as? String, "probe words")

        let portQConnects = await listenerQ.connectCount
        let irohStreams = bridge.openedStreamCount
        XCTAssertGreaterThanOrEqual(portQConnects, 1, "Port Q must accept CONNECT from nonPersistent store")
        XCTAssertGreaterThanOrEqual(irohStreams, 1, "Real IrohLib loopback stream must carry hidden voice traffic")

        // Close hidden voice WebView and shut Port Q.
        voiceWebView?.stopLoading()
        voiceWebView?.navigationDelegate = nil
        voiceWebView = nil
        voiceStore = nil
        await listenerQ.stop()
        portQ = nil
        let statsAfterPartA = try await Self.readServerStats(ctrlPort: ctrlPort)

        // --- Part B: Fail-closed checks when Port Q is shut or refusing ---
        // B1: Closed port (ECONNREFUSED) + allowFailover = false.
        let closedStore = WKWebsiteDataStore.nonPersistent()
        closedStore.proxyConfigurations = [Self.proxyRoute(port: boundQ, host: host, allowsFailover: false)]
        let closedConfig = WKWebViewConfiguration()
        closedConfig.websiteDataStore = closedStore
        failClosedWebView = WKWebView(frame: .zero, configuration: closedConfig)
        let b1 = await Self.loadExpectingFailure(
            try XCTUnwrap(failClosedWebView), url: originURL.appending(path: "api/csrf-token")
        )
        XCTAssertNotNil(b1.error, "allowFailover=false with closed port must fail")
        XCTAssertFalse(b1.error is ProbeLoadTimedOut, "B1 must fail from WebKit, not from helper timeout")
        failClosedWebView?.stopLoading()
        failClosedWebView?.navigationDelegate = nil
        failClosedWebView = nil

        // B2: Refusing port (503, no road) + allowFailover = false.
        let refusingPort = ProbeConnectPort(host: host, refuseStatus: 503) {
            throw DirectConnectError.noAnswer
        }
        let boundRefuse = try await refusingPort.bind(port: nil)
        let refuseStore = WKWebsiteDataStore.nonPersistent()
        refuseStore.proxyConfigurations = [Self.proxyRoute(port: boundRefuse, host: host, allowsFailover: false)]
        let refuseConfig = WKWebViewConfiguration()
        refuseConfig.websiteDataStore = refuseStore
        refuseWebView = WKWebView(frame: .zero, configuration: refuseConfig)
        let b2 = await Self.loadExpectingFailure(
            try XCTUnwrap(refuseWebView), url: originURL.appending(path: "api/csrf-token")
        )
        let refusedConnects = await refusingPort.connectCount
        await refusingPort.stop()
        XCTAssertNotNil(b2.error, "allowFailover=false with 503 refusing port must fail")
        XCTAssertFalse(b2.error is ProbeLoadTimedOut, "B2 must fail from WebKit, not from helper timeout")
        XCTAssertGreaterThanOrEqual(refusedConnects, 1, "Refusing port must have received WebKit CONNECT")
        refuseWebView?.stopLoading()
        refuseWebView?.navigationDelegate = nil
        refuseWebView = nil

        // B3: Control — same closed port with allowFailover = true (compares error code against B1).
        let controlStore = WKWebsiteDataStore.nonPersistent()
        controlStore.proxyConfigurations = [Self.proxyRoute(port: boundQ, host: host, allowsFailover: true)]
        let controlConfig = WKWebViewConfiguration()
        controlConfig.websiteDataStore = controlStore
        controlWebView = WKWebView(frame: .zero, configuration: controlConfig)
        let b3 = await Self.loadExpectingFailure(
            try XCTUnwrap(controlWebView), url: originURL.appending(path: "api/csrf-token")
        )
        XCTAssertFalse(b3.error is ProbeLoadTimedOut, "B3 control must fail from WebKit, not from helper timeout")
        controlWebView?.stopLoading()
        controlWebView?.navigationDelegate = nil
        controlWebView = nil

        let statsAfterPartB = try await Self.readServerStats(ctrlPort: ctrlPort)
        XCTAssertEqual(
            statsAfterPartB.count,
            statsAfterPartA.count,
            "Zero requests may reach the server during fail-closed checks"
        )

        // --- Part C (return): Re-bind Port P on exact port P and verify page pool stays on Port P ---
        let reboundP = try await listenerP.bind(port: boundP)
        XCTAssertEqual(reboundP, boundP, "Port P must re-bind on the exact same port")
        accountStore.proxyConfigurations = [Self.proxyRoute(port: boundP, host: host, allowsFailover: true)]

        let portPConnectsAtReturn = await listenerP.connectCount
        for index in 1...5 {
            let status = try await Self.fetchStatus(in: try XCTUnwrap(pageWebView), path: "/api/ping?after=\(index)")
            XCTAssertEqual(status, 200, "post-return ping \(index) must succeed")
        }
        let portPConnectsAfterReturn = await listenerP.connectCount
        XCTAssertGreaterThan(
            portPConnectsAfterReturn,
            portPConnectsAtReturn,
            "Foreground page must open a fresh CONNECT through re-bound Port P after return"
        )

        let summary =
            "[voice-route-probe] partA_ok=true portQ_connects=\(portQConnects) iroh_streams=\(irohStreams) "
            + "copy=\(copyOutcome.rawValue) "
            + "partB_closed_noFailover=\(Self.describe(b1.error))(\(b1.elapsedMs)ms) "
            + "partB_refuse503_noFailover=\(Self.describe(b2.error))(\(b2.elapsedMs)ms,connects=\(refusedConnects)) "
            + "partB_closed_allowFailover=\(Self.describe(b3.error))(\(b3.elapsedMs)ms) "
            + "partB_serverDelta=\(statsAfterPartB.count - statsAfterPartA.count) "
            + "partC_portP_before=\(portPConnectsBefore) atReturn=\(portPConnectsAtReturn) afterReturn=\(portPConnectsAfterReturn)"

        let pageCheck: @MainActor () -> Bool = { [weak page = pageWebView] in page != nil }
        pageWebView?.stopLoading()
        pageWebView?.navigationDelegate = nil
        pageWebView = nil
        await listenerP.stop()
        portP = nil
        await bridge.close()
        irohBridge = nil
        return (summary, b1.error, b3.error, pageCheck)
    }

    // MARK: - Probe 2: Synchronizable Keychain item with SecAccessControl

    func testSynchronizableKeychainWithAccessControlFlags() {
        let service = "bot.avibe.ios.probe.sync-ac.\(UUID().uuidString)"
        let payload = Data("probe-value".utf8)

        func deleteAll() {
            let query: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrSynchronizable as String: kSecAttrSynchronizableAny,
            ]
            SecItemDelete(query as CFDictionary)
        }
        deleteAll()
        defer { deleteAll() }

        func addNoAC(account: String, synchronizable: Bool, accessible: CFString) -> String {
            let query: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
                kSecValueData as String: payload,
                kSecAttrSynchronizable as String: synchronizable ? kCFBooleanTrue! : kCFBooleanFalse!,
                kSecAttrAccessible as String: accessible,
            ]
            let status = SecItemAdd(query as CFDictionary, nil)
            return Self.formatOSStatus(status)
        }

        func addWithAC(
            account: String,
            synchronizable: Bool,
            protection: CFTypeRef,
            flags: SecAccessControlCreateFlags
        ) -> String {
            var cfError: Unmanaged<CFError>?
            guard let access = SecAccessControlCreateWithFlags(
                kCFAllocatorDefault, protection, flags, &cfError
            ) else {
                let err = cfError?.takeRetainedValue()
                return "ac_create_err(\(String(describing: err)))"
            }
            let query: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrService as String: service,
                kSecAttrAccount as String: account,
                kSecValueData as String: payload,
                kSecAttrSynchronizable as String: synchronizable ? kCFBooleanTrue! : kCFBooleanFalse!,
                kSecAttrAccessControl as String: access,
            ]
            let status = SecItemAdd(query as CFDictionary, nil)
            return Self.formatOSStatus(status)
        }

        let results: [(String, String)] = [
            ("sync_control_no_ac", addNoAC(account: "sync-ctrl", synchronizable: true, accessible: kSecAttrAccessibleWhenUnlocked)),
            ("sync_userPresence", addWithAC(account: "sync-up", synchronizable: true, protection: kSecAttrAccessibleWhenUnlocked, flags: .userPresence)),
            ("sync_biometryAny", addWithAC(account: "sync-ba", synchronizable: true, protection: kSecAttrAccessibleWhenUnlocked, flags: .biometryAny)),
            ("sync_biometryCurrentSet", addWithAC(account: "sync-bcs", synchronizable: true, protection: kSecAttrAccessibleWhenUnlocked, flags: .biometryCurrentSet)),
            ("local_control_no_ac", addNoAC(account: "local-ctrl", synchronizable: false, accessible: kSecAttrAccessibleWhenUnlockedThisDeviceOnly)),
            ("local_userPresence", addWithAC(account: "local-up", synchronizable: false, protection: kSecAttrAccessibleWhenUnlockedThisDeviceOnly, flags: .userPresence)),
            ("local_biometryAny", addWithAC(account: "local-ba", synchronizable: false, protection: kSecAttrAccessibleWhenUnlockedThisDeviceOnly, flags: .biometryAny)),
            ("local_biometryCurrentSet", addWithAC(account: "local-bcs", synchronizable: false, protection: kSecAttrAccessibleWhenUnlockedThisDeviceOnly, flags: .biometryCurrentSet)),
        ]

        let line = "[keychain-sync-probe] " + results.map { "\($0.0)=\($0.1)" }.joined(separator: " ")
        print(line)
        let attachment = XCTAttachment(string: line)
        attachment.name = "keychain-sync-probe-summary"
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    // MARK: - Helpers

    private static func formatOSStatus(_ status: OSStatus) -> String {
        let msg = (SecCopyErrorMessageString(status, nil) as String?) ?? "-"
        return "\(status)(\(msg))"
    }

    private static func describe(_ error: Error?) -> String {
        guard let error else { return "none" }
        let ns = error as NSError
        return "\(ns.domain):\(ns.code)"
    }

    private static func proxyRoute(port: UInt16, host: String, allowsFailover: Bool) -> ProxyConfiguration {
        var route = ProxyConfiguration(
            httpCONNECTProxy: .hostPort(
                host: "127.0.0.1",
                port: NWEndpoint.Port(rawValue: port) ?? .any
            )
        )
        route.matchDomains = [host]
        route.allowFailover = allowsFailover
        return route
    }

    private static func makeSessionCookie(host: String, value: String) throws -> HTTPCookie {
        let properties: [HTTPCookiePropertyKey: Any] = [
            .name: InstanceSessionCopy.cookieName,
            .value: value,
            .domain: host,
            .path: "/",
            .secure: "TRUE",
            HTTPCookiePropertyKey("HttpOnly"): "TRUE",
            .sameSitePolicy: HTTPCookieStringPolicy.sameSiteLax.rawValue,
        ]
        return try XCTUnwrap(HTTPCookie(properties: properties))
    }

    private static func loadPage(_ webView: WKWebView, url: URL) async throws {
        let delegate = ProbeNavDelegate()
        webView.navigationDelegate = delegate
        defer {
            webView.navigationDelegate = nil
            _ = delegate
        }
        try await delegate.load(url, in: webView, timeout: WebKitReadiness.webContentLaunchSeconds)
    }

    private static func loadExpectingFailure(_ webView: WKWebView, url: URL) async -> (error: Error?, elapsedMs: Int) {
        let started = ContinuousClock.now
        let delegate = ProbeNavDelegate()
        webView.navigationDelegate = delegate
        defer {
            webView.navigationDelegate = nil
            _ = delegate
        }
        do {
            try await delegate.load(url, in: webView, timeout: 45)
            let d = started.duration(to: ContinuousClock.now)
            return (nil, Int(d.components.seconds * 1000 + d.components.attoseconds / 1_000_000_000_000_000))
        } catch {
            let d = started.duration(to: ContinuousClock.now)
            return (error, Int(d.components.seconds * 1000 + d.components.attoseconds / 1_000_000_000_000_000))
        }
    }

    private static func fetchStatus(in webView: WKWebView, path: String) async throws -> Int {
        let res = try await fetchJSON(in: webView, method: "GET", path: path, body: nil)
        return res.status
    }

    private static func fetchJSON(
        in webView: WKWebView,
        method: String,
        path: String,
        body: String?
    ) async throws -> (status: Int, json: [String: Any]?) {
        let script = """
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 20000);
        try {
          const headers = { "Accept": "application/json" };
          if (method !== "GET") {
            const tok = await fetch("/api/csrf-token", {
              credentials: "same-origin", cache: "no-store", signal: controller.signal
            });
            const parsed = await tok.json();
            headers["Content-Type"] = "application/json";
            headers["X-Vibe-CSRF-Token"] = parsed.csrf_token;
          }
          const resp = await fetch(path, {
            method,
            headers,
            body: body === null ? undefined : body,
            credentials: "same-origin",
            cache: "no-store",
            redirect: "manual",
            signal: controller.signal
          });
          const text = resp.type === "opaqueredirect" ? "" : await resp.text();
          return JSON.stringify({ status: resp.status, body: text });
        } catch (error) {
          return JSON.stringify({ status: 0, error: String(error && error.name) });
        } finally {
          clearTimeout(timer);
        }
        """
        let raw = try await webView.callAsyncJavaScript(
            script,
            arguments: ["method": method, "path": path, "body": body ?? NSNull()],
            in: nil,
            contentWorld: .defaultClient
        )
        let string = try XCTUnwrap(raw as? String)
        let data = try XCTUnwrap(string.data(using: .utf8))
        let obj = try XCTUnwrap(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        let status = obj["status"] as? Int ?? 0
        let bodyText = obj["body"] as? String ?? ""
        let parsed = bodyText.data(using: .utf8).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        return (status, parsed)
    }

    private struct ServerStats: Decodable {
        let connections: Int
        let count: Int
    }

    private static func readServerStats(ctrlPort: UInt16) async throws -> ServerStats {
        let url = try XCTUnwrap(URL(string: "http://127.0.0.1:\(ctrlPort)/stats"))
        let config = URLSessionConfiguration.ephemeral
        let session = URLSession(configuration: config)
        defer { session.invalidateAndCancel() }
        let (data, _) = try await session.data(from: url)
        return try JSONDecoder().decode(ServerStats.self, from: data)
    }

    private nonisolated static func openLoopbackTCP(port: UInt16) async throws -> any DirectByteStream {
        guard let endpointPort = NWEndpoint.Port(rawValue: port) else {
            throw DirectConnectError.noAnswer
        }
        let parameters = NWParameters.tcp
        parameters.preferNoProxies = true
        let connection = NWConnection(host: "127.0.0.1", port: endpointPort, using: parameters)
        let stream = NWConnectionByteStream(connection: connection)
        try await stream.connect()
        return stream
    }
}

// MARK: - Navigation delegate helper

private struct ProbeLoadTimedOut: Error {}

@MainActor
private final class ProbeNavDelegate: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?
    private var timeoutTask: Task<Void, Never>?

    func load(_ url: URL, in webView: WKWebView, timeout: TimeInterval = WebKitReadiness.webContentLaunchSeconds) async throws {
        try await withCheckedThrowingContinuation { continuation in
            self.continuation = continuation
            self.timeoutTask = Task { @MainActor [weak self] in
                try? await Task.sleep(for: .seconds(timeout))
                self?.settle(.failure(ProbeLoadTimedOut()))
            }
            webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout))
        }
    }

    private func settle(_ result: Result<Void, Error>) {
        timeoutTask?.cancel()
        timeoutTask = nil
        guard let cont = continuation else { return }
        continuation = nil
        cont.resume(with: result)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        settle(.success(()))
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        settle(.failure(error))
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        settle(.failure(error))
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        settle(.failure(URLError(.networkConnectionLost)))
    }
}

// MARK: - Minimal loopback CONNECT port for the probe

private actor ProbeConnectPort {
    private let host: String
    private let refuseStatus: Int?
    private let openBackend: @Sendable () async throws -> any DirectByteStream
    private let queue = DispatchQueue(label: "bot.avibe.probe.connect-port")
    private var listener: NWListener?
    private var relays: [UUID: Task<Void, Never>] = [:]
    private(set) var connectCount = 0

    init(
        host: String,
        refuseStatus: Int? = nil,
        openBackend: @escaping @Sendable () async throws -> any DirectByteStream
    ) {
        self.host = host
        self.refuseStatus = refuseStatus
        self.openBackend = openBackend
    }

    func bind(port requested: UInt16?) async throws -> UInt16 {
        let parameters = NWParameters.tcp
        parameters.allowLocalEndpointReuse = false
        let endpointPort: NWEndpoint.Port
        if let requested, let exact = NWEndpoint.Port(rawValue: requested) {
            endpointPort = exact
        } else {
            endpointPort = .any
        }
        parameters.requiredLocalEndpoint = .hostPort(host: "127.0.0.1", port: endpointPort)
        let listener: NWListener
        if requested == nil {
            listener = try NWListener(using: parameters, on: .any)
        } else {
            listener = try NWListener(using: parameters)
        }
        self.listener = listener
        listener.newConnectionHandler = { [weak self, queue] connection in
            guard let self else {
                connection.cancel()
                return
            }
            connection.start(queue: queue)
            Task { await self.accept(connection) }
        }
        return try await withCheckedThrowingContinuation { continuation in
            let once = ProbeOnce()
            listener.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    if let port = listener.port?.rawValue, port != 0 {
                        once.run { continuation.resume(returning: port) }
                    } else {
                        once.run { continuation.resume(throwing: CancellationError()) }
                    }
                case .failed(let error), .waiting(let error):
                    once.run { continuation.resume(throwing: error) }
                case .cancelled:
                    once.run { continuation.resume(throwing: CancellationError()) }
                default:
                    break
                }
            }
            listener.start(queue: queue)
        }
    }

    func closeForBackground() async {
        let current = listener
        listener = nil
        if let current {
            await Self.cancelAndWait(current)
        }
        let active = Array(relays.values)
        relays.removeAll()
        for task in active { task.cancel() }
        for task in active { await task.value }
    }

    func stop() async {
        await closeForBackground()
    }

    private static func cancelAndWait(_ listener: NWListener) async {
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            let once = ProbeOnce()
            listener.stateUpdateHandler = { state in
                if case .cancelled = state {
                    once.run { continuation.resume() }
                }
            }
            listener.cancel()
            Task {
                try? await Task.sleep(for: .seconds(1))
                once.run { continuation.resume() }
            }
        }
    }

    private func accept(_ connection: NWConnection) {
        let id = UUID()
        let host = self.host
        let refuseStatus = self.refuseStatus
        let openBackend = self.openBackend
        relays[id] = Task { [weak self] in
            let port = self
            await Self.serve(
                connection,
                host: host,
                refuseStatus: refuseStatus,
                onConnect: { await port?.noteConnect() },
                openBackend: openBackend
            )
            connection.cancel()
            await port?.relayEnded(id)
        }
    }

    private func noteConnect() {
        connectCount += 1
    }

    private func relayEnded(_ id: UUID) {
        relays.removeValue(forKey: id)
    }

    private static func serve(
        _ connection: NWConnection,
        host: String,
        refuseStatus: Int?,
        onConnect: @escaping @Sendable () async -> Void,
        openBackend: @escaping @Sendable () async throws -> any DirectByteStream
    ) async {
        var received = Data()
        var early = Data()
        while true {
            switch DirectConnectRequest.parse(received, allowedHosts: [host], limit: 4096) {
            case .incomplete:
                guard let chunk = try? await connection.receiveChunk(maximumLength: 4096), !chunk.data.isEmpty else {
                    return
                }
                received.append(chunk.data)
            case .accepted(_, let earlyData):
                early = earlyData
                await onConnect()
                if let refuseStatus {
                    try? await connection.sendAll(DirectConnectWire.refusal(refuseStatus))
                    return
                }
                guard let backend = try? await openBackend() else {
                    try? await connection.sendAll(DirectConnectWire.refusal(502))
                    return
                }
                defer { backend.cancel() }
                do {
                    try await connection.sendAll(DirectConnectWire.established)
                    if !early.isEmpty {
                        try await backend.write(early)
                    }
                } catch {
                    return
                }
                await relay(connection, backend)
                return
            case .refused(let status):
                try? await connection.sendAll(DirectConnectWire.refusal(status))
                return
            case .ownershipCheck:
                try? await connection.sendAll(DirectConnectWire.refusal(403))
                return
            }
        }
    }

    private static func relay(_ connection: NWConnection, _ backend: any DirectByteStream) async {
        await withTaskGroup(of: Void.self) { group in
            group.addTask {
                do {
                    while true {
                        let next = try await connection.receiveChunk(maximumLength: 64 * 1024)
                        if !next.data.isEmpty {
                            try await backend.write(next.data)
                        }
                        if next.isComplete {
                            try await backend.closeWrite()
                            return
                        }
                    }
                } catch {
                    backend.cancel()
                    connection.cancel()
                }
            }
            group.addTask {
                do {
                    while let data = try await backend.read(maxLength: 64 * 1024) {
                        if !data.isEmpty {
                            try await connection.sendAll(data)
                        }
                    }
                    try await connection.finishSending()
                } catch {
                    backend.cancel()
                    connection.cancel()
                }
            }
            await withTaskCancellationHandler {
                await group.waitForAll()
            } onCancel: {
                backend.cancel()
                connection.cancel()
            }
        }
    }
}

// MARK: - In-process real IrohLib loopback bridge to local TLS server

private final class LoopbackIrohTLSBridge: @unchecked Sendable {
    private let clientEndpoint: any DirectIrohEndpoint
    private let clientConnection: any DirectIrohConnection
    private let serverEndpoint: IrohLib.Endpoint
    private let serverConnection: IrohLib.Connection
    private let acceptTask: Task<Void, Never>
    private let lock = NSLock()
    private var streams = 0

    var openedStreamCount: Int {
        lock.withLock { streams }
    }

    private init(
        clientEndpoint: any DirectIrohEndpoint,
        clientConnection: any DirectIrohConnection,
        serverEndpoint: IrohLib.Endpoint,
        serverConnection: IrohLib.Connection,
        acceptTask: Task<Void, Never>
    ) {
        self.clientEndpoint = clientEndpoint
        self.clientConnection = clientConnection
        self.serverEndpoint = serverEndpoint
        self.serverConnection = serverConnection
        self.acceptTask = acceptTask
    }

    static func start(tlsPort: UInt16, alpn: Data) async throws -> LoopbackIrohTLSBridge {
        let serverKey = IrohLib.SecretKey.generate()
        let serverEndpoint = try await IrohLib.Endpoint.bind(
            options: IrohLib.EndpointOptions(
                preset: IrohLib.presetMinimal(),
                bindAddr: "127.0.0.1:0",
                secretKey: serverKey.toBytes(),
                alpns: [alpn],
                relayMode: IrohLib.RelayMode.disabled()
            )
        )
        guard
            let address = serverEndpoint.boundSockets().first(where: { $0.hasPrefix("127.0.0.1:") }),
            let serverID = DirectEndpointID(bytes: serverEndpoint.id().toBytes())
        else {
            try? await serverEndpoint.close()
            throw DirectIrohError.timedOut
        }

        let binding = DirectIrohBinding()
        let clientKey = try binding.makeLaunchKey()
        let clientEndpoint = try await binding.bind(secretKey: clientKey.secret, relayURLs: [])
        let accepting = Task { () async throws -> IrohLib.Connection in
            guard let incoming = await serverEndpoint.acceptNext() else {
                throw DirectIrohError.timedOut
            }
            return try await incoming.accept().connect()
        }
        let clientConnection = try await clientEndpoint.connect(
            to: serverID,
            addresses: [address],
            relayURL: nil,
            alpn: alpn
        )
        let serverConnection = try await accepting.value

        let acceptTask = Task {
            while !Task.isCancelled {
                guard let bi = try? await serverConnection.acceptBi() else { break }
                let sendHalf = bi.send()
                let recvHalf = bi.recv()
                Task {
                    await Self.bridgeToTLS(sendHalf: sendHalf, recvHalf: recvHalf, tlsPort: tlsPort)
                }
            }
        }
        return LoopbackIrohTLSBridge(
            clientEndpoint: clientEndpoint,
            clientConnection: clientConnection,
            serverEndpoint: serverEndpoint,
            serverConnection: serverConnection,
            acceptTask: acceptTask
        )
    }

    func openStream() async throws -> any DirectByteStream {
        let halves = try await clientConnection.openStream()
        lock.withLock { streams += 1 }
        return DirectIrohByteStream(halves)
    }

    func close() async {
        acceptTask.cancel()
        clientConnection.close()
        try? serverConnection.close(errorCode: 0, reason: Data())
        await clientEndpoint.close()
        try? await serverEndpoint.close()
    }

    private static func bridgeToTLS(
        sendHalf: IrohLib.SendStream,
        recvHalf: IrohLib.RecvStream,
        tlsPort: UInt16
    ) async {
        guard let endpointPort = NWEndpoint.Port(rawValue: tlsPort) else { return }
        let params = NWParameters.tcp
        params.preferNoProxies = true
        let tcp = NWConnection(host: "127.0.0.1", port: endpointPort, using: params)
        let upstream = NWConnectionByteStream(connection: tcp)
        do {
            try await upstream.connect()
        } catch {
            return
        }
        defer { upstream.cancel() }
        await withTaskGroup(of: Void.self) { group in
            group.addTask {
                do {
                    while true {
                        let data = try await recvHalf.read(sizeLimit: UInt32(64 * 1024))
                        if data.isEmpty {
                            try await upstream.closeWrite()
                            return
                        }
                        try await upstream.write(data)
                    }
                } catch {
                    upstream.cancel()
                    try? await sendHalf.reset(errorCode: 0)
                }
            }
            group.addTask {
                do {
                    while let data = try await upstream.read(maxLength: 64 * 1024) {
                        if !data.isEmpty {
                            try await sendHalf.writeAll(buf: data)
                        }
                    }
                    try await sendHalf.finish()
                } catch {
                    upstream.cancel()
                    try? await recvHalf.stop(errorCode: 0)
                }
            }
            await group.waitForAll()
        }
    }
}

private final class ProbeOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var done = false
    func run(_ block: () -> Void) {
        let shouldRun = lock.withLock {
            guard !done else { return false }
            done = true
            return true
        }
        if shouldRun { block() }
    }
}
