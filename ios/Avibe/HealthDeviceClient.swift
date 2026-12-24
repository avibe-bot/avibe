import Foundation

/// How Health's uploads go once its device is on a device link (#4510 D7).
/// In the foreground through the request loop, on the instance's own route;
/// in the background (the App not active) through the background session,
/// over the instance's public address, with the link's bearer.
struct HealthLinkTransport {
    let bearer: String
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

    private lazy var session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.timeoutIntervalForRequest = 35
        return URLSession(configuration: config, delegate: self, delegateQueue: nil)
    }()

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
            }
        }
        // A link-only device has no legacy bearer: nothing goes to the legacy
        // paths, whatever the link provider said.
        if let credential, HealthDeviceIdentity.isLinkOnly(credential: credential) {
            throw HealthSyncError.code("link_unavailable")
        }
        var request = URLRequest(url: try Self.url(origin: origin, path: path))
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if let credential { request.setValue("Bearer " + credential, forHTTPHeaderField: "Authorization") }
        if let body {
            let data = try JSONSerialization.data(withJSONObject: body)
            guard data.count <= 256 * 1024 else { throw HealthSyncError.code("invalid_payload") }
            request.httpBody = data
        }
        let (data, response) = try await session.data(for: request)
        return try Self.response(data: data, response: response)
    }

    /// Health's days over its link; every other legacy path is closed there.
    @MainActor
    static func overLink(_ transport: HealthLinkTransport, method: String, path: String,
                         body: [String: Any]?) async throws -> [String: Any] {
        guard method == "PUT", path == "/api/mobile/device/v1/health/days", let body else {
            throw HealthSyncError.code("not_connected")
        }
        guard transport.authorizes(body) else { throw HealthSyncError.code("link_unavailable") }
        guard let response = await transport.send(body) else { throw HealthSyncError.code("network_unavailable") }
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

/// Files remain in the durable outbox until the instance acknowledges them.
/// Delegates also run after iOS relaunches the app for a background transfer.
protocol HealthUploading: AnyObject {
    var onComplete: (@MainActor (String, Result<[String: Any], Error>) async -> Void)? { get set }
    func reconnect()
    func upload(id: String, file: URL, identity: HealthDeviceIdentity) async throws
    func invalidate()
    func cancelAll() async
}

final class HealthBackgroundUploader: NSObject, HealthUploading, URLSessionDataDelegate, URLSessionTaskDelegate {
    static let identifier = "bot.avibe.ios.health.upload"
    /// Set by the App: once the device is on a link, uploads carry the
    /// link's bearer to the link's Health path.
    @MainActor var link: HealthLinkProvider?
    /// Set by the App: the instance's typed refusal of a link credential a
    /// background upload carried (that exact bearer).
    @MainActor var onLinkRefused: (@MainActor (_ bearer: String, _ updateRequired: Bool) -> Void)?
    var onComplete: (@MainActor (String, Result<[String: Any], Error>) async -> Void)?
    var systemCompletion: (() -> Void)?
    private var received: [Int: Data] = [:]
    /// Background completions in order; what iOS waits for before it may
    /// suspend the process. Read and replaced on the main thread only (the
    /// session's delegate queue is the main queue).
    private var processingTask: Task<Void, Never>?
    /// Foreground sends over the link, in order, apart from that barrier.
    @MainActor private var frontTask: Task<Void, Never>?
    private let generationLock = NSLock()
    private var generation = UUID()
    private lazy var session: URLSession = {
        let config = URLSessionConfiguration.background(withIdentifier: Self.identifier)
        config.httpShouldSetCookies = false
        config.httpCookieStorage = nil
        config.urlCache = nil
        config.sessionSendsLaunchEvents = true
        config.isDiscretionary = false
        return URLSession(configuration: config, delegate: self, delegateQueue: .main)
    }()

    func reconnect() { _ = session }

    func upload(id: String, file: URL, identity: HealthDeviceIdentity) async throws {
        let token = generationLock.withLock { generation }
        let tasks = await session.allTasks
        guard !tasks.contains(where: { $0.taskDescription == id }) else { return }
        // Prepared first; then the route, the authority and the task are one
        // decision on the main actor, with nothing suspending between them.
        // What the file holds: a body, definitely unusable (missing, or read
        // but not a JSON object), or not readable just now (kept, retried).
        enum Payload { case body([String: Any]), unusable, unreadable }
        let payload: Payload
        do {
            let data = try Data(contentsOf: file)
            // Read, but no object with something in it: only this entry fails.
            if let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], !object.isEmpty {
                payload = .body(object)
            } else {
                payload = .unusable
            }
        } catch CocoaError.fileReadNoSuchFile, CocoaError.fileNoSuchFile {
            payload = .unusable
        } catch {
            // Any other read failure may pass (protection, access): retried.
            payload = .unreadable
        }
        let body: [String: Any]
        if case .body(let parsed) = payload { body = parsed } else { body = [:] }
        try await MainActor.run {
            let route = link?(identity.origin, identity.credential) ?? .legacy
            switch route {
            case .legacy:
                try startTransfer(id: id, file: file, token: token, request: Self.legacyRequest(identity))
            case .unavailable:
                throw HealthSyncError.code("link_unavailable")
            case .link(let linked):
                if case .unreadable = payload { throw HealthSyncError.code("link_unavailable") }
                guard case .body = payload else {
                    // A queued file that cannot be read is dropped (terminal for
                    // that entry only), never left blocking the queue.
                    let previous = frontTask
                    frontTask = Task { @MainActor in
                        await previous?.value
                        await self.onComplete?(id, .failure(HealthSyncError.http(400, "unreadable_upload", nil)))
                    }
                    return
                }
                if linked.foreground {
                    // In front: on the instance's own route, never the tunnel.
                    try sendInFront(id: id, body: body, transport: linked, token: token)
                    return
                }
                guard linked.authorizes(body),
                      let url = DeviceChannelClient.url(origin: identity.origin, path: .healthDays)
                else {
                    throw HealthSyncError.code("link_unavailable")
                }
                var request = URLRequest(url: url)
                request.httpMethod = "PUT"
                request.setValue("application/json", forHTTPHeaderField: "Content-Type")
                request.setValue("Bearer " + linked.bearer, forHTTPHeaderField: "Authorization")
                request.setValue("no-store", forHTTPHeaderField: "Cache-Control")
                try startTransfer(id: id, file: file, token: token, request: request)
            }
        }
    }

    private static func legacyRequest(_ identity: HealthDeviceIdentity) throws -> URLRequest {
        guard !identity.isLinkOnly else { throw HealthSyncError.code("link_unavailable") }
        var request = URLRequest(url: try HealthDeviceClient.url(origin: identity.origin,
                                                                 path: "/api/mobile/device/v1/health/days"))
        request.httpMethod = "PUT"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("Bearer " + identity.credential, forHTTPHeaderField: "Authorization")
        return request
    }

    private func startTransfer(id: String, file: URL, token: UUID, request: URLRequest) throws {
        try generationLock.withLock {
            guard token == generation else { throw HealthSyncError.code("connection_changed") }
            let task = session.uploadTask(with: request, fromFile: file)
            task.taskDescription = id
            task.resume()
        }
    }

    /// A queued entry sent in the foreground over the link; its answer
    /// reaches `onComplete` like a background transfer's.
    @MainActor
    private func sendInFront(id: String, body: [String: Any], transport: HealthLinkTransport, token: UUID) throws {
        guard !body.isEmpty else { throw HealthSyncError.code("invalid_payload") }
        let previous = frontTask
        frontTask = Task { @MainActor in
            await previous?.value
            guard self.generationLock.withLock({ token == self.generation }) else { return }
            let result: Result<[String: Any], Error>
            do {
                result = .success(try await HealthDeviceClient.overLink(
                    transport, method: "PUT", path: "/api/mobile/device/v1/health/days", body: body
                ))
            } catch {
                result = .failure(error)
            }
            await self.onComplete?(id, result)
        }
    }

    func invalidate() { generationLock.withLock { generation = UUID() } }

    func cancelAll() async {
        invalidate()
        for task in await session.allTasks { task.cancel() }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        // Response envelopes contain status only. Bound retained data as well.
        if (received[dataTask.taskIdentifier]?.count ?? 0) + data.count <= 256 * 1024 {
            received[dataTask.taskIdentifier, default: Data()].append(data)
        } else { dataTask.cancel() }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        let data = received.removeValue(forKey: task.taskIdentifier) ?? Data()
        guard let id = task.taskDescription else { return }
        let overLink = task.originalRequest?.url?.path == DeviceChannelPath.healthDays.rawValue
        let result = Result { () throws -> [String: Any] in
            if let error { throw error }
            do {
                return try HealthDeviceClient.response(data: data, response: task.response)
            } catch HealthSyncError.http(let status, _, _) where overLink && [401, 403].contains(status) {
                // The link's own refusal: the link layer decides, the entry stays.
                throw HealthSyncError.code("link_refused")
            }
        }
        // The instance's typed word that this exact credential is gone goes
        // to the link layer, which retires it.
        if overLink, let http = task.response as? HTTPURLResponse,
           let bearer = task.originalRequest?.value(forHTTPHeaderField: "Authorization")
               .flatMap({ $0.hasPrefix("Bearer ") ? String($0.dropFirst(7)) : nil })
        {
            let answer = DeviceChannelResponse(
                status: http.statusCode,
                body: (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                retryAfter: nil
            )
            if answer.retiresCredential || http.statusCode == 426 {
                Task { @MainActor in self.onLinkRefused?(bearer, http.statusCode == 426) }
            }
        }
        let previous = processingTask
        processingTask = Task { @MainActor in
            await previous?.value
            await self.onComplete?(id, result)
        }
    }

    func urlSessionDidFinishEvents(forBackgroundURLSession session: URLSession) {
        let processing = processingTask
        Task { @MainActor in
            // Persist upload ACKs before telling iOS it may suspend this process.
            await processing?.value
            let completion = self.systemCompletion
            self.systemCompletion = nil
            completion?()
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) { completionHandler(nil) }
}
