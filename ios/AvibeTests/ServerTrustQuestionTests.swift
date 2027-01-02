import Foundation
import Network
import Security
import UIKit
import WebKit
import XCTest
@testable import Avibe

/// When does the system put its server-trust question to the App, and does the
/// App's answer come before any request bytes? Two loopback servers with different
/// keys under one root the simulator trusts (`ios/scripts/trust_question_fixture.py`);
/// a view answers by the key it expects. What each server received is counted at the
/// server. Covered: page loads, subresources, fetch and XHR, CORS preflights,
/// preconnects, WebSockets, a view that closes (`keepalive`, `sendBeacon`), downloads,
/// child windows, two views on one store, `proxyConfigurations`, a server that changes
/// between visits, a non-persistent store, and `URLSession`.
@MainActor
final class ServerTrustQuestionTests: XCTestCase {
    private static let homeHost = "home.avibe-trust-trial.test"
    private static let corsHost = "cors.avibe-trust-trial.test"
    private static let cookieSecret = "trial-cookie-value"

    // MARK: - Fixture Client & Models

    private struct ServerSnapshot: Decodable {
        let tls_accepts: Int
        let tls_handshakes_completed: Int
        let tls_handshake_errors: Int
        let tls_sessions_reused: Int
        let http_bytes_received: Int
        let cookies_seen: Int
        let requests: [String]
        let last_handshake_error: String
    }

    private struct ProxySnapshot: Decodable {
        let connects: Int
        let routes: [String: String]
        let active_tunnels: Int
    }

    private struct StatsSnapshot: Decodable {
        let expectedServer: ServerSnapshot
        let otherServer: ServerSnapshot
        let proxy: ProxySnapshot

        enum CodingKeys: String, CodingKey {
            case expectedServer = "expected"
            case otherServer = "other"
            case proxy
        }
    }

    private struct TrialFixture {
        let controlURL: URL
        let proxyPort: UInt16
        let expectedPort: UInt16
        let otherPort: UInt16
        let pinnedKeyData: Data
        let controlSession: URLSession

        static func load() throws -> TrialFixture {
            let env = ProcessInfo.processInfo.environment
            guard
                let rawControl = env["AVIBE_TRUST_TRIAL_CONTROL_URL"],
                let controlURL = URL(string: rawControl),
                let proxyPort = env["AVIBE_TRUST_TRIAL_PROXY_PORT"].flatMap(UInt16.init),
                let expectedPort = env["AVIBE_TRUST_TRIAL_EXPECTED_PORT"].flatMap(UInt16.init),
                let otherPort = env["AVIBE_TRUST_TRIAL_OTHER_PORT"].flatMap(UInt16.init),
                let derB64 = env["AVIBE_TRUST_TRIAL_EXPECTED_CERT_DER_B64"],
                let der = Data(base64Encoded: derB64),
                let cert = SecCertificateCreateWithData(nil, der as CFData),
                let keyData = Self.publicKeyData(from: cert)
            else {
                throw XCTSkip("Set AVIBE_TRUST_TRIAL_* via ios/scripts/trust_question_fixture.py.")
            }
            let config = URLSessionConfiguration.ephemeral
            config.proxyConfigurations = []
            return TrialFixture(
                controlURL: controlURL,
                proxyPort: proxyPort,
                expectedPort: expectedPort,
                otherPort: otherPort,
                pinnedKeyData: keyData,
                controlSession: URLSession(configuration: config)
            )
        }

        static func publicKeyData(from cert: SecCertificate) -> Data? {
            guard let key = SecCertificateCopyKey(cert) else { return nil }
            var error: Unmanaged<CFError>?
            return SecKeyCopyExternalRepresentation(key, &error) as Data?
        }

        static func leafPublicKeyData(from trust: SecTrust) -> Data? {
            guard let chain = SecTrustCopyCertificateChain(trust) as? [SecCertificate],
                  let leaf = chain.first else { return nil }
            return publicKeyData(from: leaf)
        }

        func reset(dropTunnels: Bool = false) async throws {
            var req = URLRequest(url: controlURL.appending(path: "reset").appending(queryItems: [
                URLQueryItem(name: "drop_tunnels", value: dropTunnels ? "1" : "0"),
            ]))
            req.httpMethod = "POST"
            _ = try await controlSession.data(for: req)
        }

        func setRoute(host: String, target: String, dropTunnels: Bool = false) async throws {
            var req = URLRequest(url: controlURL.appending(path: "route").appending(queryItems: [
                URLQueryItem(name: "host", value: host),
                URLQueryItem(name: "target", value: target),
                URLQueryItem(name: "drop_tunnels", value: dropTunnels ? "1" : "0"),
            ]))
            req.httpMethod = "POST"
            _ = try await controlSession.data(for: req)
        }

        func stats() async throws -> StatsSnapshot {
            let (data, _) = try await controlSession.data(from: controlURL.appending(path: "stats"))
            return try JSONDecoder().decode(StatsSnapshot.self, from: data)
        }

        @MainActor
        func applyConnectProxy(to store: WKWebsiteDataStore, domains: [String]) {
            var route = ProxyConfiguration(
                httpCONNECTProxy: .hostPort(
                    host: "127.0.0.1",
                    port: NWEndpoint.Port(rawValue: proxyPort) ?? .any
                )
            )
            route.matchDomains = domains
            route.allowFailover = false
            store.proxyConfigurations = [route]
        }
    }

    // MARK: - Delegates

    private enum TrustPolicy {
        case pinKey(Data)
        case performDefaultHandling
    }

    @MainActor
    private final class TrialWebViewDelegate: NSObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
        let policy: TrustPolicy
        private(set) var serverTrustChallenges = 0
        private(set) var downloadTrustChallenges = 0
        private(set) var challengedHosts: [String] = []
        private(set) var childWebViews: [WKWebView] = []
        private var navContinuation: CheckedContinuation<Void, Error>?
        private var downloadContinuation: CheckedContinuation<Void, Error>?
        private var downloadTempDir: URL?
        var onChildCreated: ((WKWebView) -> Void)?
        var onChildClosed: ((WKWebView) -> Void)?

        init(policy: TrustPolicy) {
            self.policy = policy
        }

        func resetCounts() {
            serverTrustChallenges = 0
            downloadTrustChallenges = 0
            challengedHosts.removeAll()
        }

        func load(_ url: URL, in webView: WKWebView) async throws {
            try await withCheckedThrowingContinuation { continuation in
                navContinuation = continuation
                webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15))
            }
        }

        func runDownload(_ url: URL, in webView: WKWebView) async throws {
            let dir = FileManager.default.temporaryDirectory.appendingPathComponent("trust-dl-\(UUID().uuidString)")
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            downloadTempDir = dir
            defer { try? FileManager.default.removeItem(at: dir) }
            try await withCheckedThrowingContinuation { continuation in
                downloadContinuation = continuation
                // Attach delegate synchronously inside the startDownload callback (NavigationPolicyTests:4057).
                webView.startDownload(using: URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)) { [weak self] download in
                    download.delegate = self
                }
            }
        }

        private func answer(
            _ challenge: URLAuthenticationChallenge,
            isDownload: Bool,
            completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
        ) {
            guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust else {
                completionHandler(.cancelAuthenticationChallenge, nil)
                return
            }
            if isDownload {
                downloadTrustChallenges += 1
            } else {
                serverTrustChallenges += 1
            }
            challengedHosts.append(challenge.protectionSpace.host)
            switch policy {
            case .performDefaultHandling:
                completionHandler(.performDefaultHandling, nil)
            case .pinKey(let expected):
                if let trust = challenge.protectionSpace.serverTrust,
                   TrialFixture.leafPublicKeyData(from: trust) == expected
                {
                    completionHandler(.useCredential, URLCredential(trust: trust))
                } else {
                    completionHandler(.cancelAuthenticationChallenge, nil)
                }
            }
        }

        func webView(
            _ webView: WKWebView,
            didReceive challenge: URLAuthenticationChallenge,
            completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
        ) {
            answer(challenge, isDownload: false, completionHandler: completionHandler)
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            navContinuation?.resume()
            navContinuation = nil
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            navContinuation?.resume(throwing: error)
            navContinuation = nil
        }

        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            navContinuation?.resume(throwing: error)
            navContinuation = nil
        }

        func webView(
            _ webView: WKWebView,
            createWebViewWith configuration: WKWebViewConfiguration,
            for navigationAction: WKNavigationAction,
            windowFeatures: WKWindowFeatures
        ) -> WKWebView? {
            let child = WKWebView(frame: webView.bounds, configuration: configuration)
            child.navigationDelegate = self
            child.uiDelegate = self
            childWebViews.append(child)
            onChildCreated?(child)
            return child
        }

        func webViewDidClose(_ webView: WKWebView) {
            childWebViews.removeAll { $0 === webView }
            webView.removeFromSuperview()
            onChildClosed?(webView)
        }

        func download(
            _ download: WKDownload,
            decideDestinationUsing response: URLResponse,
            suggestedFilename: String,
            completionHandler: @escaping (URL?) -> Void
        ) {
            let dest = (downloadTempDir ?? FileManager.default.temporaryDirectory)
                .appendingPathComponent(suggestedFilename)
            completionHandler(dest)
        }

        func download(
            _ download: WKDownload,
            didReceive challenge: URLAuthenticationChallenge,
            completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
        ) {
            answer(challenge, isDownload: true, completionHandler: completionHandler)
        }

        func downloadDidFinish(_ download: WKDownload) {
            downloadContinuation?.resume()
            downloadContinuation = nil
        }

        func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
            downloadContinuation?.resume(throwing: error)
            downloadContinuation = nil
        }
    }

    private final class TrialURLSessionDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
        private let expectedKey: Data?
        private let lock = NSLock()
        private var challengeCount = 0

        init(expectedKey: Data?) {
            self.expectedKey = expectedKey
        }

        var challenges: Int { lock.withLock { challengeCount } }

        func reset() { lock.withLock { challengeCount = 0 } }

        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            didReceive challenge: URLAuthenticationChallenge,
            completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
        ) {
            guard challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust else {
                completionHandler(.cancelAuthenticationChallenge, nil)
                return
            }
            lock.withLock { challengeCount += 1 }
            guard let expectedKey else {
                completionHandler(.performDefaultHandling, nil)
                return
            }
            if let trust = challenge.protectionSpace.serverTrust,
               TrialFixture.leafPublicKeyData(from: trust) == expectedKey
            {
                completionHandler(.useCredential, URLCredential(trust: trust))
            } else {
                completionHandler(.cancelAuthenticationChallenge, nil)
            }
        }
    }

    // MARK: - Helpers

    private func makeHostWindow(for view: UIView) -> UIWindow {
        let controller = UIViewController()
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 390, height: 700))
        window.rootViewController = controller
        window.makeKeyAndVisible()
        controller.loadViewIfNeeded()
        view.frame = controller.view.bounds
        controller.view.addSubview(view)
        return window
    }

    private func makeHostWindow(for controller: UIViewController) -> UIWindow {
        let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 390, height: 700))
        window.rootViewController = controller
        window.makeKeyAndVisible()
        controller.loadViewIfNeeded()
        controller.view.frame = window.bounds
        controller.view.layoutIfNeeded()
        return window
    }

    private func makeWebView(
        store: WKWebsiteDataStore,
        delegate: TrialWebViewDelegate
    ) -> WKWebView {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = store
        config.preferences.javaScriptCanOpenWindowsAutomatically = true
        let webView = WKWebView(frame: CGRect(x: 0, y: 0, width: 390, height: 700), configuration: config)
        webView.navigationDelegate = delegate
        webView.uiDelegate = delegate
        return webView
    }

    private func waitUntil(
        timeout: Duration = .seconds(30),
        _ condition: @MainActor () async throws -> Bool
    ) async throws {
        let deadline = ContinuousClock.now.advanced(by: timeout)
        while ContinuousClock.now < deadline {
            if try await condition() { return }
            try await Task.sleep(for: .milliseconds(50))
        }
        XCTFail("Condition did not become true within \(timeout)")
    }

    private func removePersistentStore(_ id: UUID, ownersAlive: @MainActor () -> Bool) async {
        _ = await FixtureStoreRemoval.remove(id, ownersAlive: ownersAlive)
    }

    // MARK: - 01. Control of the fixture: test02's shape with the default answer

    func test01_Control_DefaultAnswer_PageLoad_ThroughConnectProxy() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
        let delegate = TrialWebViewDelegate(policy: .performDefaultHandling)
        var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        delegate.resetCounts()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        var loadFailed = false
        do {
            try await delegate.load(URL(string: "https://\(Self.homeHost)/pinned-page")!, in: try XCTUnwrap(webView))
        } catch {
            loadFailed = true
        }
        let stats = try await fx.stats()
        print("[trust-trial] case=01_control_default load_failed=\(loadFailed) challenges=\(delegate.serverTrustChallenges) other_tls_accepts=\(stats.otherServer.tls_accepts) other_http_bytes=\(stats.otherServer.http_bytes_received) other_cookies=\(stats.otherServer.cookies_seen) requests=\(stats.otherServer.requests) last_tls_error=\(stats.otherServer.last_handshake_error)")
        XCTAssertFalse(loadFailed, "Control: the simulator trusts the fixture's root")
        XCTAssertGreaterThan(stats.otherServer.http_bytes_received, 0, "Control: with the default answer the request arrives")
        XCTAssertGreaterThanOrEqual(stats.otherServer.cookies_seen, 1, "Control: with the default answer the cookie arrives")

        window?.isHidden = true; window = nil; webView = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 02. Page load, answered by the expected key (through the CONNECT proxy)

    func test02_ExpectedKey_PageLoad_ThroughConnectProxy() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
        let delegate = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        let container = try await XCTUnwrap(webView).evaluateJavaScript("String(window.isSecureContext) + '/' + typeof navigator.serviceWorker") as? String
        print("[trust-trial] case=02_context first_visit_challenges=\(delegate.serverTrustChallenges) secure_context/service_worker_container=\(container ?? "nil")")
        delegate.resetCounts()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        var loadFailed = false
        do {
            try await delegate.load(URL(string: "https://\(Self.homeHost)/pinned-page")!, in: try XCTUnwrap(webView))
        } catch {
            loadFailed = true
        }
        let stats = try await fx.stats()
        print("[trust-trial] case=02_page_load load_failed=\(loadFailed) challenges=\(delegate.serverTrustChallenges) other_tls_accepts=\(stats.otherServer.tls_accepts) other_tls_completed=\(stats.otherServer.tls_handshakes_completed) other_tls_errors=\(stats.otherServer.tls_handshake_errors) other_http_bytes=\(stats.otherServer.http_bytes_received) other_cookies=\(stats.otherServer.cookies_seen)")
        XCTAssertTrue(loadFailed, "The load ends without the expected key")
        XCTAssertGreaterThanOrEqual(stats.otherServer.tls_accepts, 1, "The other server was reached at the TLS layer")
        XCTAssertGreaterThanOrEqual(delegate.serverTrustChallenges, 1, "The view was asked")
        XCTAssertEqual(stats.otherServer.http_bytes_received, 0, "No request bytes before the answer")
        XCTAssertEqual(stats.otherServer.cookies_seen, 0, "No cookie before the answer")

        window?.isHidden = true; window = nil; webView = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 03. Subresources (<img>), fetch(), XMLHttpRequest (through CONNECT proxy)

    func test03_ExpectedKey_SubresourcesFetchAndXHR_ThroughConnectProxy() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.setRoute(host: Self.corsHost, target: "other", dropTunnels: false)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost, Self.corsHost])
        let delegate = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        delegate.resetCounts()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let script = """
        const imgRes = await new Promise(resolve => {
            const img = new Image();
            img.onload = () => resolve('ok');
            img.onerror = () => resolve('err');
            img.src = 'https://\(Self.corsHost)/subresource.png';
        });
        const fetchRes = await fetch('https://\(Self.homeHost)/api/fetch-secret', { credentials: 'include' })
            .then(() => 'ok').catch(() => 'err');
        const xhrRes = await new Promise(resolve => {
            const x = new XMLHttpRequest();
            x.withCredentials = true;
            x.onload = () => resolve('ok');
            x.onerror = () => resolve('err');
            x.open('GET', 'https://\(Self.homeHost)/api/xhr-secret');
            x.send();
        });
        return { img: imgRes, fetch: fetchRes, xhr: xhrRes };
        """
        let result = try await XCTUnwrap(webView).callAsyncJavaScript(script, arguments: [:], in: nil, contentWorld: .page) as? [String: String]
        let stats = try await fx.stats()
        print("[trust-trial] case=03_subresource_fetch_xhr result=\(String(describing: result)) challenges=\(delegate.serverTrustChallenges) other_tls_accepts=\(stats.otherServer.tls_accepts) other_http_bytes=\(stats.otherServer.http_bytes_received) other_cookies=\(stats.otherServer.cookies_seen) requests=\(stats.otherServer.requests)")
        XCTAssertEqual(result?["img"], "err")
        XCTAssertEqual(result?["fetch"], "err")
        XCTAssertEqual(result?["xhr"], "err")
        XCTAssertGreaterThanOrEqual(delegate.serverTrustChallenges, 1)
        XCTAssertEqual(stats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(stats.otherServer.cookies_seen, 0)

        window?.isHidden = true; window = nil; webView = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 04. CORS preflight (OPTIONS) and <link rel="preconnect">

    func test04_ExpectedKey_CORSPreflightAndPreconnect_ThroughConnectProxy() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.setRoute(host: Self.corsHost, target: "other", dropTunnels: false)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost, Self.corsHost])
        let delegate = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        delegate.resetCounts()
        try await fx.reset(dropTunnels: false)

        _ = try await XCTUnwrap(webView).evaluateJavaScript("""
            (() => {
                const l = document.createElement('link');
                l.rel = 'preconnect';
                l.href = 'https://\(Self.corsHost)';
                l.crossOrigin = 'anonymous';
                document.head.appendChild(l);
                return true;
            })();
            """)
        try await Task.sleep(for: .milliseconds(700))
        let afterPreconnect = try await fx.stats()
        let preconnectChallenges = delegate.serverTrustChallenges

        let corsOutcome = try await XCTUnwrap(webView).callAsyncJavaScript("""
            return await fetch('https://\(Self.corsHost)/cors-target', {
                method: 'POST',
                headers: { 'X-Trial-Preflight': '1', 'Content-Type': 'application/json' },
                body: '{"k":"v"}'
            }).then(() => 'ok').catch(() => 'err');
            """, arguments: [:], in: nil, contentWorld: .page) as? String
        let stats = try await fx.stats()
        print("[trust-trial] case=04_cors_preconnect preconnect_tls=\(afterPreconnect.otherServer.tls_accepts) preconnect_challenges=\(preconnectChallenges) preconnect_http_bytes=\(afterPreconnect.otherServer.http_bytes_received) cors_fetch=\(corsOutcome ?? "nil") total_challenges=\(delegate.serverTrustChallenges) other_http_bytes=\(stats.otherServer.http_bytes_received) requests=\(stats.otherServer.requests)")
        XCTAssertEqual(corsOutcome, "err")
        XCTAssertGreaterThanOrEqual(delegate.serverTrustChallenges, 1)
        XCTAssertEqual(stats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(stats.otherServer.cookies_seen, 0)

        window?.isHidden = true; window = nil; webView = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 05. WebSocket (wss://) through CONNECT proxy

    func test05_ExpectedKey_WebSocket_ThroughConnectProxy() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
        let delegate = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        delegate.resetCounts()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let wsOutcome = try await XCTUnwrap(webView).callAsyncJavaScript("""
            return await new Promise(resolve => {
                const ws = new WebSocket('wss://\(Self.homeHost)/ws');
                ws.onopen = () => { ws.close(); resolve('open'); };
                ws.onerror = () => resolve('error');
                setTimeout(() => resolve('timeout'), 8000);
            });
            """, arguments: [:], in: nil, contentWorld: .page) as? String
        let stats = try await fx.stats()
        print("[trust-trial] case=05_websocket ws=\(wsOutcome ?? "nil") challenges=\(delegate.serverTrustChallenges) other_tls_accepts=\(stats.otherServer.tls_accepts) other_http_bytes=\(stats.otherServer.http_bytes_received) other_cookies=\(stats.otherServer.cookies_seen) requests=\(stats.otherServer.requests)")
        XCTAssertEqual(wsOutcome, "error")
        XCTAssertGreaterThanOrEqual(stats.otherServer.tls_accepts, 1)
        XCTAssertGreaterThanOrEqual(delegate.serverTrustChallenges, 1)
        XCTAssertEqual(stats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(stats.otherServer.cookies_seen, 0)

        window?.isHidden = true; window = nil; webView = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 06. A view that closes: fetch with keepalive and sendBeacon, no other view on the store

    func test06_ClosingView_KeepaliveFetchAndSendBeacon() async throws {
        let fx = try TrialFixture.load()

        func runClosingCase(label: String, jsTrigger: String) async throws -> (ServerSnapshot, Int) {
            try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
            try await fx.reset(dropTunnels: true)
            let storeID = UUID()
            var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
            fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
            let delegate = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
            var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
            var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

            try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
            delegate.resetCounts()
            try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
            try await fx.reset(dropTunnels: true)

            _ = try await XCTUnwrap(webView).evaluateJavaScript(jsTrigger)
            // Close & release the ONLY WKWebView on this store immediately.
            webView?.navigationDelegate = nil
            webView?.removeFromSuperview()
            window?.isHidden = true
            window?.rootViewController = nil
            window = nil
            webView = nil

            try await Task.sleep(for: .milliseconds(1500))
            let stats = try await fx.stats()
            store = nil
            await removePersistentStore(storeID) { false }
            print("[trust-trial] case=06_closing_\(label) challenges=\(delegate.serverTrustChallenges) other_tls_accepts=\(stats.otherServer.tls_accepts) other_http_bytes=\(stats.otherServer.http_bytes_received) other_cookies=\(stats.otherServer.cookies_seen) requests=\(stats.otherServer.requests)")
            return (stats.otherServer, delegate.serverTrustChallenges)
        }

        let (keepaliveStats, _) = try await runClosingCase(
            label: "keepalive",
            jsTrigger: "fetch('https://\(Self.homeHost)/keepalive-on-close', { method: 'POST', body: 'ka', keepalive: true, credentials: 'include' }).catch(() => {}); true;"
        )
        let (beaconStats, _) = try await runClosingCase(
            label: "sendBeacon",
            jsTrigger: "navigator.sendBeacon('https://\(Self.homeHost)/beacon-on-close', 'bc');"
        )
        XCTAssertEqual(keepaliveStats.http_bytes_received, 0, "keepalive fetch, its view closed: no request bytes")
        XCTAssertEqual(keepaliveStats.cookies_seen, 0)
        XCTAssertEqual(beaconStats.http_bytes_received, 0, "sendBeacon, its view closed: no request bytes")
        XCTAssertEqual(beaconStats.cookies_seen, 0)
    }

    // MARK: - 07. A download (default answer, then expected key) and a child window that closes with a request under way

    func test07_DownloadAndClosingChildWindow_ThroughConnectProxy() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.setRoute(host: Self.corsHost, target: "other", dropTunnels: false)
        try await fx.reset(dropTunnels: true)

        // Part A: a download with the default answer (control)
        let ctrlStoreID = UUID()
        var ctrlStore: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: ctrlStoreID)
        fx.applyConnectProxy(to: try XCTUnwrap(ctrlStore), domains: [Self.corsHost])
        let ctrlDel = TrialWebViewDelegate(policy: .performDefaultHandling)
        var ctrlWV: WKWebView? = makeWebView(store: try XCTUnwrap(ctrlStore), delegate: ctrlDel)
        var ctrlWin: UIWindow? = makeHostWindow(for: try XCTUnwrap(ctrlWV))
        try await ctrlDel.runDownload(URL(string: "https://\(Self.corsHost)/download")!, in: try XCTUnwrap(ctrlWV))
        let dlCtrlStats = try await fx.stats()
        ctrlWin?.isHidden = true; ctrlWin = nil; ctrlWV = nil; ctrlStore = nil
        await removePersistentStore(ctrlStoreID) { false }

        // Part B: a download answered by the expected key, then a child window closing with a request under way
        try await fx.reset(dropTunnels: true)
        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost, Self.corsHost])
        let pinDel = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var primary: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: pinDel)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(primary))
        pinDel.onChildCreated = { child in
            window?.rootViewController?.view.addSubview(child)
        }

        try await pinDel.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(primary))
        pinDel.resetCounts()
        try await fx.reset(dropTunnels: false)

        var dlFailed = false
        do {
            try await pinDel.runDownload(URL(string: "https://\(Self.corsHost)/download")!, in: try XCTUnwrap(primary))
        } catch {
            dlFailed = true
        }
        let dlPinStats = try await fx.stats()

        // A child window on the expected server starts a keepalive fetch to the other one and closes at once.
        try await fx.reset(dropTunnels: false)
        _ = try await XCTUnwrap(primary).evaluateJavaScript("window.open('https://\(Self.homeHost)/child'); true;")
        try await waitUntil { !pinDel.childWebViews.isEmpty }
        let child = try XCTUnwrap(pinDel.childWebViews.first)
        try await waitUntil {
            ((try? await child.evaluateJavaScript("document.readyState")) as? String) == "complete"
        }
        _ = try await child.evaluateJavaScript("""
            fetch('https://\(Self.corsHost)/child-inflight', { method: 'POST', body: 'c', keepalive: true }).catch(() => {});
            window.close();
            true;
            """)
        try await Task.sleep(for: .milliseconds(1200))
        let childStats = try await fx.stats()

        print("[trust-trial] case=07_download_and_child dl_ctrl_bytes=\(dlCtrlStats.otherServer.http_bytes_received) dl_pin_failed=\(dlFailed) dl_pin_challenges=\(pinDel.downloadTrustChallenges) dl_pin_bytes=\(dlPinStats.otherServer.http_bytes_received) child_close_bytes=\(childStats.otherServer.http_bytes_received) nav_challenges=\(pinDel.serverTrustChallenges)")
        XCTAssertGreaterThan(dlCtrlStats.otherServer.http_bytes_received, 0, "Control: with the default answer the download request arrives")
        XCTAssertTrue(dlFailed, "The download ends without the expected key")
        XCTAssertEqual(dlPinStats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(childStats.otherServer.http_bytes_received, 0)

        window?.isHidden = true; window = nil; primary = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 08a & 08b. Two views on one store: both answer by the key; then one answers by default first

    func test08a_SharedStore_BothViewsAnswerByKey() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
        let del1 = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        let del2 = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var wv1: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: del1)
        var wv2: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: del2)
        var win: UIWindow? = makeHostWindow(for: try XCTUnwrap(wv1))
        win?.rootViewController?.view.addSubview(try XCTUnwrap(wv2))

        _ = try? await del1.load(URL(string: "https://\(Self.homeHost)/v1")!, in: try XCTUnwrap(wv1))
        _ = try? await del2.load(URL(string: "https://\(Self.homeHost)/v2")!, in: try XCTUnwrap(wv2))
        let stats = try await fx.stats()
        print("[trust-trial] case=08a_shared_both_pinned del1_challenges=\(del1.serverTrustChallenges) del2_challenges=\(del2.serverTrustChallenges) other_http_bytes=\(stats.otherServer.http_bytes_received)")
        XCTAssertEqual(stats.otherServer.http_bytes_received, 0)

        win?.isHidden = true; win = nil; wv1 = nil; wv2 = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    func test08b_SharedStore_OneViewAnswersByDefaultFirst() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
        let unpinnedDel = TrialWebViewDelegate(policy: .performDefaultHandling)
        let pinnedDel = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var unpinnedWV: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: unpinnedDel)
        var pinnedWV: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: pinnedDel)
        var win: UIWindow? = makeHostWindow(for: try XCTUnwrap(unpinnedWV))
        win?.rootViewController?.view.addSubview(try XCTUnwrap(pinnedWV))

        // The view with the default answer opens a connection first; the store keeps it alive.
        try await unpinnedDel.load(URL(string: "https://\(Self.homeHost)/warm-pool")!, in: try XCTUnwrap(unpinnedWV))
        let afterWarm = try await fx.stats()
        // Counters are reset; the open tunnel stays.
        try await fx.reset(dropTunnels: false)
        pinnedDel.resetCounts()

        var pinnedSucceeded = false
        do {
            try await pinnedDel.load(URL(string: "https://\(Self.homeHost)/from-pinned-sibling")!, in: try XCTUnwrap(pinnedWV))
            pinnedSucceeded = true
        } catch {
            pinnedSucceeded = false
        }
        let afterPinned = try await fx.stats()
        print("[trust-trial] case=08b_shared_default_first warm_bytes=\(afterWarm.otherServer.http_bytes_received) pinned_succeeded=\(pinnedSucceeded) pinned_challenges=\(pinnedDel.serverTrustChallenges) pinned_other_bytes=\(afterPinned.otherServer.http_bytes_received)")
        XCTAssertGreaterThan(afterWarm.otherServer.http_bytes_received, 0)
        XCTAssertEqual(afterPinned.otherServer.http_bytes_received, 0, "The second view's request waits for its own answer")

        win?.isHidden = true; win = nil; unpinnedWV = nil; pinnedWV = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 09. A second visit: the same server again, then the other one behind the same proxy port, then after background notifications

    func test09_Resuming_ServerChangesBehindProxyPort_BetweenVisitsAndAfterBackground() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        let storeID = UUID()
        var store: WKWebsiteDataStore? = WKWebsiteDataStore(forIdentifier: storeID)
        fx.applyConnectProxy(to: try XCTUnwrap(store), domains: [Self.homeHost])
        let delegate = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        var webView: WKWebView? = makeWebView(store: try XCTUnwrap(store), delegate: delegate)
        var window: UIWindow? = makeHostWindow(for: try XCTUnwrap(webView))

        // Visit 1: the expected server (cookie, TLS session cache)
        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        let visit1Challenges = delegate.serverTrustChallenges

        // Visit 2: the tunnel is dropped, the server is the same: is the session resumed, is the view asked again?
        delegate.resetCounts()
        try await fx.reset(dropTunnels: true)
        try await delegate.load(URL(string: "https://\(Self.homeHost)/visit2-true")!, in: try XCTUnwrap(webView))
        let v2Stats = try await fx.stats()
        let visit2Challenges = delegate.serverTrustChallenges

        // Visit 3: behind the same proxy port now the other server (tunnel dropped).
        delegate.resetCounts()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)
        var v3Failed = false
        do {
            try await delegate.load(URL(string: "https://\(Self.homeHost)/visit3-false")!, in: try XCTUnwrap(webView))
        } catch {
            v3Failed = true
        }
        let v3Stats = try await fx.stats()
        let visit3Challenges = delegate.serverTrustChallenges

        // Visit 4: background notifications, the server behind the port changes, foreground notifications.
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await delegate.load(URL(string: "https://\(Self.homeHost)/seed")!, in: try XCTUnwrap(webView))
        NotificationCenter.default.post(name: UIApplication.didEnterBackgroundNotification, object: UIApplication.shared)
        try await Task.sleep(for: .milliseconds(300))
        delegate.resetCounts()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)
        NotificationCenter.default.post(name: UIApplication.willEnterForegroundNotification, object: UIApplication.shared)
        NotificationCenter.default.post(name: UIApplication.didBecomeActiveNotification, object: UIApplication.shared)
        var v4Failed = false
        do {
            try await delegate.load(URL(string: "https://\(Self.homeHost)/visit4-after-bg")!, in: try XCTUnwrap(webView))
        } catch {
            v4Failed = true
        }
        let v4Stats = try await fx.stats()

        print("[trust-trial] case=09_resuming v1_ch=\(visit1Challenges) v2_expected_reused=\(v2Stats.expectedServer.tls_sessions_reused) v2_ch=\(visit2Challenges) v3_failed=\(v3Failed) v3_ch=\(visit3Challenges) v3_other_bytes=\(v3Stats.otherServer.http_bytes_received) v3_cookies=\(v3Stats.otherServer.cookies_seen) v4_failed=\(v4Failed) v4_other_bytes=\(v4Stats.otherServer.http_bytes_received) v4_cookies=\(v4Stats.otherServer.cookies_seen)")
        XCTAssertTrue(v3Failed)
        XCTAssertEqual(v3Stats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(v3Stats.otherServer.cookies_seen, 0)
        XCTAssertTrue(v4Failed)
        XCTAssertEqual(v4Stats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(v4Stats.otherServer.cookies_seen, 0)

        window?.isHidden = true; window = nil; webView = nil; store = nil
        await removePersistentStore(storeID) { false }
    }

    // MARK: - 10. A view on a non-persistent store: the default answer, then the expected key (direct and proxied)

    func test10_NonPersistentStore_DefaultAnswerAndExpectedKey() async throws {
        let fx = try TrialFixture.load()
        let otherDirect = try XCTUnwrap(URL(string: "https://127.0.0.1:\(fx.otherPort)"))

        try await fx.reset(dropTunnels: true)
        let controlStore = WKWebsiteDataStore.nonPersistent()
        let controlDel = TrialWebViewDelegate(policy: .performDefaultHandling)
        let controlWV = makeWebView(store: controlStore, delegate: controlDel)
        let controlWin = makeHostWindow(for: controlWV)
        _ = try? await controlDel.load(otherDirect.appending(path: "api/csrf-token"), in: controlWV)
        let ctrlStats = try await fx.stats()
        controlWin.isHidden = true

        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)
        let directStore = WKWebsiteDataStore.nonPersistent()
        let directDel = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        let directWV = makeWebView(store: directStore, delegate: directDel)
        let directWin = makeHostWindow(for: directWV)
        _ = try? await directDel.load(otherDirect.appending(path: "api/csrf-token"), in: directWV)
        let directPinStats = try await fx.stats()
        directWin.isHidden = true

        try await fx.reset(dropTunnels: true)
        let proxyStore = WKWebsiteDataStore.nonPersistent()
        fx.applyConnectProxy(to: proxyStore, domains: [Self.homeHost])
        let proxyDel = TrialWebViewDelegate(policy: .pinKey(fx.pinnedKeyData))
        let proxyWV = makeWebView(store: proxyStore, delegate: proxyDel)
        let proxyWin = makeHostWindow(for: proxyWV)
        _ = try? await proxyDel.load(URL(string: "https://\(Self.homeHost)/api/csrf-token")!, in: proxyWV)
        let proxyPinStats = try await fx.stats()
        proxyWin.isHidden = true

        print("[trust-trial] case=10_nonpersistent ctrl_ch=\(controlDel.serverTrustChallenges) ctrl_bytes=\(ctrlStats.otherServer.http_bytes_received) key_direct_ch=\(directDel.serverTrustChallenges) key_direct_bytes=\(directPinStats.otherServer.http_bytes_received) key_proxy_ch=\(proxyDel.serverTrustChallenges) key_proxy_bytes=\(proxyPinStats.otherServer.http_bytes_received)")
        XCTAssertGreaterThan(ctrlStats.otherServer.http_bytes_received, 0, "Control: with the default answer the request arrives")
        XCTAssertEqual(directPinStats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(proxyPinStats.otherServer.http_bytes_received, 0)
    }

    // MARK: - 11. URLSession, direct and through the CONNECT proxy

    func test11_URLSession_DirectAndConnectProxy_DefaultAnswerAndExpectedKey() async throws {
        let fx = try TrialFixture.load()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)

        func makeProxyConfig() -> URLSessionConfiguration {
            let cfg = URLSessionConfiguration.ephemeral
            cfg.httpCookieStorage = nil
            cfg.urlCache = nil
            cfg.urlCredentialStorage = nil
            var proxy = ProxyConfiguration(
                httpCONNECTProxy: .hostPort(host: "127.0.0.1", port: NWEndpoint.Port(rawValue: fx.proxyPort) ?? .any)
            )
            proxy.allowFailover = false
            cfg.proxyConfigurations = [proxy]
            return cfg
        }

        func makeRequest(_ url: URL) -> URLRequest {
            var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 10)
            req.setValue("Bearer \(Self.cookieSecret)", forHTTPHeaderField: "Authorization")
            return req
        }

        // Control: the default answer through the CONNECT proxy.
        let ctrlDel = TrialURLSessionDelegate(expectedKey: nil)
        let ctrlSession = URLSession(configuration: makeProxyConfig(), delegate: ctrlDel, delegateQueue: nil)
        defer { ctrlSession.invalidateAndCancel() }
        _ = try await ctrlSession.data(for: makeRequest(URL(string: "https://\(Self.homeHost)/urlsession-ctrl")!))
        let ctrlStats = try await fx.stats()

        // The expected key, direct to the other server
        try await fx.reset(dropTunnels: true)
        let pinDirectDel = TrialURLSessionDelegate(expectedKey: fx.pinnedKeyData)
        let pinDirectCfg = URLSessionConfiguration.ephemeral
        pinDirectCfg.proxyConfigurations = []
        let pinDirectSession = URLSession(configuration: pinDirectCfg, delegate: pinDirectDel, delegateQueue: nil)
        defer { pinDirectSession.invalidateAndCancel() }
        _ = try? await pinDirectSession.data(for: makeRequest(URL(string: "https://127.0.0.1:\(fx.otherPort)/direct-pin")!))
        let pinDirectStats = try await fx.stats()

        // The expected key through the proxy: the expected server, again after a dropped tunnel, then the other server
        try await fx.setRoute(host: Self.homeHost, target: "expected", dropTunnels: true)
        try await fx.reset(dropTunnels: true)
        let pinProxyDel = TrialURLSessionDelegate(expectedKey: fx.pinnedKeyData)
        let pinProxySession = URLSession(configuration: makeProxyConfig(), delegate: pinProxyDel, delegateQueue: nil)
        defer { pinProxySession.invalidateAndCancel() }
        _ = try await pinProxySession.data(for: makeRequest(URL(string: "https://\(Self.homeHost)/true-1")!))

        pinProxyDel.reset()
        try await fx.reset(dropTunnels: true)
        _ = try await pinProxySession.data(for: makeRequest(URL(string: "https://\(Self.homeHost)/true-2")!))
        let trueResumeStats = try await fx.stats()
        let trueResumeChallenges = pinProxyDel.challenges

        pinProxyDel.reset()
        try await fx.setRoute(host: Self.homeHost, target: "other", dropTunnels: true)
        try await fx.reset(dropTunnels: true)
        _ = try? await pinProxySession.data(for: makeRequest(URL(string: "https://\(Self.homeHost)/after-switch")!))
        let switchStats = try await fx.stats()

        print("[trust-trial] case=11_urlsession ctrl_bytes=\(ctrlStats.otherServer.http_bytes_received) ctrl_cookies=\(ctrlStats.otherServer.cookies_seen) pin_direct_ch=\(pinDirectDel.challenges) pin_direct_bytes=\(pinDirectStats.otherServer.http_bytes_received) expected_resume_reused=\(trueResumeStats.expectedServer.tls_sessions_reused) expected_resume_ch=\(trueResumeChallenges) switch_ch=\(pinProxyDel.challenges) switch_other_bytes=\(switchStats.otherServer.http_bytes_received)")
        XCTAssertGreaterThan(ctrlStats.otherServer.http_bytes_received, 0)
        XCTAssertGreaterThanOrEqual(ctrlStats.otherServer.cookies_seen, 1)
        XCTAssertEqual(pinDirectStats.otherServer.http_bytes_received, 0)
        XCTAssertEqual(switchStats.otherServer.http_bytes_received, 0)
    }
}
