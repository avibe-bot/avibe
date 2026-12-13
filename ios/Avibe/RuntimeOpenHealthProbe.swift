import Foundation
import Network

/// Whether an instance's unauthenticated `GET <origin>/health` probe reports
/// that the service is migrating its database.
enum RuntimeOpenHealthProbeResult: Equatable, Sendable {
    /// A parsed JSON object on an HTTP answer had `phase == "database_migrating"`.
    case migrating
    /// A parsed JSON object on an HTTP answer lacked `phase == "database_migrating"`.
    case notMigrating
    /// No parsed JSON HTTP answer from the origin (transport error, timeout,
    /// cancellation, redirect refusal, oversized body, `.unavailable` route,
    /// non-JSON body, or gateway 502/504). Keeps the current migrating state.
    case unknown
}

/// Probes an instance's unauthenticated health endpoint during a slow open.
protocol RuntimeOpenHealthProbing: Sendable {
    func probe(
        instanceURL: URL,
        route: DeviceChannelRoute
    ) async -> RuntimeOpenHealthProbeResult
}

/// Static probe result, for tests that do not exercise live HTTP health checks.
struct StaticRuntimeOpenHealthProbe: RuntimeOpenHealthProbing {
    let result: RuntimeOpenHealthProbeResult

    init(_ result: RuntimeOpenHealthProbeResult) {
        self.result = result
    }

    func probe(
        instanceURL: URL,
        route: DeviceChannelRoute
    ) async -> RuntimeOpenHealthProbeResult {
        result
    }
}

/// Live unauthenticated `GET <origin>/health` probe over the same route
/// (direct listener proxy or tunnel) that the open attempt uses.
///
/// Sends no cookies, authorization headers, or credentials of any kind,
/// refuses all redirects and HTTP authentication challenges, enforces a tight
/// timeout and response body size cap, and classifies a response as migrating
/// iff the strictly parsed JSON object carries `phase == "database_migrating"`.
struct LiveRuntimeOpenHealthProbe: RuntimeOpenHealthProbing {
    // Known-by-design: probes the already auth-exempt `/health` endpoint rather
    // than `/ready` (which requires the remote-access session cookie on remote
    // origins). The backend emits optional `"phase": "database_migrating"` on
    // `/health` while migrating; older backends without it classify as `.notMigrating`.
    static let probePath = "/health"
    static let migratingPhaseValue = "database_migrating"
    static let timeout: TimeInterval = 3
    static let maxResponseBytes = 4096

    private let timeout: TimeInterval
    private let protocolClasses: [AnyClass]

    init(
        timeout: TimeInterval = LiveRuntimeOpenHealthProbe.timeout,
        protocolClasses: [AnyClass] = []
    ) {
        self.timeout = timeout
        self.protocolClasses = protocolClasses
    }

    /// Builds `<origin>/health` strictly from `instanceURL`'s origin.
    /// Rejects non-HTTPS origins other than loopback test servers and strips
    /// any path, query, fragment, or userinfo.
    static func healthURL(for instanceURL: URL) -> URL? {
        guard let origin = WebOrigin(url: instanceURL, requiresHTTPS: false) else {
            return nil
        }
        let isLoopback = origin.host == "127.0.0.1"
            || origin.host == "localhost"
            || origin.host == "::1"
        guard origin.scheme == "https" || (origin.scheme == "http" && isLoopback) else {
            return nil
        }
        var components = URLComponents()
        components.scheme = origin.scheme
        components.host = origin.host
        components.port = origin.port
        components.path = Self.probePath
        return components.url
    }

    /// Classifies one `/health` response body regardless of HTTP status.
    /// Migrating iff the body is a bounded JSON object with string field
    /// `phase == "database_migrating"`; any other valid JSON object is
    /// `.notMigrating`; empty, oversized, or non-JSON bodies are `.unknown`.
    static func parseResponse(data: Data) -> RuntimeOpenHealthProbeResult {
        guard !data.isEmpty, data.count <= maxResponseBytes else {
            return .unknown
        }
        guard
            let json = try? JSONSerialization.jsonObject(with: data),
            let object = json as? [String: Any]
        else {
            return .unknown
        }
        guard let phase = object["phase"] as? String, phase == migratingPhaseValue else {
            return .notMigrating
        }
        return .migrating
    }

    /// Ephemeral, cookie-free, credential-free, cache-free configuration using
    /// the exact route (tunnel or direct listener CONNECT proxy) of the open.
    static func sessionConfiguration(
        route: DeviceChannelRoute,
        timeout: TimeInterval = LiveRuntimeOpenHealthProbe.timeout,
        protocolClasses: [AnyClass] = []
    ) -> URLSessionConfiguration {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.httpCookieAcceptPolicy = .never
        configuration.urlCache = nil
        configuration.urlCredentialStorage = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        configuration.waitsForConnectivity = false
        configuration.timeoutIntervalForRequest = timeout
        configuration.timeoutIntervalForResource = timeout
        if case .listener(let port, let allowsFailover) = route,
           let endpointPort = NWEndpoint.Port(rawValue: port)
        {
            var proxy = ProxyConfiguration(
                httpCONNECTProxy: .hostPort(host: "127.0.0.1", port: endpointPort)
            )
            proxy.allowFailover = allowsFailover
            configuration.proxyConfigurations = [proxy]
        }
        if !protocolClasses.isEmpty {
            configuration.protocolClasses = protocolClasses + (configuration.protocolClasses ?? [])
        }
        return configuration
    }

    func probe(
        instanceURL: URL,
        route: DeviceChannelRoute
    ) async -> RuntimeOpenHealthProbeResult {
        guard !Task.isCancelled,
              route != .unavailable,
              let url = Self.healthURL(for: instanceURL)
        else {
            return .unknown
        }
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.cachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        request.timeoutInterval = timeout
        request.httpShouldHandleCookies = false
        request.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        request.setValue("application/json", forHTTPHeaderField: "Accept")

        let configuration = Self.sessionConfiguration(
            route: route,
            timeout: timeout,
            protocolClasses: protocolClasses
        )
        let delegate = ProbeDelegate(maxBytes: Self.maxResponseBytes)
        let session = URLSession(
            configuration: configuration,
            delegate: delegate,
            delegateQueue: nil
        )
        let task = session.dataTask(with: request)
        task.resume()
        defer { session.invalidateAndCancel() }

        let outcome = await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                delegate.attach(continuation)
            }
        } onCancel: {
            task.cancel()
            delegate.cancel()
            session.invalidateAndCancel()
        }
        guard
            !Task.isCancelled,
            let (data, response) = outcome,
            !(300...399).contains(response.statusCode),
            response.statusCode != 502,
            response.statusCode != 504
        else {
            return .unknown
        }
        return Self.parseResponse(data: data)
    }

    private final class ProbeDelegate: NSObject, URLSessionDataDelegate, @unchecked Sendable {
        private let maxBytes: Int
        private let lock = NSLock()
        private var data = Data()
        private var rejected = false
        private var finished = false
        private var outcome: (Data, HTTPURLResponse)?
        private var continuation: CheckedContinuation<(Data, HTTPURLResponse)?, Never>?

        init(maxBytes: Int) {
            self.maxBytes = maxBytes
        }

        func attach(_ continuation: CheckedContinuation<(Data, HTTPURLResponse)?, Never>) {
            let immediate: ((Data, HTTPURLResponse)?)? = lock.withLock {
                if finished {
                    return .some(outcome)
                }
                self.continuation = continuation
                return nil
            }
            if let immediate {
                continuation.resume(returning: immediate)
            }
        }

        func cancel() {
            lock.withLock { rejected = true }
            finish(nil)
        }

        private func finish(_ value: (Data, HTTPURLResponse)?) {
            let waiter: CheckedContinuation<(Data, HTTPURLResponse)?, Never>? = lock.withLock {
                guard !finished else { return nil }
                finished = true
                outcome = value
                let cont = continuation
                continuation = nil
                return cont
            }
            waiter?.resume(returning: value)
        }

        func urlSession(
            _ session: URLSession,
            didReceive challenge: URLAuthenticationChallenge,
            completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
        ) {
            if challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust {
                completionHandler(.performDefaultHandling, nil)
            } else {
                completionHandler(.cancelAuthenticationChallenge, nil)
            }
        }

        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            didReceive challenge: URLAuthenticationChallenge,
            completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
        ) {
            if challenge.protectionSpace.authenticationMethod == NSURLAuthenticationMethodServerTrust {
                completionHandler(.performDefaultHandling, nil)
            } else {
                completionHandler(.cancelAuthenticationChallenge, nil)
            }
        }

        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            willPerformHTTPRedirection response: HTTPURLResponse,
            newRequest request: URLRequest,
            completionHandler: @escaping (URLRequest?) -> Void
        ) {
            lock.withLock { rejected = true }
            completionHandler(nil)
            task.cancel()
            finish(nil)
        }

        func urlSession(
            _ session: URLSession,
            dataTask: URLSessionDataTask,
            didReceive response: URLResponse,
            completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
        ) {
            guard let http = response as? HTTPURLResponse,
                  !(300...399).contains(http.statusCode),
                  response.expectedContentLength <= Int64(maxBytes)
            else {
                lock.withLock { rejected = true }
                completionHandler(.cancel)
                finish(nil)
                return
            }
            completionHandler(.allow)
        }

        func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive chunk: Data) {
            let exceeded: Bool = lock.withLock {
                guard !finished, !rejected else { return false }
                if data.count + chunk.count > maxBytes {
                    rejected = true
                    return true
                }
                data.append(chunk)
                return false
            }
            if exceeded {
                dataTask.cancel()
                finish(nil)
            }
        }

        func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
            let value: (Data, HTTPURLResponse)? = lock.withLock {
                guard !rejected, error == nil, let http = task.response as? HTTPURLResponse else {
                    return nil
                }
                return (data, http)
            }
            finish(value)
        }
    }
}
