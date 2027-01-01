import ActivityKit
import Foundation

/// Shared with AvibeLiveActivity. Push times are Unix seconds, never Date's
/// reference-date encoding. Names and partner faces are immutable, phone-local
/// attributes and never enter relay push payloads.
struct TurnActivityAttributes: ActivityAttributes {
    enum Phase: String, Codable, Hashable {
        case working, needsYou, done, failed, stopped
        var isRunning: Bool { self == .working || self == .needsYou }
    }

    /// Partner face rendered in place of the Avibe mark on Lock Screen and
    /// Dynamic Island cards. Uploaded images are small HEIC/JPEG thumbnails
    /// bounded well below ActivityKit's 4 KB total payload limit; missing or
    /// oversized pictures fall back to `nil` (AvibeMark).
    enum PartnerAvatar: Codable, Hashable {
        case mascot
        case emoji(String, hue: Int)
        case initial(hue: Int)
        case image(Data)
    }

    struct ContentState: Codable, Hashable {
        var phase: Phase
        var startedAt: Int
        var endedAt: Int?
        var confirmedAt: Int

        var staleDate: Date? {
            phase.isRunning ? Date(timeIntervalSince1970: Double(confirmedAt + 2400)) : nil
        }
        var dismissalDate: Date {
            Date(timeIntervalSince1970: Double((endedAt ?? confirmedAt) + 3600))
        }
        func elapsed(at date: Date) -> TimeInterval {
            max(0, Double(endedAt ?? Int(date.timeIntervalSince1970)) - Double(startedAt))
        }
    }

    var agentName: String
    var sessionTitle: String?
    var accountID: String
    var instanceOrigin: String
    var sessionID: String
    var turnID: String
    var isPartner: Bool
    var partnerAvatar: PartnerAvatar?

    init(
        agentName: String,
        sessionTitle: String? = nil,
        accountID: String,
        instanceOrigin: String,
        sessionID: String,
        turnID: String,
        isPartner: Bool = false,
        partnerAvatar: PartnerAvatar? = nil
    ) {
        self.agentName = agentName
        // Never carry a chat or topic title onto new Live Activity cards
        // (locked or unlocked); `sessionTitle` stays on the struct solely so
        // cards started by an older App still decode cleanly.
        self.sessionTitle = nil
        self.accountID = accountID
        self.instanceOrigin = instanceOrigin
        self.sessionID = sessionID
        self.turnID = turnID
        self.isPartner = isPartner
        self.partnerAvatar = isPartner ? partnerAvatar : nil
    }

    enum CodingKeys: String, CodingKey {
        case agentName, sessionTitle, accountID, instanceOrigin, sessionID, turnID, isPartner, partnerAvatar
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        agentName = try values.decode(String.self, forKey: .agentName)
        sessionTitle = try values.decodeIfPresent(String.self, forKey: .sessionTitle)
        accountID = try values.decode(String.self, forKey: .accountID)
        instanceOrigin = try values.decode(String.self, forKey: .instanceOrigin)
        sessionID = try values.decode(String.self, forKey: .sessionID)
        turnID = try values.decode(String.self, forKey: .turnID)
        isPartner = try values.decodeIfPresent(Bool.self, forKey: .isPartner) ?? false
        partnerAvatar = try values.decodeIfPresent(PartnerAvatar.self, forKey: .partnerAvatar)
    }

    /// ActivityKit enforces a 4,096-byte serialized ceiling on attributes +
    /// initial ContentState combined. Leave headroom for internal Foundation
    /// reserialization expansion before passing a thumbnail into Activity.request.
    static let maxEncodedPayloadBytes = 3400

    static func fitsActivityBudget(
        attributes: TurnActivityAttributes,
        state: ContentState,
        limit: Int = maxEncodedPayloadBytes
    ) -> Bool {
        let encoder = JSONEncoder()
        guard let attrData = try? encoder.encode(attributes),
              let stateData = try? encoder.encode(state) else { return false }
        return attrData.count + stateData.count <= limit
    }

    /// Matches `ui/src/lib/bots.ts` `BOT_AVATAR_HUES` and `nameHue`.
    static let avatarHues = [165, 210, 32, 268, 345, 192, 138, 12]

    static func nameHue(_ name: String) -> Int {
        var hash: UInt32 = 0
        for unit in name.trimmingCharacters(in: .whitespacesAndNewlines).utf16 {
            hash = hash &* 31 &+ UInt32(unit)
        }
        return avatarHues[Int(hash % UInt32(avatarHues.count))]
    }

    static func nameInitial(_ name: String) -> String {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let first = trimmed.first else { return "?" }
        return String(first).uppercased()
    }

    static func displayName(_ text: String, limit: Int) -> String {
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return value.count > limit ? String(value.prefix(limit - 1)) + "…" : value
    }

    static func displayTitle(_ title: String?, agentName: String) -> String? {
        let value = title?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return value.isEmpty || value == agentName ? nil : displayName(value, limit: 60)
    }

    static func activityID(from url: URL) -> String? {
        guard url.scheme == "avibe-app", url.host == "live-activity",
              url.user == nil, url.password == nil, url.port == nil,
              url.query == nil, url.fragment == nil else { return nil }
        let id = String(url.path.dropFirst())
        guard (1...64).contains(id.count), id.utf8.allSatisfy({
            (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45
        }) else { return nil }
        return id
    }
}
