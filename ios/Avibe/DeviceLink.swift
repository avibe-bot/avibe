import CryptoKit
import Foundation
import Network
import OSLog
import Security

/// The device channel's link, the App half (#4510,
/// docs/plans/device-channel.md, "Link on first open after sign-in"): a
/// bearer of this iPhone's own, made here and never shown to the page, that
/// the instance's device channel knows for this account, instance and
/// installation. The page asks for a challenge (`device.linkChallenge`),
/// has the instance issue a one-use code for it, and hands the code back
/// (`device.linkRedeem`); native redeems it with the instance itself.
enum DeviceChannelRelease {
    /// Whether this build announces `deviceLink` and answers its methods: the
    /// whole App half (link, claim loop, schedules, Health and the request
    /// push) is on. An instance treats an App that announces it as v1 and
    /// stops using the old schedule bridge for it. The notification
    /// extension's own constant (`PushNotificationProcessor
    /// .rendersDeviceRequests`) moves with this one.
    ///
    /// On, this brings 18 of the 19 dormant tests back into the iOS RC set
    /// (the code they guard is live): SystemScheduleTests claimed-cancel/
    /// deadline x11 and SystemScheduleClaimsTests x7, listed in
    /// `ios/ci/rc-candidate-set.tsv`; `tests/test_ios_method_gate.py` fails
    /// while this is on and they are not in it. The 19th (NativePushCoordinator
    /// Live-Activity registration) follows `shipsLockScreenProgress` and stays
    /// dormant (`ios/ci/dormant-feature-rc.tsv`).
    static let shipsV1 = true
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

/// The instance's link epoch: an opaque string (32 lowercase hex today).
/// Compared for equality only, never parsed, ordered, truncated or shown.
enum LinkEpoch {
    /// A nonempty string of at most 128 characters of `[0-9a-zA-Z_-]`, and
    /// nothing else (not the wider grammar of the other opaque identifiers).
    static func isValid(_ text: String) -> Bool {
        (1...128).contains(text.utf8.count) && text.utf8.allSatisfy { byte in
            (byte >= 0x30 && byte <= 0x39) || (byte >= 0x41 && byte <= 0x5A)
                || (byte >= 0x61 && byte <= 0x7A) || byte == 0x2D || byte == 0x5F
        }
    }

    /// A reply's `link_epoch`: a valid string. A number, null or an object is
    /// refused.
    static func valid(_ value: Any?) -> String? {
        guard let text = value as? String, isValid(text) else { return nil }
        return text
    }

    /// A stored epoch. A record an older build wrote holds an integer; it
    /// reads as its decimal string, so the record still loads. Anything else
    /// that is no valid epoch makes the whole stored item unreadable: by the
    /// coordinator's rule for any corrupt item it is dropped and the next
    /// open links anew. It is never taken for a different link's epoch, and
    /// receipts waiting for it stay queued.
    static func decode<Key: CodingKey>(_ container: KeyedDecodingContainer<Key>, _ key: Key) throws -> String {
        if let text = try? container.decode(String.self, forKey: key) {
            guard isValid(text) else {
                throw DecodingError.dataCorruptedError(forKey: key, in: container, debugDescription: "link epoch")
            }
            return text
        }
        let number = try container.decode(Int.self, forKey: key)
        guard number >= 0 else {
            throw DecodingError.dataCorruptedError(forKey: key, in: container, debugDescription: "link epoch")
        }
        return String(number)
    }

    static func decodeIfPresent<Key: CodingKey>(_ container: KeyedDecodingContainer<Key>, _ key: Key) throws -> String? {
        try container.contains(key) && !container.decodeNil(forKey: key) ? decode(container, key) : nil
    }
}

/// A link this iPhone holds with one instance.
struct DeviceLinkCredential: Codable, Equatable {
    let bearer: String
    let deviceID: String
    let linkEpoch: String
    /// The App version that made it. The first open after an update links
    /// again, with this bearer, and the instance rotates it.
    let shellVersion: String
    /// Older records have no proof that this credential was redeemed over the secure route.
    let secureTransport: Bool

    private enum CodingKeys: String, CodingKey { case bearer, deviceID, linkEpoch, shellVersion, secureTransport }

    init(bearer: String, deviceID: String, linkEpoch: String, shellVersion: String, secureTransport: Bool = true) {
        self.bearer = bearer
        self.deviceID = deviceID
        self.linkEpoch = linkEpoch
        self.shellVersion = shellVersion
        self.secureTransport = secureTransport
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        bearer = try c.decode(String.self, forKey: .bearer)
        deviceID = try c.decode(String.self, forKey: .deviceID)
        linkEpoch = try LinkEpoch.decode(c, .linkEpoch)
        shellVersion = try c.decode(String.self, forKey: .shellVersion)
        secureTransport = try c.decodeIfPresent(Bool.self, forKey: .secureTransport) ?? false
    }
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
    /// For a rotation: the device and management epoch of the link it
    /// replaces. Its outcome must keep both (#4517 L9).
    var rotates: DeviceLinkIdentity? = nil
    /// Missing on an admission journal from an older app.
    var secureTransport: Bool? = nil
}

struct DeviceLinkIdentity: Codable, Equatable {
    let deviceID: String
    let linkEpoch: String

    private enum CodingKeys: String, CodingKey { case deviceID, linkEpoch }

    init(deviceID: String, linkEpoch: String) {
        self.deviceID = deviceID
        self.linkEpoch = linkEpoch
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        deviceID = try c.decode(String.self, forKey: .deviceID)
        linkEpoch = try LinkEpoch.decode(c, .linkEpoch)
    }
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
    let linkEpoch: String?
    let bearer: String
    /// For a candidate: the code of the redeem that carried it. Its
    /// withdrawal closes that exact admission as well, so it can no longer
    /// install the bearer, whichever reaches the instance first.
    let code: String?

    private enum CodingKeys: String, CodingKey {
        case accountID, instanceID, origin, installationID, linkEpoch, bearer, code
    }

    init(
        accountID: String, instanceID: String, origin: String, installationID: String,
        linkEpoch: String?, bearer: String, code: String?
    ) {
        self.accountID = accountID
        self.instanceID = instanceID
        self.origin = origin
        self.installationID = installationID
        self.linkEpoch = linkEpoch
        self.bearer = bearer
        self.code = code
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        accountID = try c.decode(String.self, forKey: .accountID)
        instanceID = try c.decode(String.self, forKey: .instanceID)
        origin = try c.decode(String.self, forKey: .origin)
        installationID = try c.decode(String.self, forKey: .installationID)
        linkEpoch = try LinkEpoch.decodeIfPresent(c, .linkEpoch)
        bearer = try c.decode(String.self, forKey: .bearer)
        code = try c.decodeIfPresent(String.self, forKey: .code)
    }
}

/// Evidence that one link's epoch is over (retired here, or refused by its
/// instance): receipts made over it can never be delivered.
struct DeviceLinkEnded: Codable, Hashable {
    let accountID: String
    let instanceID: String
    let linkEpoch: String

    private enum CodingKeys: String, CodingKey { case accountID, instanceID, linkEpoch }

    init(accountID: String, instanceID: String, linkEpoch: String) {
        self.accountID = accountID
        self.instanceID = instanceID
        self.linkEpoch = linkEpoch
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        accountID = try c.decode(String.self, forKey: .accountID)
        instanceID = try c.decode(String.self, forKey: .instanceID)
        linkEpoch = try LinkEpoch.decode(c, .linkEpoch)
    }
}

struct DeviceLinkState: Codable, Equatable {
    var links: [DeviceLinkRecord] = []
    var revokes: [DeviceLinkRevoke] = []
    /// Kept after the withdrawal itself is done, until no receipt or
    /// running request of that epoch is left (`pruneEnded`).
    var ended: [DeviceLinkEnded]? = nil

    var isEmpty: Bool { links.isEmpty && revokes.isEmpty && (ended ?? []).isEmpty }

    mutating func noteEnded(accountID: String, instanceID: String, epoch: String) {
        let entry = DeviceLinkEnded(accountID: accountID, instanceID: instanceID, linkEpoch: epoch)
        var list = ended ?? []
        guard !list.contains(entry) else { return }
        list.append(entry)
        ended = list
    }

    func hasEnded(accountID: String, instanceID: String, epoch: String) -> Bool {
        (ended ?? []).contains(DeviceLinkEnded(accountID: accountID, instanceID: instanceID, linkEpoch: epoch))
    }

    /// Ends `record`: its bearers (the current one, and a candidate the
    /// instance may hold) wait for their withdrawal.
    mutating func retire(_ record: DeviceLinkRecord) {
        retireLocally(record)
        var ended: [(bearer: String, epoch: String?, code: String?)] =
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

    /// Ends `record` locally without queuing a network withdrawal (`DELETE`):
    /// used when its stored origin is no longer avibe.bot's confirmed listed
    /// address (or is unconfirmed), so no credential leaves the phone.
    mutating func retireLocally(_ record: DeviceLinkRecord) {
        links.removeAll { $0.accountID == record.accountID && $0.instanceID == record.instanceID }
        // The epoch that ends: the current link's, or with none left, the
        // one a sent rotation candidate was journaled to keep.
        if let epoch = record.current?.linkEpoch ?? record.candidate.flatMap({ $0.sent ? $0.rotates?.linkEpoch : nil }) {
            noteEnded(accountID: record.accountID, instanceID: record.instanceID, epoch: epoch)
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

// MARK: - Listed-origin credential guard

/// What avibe.bot currently confirms as the origin of `(accountID, instanceID)`
/// in this process. A cached snapshot from disk is `.unconfirmed`.
enum DeviceListedOrigin: Equatable {
    /// avibe.bot confirmed this account lists this instance at this origin.
    case confirmed(String)
    /// avibe.bot confirmed the account's list and this instance is not in it
    /// (or another account is confirmed signed in).
    case confirmedAbsent
    /// No confirmed answer from avibe.bot yet in this process (cold-start
    /// snapshot, lapsed session, or signed out).
    case unconfirmed
}

/// Origin equality for the device channel's credential boundary.
enum DeviceChannelOrigin {
    /// Whether two origins are the same http(s) scheme, ASCII/punycode
    /// lowercased host, and port (normalizing default 443/80), with no
    /// userinfo, non-root path, query, or fragment.
    static func sameOrigin(_ a: String, _ b: String) -> Bool {
        func parts(_ value: String) -> (scheme: String, host: String, port: Int)? {
            guard let url = URL(string: value),
                  let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
                  let scheme = url.scheme?.lowercased(),
                  scheme == "https" || scheme == "http",
                  let host = url.host?.lowercased(), !host.isEmpty,
                  url.user == nil, url.password == nil,
                  components.user == nil, components.password == nil,
                  url.query == nil, url.fragment == nil,
                  components.query == nil, components.fragment == nil,
                  components.path.isEmpty || components.path == "/"
            else {
                return nil
            }
            let port = url.port ?? (scheme == "https" ? 443 : 80)
            guard (1...65535).contains(port) else { return nil }
            return (scheme, host, port)
        }
        guard let left = parts(a), let right = parts(b) else { return false }
        return left == right
    }
}

/// Closed-alphabet diagnostic events for the listed-origin credential guard.
/// Never carries origins, bearers, tokens, account IDs, or instance IDs.
enum DeviceOriginGuardEvent: String, CaseIterable, Equatable {
    case originMismatch = "origin_mismatch"
    case instanceAbsent = "instance_absent"
    case listUnconfirmed = "list_unconfirmed"
    case unlistedReplyStopped = "unlisted_reply_stopped"
    case deleteRetiredLocally = "delete_retired_locally"

    var logLine: String { "device_channel_guard:\(rawValue)" }
}

enum DeviceChannelLog {
    private static let logger = Logger(subsystem: "bot.avibe.ios", category: "device-channel")

    static func emit(_ line: String) {
        logger.notice("\(line, privacy: .public)")
    }
}

// MARK: - Requests to the instance

/// A reservation for the dedicated proxy. Its controller invalidates all
/// submitted sessions before retiring the listening socket.
final class DeviceSecureProxyRoute: Equatable, @unchecked Sendable {
    let port: UInt16
    private let isServing: @Sendable () -> Bool
    private let lock = NSLock()
    private var retired = false
    private var sessions: [UUID: URLSession] = [:]

    init(port: UInt16, isServing: @escaping @Sendable () -> Bool) {
        self.port = port
        self.isServing = isServing
    }

    static func == (lhs: DeviceSecureProxyRoute, rhs: DeviceSecureProxyRoute) -> Bool { lhs === rhs }

    var available: Bool { lock.withLock { !retired && port != 0 && isServing() } }

    func attach(_ session: URLSession) -> UUID? {
        lock.withLock {
            guard !retired, port != 0, isServing() else { return nil }
            let id = UUID()
            sessions[id] = session
            return id
        }
    }

    func detach(_ id: UUID) {
        _ = lock.withLock { sessions.removeValue(forKey: id) }
    }

    func invalidate() {
        let active = lock.withLock {
            retired = true
            let active = Array(sessions.values)
            sessions.removeAll()
            return active
        }
        for session in active { session.invalidateAndCancel() }
    }
}

/// The ordinary page route or the dedicated iroh-only native route.
enum DeviceChannelRoute: Equatable {
    /// No route of the App's for that host: the ordinary path (the tunnel).
    case normal
    /// Through the App's local listener, as the page's store routes the host.
    case listener(port: UInt16, allowsFailover: Bool)
    /// A dedicated listener whose planner has no public opener.
    case secureListener(DeviceSecureProxyRoute)
    /// The host's route is held or its port may be foreign: no request now.
    case unavailable

    var secureProxy: DeviceSecureProxyRoute? {
        if case .secureListener(let proxy) = self, proxy.available { return proxy }
        return nil
    }

    var securePort: UInt16? { secureProxy?.port }
}

enum DeviceChannelPath: String {
    case redeem = "/api/device/v1/redeem"
    case manifest = "/api/device/v1/manifest"
    case link = "/api/device/v1/link"
    case claim = "/api/device/v1/requests/claim"
    case progress = "/api/device/v1/requests/progress"
    case result = "/api/device/v1/requests/result"
    /// Health's signed approval, consumed by the instance (#4510 D7, part b).
    case consent = "/api/device/v1/requests/consent"
    /// Health's days, recent or history, under its grant (#4510 D7).
    case healthDays = "/api/device/v1/health/days"

    /// The largest body this App sends there: Health's upload body is the
    /// Health client's, the rest are small.
    var maxRequestBytes: Int {
        self == .healthDays ? 256 * 1024 : DeviceChannelClient.maxBodyBytes
    }
}

struct DeviceChannelResponse {
    let status: Int
    let body: [String: Any]?
    let retryAfter: TimeInterval?

    /// The contract's fixed error code, `{ok:false, code}`.
    var errorCode: String? { body?["code"] as? String }

    /// The code of a typed refusal: the fixed envelope exactly, `ok` the JSON
    /// boolean false and `code` a string.
    var typedErrorCode: String? {
        guard let ok = body?["ok"] as? NSNumber, CFGetTypeID(ok) == CFBooleanGetTypeID(), !ok.boolValue else { return nil }
        return errorCode
    }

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
    static let linkChanged = "link_changed"
}

enum HealthSyncError: Error, Equatable {
    case code(String)
    case http(Int, String, TimeInterval?)

    var code: String {
        switch self {
        case .code(let code), .http(_, let code, _): return code
        }
    }
}

protocol DeviceChannelRequesting {
    @MainActor
    func send(
        origin: String, route: DeviceChannelRoute, bearer: String?, method: String,
        path: DeviceChannelPath, body: [String: Any]?, timeout: TimeInterval
    ) async throws -> DeviceChannelResponse
}

/// An ephemeral session per request: no cookies, cache, stored credentials
/// or redirects; through the listener when the host is routed there.
final class DeviceChannelClient: NSObject, DeviceChannelRequesting {
    static let maxBodyBytes = 16 * 1024
    /// URL protocols tried first (tests stand in for the instance).
    private let protocolClasses: [AnyClass]

    init(protocolClasses: [AnyClass] = []) {
        self.protocolClasses = protocolClasses
    }

    /// Per-request delegate so concurrent sends stay isolated while refusing
    /// redirects and enforcing `maxBodyBytes` during streaming.
    private final class RequestDelegate: NSObject, URLSessionDataDelegate, URLSessionTaskDelegate, @unchecked Sendable {
        private let maxBytes: Int
        private let lock = NSLock()
        private var data = Data()
        private var oversized = false
        private var result: Result<(Data, URLResponse?), Error>?
        private var continuation: CheckedContinuation<(Data, URLResponse?), Error>?

        init(maxBytes: Int) {
            self.maxBytes = maxBytes
        }

        func attach(_ continuation: CheckedContinuation<(Data, URLResponse?), Error>) {
            let immediate: Result<(Data, URLResponse?), Error>? = lock.withLock {
                if let result { return result }
                self.continuation = continuation
                return nil
            }
            if let immediate { continuation.resume(with: immediate) }
        }

        private func finish(_ outcome: Result<(Data, URLResponse?), Error>) {
            let waiter: CheckedContinuation<(Data, URLResponse?), Error>? = lock.withLock {
                guard result == nil else { return nil }
                result = outcome
                let cont = continuation
                continuation = nil
                return cont
            }
            waiter?.resume(with: outcome)
        }

        func urlSession(
            _ session: URLSession, task: URLSessionTask,
            willPerformHTTPRedirection response: HTTPURLResponse,
            newRequest request: URLRequest,
            completionHandler: @escaping (URLRequest?) -> Void
        ) {
            completionHandler(nil)
        }

        func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive chunk: Data) {
            let exceeded: Bool = lock.withLock {
                guard result == nil else { return false }
                if data.count + chunk.count > maxBytes {
                    oversized = true
                    return true
                }
                data.append(chunk)
                return false
            }
            if exceeded {
                dataTask.cancel()
                finish(.failure(URLError(.dataLengthExceedsMaximum)))
            }
        }

        func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
            let outcome: Result<(Data, URLResponse?), Error> = lock.withLock {
                if oversized { return .failure(URLError(.dataLengthExceedsMaximum)) }
                if let error { return .failure(error) }
                return .success((data, task.response))
            }
            finish(outcome)
        }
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

    static func configuration(proxy: DeviceSecureProxyRoute, timeout: TimeInterval) throws -> URLSessionConfiguration {
        guard let port = NWEndpoint.Port(rawValue: proxy.port), proxy.port != 0 else {
            throw HealthSyncError.code("secure_connection_required")
        }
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
        var connectProxy = ProxyConfiguration(httpCONNECTProxy: .hostPort(host: "127.0.0.1", port: port))
        connectProxy.allowFailover = false
        configuration.proxyConfigurations = [connectProxy]
        return configuration
    }

    /// The request body's bytes, the same for the same content: a request
    /// sent again (a consent after a lost reply) is identical on the wire.
    static func encode(_ body: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: body, options: [.sortedKeys])
    }

    @MainActor
    func send(
        origin: String, route: DeviceChannelRoute, bearer: String?, method: String,
        path: DeviceChannelPath, body: [String: Any]?, timeout: TimeInterval
    ) async throws -> DeviceChannelResponse {
        // Stays synchronously on @MainActor from the caller's listed-origin
        // check through URLSession task submission, suspending only after
        // `task.resume()`.
        try Task.checkCancellation()
        guard let proxy = route.secureProxy else { throw HealthSyncError.code("secure_connection_required") }
        guard let url = Self.url(origin: origin, path: path), url.scheme == "https" else {
            throw URLError(.cannotConnectToHost)
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("no-store", forHTTPHeaderField: "Cache-Control")
        if let bearer {
            request.setValue("Bearer " + bearer, forHTTPHeaderField: "Authorization")
        }
        if let body {
            let data = try Self.encode(body)
            guard data.count <= path.maxRequestBytes else { throw URLError(.dataLengthExceedsMaximum) }
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = data
        }
        let (data, response) = try await exchange(request, proxy: proxy, timeout: timeout, maxBytes: Self.maxBodyBytes)
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        return DeviceChannelResponse(
            status: http.statusCode,
            body: object,
            retryAfter: HealthDeviceClient.retryDelay(http.value(forHTTPHeaderField: "Retry-After"))
        )
    }

    /// Shared by the v1 link and the older Health API: the same session policy,
    /// route reservation, redirect refusal and task cancellation.
    @MainActor
    func exchange(_ request: URLRequest, proxy: DeviceSecureProxyRoute,
                  timeout: TimeInterval, maxBytes: Int) async throws -> (Data, URLResponse?) {
        try Task.checkCancellation()
        guard request.url?.scheme == "https" else { throw URLError(.cannotConnectToHost) }
        let configuration = try Self.configuration(proxy: proxy, timeout: timeout)
        if !protocolClasses.isEmpty {
            configuration.protocolClasses = protocolClasses + (configuration.protocolClasses ?? [])
        }
        let delegate = RequestDelegate(maxBytes: maxBytes)
        let session = URLSession(configuration: configuration, delegate: delegate, delegateQueue: nil)
        guard let reservation = proxy.attach(session) else {
            session.invalidateAndCancel()
            throw HealthSyncError.code("secure_connection_required")
        }
        let task = session.dataTask(with: request)
        task.resume()
        defer {
            proxy.detach(reservation)
            session.finishTasksAndInvalidate()
        }
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { continuation in
                delegate.attach(continuation)
            }
        } onCancel: {
            task.cancel()
            session.invalidateAndCancel()
        }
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

/// One link's credential, taken for native requests (`DeviceLinkCoordinator.use`).
/// What an instance confirmed of a link: its exact credential, device and
/// epoch.
struct DeviceLinkConfirmation: Equatable {
    let bearer: String
    let deviceID: String
    let linkEpoch: String
}

struct DeviceLinkUse: Equatable {
    let accountID: String
    let instanceID: String
    let origin: String
    let bearer: String
    let deviceID: String
    let linkEpoch: String
    /// The coordinator's erase generation when it was taken.
    let generation: Int
}

enum DeviceLinkOutcome {
    case answer([String: Any])
    case forbidden
    case busy
}

/// Closed reason alphabet when `device.openRequest` does not raise a confirmation card.
enum DeviceOpenRequestReason: String, CaseIterable, Equatable {
    case busy
    case covered
    case notPending = "not_pending"
    case linkUnavailable = "link_unavailable"
    case retryLater = "retry_later"
}

/// Additive result of `device.openRequest`: `{opened: true}` or `{opened: false, reason}`.
enum DeviceOpenRequestOutcome: Equatable {
    case opened
    case notOpened(DeviceOpenRequestReason)

    var opened: Bool {
        if case .opened = self { return true }
        return false
    }

    var reason: DeviceOpenRequestReason? {
        if case .notOpened(let reason) = self { return reason }
        return nil
    }

    var jsonObject: [String: Any] {
        switch self {
        case .opened:
            return ["opened": true]
        case .notOpened(let reason):
            return ["opened": false, "reason": reason.rawValue]
        }
    }
}

/// One admitted bridge call, bound to its context.
struct DeviceLinkAdmission {
    let challenge: @MainActor () async -> DeviceLinkOutcome
    let redeem: @MainActor (_ attempt: String, _ code: String) async -> DeviceLinkOutcome
    let openRequest: @MainActor (_ requestID: String) async -> DeviceOpenRequestOutcome

    init(
        challenge: @escaping @MainActor () async -> DeviceLinkOutcome,
        redeem: @escaping @MainActor (_ attempt: String, _ code: String) async -> DeviceLinkOutcome,
        openRequest: @escaping @MainActor (_ requestID: String) async -> DeviceOpenRequestOutcome = { _ in .notOpened(.linkUnavailable) }
    ) {
        self.challenge = challenge
        self.redeem = redeem
        self.openRequest = openRequest
    }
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
    /// What a new link takes over, for exactly this account, instance and
    /// the origin the link is made at.
    private let adoption: @MainActor (_ accountID: String, _ instanceID: String, _ origin: String) -> DeviceLinkAdoption
    private let random: (Int) -> String?
    private let now: () -> Date
    /// Whether the App is in front: withdrawals go out only then, when the
    /// instance's route can be read for what it is.
    private let isActive: @MainActor () -> Bool
    /// avibe.bot's confirmed origin for `(accountID, instanceID)`. Checked
    /// synchronously right before any credential leaves the phone.
    private let listedOrigin: @MainActor (_ accountID: String, _ instanceID: String) -> DeviceListedOrigin
    private let log: @MainActor (String) -> Void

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
    /// avibe.bot's last confirmed answer: the account and the instances it
    /// lists. Kept even when the Keychain could not be read to act on it.
    private var membership: (accountID: String, instances: Set<String>)?
    /// The exact credential, device and epoch each binding's instance
    /// confirmed since this launch and the last lapse; any other is asked
    /// before it is reported, rotated or used.
    private var confirmed: [String: DeviceLinkConfirmation] = [:]
    /// avibe.bot's confirmed lists not yet applied to the links (each
    /// `[accountID] + instanceIDs`), kept across a locked Keychain and
    /// relaunches. The next read of the links retires every link any of them
    /// excludes: a later list does not undo an earlier one's removal.
    private let listsKey = "deviceLink.unappliedLists"
    private var unappliedLists: [[String]] {
        get { (defaults.array(forKey: listsKey) as? [[String]]) ?? [] }
        set { newValue.isEmpty ? defaults.removeObject(forKey: listsKey) : defaults.set(newValue, forKey: listsKey) }
    }

    /// Whether any unapplied list excludes the binding.
    private func excludedByUnappliedLists(accountID: String, instanceID: String) -> Bool {
        unappliedLists.contains { list in list.first != accountID || !list.dropFirst().contains(instanceID) }
    }
    private let pendingEraseKey = "deviceLink.erasePending"
    private let defaults: UserDefaults

    init(
        store: DeviceLinkStoring,
        defaults: UserDefaults,
        client: DeviceChannelRequesting,
        shellVersion: String,
        route: @escaping @MainActor (String) -> DeviceChannelRoute,
        manifestBody: @escaping @MainActor () -> [String: Any],
        adoption: @escaping @MainActor (String, String, String) -> DeviceLinkAdoption,
        listedOrigin: @escaping @MainActor (_ accountID: String, _ instanceID: String) -> DeviceListedOrigin,
        random: @escaping (Int) -> String? = DeviceLinkEncoding.random(bytes:),
        now: @escaping () -> Date = Date.init,
        isActive: @escaping @MainActor () -> Bool = { true },
        log: @escaping @MainActor (String) -> Void = DeviceChannelLog.emit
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
        self.listedOrigin = listedOrigin
        self.random = random
        self.log = log
    }

    private func isOriginListed(accountID: String, instanceID: String, origin: String) -> Bool {
        guard case .confirmed(let listed) = listedOrigin(accountID, instanceID) else { return false }
        return DeviceChannelOrigin.sameOrigin(origin, listed)
    }

    private func originRefusalEvent(accountID: String, instanceID: String, origin: String) -> DeviceOriginGuardEvent? {
        switch listedOrigin(accountID, instanceID) {
        case .confirmed(let listed):
            return DeviceChannelOrigin.sameOrigin(origin, listed) ? nil : .originMismatch
        case .confirmedAbsent:
            return .instanceAbsent
        case .unconfirmed:
            return .listUnconfirmed
        }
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
            let lists = unappliedLists
            if !lists.isEmpty {
                state.links.filter { excludedByUnappliedLists(accountID: $0.accountID, instanceID: $0.instanceID) }
                    .forEach { state.retire($0) }
                try store.save(state)
                unappliedLists = []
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
        if adoption(context.accountID, context.instanceID, context.origin) == .blocked {
            return Self.unavailable("local_state_unavailable")
        }
        var record = state.links.first {
            $0.accountID == context.accountID && $0.instanceID == context.instanceID
        }
        if let existing = record,
           existing.installationID != installationID || !DeviceChannelOrigin.sameOrigin(existing.origin, context.origin) {
            // Another installation's or another address's link: not this
            // one's to use.
            if isOriginListed(accountID: existing.accountID, instanceID: existing.instanceID, origin: existing.origin) {
                // Still the confirmed listed address (e.g. another installation):
                // withdraw it before anything new is made.
                guard update({ $0.retire(existing) }) else { return Self.unavailable("local_state_unavailable") }
                Task { await self.withdrawPending() }
                return Self.unavailable("revoke_pending")
            } else {
                // The stored address differs from the listed one (or is
                // unconfirmed): retire locally only without sending a
                // credential, so this open can link anew at the listed address.
                guard update({ $0.retireLocally(existing) }) else { return Self.unavailable("local_state_unavailable") }
                confirmed[binding] = nil
                log(DeviceOriginGuardEvent.deleteRetiredLocally.logLine)
                record = nil
            }
        }
        var next = record ?? DeviceLinkRecord(
            accountID: context.accountID, instanceID: context.instanceID,
            origin: context.origin, installationID: installationID
        )
        record = nil

        guard route(context.origin) != .unavailable else { return Self.unavailable("secure_connection_required") }

        if let candidate = next.candidate, candidate.sent {
            // A redeem whose answer was lost: the instance may hold this
            // bearer now. Ask with it before anything replaces it.
            let verified = await verify(
                candidate.bearer, accountID: context.accountID, instanceID: context.instanceID, origin: context.origin
            )
            // The admission is asked again before anything else goes out;
            // the journal stays for the next authorized recovery.
            guard generation == eraseGeneration, isCurrent() else { return .forbidden }
            switch verified {
            case .linked(let deviceID, let epoch)
                where candidate.rotates.map({ $0.deviceID == deviceID && $0.linkEpoch == epoch }) ?? true:
                next.current = DeviceLinkCredential(
                    bearer: candidate.bearer, deviceID: deviceID, linkEpoch: epoch,
                    shellVersion: shellVersion, secureTransport: candidate.secureTransport == true
                )
                next.candidate = nil
                marks.insert(accountID: context.accountID, instanceID: context.instanceID)
            case .rejected:
                // Not installed so far. Its admission is closed with its
                // exact code before anything replaces it, so the redeem can
                // no longer install it later.
                guard let code = candidate.code,
                      await close(
                          candidate.bearer, code: code,
                          accountID: context.accountID, instanceID: context.instanceID, origin: context.origin
                      ),
                      generation == eraseGeneration, isCurrent()
                else {
                    return isCurrent() ? Self.unavailable("unavailable") : .forbidden
                }
                next.candidate = nil
                // The last possible credential of a rotated epoch is gone:
                // that epoch is over, recorded with the candidate's removal.
                if next.current == nil, let rotated = candidate.rotates {
                    guard update({ state in
                        state.links.removeAll { $0.accountID == context.accountID && $0.instanceID == context.instanceID }
                        state.links.append(next)
                        state.noteEnded(accountID: context.accountID, instanceID: context.instanceID, epoch: rotated.linkEpoch)
                    }) else {
                        return Self.unavailable("local_state_unavailable")
                    }
                }
            case .linked, .unknown:
                // Not known, or not the identity the rotation keeps: the
                // recovery state stays as it is.
                return isCurrent() ? Self.unavailable("unavailable") : .forbidden
            }
            guard write(next, replacing: context) else {
                return Self.unavailable("local_state_unavailable")
            }
            // Confirmed only once durably the current credential.
            if let current = next.current, current.bearer == candidate.bearer {
                confirmed[binding] = DeviceLinkConfirmation(
                    bearer: current.bearer, deviceID: current.deviceID, linkEpoch: current.linkEpoch
                )
            }
        }

        if let current = next.current,
           confirmed[binding] != DeviceLinkConfirmation(
               bearer: current.bearer, deviceID: current.deviceID, linkEpoch: current.linkEpoch
           ) {
            // A link kept from before this launch or a lapse: its instance
            // confirms it before it is reported or rotated.
            let verified = await verify(
                current.bearer, accountID: context.accountID, instanceID: context.instanceID, origin: context.origin
            )
            guard generation == eraseGeneration, isCurrent() else { return .forbidden }
            switch verified {
            case .linked(let deviceID, let epoch) where deviceID == current.deviceID && epoch == current.linkEpoch:
                confirmed[binding] = DeviceLinkConfirmation(
                    bearer: current.bearer, deviceID: current.deviceID, linkEpoch: current.linkEpoch
                )
            case .linked:
                // Another device or epoch than the one kept: not this link's
                // confirmation.
                return Self.unavailable("unavailable")
            case .rejected(retired: true):
                // Unknown to its instance or revoked there: nothing of it is
                // left; a new link follows. Its epoch is recorded as over in
                // the same write.
                next.current = nil
                guard update({ state in
                    state.links.removeAll { $0.accountID == context.accountID && $0.instanceID == context.instanceID }
                    state.links.append(next)
                    state.noteEnded(accountID: context.accountID, instanceID: context.instanceID, epoch: current.linkEpoch)
                }) else {
                    return Self.unavailable("local_state_unavailable")
                }
            case .rejected(retired: false), .unknown:
                // A refusal that may lift: kept, unused, asked again later.
                return Self.unavailable("unavailable")
            }
        }

        if let current = next.current, current.shellVersion == shellVersion, current.secureTransport {
            return isCurrent()
                ? .answer(["state": "linked", "device_id": current.deviceID]) : .forbidden
        }
        guard isCurrent() else { return .forbidden }
        guard let bearer = random(32), let attempt = random(16) else {
            return Self.unavailable("local_state_unavailable")
        }
        next.candidate = DeviceLinkCandidate(
            bearer: bearer, attempt: attempt, sent: false, issuedAt: now(),
            rotates: next.current.map { DeviceLinkIdentity(deviceID: $0.deviceID, linkEpoch: $0.linkEpoch) },
            secureTransport: true
        )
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
        case linked(deviceID: String, epoch: String)
        /// Refused (401/403); `retired` when the instance said in its own
        /// typed words that the credential is unknown or revoked.
        case rejected(retired: Bool)
        case unknown
    }

    private func verify(_ bearer: String, accountID: String, instanceID: String, origin: String) async -> Verified {
        let route = route(origin)
        // Final synchronous @MainActor check immediately before `client.send`.
        guard isOriginListed(accountID: accountID, instanceID: instanceID, origin: origin) else {
            return .unknown
        }
        let response = try? await client.send(
            origin: origin, route: route, bearer: bearer, method: "PUT",
            path: .manifest, body: manifestBody(), timeout: Self.manifestSeconds
        )
        guard isOriginListed(accountID: accountID, instanceID: instanceID, origin: origin) else {
            return .unknown
        }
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
    private func close(
        _ bearer: String, code: String, accountID: String, instanceID: String, origin: String
    ) async -> Bool {
        let route = route(origin)
        guard route != .unavailable else { return false }
        // Final synchronous @MainActor check immediately before `client.send`.
        if let refusal = originRefusalEvent(accountID: accountID, instanceID: instanceID, origin: origin) {
            log(refusal.logLine)
            return false
        }
        let response = try? await client.send(
            origin: origin, route: route, bearer: bearer, method: "DELETE", path: .link,
            body: ["code": code], timeout: Self.manifestSeconds
        )
        guard isOriginListed(accountID: accountID, instanceID: instanceID, origin: origin) else {
            log(DeviceOriginGuardEvent.unlistedReplyStopped.logLine)
            return false
        }
        return response?.closesAdmission ?? false
    }

    private static func linkFields(_ body: [String: Any]) -> (deviceID: String, epoch: String)? {
        guard let deviceID = body["device_id"] as? String,
              !deviceID.isEmpty, deviceID.utf8.count <= 128,
              let epoch = LinkEpoch.valid(body["link_epoch"])
        else {
            return nil
        }
        return (deviceID, epoch)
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
            switch adoption(context.accountID, context.instanceID, context.origin) {
            case .none: authorization = nil
            case .bearer(let bearer): authorization = bearer
            case .blocked: return Self.failed("unavailable")
            }
        }
        guard isOriginListed(accountID: context.accountID, instanceID: context.instanceID, origin: context.origin) else {
            return Self.failed("unavailable")
        }
        let route = route(context.origin)
        guard route != .unavailable else { return Self.failed("secure_connection_required") }
        // Re-check listed origin right before journaling and sending.
        guard isOriginListed(accountID: context.accountID, instanceID: context.instanceID, origin: context.origin) else {
            return Self.failed("unavailable")
        }
        // From here the instance may install it: kept until known either way.
        record.candidate?.sent = true
        record.candidate?.code = code
        guard write(record, replacing: context) else { return Self.failed("unavailable") }
        // Final synchronous @MainActor check immediately before `client.send`.
        guard isOriginListed(accountID: context.accountID, instanceID: context.instanceID, origin: context.origin) else {
            record.candidate?.sent = false
            record.candidate?.code = nil
            _ = write(record, replacing: context)
            return Self.failed("unavailable")
        }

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
        guard isOriginListed(accountID: context.accountID, instanceID: context.instanceID, origin: context.origin) else {
            return isCurrent() ? Self.failed("unavailable") : .forbidden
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
                  let linked = Self.linkFields(body),
                  candidate.rotates.map({ $0.deviceID == linked.deviceID && $0.linkEpoch == linked.epoch }) ?? true
            else {
                // Not an answer to trust either way: the candidate stays
                // `sent`, and the next challenge asks about it.
                return isCurrent() ? Self.failed("unavailable") : .forbidden
            }
            record.current = DeviceLinkCredential(
                bearer: candidate.bearer, deviceID: linked.deviceID, linkEpoch: linked.epoch,
                shellVersion: shellVersion, secureTransport: true
            )
            record.candidate = nil
            marks.insert(accountID: context.accountID, instanceID: context.instanceID)
            guard write(record, replacing: context) else {
                // Still `sent` in the Keychain: recovered on the next challenge.
                return isCurrent() ? Self.failed("unavailable") : .forbidden
            }
            confirmed[binding] = DeviceLinkConfirmation(
                bearer: candidate.bearer, deviceID: linked.deviceID, linkEpoch: linked.epoch
            )
            outcome = .answer(["state": "linked", "device_id": linked.deviceID])
        case 401:
            outcome = Self.failed("code_invalid")
        case 409 where response.errorCode == DeviceChannelErrorCode.linkExists:
            // The instance still holds a link of this iPhone whose bearer is
            // gone: the user signs it out on the instance first.
            outcome = Self.failed("link_exists")
        case 409 where response.typedErrorCode == DeviceChannelErrorCode.linkChanged:
            // The link was rotated or replaced between the code and this
            // redeem: nothing was installed, and the page may start one fresh
            // attempt.
            outcome = Self.failed("link_changed")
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

    // MARK: Use by the request loop

    /// What one binding's link is for the request loop, from one read.
    enum LinkState: Equatable {
        /// Confirmed by its instance since this launch and the last lapse,
        /// and in avibe.bot's confirmed list: claims and receipts may use it.
        case usable(DeviceLinkUse)
        /// Kept, in the confirmed list, but not yet confirmed by its
        /// instance: only the confirmation (manifest) may use it.
        case unconfirmed(DeviceLinkUse)
        /// The link's credential is being recovered (a redeem's outcome is
        /// unknown) within the same management epoch: wait.
        case recovering
        /// The link of that epoch is positively over: refused by its
        /// instance, retired, another epoch is current, or the binding left
        /// avibe.bot's confirmed list.
        case ended(epoch: String?)
        /// Nothing can be concluded: unreadable, suspended, or no confirmed
        /// account list yet.
        case unknown
    }

    func state(accountID: String, instanceID: String) -> LinkState {
        guard !suspended, let membership, case .state(let state) = load() else { return .unknown }
        return Self.state(of: state, accountID: accountID, instanceID: instanceID, membership: membership,
                          excluded: excludedByUnappliedLists(accountID: accountID, instanceID: instanceID),
                          confirmed: confirmed, generation: eraseGeneration)
    }

    private static func state(
        of state: DeviceLinkState, accountID: String, instanceID: String,
        membership: (accountID: String, instances: Set<String>), excluded: Bool,
        confirmed: [String: DeviceLinkConfirmation], generation: Int
    ) -> LinkState {
        let binding = accountID + "\u{0}" + instanceID
        guard membership.accountID == accountID, membership.instances.contains(instanceID), !excluded else {
            return .ended(epoch: nil)
        }
        guard let record = state.links.first(where: { $0.accountID == accountID && $0.instanceID == instanceID }) else {
            return .unknown
        }
        if state.revokes.contains(where: { $0.instanceID == instanceID }) { return .recovering }
        guard let current = record.current else {
            return record.candidate?.sent == true ? .recovering : .unknown
        }
        let use = DeviceLinkUse(
            accountID: accountID, instanceID: instanceID, origin: record.origin,
            bearer: current.bearer, deviceID: current.deviceID, linkEpoch: current.linkEpoch,
            generation: generation
        )
        let exact = DeviceLinkConfirmation(bearer: current.bearer, deviceID: current.deviceID, linkEpoch: current.linkEpoch)
        return confirmed[binding] == exact ? .usable(use) : .unconfirmed(use)
    }

    /// What becomes of a receipt made over (account, instance, epoch), from
    /// one read: delivered over its confirmed link, kept while nothing can
    /// be concluded, or dropped on positive evidence its epoch is over.
    enum ReceiptDisposition: Equatable {
        case deliver(DeviceLinkUse)
        case keep
        case drop
    }

    func receiptDisposition(accountID: String, instanceID: String, epoch: String) -> ReceiptDisposition {
        guard !suspended, let membership, case .state(let state) = load() else { return .keep }
        if state.hasEnded(accountID: accountID, instanceID: instanceID, epoch: epoch) { return .drop }
        switch Self.state(of: state, accountID: accountID, instanceID: instanceID, membership: membership,
                          excluded: excludedByUnappliedLists(accountID: accountID, instanceID: instanceID),
                          confirmed: confirmed, generation: eraseGeneration) {
        case .ended: return .drop
        case .usable(let use): return use.linkEpoch == epoch ? .deliver(use) : .drop
        case .unconfirmed(let use): return use.linkEpoch == epoch ? .keep : .drop
        case .recovering, .unknown: return .keep
        }
    }

    /// A link's credential for claims and receipts: only a confirmed one.
    func use(accountID: String, instanceID: String) -> DeviceLinkUse? {
        if case .usable(let use) = state(accountID: accountID, instanceID: instanceID) { return use }
        return nil
    }

    /// A link's credential for its own confirmation (the manifest), usable
    /// or not yet confirmed.
    func confirmationUse(accountID: String, instanceID: String) -> DeviceLinkUse? {
        switch state(accountID: accountID, instanceID: instanceID) {
        case .usable(let use), .unconfirmed(let use): return use
        default: return nil
        }
    }

    /// Forgets end evidence no receipt or running request still needs.
    func pruneEnded(keeping: Set<DeviceLinkEnded>) {
        guard case .state(let state) = load(), let ended = state.ended,
              ended.contains(where: { !keeping.contains($0) })
        else {
            return
        }
        update { state in
            let kept = (state.ended ?? []).filter { keeping.contains($0) }
            state.ended = kept.isEmpty ? nil : kept
        }
    }

    /// Every usable link of `accountID`.
    func uses(accountID: String) -> [DeviceLinkUse] {
        guard case .state(let state) = load() else { return [] }
        return state.links.filter { $0.accountID == accountID }.compactMap {
            use(accountID: accountID, instanceID: $0.instanceID)
        }
    }

    /// Every link of `accountID` its manifest may go out for.
    func confirmationUses(accountID: String) -> [DeviceLinkUse] {
        guard case .state(let state) = load() else { return [] }
        return state.links.filter { $0.accountID == accountID }.compactMap {
            confirmationUse(accountID: accountID, instanceID: $0.instanceID)
        }
    }

    /// Its instance answered the manifest for exactly this credential and
    /// epoch: claims and receipts may use it from now on.
    func confirm(_ use: DeviceLinkUse, epoch: String) {
        guard epoch == use.linkEpoch, use.generation == eraseGeneration,
              confirmationUse(accountID: use.accountID, instanceID: use.instanceID) == use
        else {
            return
        }
        confirmed[use.accountID + "\u{0}" + use.instanceID] = DeviceLinkConfirmation(
            bearer: use.bearer, deviceID: use.deviceID, linkEpoch: use.linkEpoch
        )
    }

    /// Whether `use` is still the binding's usable link, as it was when taken.
    func isCurrent(_ use: DeviceLinkUse) -> Bool {
        use.generation == eraseGeneration && self.use(accountID: use.accountID, instanceID: use.instanceID) == use
    }

    /// Whether `use` may still send its own confirmation.
    func isCurrentForConfirmation(_ use: DeviceLinkUse) -> Bool {
        use.generation == eraseGeneration
            && confirmationUse(accountID: use.accountID, instanceID: use.instanceID) == use
    }

    /// The instance does not know this link (401) or keeps it revoked
    /// (403): it is dropped here with nothing left to withdraw, and the
    /// next first open of that instance links anew. A candidate being
    /// recovered in the same epoch is left alone.
    func linkRefused(_ use: DeviceLinkUse) {
        update { state in
            guard let index = state.links.firstIndex(where: {
                $0.accountID == use.accountID && $0.instanceID == use.instanceID
            }), state.links[index].current?.bearer == use.bearer else { return }
            state.links[index].current = nil
            // Over, unless a sent candidate may still be this epoch's link.
            if state.links[index].candidate?.sent != true {
                state.noteEnded(accountID: use.accountID, instanceID: use.instanceID, epoch: use.linkEpoch)
            }
        }
        confirmed[use.accountID + "\u{0}" + use.instanceID] = nil
    }

    // MARK: Account and instance changes

    /// The account session lapsed, or its state is unknown: every use stops
    /// at once, and the links stay (locked in the Keychain), so the same
    /// owner signing in again finds the link that work in flight is bound
    /// to (security review of #4510: a lapse is not a sign-out).
    func suspend() {
        guard !suspended else { return }
        suspended = true
        membership = nil
        confirmed.removeAll()
        eraseGeneration += 1
        attempts.removeAll()
    }

    /// Signed out by the person: every link ends now, and its bearer is
    /// kept only to withdraw it from its instance (`DeviceLinkRevoke`).
    func signedOut() {
        // No account now: nothing is used until one is confirmed.
        suspended = true
        membership = nil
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
        let listed = Set(instanceIDs)
        // Before any read of the links: work in flight for a binding this
        // list may drop is fenced, confirmations of dropped bindings go, and
        // the list waits to be applied (a locked Keychain keeps it queued).
        if membership.map({ $0.accountID != accountID || !$0.instances.isSubset(of: listed) }) ?? true {
            eraseGeneration += 1
            attempts = attempts.filter { _, issued in
                listed.contains { issued.binding == accountID + "\u{0}" + $0 }
            }
        }
        confirmed = confirmed.filter { key, _ in
            key.hasPrefix(accountID + "\u{0}") && listed.contains(String(key.dropFirst(accountID.count + 1)))
        }
        unappliedLists.append([accountID] + instanceIDs)
        membership = (accountID, listed)
        suspended = false
        guard case .state(let state) = load() else { return }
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
            guard isActive() else { continue }
            // Only send DELETE when avibe.bot's confirmed list still places
            // this instance at `revoke.origin`; otherwise retire locally only
            // and send no credential.
            guard isOriginListed(accountID: revoke.accountID, instanceID: revoke.instanceID, origin: revoke.origin) else {
                update { $0.revokes.removeAll { $0.bearer == revoke.bearer } }
                log(DeviceOriginGuardEvent.deleteRetiredLocally.logLine)
                continue
            }
            // Never around the instance's route policy: a held or foreign
            // port waits for the next pass.
            let route = route(revoke.origin)
            guard route != .unavailable, isActive() else { continue }
            // Final synchronous @MainActor check immediately before `client.send`.
            guard isOriginListed(accountID: revoke.accountID, instanceID: revoke.instanceID, origin: revoke.origin) else {
                update { $0.revokes.removeAll { $0.bearer == revoke.bearer } }
                log(DeviceOriginGuardEvent.deleteRetiredLocally.logLine)
                continue
            }
            let response = try? await client.send(
                origin: revoke.origin, route: route,
                bearer: revoke.bearer, method: "DELETE", path: .link,
                body: revoke.code.map { ["code": $0] }, timeout: Self.manifestSeconds
            )
            // If the list changed while DELETE was in flight so this origin is
            // no longer confirmed-listed, retire locally and never resend.
            guard isOriginListed(accountID: revoke.accountID, instanceID: revoke.instanceID, origin: revoke.origin) else {
                update { $0.revokes.removeAll { $0.bearer == revoke.bearer } }
                log(DeviceOriginGuardEvent.deleteRetiredLocally.logLine)
                continue
            }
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
