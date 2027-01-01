import Darwin
import Foundation

// The rendezvous answer and what the App accepts from it
// (docs/plans/remote-direct-rendezvous.md section 5). Everything here is
// pure: no socket, endpoint or permission until the registered transport
// asks for it.
// Design: docs/plans/remote-direct-ios-transport.md.

/// An iroh endpoint ID in its wire form: an Ed25519 public key, written as
/// 64 lowercase hex characters.
struct DirectEndpointID: Hashable, Sendable {
    static let byteCount = 32

    let bytes: Data

    /// `nil` unless `bytes` holds exactly 32 bytes.
    init?(bytes: Data) {
        guard bytes.count == Self.byteCount else {
            return nil
        }
        self.bytes = Data(bytes)
    }

    /// `nil` unless `hex` is exactly 64 lowercase hex characters, the only
    /// form the rendezvous contract uses.
    init?(hex: String) {
        let characters = Array(hex.utf8)
        guard characters.count == Self.byteCount * 2 else {
            return nil
        }
        var bytes = Data(capacity: Self.byteCount)
        var index = 0
        while index < characters.count {
            guard
                let high = Self.nibble(characters[index]),
                let low = Self.nibble(characters[index + 1])
            else {
                return nil
            }
            bytes.append(high << 4 | low)
            index += 2
        }
        self.bytes = bytes
    }

    var hex: String {
        let digits = Array("0123456789abcdef".utf8)
        var characters: [UInt8] = []
        characters.reserveCapacity(bytes.count * 2)
        for byte in bytes {
            characters.append(digits[Int(byte >> 4)])
            characters.append(digits[Int(byte & 0x0F)])
        }
        return String(decoding: characters, as: UTF8.self)
    }

    private static func nibble(_ character: UInt8) -> UInt8? {
        switch character {
        case UInt8(ascii: "0")...UInt8(ascii: "9"):
            return character - UInt8(ascii: "0")
        case UInt8(ascii: "a")...UInt8(ascii: "f"):
            return character - UInt8(ascii: "a") + 10
        default:
            return nil
        }
    }
}

/// One address of the instance's endpoint that the App may send packets to.
///
/// The App holds the user's Local Network grant, so an answer must not be
/// able to point it at anything but the two classes the contract names: a
/// private IPv4 or unique-local IPv6 address (`lan`), or a global unicast
/// IPv6 address (`ipv6`). Everything else is dropped here, before any
/// endpoint exists: loopback, link-local, unspecified, multicast, shared
/// (CGNAT), documentation, IPv4-mapped, 6to4 and NAT64 forms, public IPv4,
/// names, zones, and an address whose class does not match its `kind`.
struct DirectCandidateAddress: Hashable, Sendable {
    enum Kind: String, Sendable {
        case lan
        case ipv6
    }

    let kind: Kind
    /// The numeric socket address, written again from the parsed bytes:
    /// `a.b.c.d:port` or `[x:x:x:x:x:x:x:x]:port`. What is dialled is what
    /// was checked, never the answer's own text.
    let socketAddress: String

    /// `nil` unless `address` is a numeric socket address of the class its
    /// `kind` names. An unknown kind is skipped, as the contract requires.
    static func admit(kind: String, address: String) -> DirectCandidateAddress? {
        guard
            let kind = Kind(rawValue: kind),
            let parsed = parse(address)
        else {
            return nil
        }
        switch parsed.host {
        case .ipv4(let octets):
            guard kind == .lan, isPrivateIPv4(octets) else {
                return nil
            }
            let host = octets.map { String($0) }.joined(separator: ".")
            return DirectCandidateAddress(
                kind: kind,
                socketAddress: "\(host):\(parsed.port)"
            )
        case .ipv6(let bytes):
            guard let actual = ipv6Kind(bytes), actual == kind else {
                return nil
            }
            var groups: [String] = []
            var index = 0
            while index < 16 {
                let group = UInt16(bytes[index]) << 8 | UInt16(bytes[index + 1])
                groups.append(String(group, radix: 16))
                index += 2
            }
            return DirectCandidateAddress(
                kind: kind,
                socketAddress: "[\(groups.joined(separator: ":"))]:\(parsed.port)"
            )
        }
    }

    private enum Host {
        case ipv4([UInt8])
        case ipv6([UInt8])
    }

    private static func parse(_ address: String) -> (host: Host, port: Int)? {
        // The longest text form of a socket address is well under this.
        guard address.utf8.count <= 64 else {
            return nil
        }
        if address.hasPrefix("[") {
            guard let close = address.range(of: "]:", options: .backwards) else {
                return nil
            }
            let host = String(address[address.index(after: address.startIndex)..<close.lowerBound])
            guard
                let port = parsePort(address[close.upperBound...]),
                let bytes = parseIPv6(host)
            else {
                return nil
            }
            return (.ipv6(bytes), port)
        }
        guard let colon = address.lastIndex(of: ":") else {
            return nil
        }
        guard
            let port = parsePort(address[address.index(after: colon)...]),
            let octets = parseIPv4(address[..<colon])
        else {
            return nil
        }
        return (.ipv4(octets), port)
    }

    private static func parsePort(_ text: Substring) -> Int? {
        guard
            (1...5).contains(text.utf8.count),
            text.utf8.allSatisfy(isDigit),
            // No leading zero: one address has one spelling.
            text.utf8.first != UInt8(ascii: "0"),
            let port = Int(text),
            (1...65_535).contains(port)
        else {
            return nil
        }
        return port
    }

    /// Four decimal octets, with no leading zeros and nothing else.
    private static func parseIPv4(_ text: Substring) -> [UInt8]? {
        let parts = text.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 4 else {
            return nil
        }
        var octets: [UInt8] = []
        for part in parts {
            guard
                (1...3).contains(part.utf8.count),
                part.utf8.allSatisfy(isDigit),
                part.utf8.count == 1 || part.utf8.first != UInt8(ascii: "0"),
                let value = Int(part),
                value <= 255
            else {
                return nil
            }
            octets.append(UInt8(value))
        }
        return octets
    }

    /// The 16 bytes of an IPv6 address in any standard text form. A zone
    /// (`%en0`) is refused: the character check rejects it, and so does
    /// `inet_pton`.
    private static func parseIPv6(_ text: String) -> [UInt8]? {
        guard
            !text.isEmpty,
            text.utf8.allSatisfy({ byte in
                isDigit(byte)
                    || (UInt8(ascii: "a")...UInt8(ascii: "f")).contains(byte)
                    || (UInt8(ascii: "A")...UInt8(ascii: "F")).contains(byte)
                    || byte == UInt8(ascii: ":")
                    || byte == UInt8(ascii: ".")
            })
        else {
            return nil
        }
        var address = in6_addr()
        guard inet_pton(AF_INET6, text, &address) == 1 else {
            return nil
        }
        return withUnsafeBytes(of: address) { Array($0) }
    }

    private static func isDigit(_ byte: UInt8) -> Bool {
        (UInt8(ascii: "0")...UInt8(ascii: "9")).contains(byte)
    }

    /// 10/8, 172.16/12, and 192.168/16.
    private static func isPrivateIPv4(_ octets: [UInt8]) -> Bool {
        octets[0] == 10
            || (octets[0] == 172 && (16...31).contains(octets[1]))
            || (octets[0] == 192 && octets[1] == 168)
    }

    private static func ipv6Kind(_ bytes: [UInt8]) -> Kind? {
        guard bytes.count == 16 else {
            return nil
        }
        // Unique-local, fc00::/7.
        if bytes[0] & 0xFE == 0xFC {
            return .lan
        }
        // Global unicast is 2000::/3. That alone leaves out loopback,
        // unspecified, IPv4-mapped and NAT64 (64:ff9b::/96) forms,
        // link-local, site-local, and multicast.
        guard bytes[0] & 0xE0 == 0x20 else {
            return nil
        }
        // 2001::/23: protocol assignments (Teredo, benchmarking, ORCHID).
        if bytes[0] == 0x20, bytes[1] == 0x01, bytes[2] & 0xFE == 0 {
            return nil
        }
        // 2001:db8::/32 and 3fff::/20: documentation.
        if bytes[0] == 0x20, bytes[1] == 0x01, bytes[2] == 0x0D, bytes[3] == 0xB8 {
            return nil
        }
        if bytes[0] == 0x3F, bytes[1] == 0xFF, bytes[2] & 0xF0 == 0 {
            return nil
        }
        // 2002::/16: 6to4, a public IPv4 address in another form.
        if bytes[0] == 0x20, bytes[1] == 0x02 {
            return nil
        }
        return .ipv6
    }
}

/// A relay the instance's endpoint is connected to, under a relay policy the
/// App knows (docs/plans/remote-direct-relay.md, the public-relay owner trial).
struct DirectTrialRelay: Equatable, Sendable {
    enum Policy: String, Sendable {
        /// iroh 1.4.1's n0 production relays, as introducers and fallback.
        case publicTrialV1 = "public-trial-v1"
    }

    let policy: Policy
    /// Exactly one of `relayURLs`.
    let url: String

    /// The relays a dial under `policy` may use: the pinned iroh 1.4.1
    /// `defaults::prod::default_relay_map()`, the same map the instance's
    /// endpoint is bound with.
    var relayURLs: [String] {
        switch policy {
        case .publicTrialV1:
            return Self.publicTrialRelayURLs
        }
    }

    static let publicTrialRelayURLs = ["use1", "usw1", "euc1", "aps1"].map {
        "https://\($0)-1.relay.n0.iroh.link./"
    }

    /// The relay an answer names, or nil: an unknown or missing policy, or a
    /// URL outside the policy's map, means no relay is dialled. It is never
    /// read as another relay mode.
    static func admit(policy: String?, url: String?) -> DirectTrialRelay? {
        guard
            let policy = policy.flatMap(Policy.init(rawValue:)),
            let url
        else {
            return nil
        }
        let relay = DirectTrialRelay(policy: policy, url: url)
        return relay.relayURLs.contains(url) ? relay : nil
    }
}

/// A `ready` answer the App accepted: whom to dial, where, and for how long.
struct DirectRendezvousOffer: Equatable, Sendable {
    /// Opaque. Changes when the instance's endpoint key, address set, relay
    /// or relay policy does.
    let generation: String
    /// The instance's endpoint. The App dials this identity and no other.
    let endpointID: DirectEndpointID
    /// At most eight addresses, each checked by the App. Empty only when
    /// `relay` is set.
    let addresses: [DirectCandidateAddress]
    /// The relay the instance's endpoint is connected to, or nil: then the
    /// dial uses no relay at all.
    let relay: DirectTrialRelay?
    /// How long the answer and the client's admission last, counted from
    /// the moment its request was sent: at most 300 seconds.
    let lifetimeSeconds: Int
    /// The instance keeps this client's key admitted by itself for as long
    /// as the session that named it counts (rendezvous contract, section
    /// 4a). Only then may the App remember the endpoint and dial it again
    /// without asking first.
    var isLasting = false
    /// The instance's opaque name for the sign-in that made the request: 32
    /// lowercase hex characters, or nil. What the App remembers belongs to
    /// one sign-in.
    var signIn: String?
}

enum DirectRendezvousAnswer: Equatable, Sendable {
    case ready(DirectRendezvousOffer)
    /// No direct path for now; ask again after this many seconds.
    case unavailable(retryAfterSeconds: Int)
}

/// What an answer must agree with: the instance the user selected and the
/// endpoint ID this launch sent.
struct DirectRendezvousExpectation: Equatable, Sendable {
    let instanceID: String
    let hostname: String
    let clientEndpointID: DirectEndpointID
}

/// Why an answer was not accepted. Every one of them leaves the App on the
/// public origin; none is shown to the user.
enum DirectRendezvousRejection: Error, Equatable {
    case malformed
    case unsupportedVersion
    case wrongInstance
    case wrongHostname
    case wrongProtocol
    case wrongClient
    case invalidEndpoint
    case invalidGeneration
    case invalidLifetime
    case noAdmittedAddress
}

enum DirectRendezvous {
    static let version = 1
    /// The application protocol the instance's endpoint accepts.
    static let alpn = "avibe-direct/1"
    static let path = "/api/direct/rendezvous"
    /// The most addresses the App dials for one answer.
    static let maxAddresses = 8
    /// The entries of an answer's address list that are looked at. The
    /// contract lists at most eight; the margin is for kinds a later
    /// version adds, which this one skips.
    static let maxListedAddresses = 32
    /// The answer's lifetime in the contract. A longer one is cut to this.
    static let maxLifetimeSeconds = 300
    /// The largest answer body that is read.
    static let maxAnswerBytes = 16 * 1024
    static let retryAfterSecondsRange = 30...900
    static let defaultRetryAfterSeconds = 60
    private static let maxGenerationBytes = 128

    /// The most listener failures one request reports. The instance ignores
    /// a longer list whole.
    static let maxListenerFaults = DirectListenerFaultReport.limit

    /// The request body: the protocol version and this launch's endpoint ID;
    /// and, when the App's own listener failed since the last request that
    /// was answered, `listener_faults`: the last few failures, oldest
    /// first. Each entry has exactly `step`, `code` and
    /// `background_seconds`, as the instance requires
    /// (docs/plans/remote-direct-rendezvous.md section 2): a failure with
    /// no error number is sent as `code` 0, and one with no background
    /// before it as 0 seconds. One entry the instance does not accept makes
    /// it ignore them all. No wall time, address, port or identifier. An
    /// instance that does not know the field ignores it.
    ///
    /// `slow_store_removals_ms`, when there are any: how long the App's
    /// recent WebKit store removals that took over a second took, in
    /// milliseconds (`SlowStoreRemovals`), at most five non-negative
    /// integers. An instance that does not know the field ignores it.
    ///
    /// `path_use`, when there are any: the App's account of which leg
    /// carried its pages' connections, one entry for each finished minute
    /// and direct path present in it, oldest first, at most ten
    /// (`DirectPathUse`). Each entry has exactly the 22 keys the instance
    /// requires; one it does not accept makes it ignore them all. An
    /// instance that does not know the field ignores it.
    ///
    /// `startup`, when there are any: the App's cold starts of a restored
    /// instance (`ColdStartTimings`), oldest first, at most five. Each entry
    /// has exactly `bind_ms`, `visible_ms`, `late` and `visible`; one the
    /// instance does not accept makes it ignore the list (and only the
    /// list). No identifier, address or time of day.
    ///
    /// `handovers`, when there are any: the hand-overs this instance's page
    /// asked the App for (`DirectPathUse.Handover`), oldest first, at most
    /// eight. Each entry has exactly `age_s`, `ms`, `refused`, `other`,
    /// `closed`, `kept` and `path`; one the instance does not accept makes
    /// it ignore the list (and only the list). An instance that does not
    /// know the field ignores it.
    ///
    /// `public_faults`, when there are any: why the listener's public leg
    /// failed, by cause (`DirectPublicFaults`), at most five rows of exactly
    /// `cause` and `count`. `route_fallbacks`, when there are any: how often
    /// the App took a host it could not carry off its route, by reason
    /// (`DirectRouteFallbacks`), at most five rows of exactly `reason` and
    /// `count`. Either list the instance does not accept is ignored alone.
    ///
    /// `path_guard`, when there are any: the probation level of this
    /// instance's link in the finished minutes that had one
    /// (`DirectPathUse.GuardReport`), oldest first, at most ten rows of
    /// exactly `client`, `age_min`, `path`, `guard_level_s`, `guard_rose`
    /// and `held`. A sibling of `path_use`, never inside it: an instance
    /// that does not accept it ignores it alone, and one that does not know
    /// it still takes `path_use`.
    /// `lasting` asks that the key's admission be kept (section 4a): sent
    /// only with the App's kept key. `dialFaults` are rows of
    /// `DirectDialFaults`, `requestFaults` of `DirectRequestFaults`,
    /// `memoryReturns` of `DirectMemoryReturns`, at most eight each.
    static func requestBody(
        clientEndpointID: DirectEndpointID,
        lasting: Bool = false,
        dialFaults: [String] = [],
        requestFaults: [String] = [],
        memoryReturns: [String] = [],
        listenerFaults: [DirectListenerFailure],
        slowStoreRemovalsMs: [Int] = [],
        pathUse: [DirectPathUse.Report] = [],
        startup: [String] = [],
        handovers: [String] = [],
        publicFaults: [String] = [],
        routeFallbacks: [String] = [],
        pathGuard: [String] = [],
        returns: [String] = [],
        turnCard: [String] = []
    ) -> String {
        let head = "{\"version\":\(version),\"client_endpoint_id\":\"\(clientEndpointID.hex)\""
        let faults = listenerFaults.suffix(maxListenerFaults).map { fault -> String in
            // Written by hand, in a fixed order: a step is one of the enum's words,
            // and the rest are integers within the instance's bounds.
            let code = fault.code ?? 0
            let seconds = min(max(fault.backgroundSeconds ?? 0, 0), DirectListenerFailure.maxBackgroundSeconds)
            return "{\"step\":\"\(fault.step.rawValue)\",\"code\":\(code),\"background_seconds\":\(seconds)}"
        }
        var body = head
        if lasting {
            body += ",\"lasting\":true"
        }
        let dials = dialFaults.prefix(DirectDialFaults.limit)
        if !dials.isEmpty {
            body += ",\"dial_faults\":[" + dials.joined(separator: ",") + "]"
        }
        let requests = requestFaults.prefix(DirectRequestFaults.limit)
        if !requests.isEmpty {
            body += ",\"request_faults\":[" + requests.joined(separator: ",") + "]"
        }
        let memory = memoryReturns.suffix(DirectMemoryReturns.limit)
        if !memory.isEmpty {
            body += ",\"memory_returns\":[" + memory.joined(separator: ",") + "]"
        }
        if !faults.isEmpty {
            body += ",\"listener_faults\":[" + faults.joined(separator: ",") + "]"
        }
        let removals = slowStoreRemovalsMs.suffix(SlowStoreRemovals.limit).map { min(max($0, 0), Int(Int32.max)) }
        if !removals.isEmpty {
            body += ",\"slow_store_removals_ms\":[" + removals.map(String.init).joined(separator: ",") + "]"
        }
        let use = pathUse.prefix(DirectPathUse.reportLimit).map(\.json)
        if !use.isEmpty {
            body += ",\"path_use\":[" + use.joined(separator: ",") + "]"
        }
        let starts = startup.suffix(ColdStartTimings.limit)
        if !starts.isEmpty {
            body += ",\"startup\":[" + starts.joined(separator: ",") + "]"
        }
        let asked = handovers.suffix(DirectPathUse.handoverLimit)
        if !asked.isEmpty {
            body += ",\"handovers\":[" + asked.joined(separator: ",") + "]"
        }
        let refused = publicFaults.prefix(DirectPublicFaults.limit)
        if !refused.isEmpty {
            body += ",\"public_faults\":[" + refused.joined(separator: ",") + "]"
        }
        let bypassed = routeFallbacks.prefix(DirectRouteFallbacks.limit)
        if !bypassed.isEmpty {
            body += ",\"route_fallbacks\":[" + bypassed.joined(separator: ",") + "]"
        }
        let guarded = pathGuard.suffix(DirectPathUse.guardLimit)
        if !guarded.isEmpty {
            body += ",\"path_guard\":[" + guarded.joined(separator: ",") + "]"
        }
        let returned = returns.suffix(DirectPathUse.returnLimit)
        if !returned.isEmpty {
            body += ",\"returns\":[" + returned.joined(separator: ",") + "]"
        }
        let cards = turnCard.suffix(DirectPathUse.turnCardLimit)
        if !cards.isEmpty {
            body += ",\"turn_card\":[" + cards.joined(separator: ",") + "]"
        }
        return body + "}"
    }

    /// Reads the answer native code fetched for itself and checks it against
    /// the selected instance, whichever its status. Unknown fields are
    /// ignored; unknown address kinds and malformed address entries are
    /// skipped.
    static func answer(
        from data: Data,
        expecting expectation: DirectRendezvousExpectation
    ) throws -> DirectRendezvousAnswer {
        guard
            data.count <= maxAnswerBytes,
            let wire = try? JSONDecoder().decode(Wire.self, from: data)
        else {
            throw DirectRendezvousRejection.malformed
        }
        guard wire.version == version else {
            throw DirectRendezvousRejection.unsupportedVersion
        }
        guard wire.status == "ready" || wire.status == "unavailable" else {
            throw DirectRendezvousRejection.malformed
        }
        // Either answer speaks for one instance. An answer that names
        // another one, or none, says nothing about the selected instance:
        // it must not bring a path up, and it must not take one down.
        guard
            let instanceID = wire.instanceID,
            let hostname = wire.hostname
        else {
            throw DirectRendezvousRejection.malformed
        }
        guard instanceID == expectation.instanceID else {
            throw DirectRendezvousRejection.wrongInstance
        }
        guard hostname == expectation.hostname else {
            throw DirectRendezvousRejection.wrongHostname
        }
        guard wire.status == "ready" else {
            let requested = wire.retryAfterSeconds ?? defaultRetryAfterSeconds
            return .unavailable(
                retryAfterSeconds: min(
                    max(requested, retryAfterSecondsRange.lowerBound),
                    retryAfterSecondsRange.upperBound
                )
            )
        }
        return .ready(try offer(from: wire, expecting: expectation))
    }

    private static func offer(
        from wire: Wire,
        expecting expectation: DirectRendezvousExpectation
    ) throws -> DirectRendezvousOffer {
        guard
            let generation = wire.generation,
            let issuedAt = wire.issuedAt,
            let expiresAt = wire.expiresAt,
            let alpn = wire.alpn,
            let endpoint = wire.endpoint,
            let client = wire.client
        else {
            throw DirectRendezvousRejection.malformed
        }
        guard alpn == Self.alpn else {
            throw DirectRendezvousRejection.wrongProtocol
        }
        // The admission is for the endpoint this launch sent, or it is not
        // ours to use.
        guard client.endpointID == expectation.clientEndpointID.hex else {
            throw DirectRendezvousRejection.wrongClient
        }
        guard
            !generation.isEmpty,
            generation.utf8.count <= maxGenerationBytes
        else {
            throw DirectRendezvousRejection.invalidGeneration
        }
        guard
            let endpointID = DirectEndpointID(hex: endpoint.id),
            endpointID != expectation.clientEndpointID
        else {
            throw DirectRendezvousRejection.invalidEndpoint
        }
        // The lifetime is the answer's own span, which the caller counts
        // from the moment it sent the request. The phone's wall clock is not
        // compared with the instance's: a wrong clock must neither refuse a
        // fresh answer nor keep a stale one.
        guard
            issuedAt >= 0,
            expiresAt > issuedAt,
            client.admittedUntil > issuedAt
        else {
            throw DirectRendezvousRejection.invalidLifetime
        }
        let lifetime = min(
            expiresAt - issuedAt,
            client.admittedUntil - issuedAt,
            maxLifetimeSeconds
        )

        var addresses: [DirectCandidateAddress] = []
        for entry in endpoint.addresses.prefix(maxListedAddresses) {
            guard
                addresses.count < maxAddresses,
                let kind = entry.kind,
                let address = entry.address,
                let candidate = DirectCandidateAddress.admit(kind: kind, address: address),
                !addresses.contains(where: { $0.socketAddress == candidate.socketAddress })
            else {
                continue
            }
            addresses.append(candidate)
        }
        // A relay is read only under a policy this version knows, with a
        // URL from that policy's map; anything else is no relay, and the
        // addresses stay usable on their own.
        let relay = DirectTrialRelay.admit(policy: endpoint.relay?.policy, url: endpoint.relay?.url)
        // An answer is dialable with an address, or with a relay alone.
        guard !addresses.isEmpty || relay != nil else {
            throw DirectRendezvousRejection.noAdmittedAddress
        }
        // The tag names the sign-in; without a well-formed one nothing may
        // be remembered, so the answer is not read as lasting either.
        let signIn = client.signIn.flatMap { tag -> String? in
            tag.utf8.count == 32 && tag.utf8.allSatisfy {
                (UInt8(ascii: "0")...UInt8(ascii: "9")).contains($0) || (UInt8(ascii: "a")...UInt8(ascii: "f")).contains($0)
            } ? tag : nil
        }
        return DirectRendezvousOffer(
            generation: generation,
            endpointID: endpointID,
            addresses: addresses,
            relay: relay,
            lifetimeSeconds: lifetime,
            isLasting: client.lasting && signIn != nil,
            signIn: signIn
        )
    }

    private struct Wire: Decodable {
        struct Endpoint: Decodable {
            let id: String
            let addresses: [Address]
            let relay: Relay?

            enum CodingKeys: String, CodingKey {
                case id
                case addresses
                case relay
            }

            init(from decoder: Decoder) throws {
                let container = try decoder.container(keyedBy: CodingKeys.self)
                id = try container.decode(String.self, forKey: .id)
                addresses = try container.decode([Address].self, forKey: .addresses)
                // A relay of any shape this version does not read is no
                // relay; it never fails the answer.
                relay = try? container.decodeIfPresent(Relay.self, forKey: .relay)
            }
        }

        /// The endpoint's relay. Fields of any other type decode as absent.
        struct Relay: Decodable {
            let policy: String?
            let url: String?

            enum CodingKeys: String, CodingKey {
                case policy
                case url
            }

            init(from decoder: Decoder) throws {
                let container = try decoder.container(keyedBy: CodingKeys.self)
                policy = try? container.decode(String.self, forKey: .policy)
                url = try? container.decode(String.self, forKey: .url)
            }
        }

        /// One entry of the address list. An entry of any other shape is
        /// one this version does not know, so it decodes as empty and is
        /// skipped instead of failing the answer.
        struct Address: Decodable {
            let kind: String?
            let address: String?

            enum CodingKeys: String, CodingKey {
                case kind
                case address
            }

            init(from decoder: Decoder) throws {
                guard let container = try? decoder.container(keyedBy: CodingKeys.self) else {
                    kind = nil
                    address = nil
                    return
                }
                kind = try? container.decode(String.self, forKey: .kind)
                address = try? container.decode(String.self, forKey: .address)
            }
        }

        struct Client: Decodable {
            let endpointID: String
            let admittedUntil: Int
            /// Only the JSON `true` counts; anything else, or an instance
            /// from before the field, is false.
            let lasting: Bool
            let signIn: String?

            enum CodingKeys: String, CodingKey {
                case endpointID = "endpoint_id"
                case admittedUntil = "admitted_until"
                case lasting
                case signIn = "sign_in"
            }

            init(from decoder: Decoder) throws {
                let container = try decoder.container(keyedBy: CodingKeys.self)
                endpointID = try container.decode(String.self, forKey: .endpointID)
                admittedUntil = try container.decode(Int.self, forKey: .admittedUntil)
                lasting = (try? container.decode(Bool.self, forKey: .lasting)) ?? false
                signIn = try? container.decode(String.self, forKey: .signIn)
            }
        }

        let version: Int
        let status: String
        let instanceID: String?
        let hostname: String?
        let generation: String?
        let issuedAt: Int?
        let expiresAt: Int?
        let alpn: String?
        let endpoint: Endpoint?
        let client: Client?
        let retryAfterSeconds: Int?

        enum CodingKeys: String, CodingKey {
            case version
            case status
            case instanceID = "instance_id"
            case hostname
            case generation
            case issuedAt = "issued_at"
            case expiresAt = "expires_at"
            case alpn
            case endpoint
            case client
            case retryAfterSeconds = "retry_after_seconds"
        }
    }
}

/// Which of the listener's failures the rendezvous requests still have to
/// report: each failure goes to the instance once, with the first request
/// that is answered after it. A request that fails reports them again.
struct DirectListenerFaultReport {
    /// The most one request carries.
    static let limit = 5

    /// When the newest failure an answered request carried happened.
    private var reportedThrough: ContinuousClock.Instant?

    /// The failures no answered request has carried yet, oldest first, at
    /// most `limit` (the newest).
    func pending(from failures: [DirectListenerFailure]) -> [DirectListenerFailure] {
        let unreported = failures.filter { failure in
            reportedThrough.map { failure.at > $0 } ?? true
        }
        return Array(unreported.suffix(Self.limit))
    }

    /// A request that carried `sent` was answered.
    mutating func answered(_ sent: [DirectListenerFailure]) {
        guard let newest = sent.map(\.at).max() else {
            return
        }
        if reportedThrough.map({ newest > $0 }) ?? true {
            reportedThrough = newest
        }
    }
}
