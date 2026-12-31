import Foundation
import Security

// The App's own transport key for each account and instance
// (docs/plans/remote-direct-rendezvous.md, section 4a, "Lasting admission").
//
// Until now the key was made anew at every launch. The App keeps it instead,
// so that the instance can keep it admitted while the session that named it
// counts. The key is the transport's door and nothing else: no request is
// answered for it, and it is not a login.

/// The account and the instance one kept key belongs to.
struct DirectHomeBinding: Hashable, Sendable {
    let accountID: String
    let instanceID: String

    /// One string for both: neither identifier contains a NUL.
    var name: String {
        accountID + "\u{0}" + instanceID
    }

    init(accountID: String, instanceID: String) {
        self.accountID = accountID
        self.instanceID = instanceID
    }

    init?(name: String) {
        let parts = name.split(separator: "\u{0}", maxSplits: 1, omittingEmptySubsequences: false)
        guard parts.count == 2, !parts[0].isEmpty, !parts[1].isEmpty else {
            return nil
        }
        self.init(accountID: String(parts[0]), instanceID: String(parts[1]))
    }
}

/// One kept key: its 32 secret bytes, and the endpoint ID that is their
/// public half, as the binding gave both when it made the key.
struct DirectHomeKey: Codable, Equatable {
    let secret: Data
    /// 64 lowercase hex characters.
    let endpointID: String

    var launchKey: DirectIrohLaunchKey? {
        guard secret.count == DirectEndpointID.byteCount, let id = DirectEndpointID(hex: endpointID) else {
            return nil
        }
        return DirectIrohLaunchKey(secret: secret, endpointID: id)
    }
}

/// Everything kept, by `DirectHomeBinding.name`.
struct DirectHomeState: Codable, Equatable {
    var keys: [String: DirectHomeKey] = [:]

    var isEmpty: Bool {
        keys.isEmpty
    }
}

enum DirectHomeStoreError: Error, Equatable {
    /// The Keychain cannot be read while the iPhone is locked.
    case locked
    case unavailable
    /// The item is there and unreadable: nothing in it can be used.
    case corrupt
}

protocol DirectHomeStoring {
    func load() throws -> DirectHomeState
    func save(_ state: DirectHomeState) throws
}

/// One App-private Keychain item: readable only while the iPhone is unlocked
/// (the App dials only in front), this device only, never synchronized. It is
/// not in a backup that another iPhone could restore.
struct DirectHomeKeychainStore: DirectHomeStoring {
    private let itemAccess: PushKeychainItemAccessing

    init(itemAccess: PushKeychainItemAccessing = SystemPushKeychainItemAccess()) {
        self.itemAccess = itemAccess
    }

    private struct Contents: Codable {
        var version = 1
        var state: DirectHomeState
    }

    private var query: [String: Any] {
        [kSecClass as String: kSecClassGenericPassword,
         kSecAttrService as String: "bot.avibe.ios.direct.home",
         kSecAttrAccount as String: "keys",
         kSecAttrSynchronizable as String: false]
    }

    func load() throws -> DirectHomeState {
        var request = query
        request[kSecReturnData as String] = true
        request[kSecMatchLimit as String] = kSecMatchLimitOne
        let (status, value) = itemAccess.copyMatching(request)
        switch status {
        case errSecSuccess: break
        case errSecItemNotFound: return DirectHomeState()
        case errSecInteractionNotAllowed: throw DirectHomeStoreError.locked
        default: throw DirectHomeStoreError.unavailable
        }
        guard let data = value as? Data,
              let contents = try? JSONDecoder().decode(Contents.self, from: data),
              contents.version == 1
        else {
            throw DirectHomeStoreError.corrupt
        }
        return contents.state
    }

    func save(_ state: DirectHomeState) throws {
        if state.isEmpty {
            let status = itemAccess.delete(query)
            guard status == errSecSuccess || status == errSecItemNotFound else {
                throw status == errSecInteractionNotAllowed
                    ? DirectHomeStoreError.locked : DirectHomeStoreError.unavailable
            }
            return
        }
        guard let data = try? JSONEncoder().encode(Contents(state: state)) else {
            throw DirectHomeStoreError.unavailable
        }
        let attributes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        ]
        var status = itemAccess.update(query, attributes: attributes)
        if status == errSecItemNotFound {
            var insert = query
            insert.merge(attributes) { _, new in new }
            status = itemAccess.add(insert)
        }
        guard status == errSecSuccess else {
            throw status == errSecInteractionNotAllowed
                ? DirectHomeStoreError.locked : DirectHomeStoreError.unavailable
        }
    }
}

/// The kept keys, and when each one ends.
///
/// - **Made once** for an account and instance, at the first selection, and
///   kept. A key the Keychain cannot give or take just now (the iPhone is
///   locked) is `nil`: the transport then uses a key for this launch only,
///   as it always did.
/// - **Ends with the sign-in to avibe.bot:** the person signing out ends them
///   all; avibe.bot's confirmed answer ends those of another account and of
///   instances it no longer lists. A lapsed or unknown account session ends
///   nothing: the instance is still the person's own, and reaching it must
///   not wait for avibe.bot.
/// - **Ends with the App.** A Keychain item outlives the App's deletion. It
///   counts only beside a mark in the App's own preferences, which do not:
///   without the mark whatever is found is erased unread.
/// - An erasure the Keychain refuses (locked) is owed and done before
///   anything is read again.
@MainActor
final class DirectHomeKeys {
    static let shared = DirectHomeKeys()

    private let store: DirectHomeStoring
    private let defaults: UserDefaults
    private let makeKey: () -> DirectIrohLaunchKey?

    private static let installedKey = "bot.avibe.direct.home.installed"
    private static let owedEraseKey = "bot.avibe.direct.home.owedErase"
    private static let owedListsKey = "bot.avibe.direct.home.owedLists"

    init(
        store: DirectHomeStoring = DirectHomeKeychainStore(),
        defaults: UserDefaults = .standard,
        makeKey: @escaping () -> DirectIrohLaunchKey? = { try? DirectIrohBinding().makeLaunchKey() }
    ) {
        self.store = store
        self.defaults = defaults
        self.makeKey = makeKey
    }

    /// The key of `binding`: the kept one, or one made and kept now. `nil`
    /// when nothing can be read or kept at this moment.
    func key(for binding: DirectHomeBinding) -> DirectIrohLaunchKey? {
        guard !binding.accountID.isEmpty, !binding.instanceID.isEmpty, var state = settled() else {
            return nil
        }
        if let kept = state.keys[binding.name] {
            if let key = kept.launchKey {
                return key
            }
            // Not a key: dropped, and another is made below.
            state.keys[binding.name] = nil
        }
        guard let made = makeKey() else {
            return nil
        }
        state.keys[binding.name] = DirectHomeKey(secret: made.secret, endpointID: made.endpointID.hex)
        do {
            try store.save(state)
        } catch {
            // Not kept, so not used as a kept key: it would be another one
            // at the next launch while the instance still held this one.
            return nil
        }
        return made
    }

    /// The account's sign-in to avibe.bot changed.
    func accountEvent(_ event: HealthAccountEvent) {
        switch event {
        case .signedOut(explicit: true):
            defaults.set(true, forKey: Self.owedEraseKey)
            defaults.removeObject(forKey: Self.owedListsKey)
        case .signedOut(explicit: false), .authorizationUnavailable:
            return
        case .authenticated(let accountID, let instanceIDs):
            // What is owed stays one list, however long the Keychain stays
            // locked. Two lists of one account keep what both list. A list
            // of another account after one that is still owed leaves
            // nothing of either: the first ends every key that is not its
            // account's, the second every key that is.
            let owed = (defaults.array(forKey: Self.owedListsKey) as? [[String]])?.last
            var listed = instanceIDs
            if let owed, let owedAccount = owed.first {
                if owedAccount == accountID {
                    let before = Set(owed.dropFirst())
                    listed = instanceIDs.filter(before.contains)
                } else {
                    defaults.set(true, forKey: Self.owedEraseKey)
                }
            }
            defaults.set([[accountID] + listed], forKey: Self.owedListsKey)
        }
        _ = settled()
    }

    /// The state after everything owed has been done to it, or `nil` when
    /// the Keychain cannot be read or changed now. Nothing is read before a
    /// survivor of an earlier installation and an owed erasure are gone.
    private func settled() -> DirectHomeState? {
        if !defaults.bool(forKey: Self.installedKey) || defaults.bool(forKey: Self.owedEraseKey) {
            do {
                try store.save(DirectHomeState())
            } catch {
                return nil
            }
            defaults.set(true, forKey: Self.installedKey)
            defaults.removeObject(forKey: Self.owedEraseKey)
        }
        var state: DirectHomeState
        do {
            state = try store.load()
        } catch DirectHomeStoreError.corrupt {
            guard (try? store.save(DirectHomeState())) != nil else {
                return nil
            }
            state = DirectHomeState()
        } catch {
            return nil
        }
        let lists = defaults.array(forKey: Self.owedListsKey) as? [[String]] ?? []
        guard !lists.isEmpty else {
            return state
        }
        // Each confirmed list in turn: a later one does not bring back what
        // an earlier one ended.
        var kept = state
        for list in lists {
            guard let accountID = list.first else {
                continue
            }
            let listed = Set(list.dropFirst())
            kept.keys = kept.keys.filter { name, _ in
                guard let binding = DirectHomeBinding(name: name) else {
                    return false
                }
                return binding.accountID == accountID && listed.contains(binding.instanceID)
            }
        }
        if kept != state {
            guard (try? store.save(kept)) != nil else {
                return nil
            }
        }
        defaults.removeObject(forKey: Self.owedListsKey)
        return kept
    }
}
