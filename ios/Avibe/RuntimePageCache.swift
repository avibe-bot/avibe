import CryptoKit
import Foundation

/// The last instance document the App showed, kept so a cold start can show
/// it at once (cold-start plan, step 2). Each entry is one real response from
/// the instance: its status, its headers and its bytes, captured by the page
/// fetching its own URL right after a live load, and kept only when its
/// security headers equal the live navigation response's (`capture`). The
/// cache is per account and instance origin, and the whole cache is removed
/// when the account changes or signs out.
struct RuntimeCachedPage: Codable, Equatable {
    let url: URL
    /// Header names as the instance sent them, minus the ones that describe
    /// the transfer rather than the document (see `transferHeaders`).
    let headers: [String: String]
    let body: Data
    let capturedAt: Date
    /// The stored bytes carry `<meta name="avibe-cached-shell" content="1">`:
    /// that Web UI keeps its shell while its instance cannot be reached, so
    /// the App may show it uncovered while connecting. Read from the bytes
    /// when the page is captured; absent (nil) in entries from before.
    var keepsShellUnreachable: Bool? = nil

    /// Whether the App may show this page uncovered before its instance
    /// answers.
    var keepsShell: Bool { keepsShellUnreachable == true }

    func response() -> HTTPURLResponse? {
        HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: headers)
    }
}

enum RuntimePageCapture {
    /// The headers that decide what the document may do. A captured response
    /// is kept only when each of these is byte-identical to the live
    /// navigation response's (present in both with the same value, or absent
    /// from both).
    static let securityHeaders: Set<String> = [
        "content-security-policy",
        "content-security-policy-report-only",
        "permissions-policy",
        "feature-policy",
        "document-policy",
        "cross-origin-opener-policy",
        "cross-origin-embedder-policy",
        "cross-origin-resource-policy",
        "x-frame-options",
        "x-content-type-options",
        "referrer-policy",
        "strict-transport-security",
        "origin-agent-cluster",
        // The instance's Workbench mark (#4510): a document captured without
        // it never gains it from a later fetch.
        "x-avibe-workbench",
    ]

    /// Headers about how the bytes travelled. `fetch` hands the decoded body
    /// over, so these no longer describe what is stored.
    static let transferHeaders: Set<String> = [
        "content-encoding", "content-length", "transfer-encoding", "connection",
        "keep-alive", "set-cookie",
    ]

    /// Largest document kept; the Web UI's shell is far below it.
    static let maximumBodySize = 2 * 1_024 * 1_024

    /// The entry to keep from a live load, or nil (nothing is cached; the
    /// next live load tries again). `live` is the navigation response's
    /// headers; `status`, `fetched` and `body` are one response to the
    /// page's own fetch of the same URL.
    static func capture(
        url: URL,
        live: [String: String],
        status: Int,
        fetched: [String: String],
        body: Data
    ) -> RuntimeCachedPage? {
        guard
            status == 200,
            !body.isEmpty,
            body.count <= maximumBodySize,
            lowercased(fetched)["content-type"]?.lowercased().hasPrefix("text/html") == true
        else {
            return nil
        }
        let liveHeaders = lowercased(live)
        let fetchedHeaders = lowercased(fetched)
        for name in securityHeaders where liveHeaders[name] != fetchedHeaders[name] {
            return nil
        }
        let kept = fetched.filter { !transferHeaders.contains($0.key.lowercased()) }
        return RuntimeCachedPage(
            url: url, headers: kept, body: body, capturedAt: Date(),
            keepsShellUnreachable: declaresCachedShell(body)
        )
    }

    /// Whether the document declares `<meta name="avibe-cached-shell"
    /// content="1">` (ui/index.html), in either attribute order.
    static func declaresCachedShell(_ body: Data) -> Bool {
        guard let html = String(data: body.prefix(64 * 1_024), encoding: .utf8) else {
            return false
        }
        let pattern = #"<meta\s+(?:name\s*=\s*["']avibe-cached-shell["']\s+content\s*=\s*["']1["']|content\s*=\s*["']1["']\s+name\s*=\s*["']avibe-cached-shell["'])\s*/?>"#
        return html.range(of: pattern, options: [.regularExpression, .caseInsensitive]) != nil
    }

    /// Whether a fresh response to the same URL is still the stored page:
    /// status 200, the same bytes and the same security headers. If not,
    /// the entry is dropped and the next launch loads live.
    static func matches(
        _ page: RuntimeCachedPage,
        status: Int,
        fetched: [String: String],
        body: Data
    ) -> Bool {
        guard status == 200, body == page.body else { return false }
        let stored = lowercased(page.headers)
        let fresh = lowercased(fetched)
        return securityHeaders.allSatisfy { stored[$0] == fresh[$0] }
    }

    private static func lowercased(_ headers: [String: String]) -> [String: String] {
        Dictionary(headers.map { ($0.key.lowercased(), $0.value) }, uniquingKeysWith: { first, _ in first })
    }
}

/// What one runtime's controller may do with the cache: read its page, and
/// store a new one (the App checks the runtime is still current).
struct RuntimePageCacheAccess {
    let load: @MainActor () -> RuntimeCachedPage?
    let store: @MainActor (RuntimeCachedPage) -> Void
    var remove: @MainActor () -> Void = {}
    /// Advances whenever stored pages were removed because what they hold
    /// may not be the instance's (`AppModel.reloadPageAfterFormerEndpoint`).
    /// A capture reads it when it begins and stores only if it has not
    /// moved: one that was under way must not bring the page back.
    var epoch: @MainActor () -> Int = { 0 }
}

/// Files under Application Support, protected until the first unlock after
/// a restart, never backed up.
@MainActor
final class RuntimePageCache {
    /// How long a stored page is used before a launch loads live again.
    static let maximumAge: TimeInterval = 24 * 60 * 60

    static var root: URL {
        FileManager.default
            .urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("RuntimePageCache", isDirectory: true)
    }

    private let directory: URL
    private let fileManager = FileManager.default

    init(directory: URL) {
        self.directory = directory
    }

    func page(accountID: String, origin: String) -> RuntimeCachedPage? {
        guard let data = try? Data(contentsOf: fileURL(accountID: accountID, origin: origin)) else {
            return nil
        }
        return try? JSONDecoder().decode(RuntimeCachedPage.self, from: data)
    }

    func store(_ page: RuntimeCachedPage, accountID: String, origin: String) {
        let url = fileURL(accountID: accountID, origin: origin)
        do {
            try fileManager.createDirectory(
                at: url.deletingLastPathComponent(), withIntermediateDirectories: true
            )
            try JSONEncoder().encode(page).write(
                to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication]
            )
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            var root = Self.root
            try? root.setResourceValues(values)
        } catch {
            try? fileManager.removeItem(at: url)
        }
    }

    func removePage(accountID: String, origin: String) {
        try? fileManager.removeItem(at: fileURL(accountID: accountID, origin: origin))
    }

    /// This store's pages: a sign-out or an account change.
    func removeAll() {
        try? fileManager.removeItem(at: directory)
    }

    private func fileURL(accountID: String, origin: String) -> URL {
        directory
            .appendingPathComponent(Self.digest(accountID), isDirectory: true)
            .appendingPathComponent(Self.digest(origin) + ".json")
    }

    private static func digest(_ value: String) -> String {
        SHA256.hash(data: Data(value.utf8)).map { String(format: "%02x", $0) }.joined()
    }
}


/// The page's stores of an account's instance are clean under one sign-in:
/// the tag the PUBLIC NAME last gave for it, from a rendezvous answer that
/// came while no direct path stood and that no service worker and no cache
/// could touch (`DirectIrohMemory.publicSignIn`; rendezvous contract,
/// section 6a). Another sign-in at the public name, a sign-in asked for, or
/// a no for an endpoint a path had carried to, and everything in the store
/// that can hold code goes (`AppModel.cleanPage`). The instance's own change
/// of its endpoint key leaves the tag as it was, and nothing happens.
///
/// Kept in the App's preferences, by account and instance: the tag, or
/// `notClean`. That is written before anything is removed and taken away
/// only after a live load has finished, so a cleaning that was cut at any
/// point is done once more, never once less.
struct PageSignIns {
    enum Step: Equatable {
        case nothing
        /// What can hold code is removed; with `openingAgain` the page is
        /// then opened anew.
        case clean(openingAgain: Bool)
    }

    static let notClean = "!"

    private let defaults: UserDefaults
    private let key: String
    /// The cleanings of this process that still wait for their live load:
    /// 0 while the removal runs, 1 once WebKit has confirmed it, 2 once a
    /// live load of the instance has started after that.
    private var stage: [String: Int] = [:]
    /// The tag to keep once the cleaning has ended.
    private var toKeep: [String: String] = [:]
    /// The turn of each instance's latest cleaning, and the last turn given.
    private var turn: [String: Int] = [:]
    private var turns = 0
    /// Instances whose live load started while their removal still ran.
    private var loadedEarly: Set<String> = []
    /// Instances of which a live load has started since their removal was
    /// confirmed, whether or not it finished.
    private var loadedSince: Set<String> = []

    init(defaults: UserDefaults, key: String = "avibe.mobile.pageSignIns") {
        self.defaults = defaults
        self.key = key
    }

    static func name(account: String, instance: String) -> String {
        "\(account)|\(instance)"
    }

    func kept(_ name: String) -> String? {
        (defaults.dictionary(forKey: key) as? [String: String])?[name]
    }

    private func keep(_ tag: String?, as name: String) {
        var all = (defaults.dictionary(forKey: key) as? [String: String]) ?? [:]
        all[name] = tag
        defaults.set(all, forKey: key)
    }

    /// The public name named this sign-in, or answered without one. The
    /// tag that is kept changes nothing; the first is taken as it comes;
    /// another one cleans. No tag is no other tag: an instance of before
    /// sends none.
    mutating func named(_ tag: String?, for name: String) -> Step {
        let kept = kept(name)
        if kept == Self.notClean {
            let waited = toKeep[name]
            if let tag {
                toKeep[name] = tag
            }
            if stage[name] == nil {
                // Not clean, and no cleaning of this process waits for its
                // load: one was cut. Once more, with a tag or without.
                return .clean(openingAgain: true)
            }
            if let tag, let waited, waited != tag, stage[name] != 0 {
                // Yet another sign-in while a cleaning waits for its load:
                // what was loaded since belongs to the one before.
                return .clean(openingAgain: true)
            }
            return .nothing
        }
        guard let tag else {
            return .nothing
        }
        guard let kept else {
            keep(tag, as: name)
            return .nothing
        }
        if kept != tag {
            toKeep[name] = tag
            return .clean(openingAgain: true)
        }
        return .nothing
    }

    /// The public name asked for a sign-in. Where a tag was held, what can
    /// hold code goes at once, before the sign-in page and the way back
    /// from it; asked again while that removal waits for its load, nothing
    /// more. But once a live load has started since the removal was
    /// confirmed (and failed, or was broken off), what it left belongs to
    /// the sign-in before: then it is cleaned once more.
    mutating func asked(for name: String) -> Step {
        guard let kept = kept(name) else {
            return .nothing
        }
        toKeep[name] = nil
        if kept == Self.notClean, stage[name] != nil, !loadedSince.contains(name) {
            return .nothing
        }
        return .clean(openingAgain: false)
    }

    /// The public name said no for an endpoint a path had carried to: the
    /// stores are cleaned at once, and no tag is kept for after (the next
    /// one the public name gives is taken).
    mutating func no(for name: String) -> Step {
        toKeep[name] = nil
        return .clean(openingAgain: true)
    }

    /// Whether the instance is not clean and no cleaning of this process
    /// waits for its load: one was cut, and is to be done once more.
    func isCut(_ name: String) -> Bool {
        kept(name) == Self.notClean && stage[name] == nil
    }

    /// A cleaning begins, and gets its turn: of two that overlap only the
    /// later one may say that the removal is confirmed. `inFront`: the page
    /// is the one in front and its removal starts now; otherwise it only
    /// stays not clean.
    mutating func begin(_ name: String, inFront: Bool) -> Int {
        keep(Self.notClean, as: name)
        turns += 1
        turn[name] = turns
        stage[name] = inFront ? 0 : nil
        loadedEarly.remove(name)
        loadedSince.remove(name)
        return turns
    }

    /// WebKit has confirmed the removal of the cleaning that began at
    /// `turn`. False when a later cleaning of the instance has begun
    /// meanwhile: this one then moves nothing, and opens nothing.
    mutating func removed(_ name: String, turn began: Int) -> Bool {
        guard turn[name] == began, stage[name] == 0 else {
            return false
        }
        stage[name] = 1
        return true
    }

    /// The page could not be opened again after the removal: the cleaning
    /// counts as cut, and the next answer or load does it once more.
    mutating func cut(_ name: String, turn began: Int) {
        if turn[name] == began {
            stage[name] = nil
        }
    }

    mutating func liveLoadStarted(_ name: String) {
        if stage[name] == 0 {
            loadedEarly.insert(name)
        } else if stage[name] == 1 {
            stage[name] = 2
            loadedSince.insert(name)
        }
    }

    /// A live load of the instance started while the removal still ran (a
    /// quick way back from a sign-in): it may have been served by what was
    /// removed too late, so the page is opened anew after the removal even
    /// where the cleaning itself loads nothing.
    func loadedWhileRemoving(_ name: String) -> Bool {
        loadedEarly.contains(name)
    }

    /// The live load failed or was given up: the removal stands, and the
    /// next live load of the instance is the one that counts.
    mutating func liveLoadAbandoned(_ name: String) {
        if stage[name] == 2 {
            stage[name] = 1
        }
    }

    mutating func liveLoadFinished(_ name: String) {
        guard stage[name] == 2 else {
            return
        }
        stage[name] = nil
        keep(toKeep.removeValue(forKey: name), as: name)
    }
}
