import CryptoKit
import Foundation
import Network
import Security

/// The device channel's link, the App half (#4510,
/// docs/plans/device-channel.md, "Link on first open after sign-in"): a
/// bearer of this iPhone's own, made here and never shown to the page, that
/// the instance's device channel knows for this account, instance and
/// installation. The page asks for a challenge (`device.linkChallenge`),
/// has the instance issue a one-use code for it, and hands the code back
/// (`device.linkRedeem`); native redeems it with the instance itself.
enum DeviceChannelRelease {
    /// Whether this build announces `deviceLink` and answers its methods.
    /// Off until the whole App half (link, claim loop, schedules, Health and
    /// the request push) is on master: an instance treats an App that
    /// announces it as v1 and stops using the old schedule bridge for it.
    static let shipsV1 = false
}

enum DeviceLinkEncoding {
    static func base64url(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }

    /// Unpadded base64url of exactly `length` characters.
    static func isBase64url(_ value: String, length: Int) -> Bool {
        value.utf8.count == length && value.utf8.allSatisfy { byte in
            (byte >= 0x41 && byte <= 0x5A) || (byte >= 0x61 && byte <= 0x7A)
                || (byte >= 0x30 && byte <= 0x39) || byte == 0x2D || byte == 0x5F
        }
    }

    /// `base64url(SHA256(ASCII(bearer)))`: all the page ever sees of a bearer.
    static func challenge(for bearer: String) -> String {
        base64url(Data(SHA256.hash(data: Data(bearer.utf8))))
    }

    static func random(bytes count: Int) -> String? {
        var bytes = [UInt8](repeating: 0, count: count)
        guard SecRandomCopyBytes(kSecRandomDefault, count, &bytes) == errSecSuccess else {
            return nil
        }
        return base64url(Data(bytes))
    }
}

/// A link this iPhone holds with one instance.
struct DeviceLinkCredential: Codable, Equatable {
    let bearer: String
    let deviceID: String
    let linkEpoch: Int
    /// The App version that made it. The first open after an update links
    /// again, with this bearer, and the instance rotates it.
    let shellVersion: String
}

/// A bearer offered to the instance (its challenge went to the page) and
/// not known to be installed yet.
struct DeviceLinkCandidate: Codable, Equatable {
    let bearer: String
    let attempt: String
    /// A redeem carried it and no answer came back: the instance may have
    /// installed it. Asked about once (manifest) before another is made.
    var sent: Bool
    /// When its challenge went out.
    let issuedAt: Date
    /// The exact code the redeem carrying it was sent with, recorded before
    /// it was sent: the only thing that closes that admission if the
    /// redeem's outcome is never learned (`DELETE /link {code}`).
    var code: String?
}

struct DeviceLinkRecord: Codable, Equatable {
    let accountID: String
    let instanceID: String
    let origin: String
    let installationID: String
    var current: DeviceLinkCredential?
    var candidate: DeviceLinkCandidate?
}

/// A link this iPhone ended (the person signed out, another account signed
/// in, the instance left the account) that its instance has not confirmed
/// withdrawn yet. Its bearer has one use left: `DELETE /api/device/v1/link`.
/// No new link to that instance is attempted while it waits.
struct DeviceLinkRevoke: Codable, Equatable {
    let accountID: String
    let instanceID: String
    let origin: String
    let installationID: String
    /// The ended link's epoch; nil for a candidate the instance may hold.
    let linkEpoch: Int?
    let bearer: String
    /// For a candidate: the code of the redeem that carried it. Its
    /// withdrawal closes that exact admission as well, so it can no longer
    /// install the bearer, whichever reaches the instance first.
    let code: String?
}

struct DeviceLinkState: Codable, Equatable {
    var links: [DeviceLinkRecord] = []
    var revokes: [DeviceLinkRevoke] = []

    var isEmpty: Bool { links.isEmpty && revokes.isEmpty }

    /// Ends `record`: its bearers (the current one, and a candidate the
    /// instance may hold) wait for their withdrawal.
    mutating func retire(_ record: DeviceLinkRecord) {
        links.removeAll { $0.accountID == record.accountID && $0.instanceID == record.instanceID }
        var ended: [(bearer: String, epoch: Int?, code: String?)] =
            record.current.map { [($0.bearer, $0.linkEpoch, nil)] } ?? []
        // A candidate a redeem carried may be live, or become live while
        // that redeem is still on its way: it is withdrawn as well, with the
        // code that closes its admission.
        if let candidate = record.candidate, candidate.sent {
            ended.append((candidate.bearer, nil, candidate.code))
        }
        for (bearer, epoch, code) in ended where !revokes.contains(where: { $0.bearer == bearer }) {
            revokes.append(DeviceLinkRevoke(
                accountID: record.accountID, instanceID: record.instanceID, origin: record.origin,
                installationID: record.installationID, linkEpoch: epoch, bearer: bearer, code: code
            ))
        }
    }
}

enum DeviceLinkStoreError: Error, Equatable {
    /// The Keychain cannot be read before the first unlock.
    case locked
    case unavailable
    /// The item is there but unreadable as links: nothing in it can be used.
    case corrupt
}

protocol DeviceLinkStoring {
    func load() throws -> DeviceLinkState
    func save(_ state: DeviceLinkState) throws
}

/// One App-private Keychain item for every link and pending withdrawal:
/// this device only, never synchronized, never shared with the
/// notification service.
struct DeviceLinkKeychainStore: DeviceLinkStoring {
    private let itemAccess: PushKeychainItemAccessing

    init(itemAccess: PushKeychainItemAccessing = SystemPushKeychainItemAccess()) {
        self.itemAccess = itemAccess
    }

    private struct Contents: Codable {
        var version = 1
        var state: DeviceLinkState
    }

    private var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "bot.avibe.ios.device.link",
         kSecAttrAccount as String: "links",
         kSecAttrSynchronizable as String: false]
    }

    func load() throws -> DeviceLinkState {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        let (status, value) = itemAccess.copyMatching(request)
        switch status {
        case errSecSuccess: break
        case errSecItemNotFound: return DeviceLinkState()
        case errSecInteractionNotAllowed: throw DeviceLinkStoreError.locked
        default: throw DeviceLinkStoreError.unavailable
        }
        guard let data = value as? Data,
              let contents = try? JSONDecoder().decode(Contents.self, from: data),
              contents.version == 1
        else {
            throw DeviceLinkStoreError.corrupt
        }
        return contents.state
    }

    func save(_ state: DeviceLinkState) throws {
        if state.isEmpty {
            let status = itemAccess.delete(query)
            guard status == errSecSuccess || status == errSecItemNotFound else {
                throw status == errSecInteractionNotAllowed
                    ? DeviceLinkStoreError.locked : DeviceLinkStoreError.unavailable
            }
            return
        }
        guard let data = try? JSONEncoder().encode(Contents(state: state)) else {
            throw DeviceLinkStoreError.unavailable
        }
        let attributes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        var status = itemAccess.update(query, attributes: attributes)
        if status == errSecItemNotFound {
            var insert = query
            insert.merge(attributes) { _, new in new }
            status = itemAccess.add(insert)
        }
        guard status == errSecSuccess else {
            throw status == errSecInteractionNotAllowed
                ? DeviceLinkStoreError.locked : DeviceLinkStoreError.unavailable
        }
    }
}

/// Which instance bindings (account, instance) have shown device channel
/// v1: set from a live primary document's `device.linkChallenge` or a
/// verified redeem, before either path acts. Not a secret, kept apart from
/// the links, and never cleared by sign-out, session expiry, a failed
/// redeem or rotation: once set, the old page-driven schedule bridge never
/// acts for that binding again (security review of #4510, D1).
struct DeviceChannelV1Marks {
    static let key = "deviceChannel.v1Seen"

    let defaults: UserDefaults

    private static func entry(accountID: String, instanceID: String) -> String {
        let digest = SHA256.hash(data: Data((accountID + "\u{0}" + instanceID).utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }

    func contains(accountID: String, instanceID: String) -> Bool {
        (defaults.stringArray(forKey: Self.key) ?? [])
            .contains(Self.entry(accountID: accountID, instanceID: instanceID))
    }

    func insert(accountID: String, instanceID: String) {
        let entry = Self.entry(accountID: accountID, instanceID: instanceID)
        var entries = defaults.stringArray(forKey: Self.key) ?? []
        guard !entries.contains(entry) else { return }
        entries.append(entry)
        // Never evicted: dropping one would let the old bridge act again.
        defaults.set(entries, forKey: Self.key)
    }
}

// MARK: - Requests to the instance

/// How a native request reaches an instance: as the page's own requests do.
enum DeviceChannelRoute: Equatable {
    /// No route of the App's for that host: the ordinary path (the tunnel).
    case normal
    /// Through the App's local listener, as the page's store routes the host.
    case listener(port: UInt16, allowsFailover: Bool)
    /// The host's route is held or its port may be foreign: no request now.
    case unavailable
}

enum DeviceChannelPath: String {
    case redeem = "/api/device/v1/redeem"
    case manifest = "/api/device/v1/manifest"
    case link = "/api/device/v1/link"
}

struct DeviceChannelResponse {
    let status: Int
    let body: [String: Any]?
    let retryAfter: TimeInterval?

    /// The contract's fixed error code, `{ok:false, code}`.
    var errorCode: String? { body?["code"] as? String }

    /// The instance's own word that this exact credential is not, and can
    /// no longer become, an active link: unknown to it (401) or revoked
    /// (403), as a typed protocol answer. A bare 401/403, `ineligible`, or a
    /// refusal from something in front of the instance says neither.
    var retiresCredential: Bool {
        // The fixed envelope, exactly: `ok` the JSON boolean false.
        guard let ok = body?["ok"] as? NSNumber, CFGetTypeID(ok) == CFBooleanGetTypeID(), !ok.boolValue else {
            return false
        }
        return (status == 401 && errorCode == DeviceChannelErrorCode.unknownCredential)
            || (status == 403 && errorCode == DeviceChannelErrorCode.revoked)
    }

    /// The exact close of a candidate's admission: one 204, nothing else.
    var closesAdmission: Bool { status == 204 }
}

/// The contract's error codes this App acts on (#4517).
enum DeviceChannelErrorCode {
    static let unknownCredential = "unknown_credential"
    static let revoked = "link_revoked"
    static let linkExists = "link_exists"
}

protocol DeviceChannelRequesting {
    func send(
        origin: String, route: DeviceChannelRoute, bearer: String?, method: String,
        path: DeviceChannelPath, body: [String: Any]?, timeout: TimeInterval
    ) async throws -> DeviceChannelResponse
}

/// An ephemeral session per request: no cookies, cache, stored credentials
/// or redirects; through the listener when the host is routed there.
final class DeviceChannelClient: NSObject, DeviceChannelRequesting, URLSessionTaskDelegate {
    static let maxBodyBytes = 16 * 1024
    /// URL protocols tried first (tests stand in for the instance).
    private let protocolClasses: [AnyClass]

    init(protocolClasses: [AnyClass] = []) {
        self.protocolClasses = protocolClasses
    }

    static func url(origin: String, path: DeviceChannelPath) -> URL? {
        guard let base = URL(string: origin), let host = base.host, !host.isEmpty,
              base.path.isEmpty || base.path == "/", base.user == nil, base.password == nil,
              base.query == nil, base.fragment == nil,
              base.scheme == "https"
                || (base.scheme == "http" && ["127.0.0.1", "localhost", "::1"].contains(host))
        else {
            return nil
        }
        return base.appendingPathComponent(String(path.rawValue.dropFirst()))
    }

    static func configuration(route: DeviceChannelRoute, timeout: TimeInterval) -> URLSessionConfiguration {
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
        return configuration
    }

    func send(
        origin: String, route: DeviceChannelRoute, bearer: String?, method: String,
        path: DeviceChannelPath, body: [String: Any]?, timeout: TimeInterval
    ) async throws -> DeviceChannelResponse {
        guard route != .unavailable, let url = Self.url(origin: origin, path: path) else {
            throw URLError(.cannotConnectToHost)
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        if let bearer {
            request.setValue("Bearer " + bearer, forHTTPHeaderField: "Authorization")
        }
        if let body {
            let data = try JSONSerialization.data(withJSONObject: body)
            guard data.count <= Self.maxBodyBytes else { throw URLError(.dataLengthExceedsMaximum) }
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = data
        }
        let configuration = Self.configuration(route: route, timeout: timeout)
        if !protocolClasses.isEmpty {
            configuration.protocolClasses = protocolClasses + (configuration.protocolClasses ?? [])
        }
        let session = URLSession(configuration: configuration, delegate: self, delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }
        // Read no more than the limit: a larger answer is no answer, and
        // whatever it was about stays unresolved.
        let (bytes, response) = try await session.bytes(for: request)
        var data = Data()
        for try await byte in bytes {
            guard data.count < Self.maxBodyBytes else {
                bytes.task.cancel()
                throw URLError(.dataLengthExceedsMaximum)
            }
            data.append(byte)
        }
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        return DeviceChannelResponse(
            status: http.statusCode,
            body: object,
            retryAfter: HealthDeviceClient.retryDelay(http.value(forHTTPHeaderField: "Retry-After"))
        )
    }

    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

/// `PUT /api/device/v1/manifest`'s body. Capabilities this build cannot
/// report yet are left out, as the contract asks of unsupported keys.
enum DeviceChannelManifest {
    static func body(
        appVersion: String, osVersion: String, timeZone: String,
        capabilities: [String: Any] = [:]
    ) -> [String: Any] {
        [
            "contract": 1,
            "app_version": String(appVersion.prefix(80)),
            "os_version": String(osVersion.prefix(80)),
            "timezone": timeZone,
            "capabilities": capabilities,
        ]
    }
}

// MARK: - The link

/// The primary document that called: its WebView and navigation in this
/// runtime. A redeem must come from the document its challenge went to.
struct DeviceLinkDocument: Equatable {
    let runtimeIdentity: Int
    let webViewIdentity: UUID
    let navigationEpoch: Int
}

/// Who asked, frozen when the bridge admitted the call (before any await)
/// and compared with the live state after each one.
struct DeviceLinkContext: Equatable {
    let accountID: String
    let instanceID: String
    let origin: String
    /// This iPhone's id for the instance (`device.describe`'s
    /// `installation_id`); nil while the App has none.
    let installationID: String?
    let document: DeviceLinkDocument
}

enum DeviceLinkOutcome {
    case answer([String: Any])
    case forbidden
    case busy
}

/// One admitted bridge call, bound to its context.
struct DeviceLinkAdmission {
    let challenge: @MainActor () async -> DeviceLinkOutcome
    let redeem: @MainActor (_ attempt: String, _ code: String) async -> DeviceLinkOutcome
}

/// What a link to this instance may take over: until Health moves onto the
/// link (#4510 D7), an instance Health is paired with is not linked at all,
/// because a link made without adopting Health would make its later
/// adoption impossible.
enum DeviceLinkAdoption: Equatable {
    case none
    case blocked
    case bearer(String)
}

@MainActor
final class DeviceLinkCoordinator {
    static let redeemSeconds: TimeInterval = 15
    static let manifestSeconds: TimeInterval = 8

    private let store: DeviceLinkStoring
    private let marks: DeviceChannelV1Marks
    private let client: DeviceChannelRequesting
    private let shellVersion: String
    private let route: @MainActor (String) -> DeviceChannelRoute
    private let manifestBody: @MainActor () -> [String: Any]
    private let adoption: @MainActor (_ accountID: String, _ instanceID: String) -> DeviceLinkAdoption
    private let random: (Int) -> String?
    private let now: () -> Date
    /// Whether the App is in front: withdrawals go out only then, when the
    /// instance's route can be read for what it is.
    private let isActive: @MainActor () -> Bool

    /// Bindings with a call running.
    private var busy: Set<String> = []
    /// Challenges handed out, by attempt: the binding and the document each
    /// went to. Memory only, so no attempt outlives the process.
    private var attempts: [String: (binding: String, document: DeviceLinkDocument)] = [:]
    /// Raised by every erase and every suspension: a call whose wait spans
    /// one writes nothing.
    private(set) var eraseGeneration = 0
    /// The account session lapsed, or its state is unknown (a second factor
    /// pending, no answer yet since launch): no link is used, and none is
    /// dropped, until avibe.bot confirms the account.
    private(set) var suspended = true
    /// Bindings whose link its instance confirmed since this launch and the
    /// last lapse; any other is asked before it is reported or rotated.
    private var confirmed: Set<String> = []
    private let pendingEraseKey = "deviceLink.erasePending"
    private let defaults: UserDefaults

    init(
        store: DeviceLinkStoring,
        defaults: UserDefaults,
        client: DeviceChannelRequesting,
        shellVersion: String,
        route: @escaping @MainActor (String) -> DeviceChannelRoute,
        manifestBody: @escaping @MainActor () -> [String: Any],
        adoption: @escaping @MainActor (String, String) -> DeviceLinkAdoption,
        random: @escaping (Int) -> String? = DeviceLinkEncoding.random(bytes:),
        now: @escaping () -> Date = Date.init,
        isActive: @escaping @MainActor () -> Bool = { true }
    ) {
        self.now = now
        self.isActive = isActive
        self.store = store
        self.defaults = defaults
        self.marks = DeviceChannelV1Marks(defaults: defaults)
        self.client = client
        self.shellVersion = shellVersion
        self.route = route
        self.manifestBody = manifestBody
        self.adoption = adoption
        self.random = random
    }

    func isMarkedV1(accountID: String, instanceID: String) -> Bool {
        marks.contains(accountID: accountID, instanceID: instanceID)
    }

    private static func binding(_ context: DeviceLinkContext) -> String {
        context.accountID + "\u{0}" + context.instanceID
    }

    private static func unavailable(_ reason: String) -> DeviceLinkOutcome {
        .answer(["state": "unavailable", "reason": reason])
    }

    private static func failed(_ reason: String, retryAfter: TimeInterval? = nil) -> DeviceLinkOutcome {
        var answer: [String: Any] = ["state": "failed", "reason": reason]
        if let retryAfter, retryAfter.isFinite, retryAfter >= 0 {
            answer["retry_after"] = Int(min(retryAfter, 86_400).rounded(.up))
        }
        return .answer(answer)
    }

    // MARK: Records

    private enum Loaded {
        case state(DeviceLinkState)
        case locked
        case unavailable
    }

    /// Every link and pending withdrawal, after a sign-out that a locked
    /// Keychain held back has been applied.
    private func load() -> Loaded {
        do {
            var state = try store.load()
            if defaults.bool(forKey: pendingEraseKey) {
                state.links.forEach { state.retire($0) }
                try store.save(state)
                defaults.removeObject(forKey: pendingEraseKey)
            }
            return .state(state)
        } catch DeviceLinkStoreError.locked {
            return .locked
        } catch DeviceLinkStoreError.corrupt {
            // Unusable as it is: dropped, so the next first open links anew.
            guard (try? store.save(DeviceLinkState())) != nil else { return .unavailable }
            return .state(DeviceLinkState())
        } catch {
            return .unavailable
        }
    }

    /// Reads, changes and writes the state; false when it could not.
    @discardableResult
    private func update(_ change: (inout DeviceLinkState) -> Void) -> Bool {
        guard case .state(var state) = load() else { return false }
        change(&state)
        return (try? store.save(state)) != nil
    }

    private func write(_ record: DeviceLinkRecord, replacing context: DeviceLinkContext) -> Bool {
        update { state in
            state.links.removeAll { $0.accountID == context.accountID && $0.instanceID == context.instanceID }
            state.links.append(record)
        }
    }

    // MARK: device.linkChallenge

    func challenge(
        _ context: DeviceLinkContext,
        isCurrent: @escaping @MainActor () -> Bool
    ) async -> DeviceLinkOutcome {
        guard !suspended, isCurrent() else { return .forbidden }
        let binding = Self.binding(context)
        guard !busy.contains(binding) else { return .busy }
        // A live primary document of this binding speaks v1: pinned before
        // anything else, whatever this call comes to.
        marks.insert(accountID: context.accountID, instanceID: context.instanceID)
        busy.insert(binding)
        defer { busy.remove(binding) }
        let generation = eraseGeneration

        guard let installationID = context.installationID else {
            return Self.unavailable("local_state_unavailable")
        }
        var state: DeviceLinkState
        switch load() {
        case .state(let loaded): state = loaded
        case .locked: return Self.unavailable("keychain_locked")
        case .unavailable: return Self.unavailable("local_state_unavailable")
        }
        // Matched on the instance alone: a link it holds under an earlier
        // address is still a link of this iPhone there.
        if state.revokes.contains(where: { $0.instanceID == context.instanceID }) {
            // An ended link this instance has not confirmed withdrawn comes
            // first: no new one is attempted while it may still be live.
            await withdrawPending()
            guard generation == eraseGeneration, isCurrent() else { return .forbidden }
            guard case .state(let after) = load() else { return Self.unavailable("local_state_unavailable") }
            guard !after.revokes.contains(where: { $0.instanceID == context.instanceID })
            else {
                return Self.unavailable("revoke_pending")
            }
            state = after
        }
        if adoption(context.accountID, context.instanceID) == .blocked {
            return Self.unavailable("local_state_unavailable")
        }
        var record = state.links.first {
            $0.accountID == context.accountID && $0.instanceID == context.instanceID
        }
        if let existing = record, existing.installationID != installationID || existing.origin != context.origin {
            // Another installation's or another address's link: not this
            // one's to use. It is withdrawn before anything new is made.
            guard update({ $0.retire(existing) }) else { return Self.unavailable("local_state_unavailable") }
            Task { await self.withdrawPending() }
            return Self.unavailable("revoke_pending")
        }
        var next = record ?? DeviceLinkRecord(
            accountID: context.accountID, instanceID: context.instanceID,
            origin: context.origin, installationID: installationID
        )
        record = nil

        if let candidate = next.candidate, candidate.sent {
            // A redeem whose answer was lost: the instance may hold this
            // bearer now. Ask with it before anything replaces it.
            let verified = await verify(candidate.bearer, origin: context.origin)
            // The admission is asked again before anything else goes out;
            // the journal stays for the next authorized recovery.
            guard generation == eraseGeneration, isCurrent() else { return .forbidden }
            switch verified {
            case .linked(let deviceID, let epoch):
                next.current = DeviceLinkCredential(
                    bearer: candidate.bearer, deviceID: deviceID, linkEpoch: epoch,
                    shellVersion: shellVersion
                )
                next.candidate = nil
                marks.insert(accountID: context.accountID, instanceID: context.instanceID)
                confirmed.insert(binding)
            case .rejected:
                // Not installed so far. Its admission is closed with its
                // exact code before anything replaces it, so the redeem can
                // no longer install it later.
                guard let code = candidate.code,
                      await close(candidate.bearer, code: code, origin: context.origin),
                      generation == eraseGeneration, isCurrent()
                else {
                    return isCurrent() ? Self.unavailable("unavailable") : .forbidden
                }
                next.candidate = nil
            case .unknown:
                return isCurrent() ? Self.unavailable("unavailable") : .forbidden
            }
            guard write(next, replacing: context) else {
                return Self.unavailable("local_state_unavailable")
            }
        }

        if let current = next.current, !confirmed.contains(binding) {
            // A link kept from before this launch or a lapse: its instance
            // confirms it before it is reported or rotated.
            let verified = await verify(current.bearer, origin: context.origin)
            guard generation == eraseGeneration, isCurrent() else { return .forbidden }
            switch verified {
            case .linked:
                confirmed.insert(binding)
            case .rejected(retired: true):
                // Unknown to its instance or revoked there: nothing of it is
                // left; a new link follows.
                next.current = nil
                guard write(next, replacing: context) else {
                    return Self.unavailable("local_state_unavailable")
                }
            case .rejected(retired: false), .unknown:
                // A refusal that may lift: kept, unused, asked again later.
                return Self.unavailable("unavailable")
            }
        }

        if let current = next.current, current.shellVersion == shellVersion {
            return isCurrent()
                ? .answer(["state": "linked", "device_id": current.deviceID]) : .forbidden
        }
        guard isCurrent() else { return .forbidden }
        guard let bearer = random(32), let attempt = random(16) else {
            return Self.unavailable("local_state_unavailable")
        }
        next.candidate = DeviceLinkCandidate(bearer: bearer, attempt: attempt, sent: false, issuedAt: now())
        guard write(next, replacing: context) else {
            return Self.unavailable("local_state_unavailable")
        }
        attempts = attempts.filter { $0.value.binding != binding }
        attempts[attempt] = (binding, context.document)
        var answer: [String: Any] = [
            "state": "challenge",
            "attempt": attempt,
            "challenge": DeviceLinkEncoding.challenge(for: bearer),
        ]
        // Only native knows it still holds the old bearer: the page passes
        // this to the instance's code issuance as is.
        if next.current != nil { answer["mode"] = "rotate" }
        return .answer(answer)
    }

    private enum Verified {
        case linked(deviceID: String, epoch: Int)
        /// Refused (401/403); `retired` when the instance said in its own
        /// typed words that the credential is unknown or revoked.
        case rejected(retired: Bool)
        case unknown
    }

    private func verify(_ bearer: String, origin: String) async -> Verified {
        let response = try? await client.send(
            origin: origin, route: route(origin), bearer: bearer, method: "PUT",
            path: .manifest, body: manifestBody(), timeout: Self.manifestSeconds
        )
        guard let response else { return .unknown }
        switch response.status {
        case 200..<300:
            guard let body = response.body,
                  (body["device_channel"] as? NSNumber)?.intValue == 1,
                  let linked = Self.linkFields(body)
            else {
                return .unknown
            }
            return .linked(deviceID: linked.deviceID, epoch: linked.epoch)
        case 401, 403:
            return .rejected(retired: response.retiresCredential)
        default:
            return .unknown
        }
    }

    /// Closes the admission of a candidate whose redeem's outcome is not
    /// known, with its exact code: true once the instance acknowledges.
    private func close(_ bearer: String, code: String, origin: String) async -> Bool {
        let route = route(origin)
        guard route != .unavailable else { return false }
        let response = try? await client.send(
            origin: origin, route: route, bearer: bearer, method: "DELETE", path: .link,
            body: ["code": code], timeout: Self.manifestSeconds
        )
        return response?.closesAdmission ?? false
    }

    private static func linkFields(_ body: [String: Any]) -> (deviceID: String, epoch: Int)? {
        guard let deviceID = body["device_id"] as? String,
              !deviceID.isEmpty, deviceID.utf8.count <= 128,
              let epoch = body["link_epoch"] as? NSNumber,
              CFGetTypeID(epoch) == CFNumberGetTypeID(),
              epoch.doubleValue == epoch.doubleValue.rounded(), epoch.intValue >= 0
        else {
            return nil
        }
        return (deviceID, epoch.intValue)
    }

    // MARK: device.linkRedeem

    func redeem(
        _ context: DeviceLinkContext,
        attempt: String,
        code: String,
        isCurrent: @escaping @MainActor () -> Bool
    ) async -> DeviceLinkOutcome {
        guard !suspended, isCurrent() else { return .forbidden }
        let binding = Self.binding(context)
        guard !busy.contains(binding) else { return .busy }
        guard let issued = attempts[attempt], issued.binding == binding,
              issued.document == context.document
        else {
            return Self.failed("stale_attempt")
        }
        busy.insert(binding)
        defer { busy.remove(binding) }
        // One redeem per challenge, whatever it comes to.
        attempts.removeValue(forKey: attempt)
        let generation = eraseGeneration

        guard case .state(let state) = load(),
              var record = state.links.first(where: {
                  $0.accountID == context.accountID && $0.instanceID == context.instanceID
              }),
              let candidate = record.candidate, candidate.attempt == attempt, !candidate.sent
        else {
            return Self.failed("stale_attempt")
        }
        let authorization: String?
        if let current = record.current {
            authorization = current.bearer
        } else {
            switch adoption(context.accountID, context.instanceID) {
            case .none: authorization = nil
            case .bearer(let bearer): authorization = bearer
            case .blocked: return Self.failed("unavailable")
            }
        }
        let route = route(context.origin)
        guard route != .unavailable else { return Self.failed("unavailable") }
        // From here the instance may install it: kept until known either way.
        record.candidate?.sent = true
        record.candidate?.code = code
        guard write(record, replacing: context) else { return Self.failed("unavailable") }

        let response = try? await client.send(
            origin: context.origin, route: route, bearer: authorization, method: "POST",
            path: .redeem, body: ["code": code, "credential": candidate.bearer],
            timeout: Self.redeemSeconds
        )
        guard generation == eraseGeneration else {
            // Signed out, suspended or detached while it ran: whatever the
            // answer, this call installs nothing and answers nothing. The
            // erase already set the sent candidate aside for withdrawal; a
            // suspension keeps it, and the next challenge asks about it.
            return .forbidden
        }
        guard let response else {
            return isCurrent() ? Self.failed("unavailable") : .forbidden
        }
        let outcome: DeviceLinkOutcome
        switch response.status {
        case 200..<300:
            guard let body = response.body,
                  (body["device_channel"] as? NSNumber)?.intValue == 1,
                  body["instance_id"] as? String == context.instanceID,
                  let linked = Self.linkFields(body)
            else {
                // Not an answer to trust either way: the candidate stays
                // `sent`, and the next challenge asks about it.
                return isCurrent() ? Self.failed("unavailable") : .forbidden
            }
            record.current = DeviceLinkCredential(
                bearer: candidate.bearer, deviceID: linked.deviceID, linkEpoch: linked.epoch,
                shellVersion: shellVersion
            )
            record.candidate = nil
            marks.insert(accountID: context.accountID, instanceID: context.instanceID)
            confirmed.insert(binding)
            guard write(record, replacing: context) else {
                // Still `sent` in the Keychain: recovered on the next challenge.
                return isCurrent() ? Self.failed("unavailable") : .forbidden
            }
            outcome = .answer(["state": "linked", "device_id": linked.deviceID])
        case 401:
            outcome = Self.failed("code_invalid")
        case 409 where response.errorCode == DeviceChannelErrorCode.linkExists:
            // The instance still holds a link of this iPhone whose bearer is
            // gone: the owner signs it out on the instance first.
            outcome = Self.failed("link_exists")
        case 403, 409:
            outcome = Self.failed("ineligible")
        case 404, 413, 422, 426:
            outcome = Self.failed("unsupported")
        case 429:
            outcome = Self.failed("throttled", retryAfter: response.retryAfter)
        default:
            // An answer that does not say whether it was installed.
            return isCurrent() ? Self.failed("unavailable") : .forbidden
        }
        if case .answer(let answer) = outcome, answer["state"] as? String == "failed" {
            // A definite refusal: nothing was installed.
            record.candidate = nil
            _ = write(record, replacing: context)
        }
        return isCurrent() ? outcome : .forbidden
    }

    // MARK: Account and instance changes

    /// The account session lapsed, or its state is unknown: every use stops
    /// at once, and the links stay (locked in the Keychain), so the same
    /// owner signing in again finds the link that work in flight is bound
    /// to (security review of #4510: a lapse is not a sign-out).
    func suspend() {
        guard !suspended else { return }
        suspended = true
        confirmed.removeAll()
        eraseGeneration += 1
        attempts.removeAll()
    }

    /// Signed out by the person: every link ends now, and its bearer is
    /// kept only to withdraw it from its instance (`DeviceLinkRevoke`).
    func signedOut() {
        // No account now: nothing is used until one is confirmed.
        suspended = true
        confirmed.removeAll()
        eraseGeneration += 1
        attempts.removeAll()
        let ended = update { state in state.links.forEach { state.retire($0) } }
        guard ended else {
            // Locked: applied at the next read, before anything else.
            defaults.set(true, forKey: pendingEraseKey)
            return
        }
        Task { await withdrawPending() }
    }

    /// avibe.bot's confirmed answer for the signed-in account: links of
    /// another account end, and so do links of instances it does not list,
    /// all of them when it lists none. The account's own links are usable
    /// again, each once its instance confirms it.
    func authenticated(accountID: String, instanceIDs: [String]) {
        suspended = false
        guard case .state(let state) = load() else { return }
        let listed = Set(instanceIDs)
        let gone = state.links.filter {
            $0.accountID != accountID || !listed.contains($0.instanceID)
        }
        if !gone.isEmpty {
            eraseGeneration += 1
            let goneBindings = Set(gone.map { $0.accountID + "\u{0}" + $0.instanceID })
            attempts = attempts.filter { !goneBindings.contains($0.value.binding) }
            guard update({ state in gone.forEach { state.retire($0) } }) else { return }
        }
        Task { await withdrawPending() }
    }

    // MARK: Withdrawal

    private var withdrawing: Task<Void, Never>?

    /// Sends every pending withdrawal once; one pass at a time. Called at
    /// launch, when the network returns, after a link ends, and before a
    /// new link to an instance that has one pending.
    func withdrawPending() async {
        // A pass already running may have read the state before this call:
        // it is waited for, and a pass of this call's own follows.
        while let running = withdrawing {
            await running.value
        }
        // Cleared by the pass itself as it ends, so a waiter never finds a
        // finished pass still registered.
        let pass = Task { @MainActor in
            await self.withdrawOnce()
            self.withdrawing = nil
        }
        withdrawing = pass
        await pass.value
    }

    private func withdrawOnce() async {
        guard isActive(), case .state(let state) = load(), !state.revokes.isEmpty else { return }
        for revoke in state.revokes {
            // Never around the instance's route policy: a held or foreign
            // port waits for the next pass.
            let route = route(revoke.origin)
            guard route != .unavailable, isActive() else { continue }
            let response = try? await client.send(
                origin: revoke.origin, route: route,
                bearer: revoke.bearer, method: "DELETE", path: .link,
                body: revoke.code.map { ["code": $0] }, timeout: Self.manifestSeconds
            )
            // A candidate counts as withdrawn only on the instance's
            // acknowledgement that its admission is closed: nothing else
            // proves a redeem can no longer install it. A committed link's
            // bearer cannot become active again, so the instance's typed
            // word that it is unknown or revoked retires it too; a bare
            // 401/403 (ineligible, or not from the instance) does not.
            let done: Bool
            if revoke.code != nil {
                done = response?.closesAdmission ?? false
            } else if let response {
                done = (200..<300).contains(response.status) || response.retiresCredential
            } else {
                done = false
            }
            guard done else { continue }
            update { $0.revokes.removeAll { $0.bearer == revoke.bearer } }
        }
    }

    /// Whether any withdrawal is still pending.
    var hasPendingWithdrawal: Bool {
        guard case .state(let state) = load() else { return false }
        return !state.revokes.isEmpty
    }

    private var pathMonitor: NWPathMonitor?

    /// From launch on: whenever the network is there (at once, and each
    /// time it returns), pending withdrawals are sent.
    func watchNetwork() {
        guard pathMonitor == nil else { return }
        let monitor = NWPathMonitor()
        monitor.pathUpdateHandler = { [weak self] path in
            guard path.status == .satisfied else { return }
            Task { @MainActor [weak self] in
                guard let self, self.hasPendingWithdrawal else { return }
                await self.withdrawPending()
            }
        }
        monitor.start(queue: DispatchQueue(label: "bot.avibe.device-link.path", qos: .utility))
        pathMonitor = monitor
    }
}
