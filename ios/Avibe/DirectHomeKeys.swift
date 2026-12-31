import CryptoKit
import Foundation
import os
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

/// What the App remembers of one instance's endpoint, to dial it again
/// without asking first: the last answer it accepted that said the key's
/// admission is a lasting one. Public endpoint information of the person's
/// own instance, and still kept in the Keychain beside the key: it names
/// addresses of their home network, and it must not travel in a backup.
struct DirectHomeRecord: Codable, Equatable {
    struct Address: Codable, Equatable {
        let kind: String
        let address: String
    }

    /// The instance's host the answer was for.
    let host: String
    /// The instance's endpoint ID, 64 lowercase hex characters.
    let endpointID: String
    let addresses: [Address]
    let relayPolicy: String?
    let relayURL: String?
    let generation: String
    /// The instance's tag of the sign-in the answer was given to.
    let signIn: String
    /// When the public name last said this endpoint ID is the one it leads
    /// to (`DirectHomeConfirmer`), as seconds since 1970 on the wall clock,
    /// which counts sleep and survives a restart. Nil until it has.
    var confirmedAt: Double?

    /// The answer this record stands for, read again through the same
    /// checks a fresh answer passes: an address or a relay this build would
    /// not take from an answer is not taken from memory either.
    var offer: DirectRendezvousOffer? {
        guard let id = DirectEndpointID(hex: endpointID) else {
            return nil
        }
        let admitted = addresses.prefix(DirectRendezvous.maxAddresses).compactMap {
            DirectCandidateAddress.admit(kind: $0.kind, address: $0.address)
        }
        let relay = DirectTrialRelay.admit(policy: relayPolicy, url: relayURL)
        guard !generation.isEmpty, !admitted.isEmpty || relay != nil else {
            return nil
        }
        return DirectRendezvousOffer(
            generation: generation,
            endpointID: id,
            addresses: admitted,
            relay: relay,
            lifetimeSeconds: DirectRendezvous.maxLifetimeSeconds,
            isLasting: true,
            signIn: signIn
        )
    }
}

/// Everything kept, by `DirectHomeBinding.name`.
struct DirectHomeState: Codable, Equatable {
    var keys: [String: DirectHomeKey] = [:]
    /// Absent in an item written before endpoints were remembered.
    var homes: [String: DirectHomeRecord]?
    /// The endpoint ID (hex) a path from memory has carried to since the
    /// public name last said yes for it, by binding. It outlives the record:
    /// while it stands, what that path brought into the page is unconfirmed,
    /// and the public name's no for it has the page cleaned and loaded again
    /// whenever it comes.
    var carried: [String: String]?

    var isEmpty: Bool {
        keys.isEmpty && (homes ?? [:]).isEmpty && (carried ?? [:]).isEmpty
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
    private let now: () -> Date

    /// How long a remembered endpoint may be dialled after the public name
    /// last confirmed it. The App's own limit: the instance's limits are
    /// kept by the instance, and the one computer that will not keep them is
    /// one that is no longer the person's.
    static let memoryLifetime: TimeInterval = 7 * 24 * 3600
    /// How long after the public name's yes a path to the remembered
    /// endpoint carries at once, without waiting for the next yes. The App
    /// asks every five minutes while a path is open, so this is a return
    /// within about a quarter of an hour of the last use.
    static let recentYes: TimeInterval = 15 * 60

    private static let installedKey = "bot.avibe.direct.home.installed"
    private static let owedEraseKey = "bot.avibe.direct.home.owedErase"
    private static let owedListsKey = "bot.avibe.direct.home.owedLists"
    private static let owedForgetKey = "bot.avibe.direct.home.owedForget"
    private static let localDialKey = "bot.avibe.direct.home.localDial"

    init(
        store: DirectHomeStoring = DirectHomeKeychainStore(),
        defaults: UserDefaults = .standard,
        makeKey: @escaping () -> DirectIrohLaunchKey? = { try? DirectIrohBinding().makeLaunchKey() },
        now: @escaping () -> Date = Date.init
    ) {
        self.store = store
        self.defaults = defaults
        self.makeKey = makeKey
        self.now = now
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

    /// Whether `endpointID` is the kept key of `binding`: only then is a
    /// lasting admission asked for.
    func isKept(_ endpointID: DirectEndpointID, for binding: DirectHomeBinding) -> Bool {
        settled()?.keys[binding.name]?.endpointID == endpointID.hex
    }

    // MARK: The remembered endpoint

    /// This installation has sent packets to local addresses after an
    /// accepted answer, so iOS has asked its Local Network question, or will
    /// not ask it here (it asks once for an installation). Without the mark
    /// nothing is dialled from memory: a dial before any answer must never
    /// be what brings that question up. The mark lives in the App's own
    /// preferences and ends with the App.
    var hasDialledLocally: Bool {
        defaults.bool(forKey: Self.localDialKey)
    }

    func noteLocalDial() {
        defaults.set(true, forKey: Self.localDialKey)
    }

    /// The endpoint to dial from memory for `binding` at `host`, or nil:
    /// nothing remembered, another host, never confirmed by the public name,
    /// confirmed more than `memoryLifetime` ago, or confirmed "later than
    /// now" (the clock was set back, which must not lengthen anything).
    func remembered(for binding: DirectHomeBinding, host: String) -> DirectIrohRemembered? {
        guard hasDialledLocally, let record = settled()?.homes?[binding.name], record.host == host,
              let confirmedAt = record.confirmedAt
        else {
            return nil
        }
        // A yes "from later than now" (the clock was set back) is no yes.
        let age = now().timeIntervalSince1970 - confirmedAt
        guard age >= 0, age < Self.memoryLifetime, let offer = record.offer else {
            return nil
        }
        return DirectIrohRemembered(offer: offer, confirmedRecently: age < Self.recentYes)
    }

    /// The public name said no to `endpointID`: forgotten, if that is still
    /// what is remembered for `binding`. While the item cannot be read, what
    /// is remembered cannot have changed either: it is forgotten as it is.
    func reject(_ endpointID: DirectEndpointID, for binding: DirectHomeBinding) {
        if let state = settled(), state.homes?[binding.name]?.endpointID != endpointID.hex {
            return
        }
        forget(binding)
    }

    /// An accepted answer said the key's admission is a lasting one. The
    /// record of another sign-in, or of another endpoint, is replaced and is
    /// unconfirmed again; the same one keeps its confirmation.
    /// Returns whether the public name has still to confirm it.
    @discardableResult
    func remember(_ offer: DirectRendezvousOffer, for binding: DirectHomeBinding, host: String) -> Bool {
        guard offer.isLasting, let signIn = offer.signIn, var state = settled(), state.keys[binding.name] != nil else {
            return false
        }
        var record = DirectHomeRecord(
            host: host,
            endpointID: offer.endpointID.hex,
            addresses: offer.addresses.map { .init(kind: $0.kind.rawValue, address: $0.socketAddress) },
            relayPolicy: offer.relay?.policy.rawValue,
            relayURL: offer.relay?.url,
            generation: offer.generation,
            signIn: signIn,
            confirmedAt: nil
        )
        if let known = state.homes?[binding.name], known.host == host, known.endpointID == record.endpointID,
           known.signIn == signIn
        {
            record.confirmedAt = known.confirmedAt
        }
        guard state.homes?[binding.name] != record else {
            return record.confirmedAt == nil
        }
        var homes = state.homes ?? [:]
        homes[binding.name] = record
        state.homes = homes
        try? store.save(state)
        return record.confirmedAt == nil
    }

    /// The public name said `endpointID` is the one it leads to.
    func confirmed(_ endpointID: DirectEndpointID, for binding: DirectHomeBinding) {
        guard var state = settled() else {
            return
        }
        let before = state
        if var record = state.homes?[binding.name], record.endpointID == endpointID.hex {
            record.confirmedAt = now().timeIntervalSince1970
            state.homes?[binding.name] = record
        }
        // The yes also stands for what a path to this endpoint has carried.
        if state.carried?[binding.name] == endpointID.hex {
            state.carried?[binding.name] = nil
        }
        if state != before {
            try? store.save(state)
        }
    }

    /// A path from memory is about to carry to `endpointID` without the
    /// public name's yes of this stay. Written before its first stream.
    /// Returns whether the mark stands: where it cannot be written (the
    /// Keychain is shut), the path must wait for the yes.
    func markCarried(_ endpointID: DirectEndpointID, for binding: DirectHomeBinding) -> Bool {
        guard var state = settled() else {
            return false
        }
        if let stands = state.carried?[binding.name] {
            // The mark of another endpoint is not written over: what that
            // one carried is still unsettled, and this path waits.
            return stands == endpointID.hex
        }
        var carried = state.carried ?? [:]
        carried[binding.name] = endpointID.hex
        state.carried = carried
        return (try? store.save(state)) != nil
    }

    /// The endpoint a path from memory has carried to since the public
    /// name's last yes for it. While the Keychain cannot be read that is
    /// not known, which is not the same as no mark.
    func carried(for binding: DirectHomeBinding) -> DirectIrohMark {
        guard let state = settled() else {
            return .unreadable
        }
        return state.carried?[binding.name].flatMap { DirectEndpointID(hex: $0) }.map { .endpoint($0) } ?? .nothing
    }

    /// The page was cleaned and loaded again by the public name, or an
    /// answer that came by the public origin named the endpoint. Only the
    /// mark of `endpointID` goes: one written since for another stays.
    func unmarkCarried(_ endpointID: DirectEndpointID, for binding: DirectHomeBinding) {
        guard var state = settled(), state.carried?[binding.name] == endpointID.hex else {
            return
        }
        state.carried?[binding.name] = nil
        try? store.save(state)
    }

    /// Nothing is remembered of `binding`'s endpoint any more; its key stays.
    func forget(_ binding: DirectHomeBinding) {
        // Owed first, like any erasure, and done by the next reading of the
        // item, now if it can be read now: a Keychain that cannot be read or
        // written at this moment (the iPhone is locked) must not leave what
        // the public name rejected to be dialled after the next unlock.
        var owed = defaults.stringArray(forKey: Self.owedForgetKey) ?? []
        if !owed.contains(binding.name) {
            owed.append(binding.name)
            defaults.set(owed, forKey: Self.owedForgetKey)
        }
        _ = settled()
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
        let owedForget = defaults.stringArray(forKey: Self.owedForgetKey) ?? []
        if !owedForget.isEmpty {
            let before = state
            for name in owedForget {
                state.homes?[name] = nil
            }
            if state != before {
                guard (try? store.save(state)) != nil else {
                    return nil
                }
            }
            defaults.removeObject(forKey: Self.owedForgetKey)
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
            let stays: (String) -> Bool = { name in
                guard let binding = DirectHomeBinding(name: name) else {
                    return false
                }
                return binding.accountID == accountID && listed.contains(binding.instanceID)
            }
            kept.keys = kept.keys.filter { name, _ in stays(name) }
            kept.homes = kept.homes?.filter { name, _ in stays(name) }
            kept.carried = kept.carried?.filter { name, _ in stays(name) }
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

extension DirectIrohMemory {
    /// The transport's memory over the App's kept keys and the public name.
    @MainActor
    static func kept(in keys: DirectHomeKeys, confirmer: DirectHomeConfirmer) -> DirectIrohMemory {
        let binding: (DirectIrohSelection) -> DirectHomeBinding = {
            DirectHomeBinding(accountID: $0.accountID, instanceID: $0.instanceID)
        }
        return DirectIrohMemory(
            remembered: { keys.remembered(for: binding($0), host: $0.host) },
            remember: { keys.remember($1, for: binding($0), host: $0.host) },
            forget: { keys.forget(binding($0)) },
            reject: { keys.reject($1, for: binding($0)) },
            carried: { keys.carried(for: binding($0)) },
            carrying: { keys.markCarried($1, for: binding($0)) },
            unmark: { keys.unmarkCarried($1, for: binding($0)) },
            confirm: { host, endpointID in await confirmer.confirm(host: host, endpointID: endpointID) },
            confirmed: { keys.confirmed($1, for: binding($0)) },
            dialledLocally: { keys.noteLocalDial() },
            fault: { DirectDialFaults.shared.record($0, from: $1) }
        )
    }
}

// MARK: - The public name's word

/// What the public name says of a remembered endpoint ID
/// (docs/plans/remote-direct-rendezvous.md, section 6a).
enum DirectHomeConfirmation: Equatable, Sendable {
    /// `200 {"current": true}`: it is the one the public name leads to.
    case current
    /// `200 {"current": false}`: the instance there publishes another. The
    /// only no.
    case another
    /// The public origin cannot be reached, and that is certain at once:
    /// the name does not resolve, nothing connects, what answers does not
    /// hold the name's certificate, or the edge in front of the instance
    /// says itself that it cannot reach it.
    case unreachable
    /// No answer whatever within the three seconds.
    case silence
    /// An answer under the public name's own certificate that is neither
    /// yes nor no: the instance publishes nothing just now, refuses for
    /// being asked too often, does not know the question, or the edge
    /// answers something else. The public road is there.
    case alive

    /// Neither yes nor no: nothing is moved and nothing is forgotten.
    var isNoWord: Bool {
        self != .current && self != .another
    }
}

/// Asks the instance's public name, natively and without a cookie, whether
/// the endpoint ID the App remembers is still the one published there.
///
/// The App's signed rendezvous request cannot answer that: it runs in the
/// page's WebView and rides whatever the page rides, the remembered
/// connection included. This request never does. Its session is ephemeral,
/// has no proxy (the App's listener is a proxy of the page's data store
/// only), keeps no cookie and follows no redirect, so it goes where the
/// system's DNS sends the instance's name.
final class DirectHomeConfirmer: Sendable {
    static let seconds: TimeInterval = 3
    private static let label = Data("avibe-direct-confirm/1".utf8) + Data([0])
    private static let logger = Logger(
        subsystem: Bundle.main.bundleIdentifier ?? "com.avibe",
        category: "DirectTransport"
    )

    /// `SHA-256(label || nonce || endpoint ID)` in lowercase hex.
    static func proof(nonce: Data, endpointID: DirectEndpointID) -> String {
        SHA256.hash(data: label + nonce + endpointID.bytes).map { String(format: "%02x", $0) }.joined()
    }

    static func url(host: String, nonce: Data, endpointID: DirectEndpointID) -> URL? {
        var components = URLComponents()
        components.scheme = "https"
        components.host = host
        components.path = "/api/direct/confirm"
        components.queryItems = [
            URLQueryItem(name: "n", value: nonce.map { String(format: "%02x", $0) }.joined()),
            URLQueryItem(name: "p", value: proof(nonce: nonce, endpointID: endpointID)),
        ]
        return components.url
    }

    /// Statuses with which the edge in front of the instance says that it
    /// cannot reach the instance (a bad gateway, a gateway timeout, and the
    /// edge's own 520 to 530).
    private static let edgeFailures: Set<Int> = [502, 504, 520, 521, 522, 523, 524, 525, 526, 527, 530]

    /// Reads an answer. Only the instance's own two answers are a yes or a
    /// no. The edge's own failure, by its status and its `Server` header and
    /// with a body that is not the instance's JSON, is certain news that the
    /// public origin is unreachable. Everything else that came back is
    /// something alive at the public name that said neither.
    static func read(status: Int, server: String?, mimeType: String?, body: Data) -> DirectHomeConfirmation {
        let mime = (mimeType ?? "").lowercased()
        let isJSON = mime == "application/json" || mime.hasPrefix("application/json;")
        let object = isJSON && body.count <= 256
            ? (try? JSONSerialization.jsonObject(with: body)) as? [String: Any] : nil
        if status == 200, let object, object.count == 1, let current = object["current"] as? NSNumber,
           // The JSON `true` or `false` itself: a number bridges to Bool, and 0 is not a no.
           CFGetTypeID(current) == CFBooleanGetTypeID()
        {
            return current.boolValue ? .current : .another
        }
        if edgeFailures.contains(status), object == nil, (server ?? "").lowercased() == "cloudflare" {
            return .unreachable
        }
        return .alive
    }

    /// Reads a request that got no answer.
    static func read(failure error: Error) -> DirectHomeConfirmation {
        switch (error as? URLError)?.code {
        case .cannotFindHost?, .dnsLookupFailed?, .cannotConnectToHost?, .notConnectedToInternet?,
             .networkConnectionLost?, .internationalRoamingOff?, .dataNotAllowed?:
            return .unreachable
        case .secureConnectionFailed?, .serverCertificateUntrusted?, .serverCertificateHasBadDate?,
             .serverCertificateHasUnknownRoot?, .serverCertificateNotYetValid?:
            // What answers on this network does not hold the public name's
            // certificate (a portal, a router that answers every name when
            // its line is down): the public origin is not what is reached.
            // Whoever can put that in front of the phone can as well let
            // nothing through.
            return .unreachable
        case .httpTooManyRedirects?, .redirectToNonExistentLocation?, .badServerResponse?,
             .cannotParseResponse?:
            // Under the name's certificate, and not an answer of ours.
            return .alive
        case .timedOut?:
            // The only silence: nothing came back in the three seconds.
            return .silence
        default:
            // Whatever else ended the request says nothing of the public
            // origin, and it ended at once: it lets nothing carry. Its
            // number is logged: one that belongs to "cannot be reached" and
            // is not in the list above would keep him out in a real outage.
            let failure = error as NSError
            logger.info(
                "Direct home confirm: unlisted failure \(failure.domain, privacy: .public) \(failure.code, privacy: .public)"
            )
            return .alive
        }
    }

    /// A redirect is not the instance's answer: none is followed.
    private final class NoRedirect: NSObject, URLSessionTaskDelegate {
        func urlSession(
            _ session: URLSession,
            task: URLSessionTask,
            willPerformHTTPRedirection response: HTTPURLResponse,
            newRequest request: URLRequest,
            completionHandler: @escaping (URLRequest?) -> Void
        ) {
            completionHandler(nil)
        }
    }

    private let session: URLSession = {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.httpCookieAcceptPolicy = .never
        configuration.urlCache = nil
        configuration.urlCredentialStorage = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalAndRemoteCacheData
        configuration.waitsForConnectivity = false
        configuration.timeoutIntervalForRequest = DirectHomeConfirmer.seconds
        configuration.timeoutIntervalForResource = DirectHomeConfirmer.seconds
        return URLSession(configuration: configuration, delegate: NoRedirect(), delegateQueue: nil)
    }()

    init() {}

    func confirm(host: String, endpointID: DirectEndpointID) async -> DirectHomeConfirmation {
        var nonce = Data(count: 32)
        let made = nonce.withUnsafeMutableBytes { SecRandomCopyBytes(kSecRandomDefault, 32, $0.baseAddress!) }
        guard made == errSecSuccess, let url = Self.url(host: host, nonce: nonce, endpointID: endpointID) else {
            // The question could not be asked: that is not the public name's silence.
            return .alive
        }
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        do {
            let (body, response) = try await session.data(for: request)
            guard let http = response as? HTTPURLResponse else {
                return .alive
            }
            return Self.read(
                status: http.statusCode,
                server: http.value(forHTTPHeaderField: "Server"),
                mimeType: http.mimeType,
                body: body
            )
        } catch {
            return Self.read(failure: error)
        }
    }
}

// MARK: - Why a dial ended without a link

/// One fixed word for a dial that ended without a link, and whether it
/// dialled what the App remembered or what an answer had just named. Counted
/// here and carried by the next answered rendezvous request (`dial_faults`):
/// words and counts only, no address, key or time.
enum DirectDialFault: String, CaseIterable, Sendable {
    /// Nothing came back from any address or relay in time.
    case noAnswer = "no_answer"
    /// The instance closed the connection: the key is not admitted.
    case refused
    /// Connected, and the probe's CONNECT got no 200.
    case no200 = "no_200"
    /// The App could not open its own endpoint.
    case bind
    /// Dialled from memory, and the next answer named another endpoint key.
    case keyChanged = "key_changed"
    case wrongPeer = "wrong_peer"
    /// The App withdrew the dial itself.
    case givenUp = "given_up"
    case other
}

enum DirectDialSource: String, CaseIterable, Sendable {
    case memory
    case answer
}

final class DirectDialFaults: @unchecked Sendable {
    static let shared = DirectDialFaults()
    /// The most rows a request carries (the instance's bound).
    static let limit = 8

    struct Row: Equatable, Sendable {
        let fault: DirectDialFault
        let source: DirectDialSource
        let count: Int
        /// The pair's running total this row was taken at.
        let through: Int

        var json: String {
            "{\"word\":\"\(fault.rawValue)\",\"from\":\"\(source.rawValue)\",\"count\":\(count)}"
        }
    }

    private struct Pair: Hashable {
        let fault: DirectDialFault
        let source: DirectDialSource
    }

    private let lock = NSLock()
    private var totals: [Pair: Int] = [:]
    private var carried: [Pair: Int] = [:]

    func record(_ fault: DirectDialFault, from source: DirectDialSource) {
        lock.withLock {
            let pair = Pair(fault: fault, source: source)
            totals[pair] = (totals[pair] ?? 0) &+ 1
        }
    }

    /// The counts not yet carried, the largest first, at most `limit` rows.
    var pending: [Row] {
        lock.withLock {
            var rows: [Row] = []
            for source in DirectDialSource.allCases {
                for fault in DirectDialFault.allCases {
                    let pair = Pair(fault: fault, source: source)
                    let total = totals[pair] ?? 0
                    let left = total - (carried[pair] ?? 0)
                    if left > 0 {
                        rows.append(Row(fault: fault, source: source, count: min(left, Int(Int32.max)), through: total))
                    }
                }
            }
            return Array(
                rows.enumerated()
                    .sorted { $0.element.count != $1.element.count ? $0.element.count > $1.element.count : $0.offset < $1.offset }
                    .prefix(Self.limit)
                    .map(\.element)
            )
        }
    }

    /// A request that carried `rows` was answered.
    func answered(_ rows: [Row]) {
        lock.withLock {
            for row in rows {
                let pair = Pair(fault: row.fault, source: row.source)
                carried[pair] = max(carried[pair] ?? 0, row.through)
            }
        }
    }
}
