import Foundation

/// The phone's side of the history walk (health-data.md, "recent first, then
/// all readable history"). The instance owns the frontier; the phone keeps
/// only what it needs to send the next earlier slice and to resume after a
/// relaunch. Optional fields decode state written before history existed.
struct HealthHistoryState: Codable, Equatable {
    /// The instance's frontier from the manifest or the last history ACK:
    /// the oldest continuously covered day, nil until a recent upload seeds it.
    var from: String?
    var complete = false
    /// The instance's last accepted history sequence; the phone sends above it
    /// and above everything it sent itself.
    var acceptedSeq: Int64 = 0
    var sequence: Int64 = 0
    /// At most one queued slice; its file is kept until the instance answers.
    var uploads: [String] = []
    /// Per metric, how many separate unlocked wakes failed to read the window
    /// ending on `failedThrough`; a new window starts the count again.
    var failedWakes: [String: Int] = [:]
    var failedThrough: String?
    /// The last wake that counted a failure (no second read in that wake),
    /// and per metric the wake that counted it, so one wake counts once.
    var countedWake: String?
    var countedWakes: [String: String] = [:]

    /// The confirmed set this progress belongs to; any change of scope makes
    /// the instance retire its cursor, so the phone starts over too.
    var metrics: [String] = []

    init(metrics: [String] = []) { self.metrics = metrics }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        from = try container.decodeIfPresent(String.self, forKey: .from)
        complete = try container.decodeIfPresent(Bool.self, forKey: .complete) ?? false
        acceptedSeq = try container.decodeIfPresent(Int64.self, forKey: .acceptedSeq) ?? 0
        sequence = try container.decodeIfPresent(Int64.self, forKey: .sequence) ?? 0
        uploads = try container.decodeIfPresent([String].self, forKey: .uploads) ?? []
        failedWakes = try container.decodeIfPresent([String: Int].self, forKey: .failedWakes) ?? [:]
        failedThrough = try container.decodeIfPresent(String.self, forKey: .failedThrough)
        countedWake = try container.decodeIfPresent(String.self, forKey: .countedWake)
        countedWakes = try container.decodeIfPresent([String: String].self, forKey: .countedWakes) ?? [:]
        metrics = try container.decodeIfPresent([String].self, forKey: .metrics) ?? []
    }
}

enum HealthHistory {
    /// A slice, or the completion-only envelope for a phone with nothing
    /// older than the seeded frontier.
    enum Slice: Equatable {
        case window(through: Date, days: Int, complete: Bool)
        case completionOnly
    }

    static let sliceDays = 30
    /// Unlocked wakes after which a failing metric is sent as a failure and
    /// its days are skipped (the instance reads them as `history_unreadable`).
    static let failedWakeLimit = 3

    static func calendar() -> Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = .current
        return calendar
    }

    static func day(_ name: String, calendar: Calendar) -> Date? {
        let formatter = DateFormatter()
        formatter.calendar = calendar
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = calendar.timeZone
        formatter.dateFormat = "yyyy-MM-dd"
        return formatter.date(from: name).map { calendar.startOfDay(for: $0) }
    }

    static func name(_ day: Date, calendar: Calendar) -> String {
        let formatter = DateFormatter()
        formatter.calendar = calendar
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = calendar.timeZone
        formatter.dateFormat = "yyyy-MM-dd"
        return formatter.string(from: day)
    }

    /// The next earlier slice below `from`, at most `limit` days, never older
    /// than the oldest sample's day. `complete` once the slice reaches it.
    /// `sent` says whether any history was accepted yet: the instance takes the
    /// completion-only envelope only as the very first history upload, so a
    /// later walk with nothing below `from` still sends that one queried day.
    static func next(from: Date, oldest: Date?, sent: Bool, limit: Int = sliceDays,
                     calendar: Calendar) -> Slice {
        let through = calendar.date(byAdding: .day, value: -1, to: from)!
        guard let oldest, oldest <= through else {
            return sent ? .window(through: through, days: 1, complete: true) : .completionOnly
        }
        let span = (calendar.dateComponents([.day], from: oldest, to: through).day ?? 0) + 1
        let days = max(1, min(limit, span))
        return .window(through: through, days: days, complete: span <= limit)
    }

    /// A history slice: the A2 body plus `stream` and `complete`, on the
    /// history sequence. Failures for metrics still being retried never go
    /// out; the caller sends only once a metric reaches the wake limit.
    static func payload(_ window: HealthQueryWindow, sequence: Int64, complete: Bool) -> [String: Any] {
        var body = window.payload(sequence: sequence)
        body["stream"] = "history"
        body["complete"] = complete
        return body
    }

    static func completionPayload(metrics: [String], sequence: Int64) -> [String: Any] {
        ["stream": "history", "device_seq": sequence, "metrics": metrics, "complete": true]
    }
}
