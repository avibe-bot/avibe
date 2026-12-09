import Foundation
import Security

struct HealthDeviceIdentity: Codable, Equatable {
    let installationID: String
    let accountID: String
    let instanceID: String
    let instanceName: String
    let origin: String
    let deviceID: String
    let credential: String
    var websiteDataStoreID: UUID? = nil

    /// A device that exists only on a device link (#4510 D7, part b): its
    /// phone was never paired on the legacy paths, so it has no legacy
    /// bearer. Its `credential` is this marker, never a bearer: every legacy
    /// path refuses it, and it never becomes an Authorization header.
    static let linkOnlyPrefix = "link-only:"

    var isLinkOnly: Bool { Self.isLinkOnly(credential: credential) }

    static func isLinkOnly(credential: String) -> Bool { credential.hasPrefix(linkOnlyPrefix) }

    static func linkOnly(
        installationID: String, accountID: String, instanceID: String, instanceName: String, origin: String,
        deviceID: String, websiteDataStoreID: UUID?
    ) -> HealthDeviceIdentity {
        HealthDeviceIdentity(
            installationID: installationID, accountID: accountID, instanceID: instanceID, instanceName: instanceName,
            origin: origin, deviceID: deviceID, credential: linkOnlyPrefix + deviceID,
            websiteDataStoreID: websiteDataStoreID
        )
    }
}

protocol HealthCredentialStoring {
    func load() throws -> HealthDeviceIdentity?
    func save(_ identity: HealthDeviceIdentity) throws
    func clear() throws
    func installationID() throws -> String
}

extension HealthCredentialStoring {
    func installationID() throws -> String { try load()?.installationID ?? UUID().uuidString.lowercased() }
}

/// App-private, never shared with the notification service or iCloud Keychain.
struct HealthCredentialStore: HealthCredentialStoring {
    private let itemAccess: PushKeychainItemAccessing

    init(itemAccess: PushKeychainItemAccessing = SystemPushKeychainItemAccess()) { self.itemAccess = itemAccess }

    private var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "bot.avibe.ios.health.device",
         kSecAttrAccount as String: "device",
         kSecAttrSynchronizable as String: false]
    }

    func load() throws -> HealthDeviceIdentity? {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        let (status, value) = itemAccess.copyMatching(request)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess else { throw HealthCredentialReadError.status(status) }
        guard let data = value as? Data else { throw HealthSyncError.code("credential_corrupt") }
        return try JSONDecoder().decode(HealthDeviceIdentity.self, from: data)
    }

    func save(_ identity: HealthDeviceIdentity) throws {
        let attributes: [String: Any] = [
            kSecValueData as String: try JSONEncoder().encode(identity),
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let status = itemAccess.update(query, attributes: attributes)
        if status == errSecItemNotFound {
            var insert = query
            insert.merge(attributes) { _, new in new }
            guard itemAccess.add(insert) == errSecSuccess else {
                throw HealthSyncError.code("credential_unavailable")
            }
        } else if status != errSecSuccess {
            throw HealthSyncError.code("credential_unavailable")
        }
    }

    func installationID() throws -> String {
        var installationQuery = query
        installationQuery[kSecAttrService as String] = "bot.avibe.ios.health.installation"
        var lookup = installationQuery
        lookup[kSecReturnData as String] = true
        lookup[kSecMatchLimit as String] = kSecMatchLimitOne
        let (status, value) = itemAccess.copyMatching(lookup)
        if status == errSecSuccess, let data = value as? Data,
           let value = String(data: data, encoding: .utf8), UUID(uuidString: value) != nil { return value }
        guard status == errSecItemNotFound else { throw HealthSyncError.code("credential_unavailable") }
        let id = UUID().uuidString.lowercased()
        installationQuery[kSecValueData as String] = Data(id.utf8)
        installationQuery[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        guard itemAccess.add(installationQuery) == errSecSuccess else { throw HealthSyncError.code("credential_unavailable") }
        return id
    }

    func clear() throws {
        let status = itemAccess.delete(query)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw HealthSyncError.code("credential_unavailable")
        }
    }
}

enum HealthCredentialReadError: Error { case status(OSStatus) }

enum HealthSyncError: Error, Equatable {
    case code(String)
    case http(Int, String, TimeInterval?)

    var code: String {
        switch self {
        case .code(let code), .http(_, let code, _): return code
        }
    }
}

struct HealthPendingResult: Codable {
    let id: String
    var claimToken: String
    var outcome: String
    var states: [String: String]
    var error: String?
    var uploadID: String?
    var ready = false
    var acknowledged = false
    var completedAt = Date()
}

struct HealthPendingConsent: Codable {
    let requestID: String
    let pairingCode: String
    let metrics: [String]
}

struct HealthSyncState: Codable {
    // Optional additions decode released four-metric state without rewriting it.
    var confirmedMetrics: [String]?
    var pendingConsent: HealthPendingConsent?
    var backfillMetrics: [String]?
    var sequence: Int64 = 0
    var completed: [String: HealthPendingResult] = [:]
    var uploads: [String] = []
    var initialBackfillPending = true
    /// A 426 (update required) on the legacy paths, its only cause now;
    /// lifted by adoption onto a device link.
    var suspended = false
    var cleanupPending = false
    var committedDeviceID: String?
    /// History walk progress; nil until the instance first offers history.
    var history: HealthHistoryState?
    /// The device link (`deviceID#linkEpoch`) that adopted this device
    /// (#4510 D7): set once, durably, with `suspended` cleared. From then on
    /// Health's traffic goes over that link, never to the legacy paths.
    var channelLink: String?
    /// The last grant the instance named on that link, restored at launch
    /// before the first manifest reply (nil: none named yet).
    var channelGrant: String?
    /// Set with `channelLink` until the adoption's outbox reconciliation is
    /// done.
    var channelReconcilePending: Bool?
    /// After adoption, the one fresh recent window, until it is queued.
    var channelFreshWindowOwed: Bool?
}

/// The consent this phone approved and sent over the link, written before it
/// goes out (#4510 D7, part b; device-channel.md, the consent row). It is a
/// record, never evidence: nothing reads it to widen a scope or to adopt a
/// grant. A reply that was lost is recovered by claiming the request again
/// (an identical retry returns the same grant while it is current).
struct HealthConsentJournal: Codable, Equatable {
    let requestID: String
    let metrics: [String]
    /// The link (`deviceID#linkEpoch`) it went over.
    let link: String
    /// The grant current when it was written (nil: none).
    let priorGrant: String?

    /// Beside the sync directory, never inside it: a cleanup or a rolled-back
    /// device removes that directory and must not take this record with it.
    static func url(_ directory: URL) -> URL {
        directory.deletingLastPathComponent().appendingPathComponent("\(directory.lastPathComponent)-consent-journal.json")
    }

    func write(in directory: URL) throws {
        let url = Self.url(directory)
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try JSONEncoder().encode(self).write(
            to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
        )
        // Never in a backup.
        var excluded = url
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? excluded.setResourceValues(values)
    }

    static func read(in directory: URL) -> HealthConsentJournal? {
        (try? Data(contentsOf: url(directory))).flatMap { try? JSONDecoder().decode(HealthConsentJournal.self, from: $0) }
    }

    static func clear(in directory: URL) {
        try? FileManager.default.removeItem(at: url(directory))
    }
}

/// Only health sync owns this directory; no payload is placed in app groups.
final class HealthDeviceStore {
    let directory: URL
    private(set) var state: HealthSyncState

    init(directory: URL) throws {
        self.directory = directory
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true,
                                                attributes: [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication])
        var url = directory
        var resources = URLResourceValues()
        resources.isExcludedFromBackup = true
        try url.setResourceValues(resources)
        let stateURL = directory.appendingPathComponent("state.json")
        if FileManager.default.fileExists(atPath: stateURL.path) {
            state = try JSONDecoder().decode(HealthSyncState.self, from: Data(contentsOf: stateURL))
            // Older builds also suspended for a refused upload, for good. On
            // the device link that was the only cause (adoption clears the
            // flag and the link's 426 never sets it), so it is lifted here.
            if state.suspended, state.channelLink != nil { state.suspended = false }
        } else {
            state = HealthSyncState()
        }
    }

    func update(_ change: (inout HealthSyncState) -> Void) throws {
        var next = state
        change(&next)
        try JSONEncoder().encode(next).write(to: directory.appendingPathComponent("state.json"),
                                            options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        state = next
    }

    func nextSequence() throws -> Int64 {
        guard state.sequence < Int64.max else { throw HealthSyncError.code("sequence_exhausted") }
        try update { $0.sequence += 1 }
        return state.sequence
    }

    func enqueue(_ payload: [String: Any], prepare: (inout HealthSyncState, String) -> Void = { _, _ in }) throws -> String {
        let data = try JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys])
        guard data.count <= 256 * 1024 else { throw HealthSyncError.code("invalid_payload") }
        let id = UUID().uuidString
        try data.write(to: file(id), options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        try update {
            $0.uploads.append(id)
            prepare(&$0, id)
        }
        return id
    }

    func file(_ id: String) -> URL { directory.appendingPathComponent(id + ".json") }

    /// Queues one history slice on the history sequence, above both what the
    /// instance accepted and what this phone sent.
    func enqueueHistory(_ payload: (Int64) -> [String: Any]) throws -> String {
        guard var history = state.history else { throw HealthSyncError.code("not_connected") }
        let base = max(history.sequence, history.acceptedSeq)
        guard base < Int64.max else { throw HealthSyncError.code("sequence_exhausted") }
        let data = try JSONSerialization.data(withJSONObject: payload(base + 1), options: [.sortedKeys])
        guard data.count <= 256 * 1024 else { throw HealthSyncError.code("invalid_payload") }
        let id = UUID().uuidString
        try data.write(to: file(id), options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        history.sequence = base + 1
        history.uploads.append(id)
        try update { $0.history = history }
        return id
    }

    func removeHistoryUploads(prepare: (inout HealthHistoryState) -> Void = { _ in }) throws {
        let ids = state.history?.uploads ?? []
        try update {
            $0.history?.uploads.removeAll()
            if $0.history != nil { prepare(&$0.history!) }
        }
        for id in ids where FileManager.default.fileExists(atPath: file(id).path) {
            try FileManager.default.removeItem(at: file(id))
        }
    }

    func removeUpload(_ id: String, prepare: (inout HealthSyncState) -> Void = { _ in }) throws {
        try update {
            $0.uploads.removeAll { $0 == id }
            prepare(&$0)
        }
        if FileManager.default.fileExists(atPath: file(id).path) {
            try FileManager.default.removeItem(at: file(id))
        }
    }

    func prepareForCleanup() throws {
        try update {
            $0.cleanupPending = true
            $0.committedDeviceID = nil
            $0.uploads.removeAll()
            $0.completed.removeAll()
            $0.history = nil
        }
        for file in try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            where file.lastPathComponent != "state.json" {
            try FileManager.default.removeItem(at: file)
        }
    }

    func clear() throws {
        try Self.removeDirectory(directory)
        state = HealthSyncState()
    }

    /// Removes the sync directory without decoding its state. Absence counts as
    /// removed only when the file system reports the directory missing; access
    /// or other failures are thrown so cleanup stays pending.
    static func removeDirectory(_ directory: URL) throws {
        do { try FileManager.default.removeItem(at: directory) }
        catch let error as CocoaError where error.code == .fileNoSuchFile {}
    }
}
