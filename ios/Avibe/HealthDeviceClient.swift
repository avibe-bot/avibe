import Foundation

/// How Health's uploads go once its device is on a device link (#4510 D7).
/// In the foreground through the request loop on the secure device route.
/// When that route cannot be used, the durable outbox retains its entries.
struct HealthLinkTransport {
    let foreground: Bool
    /// Whether this body may go now: its frozen grant is the current one,
    /// on this exact link. Checked as it is sent.
    let authorizes: @MainActor (_ body: [String: Any]) -> Bool
    let send: @MainActor (_ body: [String: Any]) async -> DeviceChannelResponse?
}

/// For one Health device (its origin and legacy credential): the shipped
/// legacy paths (not on a link), its link, or nothing for now (on a link
/// that cannot be used yet: never the legacy paths again).
enum HealthLinkRoute {
    case legacy
    case link(HealthLinkTransport)
    case unavailable
    case waitingForSecureConnection
}

typealias HealthLinkProvider = @MainActor (_ origin: String, _ credential: String) -> HealthLinkRoute

protocol HealthDeviceRequesting {
    func request(origin: String, credential: String?, method: String,
                 path: String, body: [String: Any]?) async throws -> [String: Any]
}

/// Dedicated session: cookies, URL cache, redirects and browser auth are disabled.
final class HealthDeviceClient: NSObject, HealthDeviceRequesting, URLSessionTaskDelegate {
    /// Set by the App: once the device is on a link, its uploads go there
    /// and nothing goes to the legacy paths.
    @MainActor var link: HealthLinkProvider?
    @MainActor var secureRoute: (String) -> DeviceChannelRoute = { _ in .unavailable }

    static func url(origin: String, path: String) throws -> URL {
        guard let base = URL(string: origin), let host = base.host, !host.isEmpty,
              base.path.isEmpty || base.path == "/", base.user == nil, base.password == nil,
              base.query == nil, base.fragment == nil,
              base.scheme == "https" || (base.scheme == "http" && ["127.0.0.1", "localhost", "::1"].contains(base.host ?? "")),
              path.hasPrefix("/api/mobile/device/v1/"),
              let decoded = path.removingPercentEncoding, decoded == path,
              !path.contains("?"), !path.contains("#"), !path.contains("\\"),
              !path.split(separator: "/").contains(where: { $0 == ".." || $0 == "." }) else {
            throw HealthSyncError.code("invalid_target")
        }
        return base.appendingPathComponent(String(path.dropFirst()))
    }

    func request(origin: String, credential: String?, method: String,
                 path: String, body: [String: Any]?) async throws -> [String: Any] {
        if let credential, let route = await MainActor.run(body: { link?(origin, credential) }) {
            switch route {
            case .legacy: break
            case .link(let transport): return try await Self.overLink(transport, method: method, path: path, body: body)
            case .unavailable: throw HealthSyncError.code("link_unavailable")
            case .waitingForSecureConnection: throw HealthSyncError.code("secure_connection_required")
            }
        }
        // A link-only device has no legacy bearer: nothing goes to the legacy
        // paths, whatever the link provider said.
        if let credential, HealthDeviceIdentity.isLinkOnly(credential: credential) {
            throw HealthSyncError.code("link_unavailable")
        }
        return try await sendLegacy(origin: origin, credential: credential, method: method, path: path, body: body)
    }

    @MainActor
    private func sendLegacy(origin: String, credential: String?, method: String,
                            path: String, body: [String: Any]?) async throws -> [String: Any] {
        let route = secureRoute(origin)
        guard let proxy = route.secureProxy else { throw HealthSyncError.code("secure_connection_required") }
        let request = try Self.legacyRequest(origin: origin, credential: credential, method: method, path: path, body: body)
        guard request.url?.scheme == "https" else { throw HealthSyncError.code("invalid_target") }
        let session = URLSession(configuration: try DeviceChannelClient.configuration(proxy: proxy, timeout: 35),
                                 delegate: self, delegateQueue: nil)
        guard let reservation = proxy.attach(session) else {
            session.invalidateAndCancel()
            throw HealthSyncError.code("secure_connection_required")
        }
        defer { proxy.detach(reservation) }
        return try await Self.perform(request, session: session)
    }

    private static func legacyRequest(origin: String, credential: String?, method: String,
                                      path: String, body: [String: Any]?) throws -> URLRequest {
        var request = URLRequest(url: try Self.url(origin: origin, path: path))
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let credential { request.setValue("Bearer " + credential, forHTTPHeaderField: "Authorization") }
        if let body {
            let data = try JSONSerialization.data(withJSONObject: body)
            guard data.count <= 256 * 1024 else { throw HealthSyncError.code("invalid_payload") }
            request.httpBody = data
        }
        return request
    }

    private static func perform(_ request: URLRequest, session: URLSession) async throws -> [String: Any] {
        defer { session.finishTasksAndInvalidate() }
        let (data, response) = try await session.data(for: request)
        return try Self.response(data: data, response: response)
    }

    #if DEBUG
    /// The local HTTP fixture exercises the shared request, response and
    /// session policy without installing a simulator TLS identity.
    func requestOnLoopbackFixture(origin: String, credential: String?, method: String,
                                  path: String, body: [String: Any]?) async throws -> [String: Any] {
        let request = try Self.legacyRequest(origin: origin, credential: credential, method: method, path: path, body: body)
        guard request.url?.scheme == "http", let host = request.url?.host,
              ["127.0.0.1", "::1"].contains(host) else { throw HealthSyncError.code("invalid_target") }
        let session = URLSession(configuration: DeviceChannelClient.ephemeralConfiguration(timeout: 35),
                                 delegate: self, delegateQueue: nil)
        return try await Self.perform(request, session: session)
    }
    #endif

    /// Health's days over its link; every other legacy path is closed there.
    @MainActor
    static func overLink(_ transport: HealthLinkTransport, method: String, path: String,
                         body: [String: Any]?) async throws -> [String: Any] {
        guard method == "PUT", path == "/api/mobile/device/v1/health/days", let body else {
            throw HealthSyncError.code("not_connected")
        }
        guard transport.foreground else { throw HealthSyncError.code("secure_connection_required") }
        guard transport.authorizes(body) else { throw HealthSyncError.code("link_unavailable") }
        guard let response = await transport.send(body) else { throw HealthSyncError.code("secure_connection_required") }
        // The link's own refusal is the link layer's to decide: the entry
        // stays (never terminal for Health's data).
        if [401, 403].contains(response.status) { throw HealthSyncError.code("link_refused") }
        guard (200..<300).contains(response.status) else {
            let code = response.errorCode ?? (response.body?["error"] as? [String: Any])?["code"] as? String ?? "internal"
            throw HealthSyncError.http(response.status, code, response.retryAfter)
        }
        guard let answer = response.body else { throw HealthSyncError.code("invalid_response") }
        return answer
    }

    static func response(data: Data, response: URLResponse?) throws -> [String: Any] {
        guard let response = response as? HTTPURLResponse else { throw HealthSyncError.code("internal") }
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
        guard (200..<300).contains(response.statusCode) else {
            let code = json["code"] as? String
                ?? (json["error"] as? [String: Any])?["code"] as? String ?? "internal"
            let retry = Self.retryDelay(response.value(forHTTPHeaderField: "Retry-After"))
            throw HealthSyncError.http(response.statusCode, code, retry)
        }
        guard !data.isEmpty, (try? JSONSerialization.jsonObject(with: data)) is [String: Any] else {
            throw HealthSyncError.code("invalid_response")
        }
        return json
    }

    static func retryDelay(_ value: String?, now: Date = Date()) -> TimeInterval? {
        guard let value else { return nil }
        if let seconds = TimeInterval(value), seconds.isFinite { return max(0, seconds) }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "EEE, dd MMM yyyy HH:mm:ss zzz"
        return formatter.date(from: value).map { max(0, $0.timeIntervalSince(now)) }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

/// Files remain in the durable outbox until the secure foreground request is acknowledged.
/// The retired system session is reopened to cancel jobs from older builds.
protocol HealthUploading: AnyObject {
    var onComplete: (@MainActor (String, Result<[String: Any], Error>) async -> Void)? { get set }
    func reconnect()
    func upload(id: String, file: URL, identity: HealthDeviceIdentity) async throws
    func invalidate()
    func cancelAll() async
}

final class HealthBackgroundUploader: NSObject, HealthUploading, URLSessionDataDelegate, URLSessionTaskDelegate {
    static let identifier = "bot.avibe.ios.health.upload"
    private let foregroundClient = HealthDeviceClient()
    private let legacySession: URLSession?

    init(legacySession: URLSession? = nil) {
        self.legacySession = legacySession
        super.init()
    }
    @MainActor var link: HealthLinkProvider? {
        get { foregroundClient.link }
        set { foregroundClient.link = newValue }
    }
    @MainActor var secureRoute: (String) -> DeviceChannelRoute {
        get { foregroundClient.secureRoute }
        set { foregroundClient.secureRoute = newValue }
    }
    var onComplete: (@MainActor (String, Result<[String: Any], Error>) async -> Void)?
    var systemCompletion: (() -> Void)?
    @MainActor private var frontTask: Task<Void, Never>?
    private let generationLock = NSLock()
    private var generation = UUID()
    // The old identifier is reopened only to cancel and drain callbacks from
    // jobs submitted by older builds. None of its responses are trusted ACKs.
    private lazy var session: URLSession = {
        if let legacySession { return legacySession }
        let config = URLSessionConfiguration.background(withIdentifier: Self.identifier)
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.sessionSendsLaunchEvents = true
        return URLSession(configuration: config, delegate: self, delegateQueue: .main)
    }()

    func reconnect() {
        let legacy = session
        Task { for task in await legacy.allTasks { task.cancel() } }
    }

    func upload(id: String, file: URL, identity: HealthDeviceIdentity) async throws {
        let token = generationLock.withLock { generation }
        // A previous build may have submitted the same file. Do not process
        // that task's result, and wait to retry until its cancellation settles.
        let legacy = await session.allTasks
        for task in legacy { task.cancel() }
        guard legacy.isEmpty else { throw HealthSyncError.code("secure_connection_required") }
        let prepared = Result { () throws -> [String: Any] in
            let data: Data
            do {
                data = try Data(contentsOf: file)
            } catch CocoaError.fileReadNoSuchFile, CocoaError.fileNoSuchFile {
                throw HealthSyncError.http(400, "unreadable_upload", nil)
            } catch {
                throw HealthSyncError.code("link_unavailable")
            }
            guard let body = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], !body.isEmpty else {
                throw HealthSyncError.http(400, "unreadable_upload", nil)
            }
            return body
        }
        await MainActor.run {
            let previous = frontTask
            frontTask = Task { @MainActor in
                await previous?.value
                guard self.generationLock.withLock({ token == self.generation }) else { return }
                let result: Result<[String: Any], Error>
                do {
                    let body = try prepared.get()
                    result = .success(try await self.foregroundClient.request(
                        origin: identity.origin, credential: identity.credential,
                        method: "PUT", path: "/api/mobile/device/v1/health/days", body: body
                    ))
                } catch {
                    result = .failure(error)
                }
                guard self.generationLock.withLock({ token == self.generation }) else { return }
                await self.onComplete?(id, result)
            }
        }
    }

    func invalidate() { generationLock.withLock { generation = UUID() } }

    func cancelAll() async {
        invalidate()
        for task in await session.allTasks { task.cancel() }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        // No response from the retired background transport can acknowledge an entry.
        dataTask.cancel()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        // Old completions are deliberately quarantined; the outbox still owns the file.
    }

    func urlSessionDidFinishEvents(forBackgroundURLSession session: URLSession) {
        let completion = systemCompletion
        systemCompletion = nil
        completion?()
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}
