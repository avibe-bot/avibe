import AuthenticationServices
import Foundation
import OSLog
import WebKit

struct MobileAccount: Codable, Equatable {
    let id: String
    let email: String
}

struct MobileInstance: Codable, Equatable {
    let id: String
    let name: String
    let host: String
    let url: URL
    let relationship: String
    let ownerEmail: String?
    let available: Bool
    let version: String?

    init(id: String, name: String, host: String, url: URL, relationship: String, ownerEmail: String?, available: Bool, version: String? = nil) {
        self.id = id
        self.name = name
        self.host = host
        self.url = url
        self.relationship = relationship
        self.ownerEmail = ownerEmail
        self.available = available
        self.version = Self.displayVersion(version)
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        self.init(
            id: try values.decode(String.self, forKey: .id),
            name: try values.decode(String.self, forKey: .name),
            host: try values.decode(String.self, forKey: .host),
            url: try values.decode(URL.self, forKey: .url),
            relationship: try values.decode(String.self, forKey: .relationship),
            ownerEmail: try values.decodeIfPresent(String.self, forKey: .ownerEmail),
            available: try values.decode(Bool.self, forKey: .available),
            version: try? values.decode(String.self, forKey: .version)
        )
    }

    private static func displayVersion(_ value: String?) -> String? {
        // ECMAScript trim, as used by the catalog API.
        let whitespace = CharacterSet(charactersIn: "\t\n\u{000B}\u{000C}\r \u{00A0}\u{1680}\u{2000}\u{2001}\u{2002}\u{2003}\u{2004}\u{2005}\u{2006}\u{2007}\u{2008}\u{2009}\u{200A}\u{2028}\u{2029}\u{202F}\u{205F}\u{3000}\u{FEFF}")
        guard let trimmed = value?.trimmingCharacters(in: whitespace), !trimmed.isEmpty, trimmed.utf16.count <= 80,
              trimmed.range(of: #"[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]"#, options: .regularExpression) == nil else {
            return nil
        }
        return trimmed
    }

    // Native selection and direct-path fences compare these values. A new heartbeat's
    // display version does not change any of the facts those fences compare.
    static func == (lhs: MobileInstance, rhs: MobileInstance) -> Bool {
        lhs.id == rhs.id && lhs.name == rhs.name && lhs.host == rhs.host && lhs.url == rhs.url
            && lhs.relationship == rhs.relationship && lhs.ownerEmail == rhs.ownerEmail
            && lhs.available == rhs.available
    }

    var jsonObject: [String: Any] {
        [
            "id": id,
            "name": name,
            "host": host,
            "url": url.absoluteString,
            "relationship": relationship,
            "owner_email": ownerEmail ?? NSNull(),
            "available": available,
            "version": version ?? NSNull(),
        ]
    }

    enum CodingKeys: String, CodingKey {
        case id
        case name
        case host
        case url
        case relationship
        case ownerEmail = "owner_email"
        case available
        case version
    }
}

struct MobileSessionSnapshot: Codable, Equatable {
    let account: MobileAccount
    let instances: [MobileInstance]
}

enum MobileSecondFactorGate: String, Equatable {
    /// The account has a method; this session must pass it.
    case challenge
    /// Policy requires a method and the account has none yet.
    case enroll
}

enum MobileSecondFactorMethod: String, Equatable {
    case passkey
    case totp
}

/// What `GET /api/mobile/session` answers with `403 two_factor_required`:
/// the email code passed, and this session still owes the second factor.
struct MobileSecondFactorRequirement: Equatable {
    let email: String?
    let gate: MobileSecondFactorGate
    let methods: [MobileSecondFactorMethod]

    func withEmail(fallback: String?) -> MobileSecondFactorRequirement {
        MobileSecondFactorRequirement(
            email: email ?? fallback,
            gate: gate,
            methods: methods
        )
    }
}

enum MobileSessionDiscovery: Equatable {
    case signedIn(MobileSessionSnapshot)
    case secondFactorRequired(MobileSecondFactorRequirement)
}

/// Why Supabase still accepted a password that no longer meets avibe.bot's
/// rules (`weak_password.reasons`).
enum MobileWeakPasswordReason: String, Equatable {
    case length
    case characters
    case pwned
}

/// What an email-code verification settled: the session read after it, and
/// whether Supabase's response indicated this sign-in created the account.
/// Missing or unparseable timestamps yield `false`.
struct MobileOTPVerificationDiscovery: Equatable {
    let discovery: MobileSessionDiscovery
    let accountCreated: Bool
}

/// What a password sign-in found. `weakPasswordReasons` is `nil` unless
/// Supabase reported `weak_password`.
struct MobilePasswordSignInDiscovery: Equatable {
    let discovery: MobileSessionDiscovery
    let weakPasswordReasons: [MobileWeakPasswordReason]?
}

/// `auth.signInWithPassword`'s answer: the session state of `auth.verifyOtp`,
/// plus `weak_password` when Supabase reported one.
struct MobilePasswordSignInResult: Equatable {
    let state: MobileSessionState
    let weakPasswordReasons: [MobileWeakPasswordReason]?

    var jsonObject: [String: Any] {
        var object = state.jsonObject
        if let weakPasswordReasons {
            object["weak_password"] = [
                "reasons": weakPasswordReasons.map(\.rawValue),
            ]
        }
        return object
    }
}

enum MobileSecondFactorCodeMethod: String, Equatable {
    case totp
    case recovery
}

/// The body of `POST /api/two-factor/verify`. Codes come from the bundled
/// page; the passkey token and assertion stay between the transport and
/// native code.
enum MobileSecondFactorProof {
    case code(MobileSecondFactorCodeMethod, String)
    case passkey(token: String, response: [String: Any])

    var jsonObject: [String: Any] {
        switch self {
        case .code(let method, let code):
            return ["method": method.rawValue, "code": code]
        case .passkey(let token, let response):
            return ["method": "passkey", "token": token, "response": response]
        }
    }
}

struct MobileRuntimeContext: Equatable {
    let account: MobileAccount
    let instance: MobileInstance
    fileprivate let generation: Int
    fileprivate let websiteDataStoreIdentifier: UUID
}

extension MobileRuntimeContext {
    /// The WebKit store this runtime belongs to (read-only outside this file).
    var websiteDataStoreID: UUID { websiteDataStoreIdentifier }
}

enum MobileSessionState: Equatable {
    case signedOut
    case signedIn(
        snapshot: MobileSessionSnapshot,
        selectedInstanceID: String?
    )
    case twoFactorRequired(MobileSecondFactorRequirement)

    var jsonObject: [String: Any] {
        switch self {
        case .signedOut:
            return ["status": "signedOut"]
        case .twoFactorRequired(let requirement):
            return [
                "status": "twoFactorRequired",
                "email": requirement.email ?? NSNull(),
                "gate": requirement.gate.rawValue,
                "methods": requirement.methods.map(\.rawValue),
            ]
        case .signedIn(let snapshot, let selectedInstanceID):
            let account = [
                "id": snapshot.account.id,
                "email": snapshot.account.email,
            ]
            let instances = snapshot.instances.map(\.jsonObject)
            return [
                "status": "signedIn",
                "account": account,
                "instances": instances,
                "selected_instance_id": selectedInstanceID ?? NSNull(),
            ]
        }
    }
}

struct MobileSignInEvidence: Equatable {
    let accepted: Bool
    let accountCreated: Bool
    let weakPasswordReasons: [MobileWeakPasswordReason]?
}

struct MobileAccountError: Error, Equatable {
    let code: String
    let message: String
    let retryAfterSeconds: Int?
    let signInEvidence: MobileSignInEvidence?

    init(
        code: String,
        message: String,
        retryAfterSeconds: Int? = nil,
        signInEvidence: MobileSignInEvidence? = nil
    ) {
        self.code = code
        self.message = message
        self.retryAfterSeconds = retryAfterSeconds
        self.signInEvidence = signInEvidence
    }

    var jsonObject: [String: Any] {
        var object: [String: Any] = [
            "code": code,
            "message": message,
        ]
        if let retryAfterSeconds {
            object["retry_after_seconds"] = retryAfterSeconds
        }
        return object
    }

    static let busy = MobileAccountError(
        code: "busy",
        message: "Another account operation is already running."
    )
    static let forbidden = MobileAccountError(
        code: "forbidden",
        message: "This account operation is not available in the current document."
    )
    static let invalidRequest = MobileAccountError(
        code: "invalid_request",
        message: "The mobile account request is malformed."
    )
    static let network = MobileAccountError(
        code: "network",
        message: "The control plane could not be reached."
    )
    static let resultUncertain = MobileAccountError(
        code: "result_uncertain",
        message: "The sign-in result could not be confirmed. Check the session again."
    )
    static let resumeAccountMismatch = MobileAccountError(
        code: "resume_account_mismatch",
        message: "Enter the email you used for this sign-in, then try again."
    )
    static let staleSession = MobileAccountError(
        code: "stale_session",
        message: "The result belongs to an older account session."
    )
    static let signedOut = MobileAccountError(
        code: "signed_out",
        message: "The account session is no longer active."
    )
    static let secondFactorInvalid = MobileAccountError(
        code: "invalid",
        message: "The second factor was not accepted."
    )
    /// A wrong email or password, or an account that never set a password.
    static let invalidCredentials = MobileAccountError(
        code: "invalid_credentials",
        message: "The email or password was not accepted."
    )
    static let emailNotConfirmed = MobileAccountError(
        code: "email_not_confirmed",
        message: "The account's email address is not confirmed."
    )
    static let passkeyCancelled = MobileAccountError(
        code: "passkey_cancelled",
        message: "The passkey request was cancelled."
    )
    static let passkeyUnavailable = MobileAccountError(
        code: "passkey_unavailable",
        message: "No passkey for this account is available on this device."
    )
    /// Passkey sign-in: avibe.bot did not accept the passkey the person chose.
    static let passkeyRejected = MobileAccountError(
        code: "invalid",
        message: "The passkey was not accepted."
    )
    /// The person closed the system sign-in window: the page shows nothing.
    static let providerCancelled = MobileAccountError(
        code: "provider_cancelled",
        message: "The sign-in was cancelled."
    )
    static let providerUnavailable = MobileAccountError(
        code: "provider_unavailable",
        message: "This sign-in method is not available right now."
    )
    static let providerEmailUnverified = MobileAccountError(
        code: "provider_email_unverified",
        message: "The provider has not verified this email address."
    )
    static let invalidOrExpired = MobileAccountError(
        code: "invalid_or_expired",
        message: "The sign-in could not be completed. Try again."
    )
    static let runtimeUnavailable = MobileAccountError(
        code: "runtime_unavailable",
        message: "No instance is open behind the account page."
    )
}

struct MobileControlPlaneConfiguration: Equatable {
    static let productionURL = URL(string: "https://avibe.bot")!
    let baseURL: URL

    init(
        arguments: [String] = ProcessInfo.processInfo.arguments
    ) {
        #if DEBUG
        if
            let index = arguments.firstIndex(of: "-AvibeControlPlaneURL"),
            arguments.indices.contains(index + 1),
            let override = URL(string: arguments[index + 1]),
            Self.isAllowedDebugURL(override)
        {
            baseURL = override
            return
        }
        #endif
        baseURL = Self.productionURL
    }

    init(testBaseURL: URL) {
        baseURL = testBaseURL
    }

    static func isAllowedDebugURL(_ url: URL) -> Bool {
        guard let scheme = url.scheme?.lowercased() else {
            return false
        }
        if scheme == "https" {
            return url.host?.isEmpty == false
        }
        #if DEBUG
        return scheme == "http"
            && ["127.0.0.1", "localhost", "::1"].contains(url.host?.lowercased() ?? "")
        #else
        return false
        #endif
    }
}

struct AccountWebsiteDataStoreOperations {
    let makeDataStore: @MainActor (UUID) -> WKWebsiteDataStore
    let removeIdentifier: @MainActor (UUID) async -> Error?
    /// The named stores WebKit has on disk.
    let listIdentifiers: @MainActor () async -> Set<UUID>

    static let live = AccountWebsiteDataStoreOperations(
        makeDataStore: { WKWebsiteDataStore(forIdentifier: $0) },
        removeIdentifier: { identifier in
            await withCheckedContinuation { continuation in
                WKWebsiteDataStore.remove(forIdentifier: identifier) {
                    continuation.resume(returning: $0)
                }
            }
        },
        listIdentifiers: {
            await withCheckedContinuation { continuation in
                WKWebsiteDataStore.fetchAllDataStoreIdentifiers {
                    continuation.resume(returning: Set($0))
                }
            }
        }
    )
}

@MainActor
final class WebsiteDataStoreReleaseBarrier {
    private final class WeakWebViewReference {
        weak var webView: WKWebView?

        init(_ webView: WKWebView) {
            self.webView = webView
        }
    }

    private let references: [WeakWebViewReference]

    init(webViews: [WKWebView]) {
        references = webViews.map(WeakWebViewReference.init)
    }

    var isReleased: Bool {
        references.allSatisfy { $0.webView == nil }
    }

    func waitForRelease() async -> Bool {
        await Self.waitForRelease(of: [self]).isEmpty
    }

    static func waitForRelease(
        of barriers: [WebsiteDataStoreReleaseBarrier]
    ) async -> [WebsiteDataStoreReleaseBarrier] {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: .seconds(1))
        var unreleased = barriers.filter { !$0.isReleased }
        while !unreleased.isEmpty {
            guard clock.now < deadline else {
                return unreleased
            }
            try? await Task.sleep(for: .milliseconds(10))
            unreleased = barriers.filter { !$0.isReleased }
        }
        return []
    }
}

@MainActor
final class AccountWebsiteDataStore {
    private static let identifierKey = "avibe.mobile.websiteDataStoreIdentifier"
    private static let ownedIdentifiersKey =
        "avibe.mobile.ownedWebsiteDataStoreIdentifiers"
    private static let logger = Logger(
        subsystem: Bundle.main.bundleIdentifier ?? "com.avibe",
        category: "MobileAccount"
    )

    private let defaults: UserDefaults
    private let operations: AccountWebsiteDataStoreOperations
    private(set) var identifier: UUID
    private(set) var dataStore: WKWebsiteDataStore
    private(set) var ownedIdentifiers: Set<UUID>
    /// The sweep running now, or the last one; each new sweep starts after it.
    private var sweep: Task<Void, Never>?
    /// Runs first in `rotate()`, while the store that is going away is still
    /// `dataStore`: an account transition. The direct path controller closes
    /// every relay here. It writes no route: the old store keeps its route
    /// and is discarded with it, and the new store starts with none.
    var onWillRotate: (@MainActor () -> Void)?

    init(
        defaults: UserDefaults = .standard,
        operations: AccountWebsiteDataStoreOperations = .live
    ) {
        self.defaults = defaults
        self.operations = operations
        var persistedIdentifiers = Set(
            (defaults.stringArray(forKey: Self.ownedIdentifiersKey) ?? [])
                .compactMap(UUID.init(uuidString:))
        )
        let resolvedIdentifier: UUID
        if
            let rawIdentifier = defaults.string(forKey: Self.identifierKey),
            let savedIdentifier = UUID(uuidString: rawIdentifier)
        {
            resolvedIdentifier = savedIdentifier
        } else {
            resolvedIdentifier = UUID()
        }
        persistedIdentifiers.insert(resolvedIdentifier)
        identifier = resolvedIdentifier
        ownedIdentifiers = persistedIdentifiers
        defaults.set(resolvedIdentifier.uuidString, forKey: Self.identifierKey)
        defaults.set(
            persistedIdentifiers.map(\.uuidString).sorted(),
            forKey: Self.ownedIdentifiersKey
        )
        dataStore = operations.makeDataStore(resolvedIdentifier)
    }

    /// Moves to a new store. The stores left behind are removed by a sweep
    /// that runs behind it, not waited for: WebKit answers a removal only
    /// once the store's own web process has exited, which has taken minutes
    /// (a sign-out must not wait for that). The sweep is returned for whoever
    /// does want to wait.
    @discardableResult
    func rotate(
        sweepOwnedStores: Bool = true,
        canSweep: @escaping @MainActor () -> Bool = { true }
    ) async -> Task<Void, Never>? {
        onWillRotate?()
        let newIdentifier = UUID()
        ownedIdentifiers.insert(newIdentifier)
        identifier = newIdentifier
        defaults.set(newIdentifier.uuidString, forKey: Self.identifierKey)
        persistOwnedIdentifiers()
        dataStore = operations.makeDataStore(newIdentifier)

        await Task.yield()
        guard sweepOwnedStores, canSweep() else {
            return nil
        }
        return startSweep(canSweep: canSweep)
    }

    /// Starts a sweep after the one running now, without waiting for it.
    @discardableResult
    func startSweep(
        canSweep: @escaping @MainActor () -> Bool = { true }
    ) -> Task<Void, Never> {
        let previous = sweep
        let next = Task { @MainActor [weak self] in
            await previous?.value
            await self?.sweepNow(canSweep: canSweep)
        }
        sweep = next
        return next
    }

    /// Removes every store this ledger owns except the current one, after
    /// any sweep already running, and returns when done. A store leaves the
    /// ledger only once WebKit no longer lists it, not when its removal
    /// reports success: a store whose network session is still closing (one
    /// released at sign-out) gets its directory back right after a removal
    /// WebKit reported as done. So the sweep that removes a store keeps it,
    /// and a later sweep (the next launch or account change) removes it
    /// again if it came back, or forgets it once it is gone.
    func sweepOrphans(
        canSweep: @escaping @MainActor () -> Bool = { true }
    ) async {
        await startSweep(canSweep: canSweep).value
    }

    /// A removal that takes longer than this is reported
    /// (`SlowStoreRemovals`).
    static let slowRemoval: Duration = .seconds(1)

    private func sweepNow(
        canSweep: @escaping @MainActor () -> Bool
    ) async {
        let candidates = ownedIdentifiers.subtracting([identifier])
        guard !candidates.isEmpty else {
            return
        }
        let listed = await operations.listIdentifiers()
        guard canSweep() else { return }

        for candidate in candidates.sorted(by: {
            $0.uuidString < $1.uuidString
        }) {
            // Asked again before each removal: while the listing or a
            // removal is suspended, a transition can record a view that still
            // holds a store (`canSweep`). Never act on an entry-time decision.
            guard canSweep() else { break }
            // The store in use now is never removed, whatever rotated
            // meanwhile.
            guard candidate != identifier else { continue }
            guard listed.contains(candidate) else {
                ownedIdentifiers.remove(candidate)
                continue
            }
            let clock = ContinuousClock()
            let started = clock.now
            let error = await operations.removeIdentifier(candidate)
            let took = started.duration(to: clock.now)
            if took > Self.slowRemoval {
                SlowStoreRemovals.shared.record(took)
            }
            if let error {
                Self.logger.error(
                    "Named WebKit store cleanup failed for \(candidate.uuidString, privacy: .public): \(String(describing: error), privacy: .public)"
                )
            }
        }

        persistOwnedIdentifiers()
    }

    private func persistOwnedIdentifiers() {
        defaults.set(
            ownedIdentifiers
                .map(\.uuidString)
                .sorted(),
            forKey: Self.ownedIdentifiersKey
        )
    }
}

/// Why this device revokes its push registrations, sent to the relay with
/// the revoke so a "my notifications stopped" report can be traced
/// (docs/plans/ios-push-relay-contract.md, revoke reasons). A closed enum,
/// never free text; the relay records an unknown value as `unspecified`.
enum PushRevokeReason: String, CaseIterable {
    /// The person signed out in the App.
    case signedOut = "signed_out"
    /// avibe.bot answered the session read `401`.
    case sessionExpired = "session_expired"
    /// A different account signed in.
    case accountChanged = "account_changed"
    /// The instance left the account's list.
    case instanceRemoved = "instance_removed"
    /// The instance page turned its notifications off (`push.unsubscribe`).
    case notificationsOff = "notifications_off"
    /// An installation left by an earlier install of the App.
    case reinstalled
    /// Not attributable: a revoke staged before reasons existed.
    case unspecified
}

@MainActor
protocol MobileAuthTransporting: AnyObject {
    /// The account store this transport's hidden view was made on
    /// (`AccountWebsiteDataStore.identifier` then). Fixed for the transport's life: a transport
    /// never moves to another store, so one whose store is no longer current is replaced.
    var storeIdentifier: UUID { get }
    func requestOTP(email: String) async throws -> Int
    func verifyOTP(email: String, code: String) async throws -> MobileOTPVerificationDiscovery
    /// Supabase's password grant, then the same callback and session read as
    /// `verifyOTP`. The password is sent only to the grant; it is never
    /// returned, logged, or kept. Throws `signedOut` for the session's `401`.
    func signInWithPassword(
        email: String,
        password: String
    ) async throws -> MobilePasswordSignInDiscovery
    /// `nil` means signed out (`401`).
    func fetchSession() async throws -> MobileSessionDiscovery?
    /// Throws `signedOut` for `401` and `passkeyUnavailable` when the account
    /// has no passkey.
    func passkeyChallenge() async throws -> MobilePasskeyChallenge
    /// Passes the second factor, then reads the session again. Throws
    /// `signedOut` for `401`.
    func verifySecondFactor(
        _ proof: MobileSecondFactorProof
    ) async throws -> MobileSessionDiscovery
    /// The ways in avibe.bot offers the App now, from one `GET /api/config/auth`:
    /// the providers its mobile broker accepts (`mobile_providers`; missing or
    /// malformed is none) and passkey sign-in (`passkey_login_enabled` exactly
    /// `true`). `nil` when the config could not be read at all. Never throws.
    func signInMethods() async -> MobileSignInMethods?
    /// `POST /api/mobile/auth/start`: a browser address for Google and GitHub,
    /// the server's nonce for Apple. Throws `providerUnavailable`,
    /// `rate_limited`, or `network`.
    func providerStart(
        provider: MobileSignInProvider,
        challenge: String,
        state: String
    ) async throws -> MobileProviderStart
    /// `POST /api/mobile/auth/exchange`, then the session read. Throws
    /// `invalidOrExpired` (also for the session's `401`),
    /// `providerEmailUnverified`, `rate_limited`, or `network`.
    func providerExchange(
        transactionID: String,
        code: String,
        verifier: String
    ) async throws -> MobileProviderExchange
    /// `POST /api/mobile/auth/apple`, then the session read; errors as
    /// `providerExchange`.
    func appleExchange(
        transactionID: String,
        identityToken: String,
        authorizationCode: String,
        verifier: String
    ) async throws -> MobileProviderExchange
    /// `POST /api/passkey-primary/options`: a flow and a discoverable request. Throws
    /// `providerUnavailable` when passkey sign-in is off (503), `rate_limited`, or `network`
    /// (a 403 is avibe.bot's HTTP boundary, not an answer about this account).
    func primaryPasskeyStart() async throws -> MobilePrimaryPasskeyStart
    /// `POST /api/passkey-primary/verify` in the same store. Success sets the session cookies
    /// there; the session is read separately (`fetchSession`). Throws `passkeyRejected` when
    /// avibe.bot does not accept the passkey (`verification_failed`, which is also its answer for
    /// an account outside the audience), `passkeyCancelled` for an ended or expired flow,
    /// `rate_limited`, or `network`.
    func primaryPasskeyVerify(
        flow: String,
        response: [String: Any]
    ) async throws
    /// `POST /api/passkey-primary/cancel`, best effort: an abandoned flow also expires.
    func primaryPasskeyCancel(flow: String) async
    func logout() async throws
    func pushManagementRequest(
        _ request: PushManagementRequest
    ) async throws -> PushManagementResponse
    func cancelAll() async
    func invalidate() -> WebsiteDataStoreReleaseBarrier?
}

private struct StoredMobileSelection: Codable, Equatable {
    let accountID: String
    let instanceID: String
    let url: URL
}

enum HealthAccountEvent {
    case signedOut(explicit: Bool)
    case authorizationUnavailable
    case authenticated(accountID: String, instanceIDs: [String])
}

/// avibe.bot's last signed-in answer for the session stored on this device,
/// and how long it lets an instance be loaded before avibe.bot is asked
/// again.
///
/// An instance address that leaves an account cannot become another
/// account's for 30 days. So within `lifetime` of a confirmation the stored
/// address still leads to the instance avibe.bot listed; past it nothing of
/// an instance is loaded (not by a cold start, an open, or the Action
/// Button's background take) until avibe.bot has answered. `lifetime` must
/// stay clearly shorter than that wait. It trusts this device's clock: a
/// clock set back makes an old confirmation look recent; one dated in the
/// future counts as none.
enum MobileSessionConfirmation {
    /// Seconds since 1970, written by the account coordinator only. It goes
    /// with the stored session.
    static let key = "avibe.mobile.lastGoodSessionConfirmedAt"
    static let lifetime: TimeInterval = 14 * 24 * 60 * 60
    /// From this age on, an App that is running asks avibe.bot again on its
    /// own (a quiet read behind the open page), so a confirmation does not
    /// run out under someone who keeps using the App.
    static let renewalAge: TimeInterval = 7 * 24 * 60 * 60

    /// False with no record (a session stored by a build from before it),
    /// or one dated in the future.
    static func isCurrent(in defaults: UserDefaults, now: Date = Date()) -> Bool {
        age(in: defaults, now: now).map { $0 < lifetime } ?? false
    }

    /// Current, and old enough to be asked for again.
    static func isDueForRenewal(in defaults: UserDefaults, now: Date = Date()) -> Bool {
        age(in: defaults, now: now).map { $0 >= renewalAge && $0 < lifetime } ?? false
    }

    /// How long ago avibe.bot confirmed; nil with no record, or one dated
    /// in the future.
    private static func age(in defaults: UserDefaults, now: Date) -> TimeInterval? {
        let confirmedAt = defaults.double(forKey: key)
        guard confirmedAt > 0 else {
            return nil
        }
        let age = now.timeIntervalSince1970 - confirmedAt
        return age >= 0 ? age : nil
    }
}

@MainActor
final class MobileSessionCoordinator {
    /// The control plane, the account's current store, and that store's identifier.
    typealias TransportFactory = @MainActor (
        URL,
        WKWebsiteDataStore,
        UUID
    ) -> MobileAuthTransporting

    private static let selectionKey = "avibe.mobile.selection"
    /// The sign-ins avibe.bot last advertised for the App (`mobile_providers`):
    /// public configuration, not per account, kept so Welcome can show them
    /// before a fresh read answers (after sign-out, on a cold start).
    private static let advertisedProvidersKey = "avibe.mobile.advertisedProviders"
    /// Passkey sign-in's switch from the same read, kept with the list.
    private static let advertisedPasskeyKey = "avibe.mobile.advertisedPasskey"
    /// The last session avibe.bot confirmed (the account and its instances,
    /// no credentials), so a cold start can open the selected instance before
    /// checking again. It follows `snapshot`: gone whenever that is.
    private static let lastGoodSessionKey = "avibe.mobile.lastGoodSession"
    /// When each instance was last opened as the selected runtime, per
    /// account: `[accountID: [instanceID: seconds since 1970]]`.
    private static let instanceUseKey = "avibe.mobile.instanceUse"
    /// The account this device's push may still be bound to: the last one
    /// signed in, until its push cleanup runs. It survives a relaunch.
    private static let pushAccountKey = "avibe.mobile.pushAccount"

    private let defaults: UserDefaults
    private let now: () -> Date
    private let controlPlane: MobileControlPlaneConfiguration
    private let websiteDataStore: AccountWebsiteDataStore
    private let transportFactory: TransportFactory
    /// The sign-in guard's read of the current store's cookies (`SignInGuard.liveCookies`).
    private let readStoreCookies: @MainActor (WKWebsiteDataStore) async -> [HTTPCookie]?
    /// The generations whose store rotation is in its release wait. While the current generation's
    /// is, no transport is made (`ensureTransport`): the store it would bind is about to be retired.
    /// A rotation of an older generation never switches (it ends `stale` after its wait).
    private var pendingRotationGenerations: [Int] = []
    /// Reads waiting for that rotation to end (`transportAfterPendingRotation`).
    private var storeRotationWaiters: [CheckedContinuation<Void, Never>] = []
    private let passkeyAuthenticator: MobilePasskeyAuthenticating
    private let webAuthenticator: MobileWebAuthenticating
    private let appleAuthorizer: MobileAppleAuthorizing
    /// The account generation whose sign-in created the account (provider exchange or email code).
    /// Memory only: any account transition moves the generation on, which retires it.
    private var accountCreatedGeneration: Int?
    private let onOpenRuntime: (MobileRuntimeContext) -> Void
    private let onPrepareAccountTransition: () -> [
        WebsiteDataStoreReleaseBarrier
    ]
    private let onDetachActiveOwner: @MainActor () -> Bool
    private let onDetachActiveOwnerForAuthenticatedAccount: @MainActor (String) -> Bool
    private let onAuthenticatedAccount: @MainActor (String) -> Bool
    private let onHealthAccountEvent: @MainActor (HealthAccountEvent) -> Void
    private var healthAuthorizationAvailable = false
    /// In-process confirmed origins captured at the start of an explicit
    /// `logout()` only while the session was already confirmed by avibe.bot
    /// (never from a disk-restored unconfirmed snapshot). Cleared as soon as
    /// `logout()` finishes so post-logout state is strictly `.unconfirmed`.
    private var logoutConfirmedOrigins: (accountID: String, origins: [String: String])?

    var healthAccountID: String? {
        guard healthAuthorizationAvailable, authoritativeTransition == nil else { return nil }
        if case .resetting = phase { return nil }
        return snapshot?.account.id
    }

    /// The origin avibe.bot confirmed for `instanceID` in `accountID`'s list in
    /// this process. Returns `.unconfirmed` while the snapshot came from disk
    /// (`snapshotIsUnconfirmed`), while signed out/lapsed/resetting, or during an
    /// authoritative transition; returns `.confirmedAbsent` when another account
    /// is confirmed or this instance is not listed.
    func confirmedListedOrigin(accountID: String, instanceID: String) -> DeviceListedOrigin {
        switch phase {
        case .resetting, .pushLogout(_, resetting: true):
            if let confirmed = logoutConfirmedOrigins {
                guard confirmed.accountID == accountID else { return .confirmedAbsent }
                return confirmed.origins[instanceID].map(DeviceListedOrigin.confirmed) ?? .confirmedAbsent
            }
            return .unconfirmed
        case .ready, .operation, .pushLogout(_, resetting: false):
            break
        }
        guard
            healthAuthorizationAvailable,
            authoritativeTransition == nil,
            !snapshotIsUnconfirmed,
            let snapshot
        else {
            return .unconfirmed
        }
        guard snapshot.account.id == accountID else { return .confirmedAbsent }
        guard let instance = snapshot.instances.first(where: { $0.id == instanceID }),
              let origin = WebOrigin(url: instance.url, requiresHTTPS: false)
        else {
            return .confirmedAbsent
        }
        return .confirmed(origin.serialized)
    }

    /// Revokes this device's push for the account, saying why
    /// (docs/plans/ios-push-relay-contract.md, revoke reasons).
    private let onPreparePushLogout: @MainActor (PushRevokeReason) async -> Void
    /// Revokes this device's registrations for the account's instance
    /// origins outside the given set (the instances it now lists), leaving
    /// the others bound. Called with the account that lists them.
    private let onReconcileInstancePush: @MainActor (Set<String>, String) async -> Void
    /// Called on the main actor after a selection-keeping exclusive operation
    /// restores `phase` to `.ready` and resumes its waiters.
    private let onSelectionKeepingOperationEnded: @MainActor () -> Void

    private var transport: MobileAuthTransporting?
    private var snapshot: MobileSessionSnapshot? {
        didSet {
            // Restoring reads the stored session; it writes nothing back.
            guard !restoringLastGoodSession else { return }
            if snapshot == nil {
                snapshotIsUnconfirmed = false
            }
            persistLastGoodSession()
        }
    }
    /// `snapshot` came from the device, not yet from avibe.bot in this
    /// process (a cold start that opened first). Only an answer from
    /// avibe.bot clears it; a local re-read or a failed check does not.
    private var snapshotIsUnconfirmed = false
    private var restoringLastGoodSession = false
    /// The email typed for the sign-in that now owes a second factor, shown
    /// when the backend's answer does not name the account.
    private var secondFactorEmail: String?
    private var secondFactorRequirement: MobileSecondFactorRequirement?

    private final class SignInAttempt {
        let id: UUID
        let generation: Int
        let store: UUID
        var email: String?
        let formEmail: String?
        let isSecondFactor: Bool
        var evidence: MobileSignInEvidence?
        var needsReconciliation = false
        var accountID: String?

        init(id: UUID, generation: Int, store: UUID, email: String?, isSecondFactor: Bool) {
            self.id = id
            self.generation = generation
            self.store = store
            self.email = email
            self.formEmail = email
            self.isSecondFactor = isSecondFactor
        }
    }

    private var signInAttempt: SignInAttempt?
    private var generation = 0
    private var phase = Phase.ready
    /// The account page that currently owns the hidden account transport.
    /// Reopening creates a new lease; an old operation may not release it.
    private var accountSurfaceLeaseID: UUID?
    /// Operation that is allowed to preserve the selected runtime while the
    /// account page refreshes or performs a push-management request.
    private var selectionKeepingOperation: UUID?
    /// Opens waiting, each up to its bound, for `selectionKeepingOperation`
    /// to finish.
    private var selectionKeepingOperationWaiters: [
        UUID: CheckedContinuation<Void, Never>
    ] = [:]
    /// The operation that currently retains the transport after its surface
    /// closes. This token is separate from `selectionKeepingOperation`:
    /// selection and transport ownership have different invariants.
    private var transportOperationToken: UUID?
    private var signedOutStoreIsFresh = false
    /// The generation whose store holds a passkey sign-in avibe.bot accepted but whose session
    /// has not been read yet. Memory only: any account transition retires it, and a relaunch
    /// reads that store's session anyway.
    private var verifiedPasskeyGeneration: Int?
    /// A replacement page must read the known result even while push/store
    /// cleanup suspends. The publication ID prevents an older continuation
    /// from clearing a newer transition's result.
    private var authoritativeTransition: (id: UUID, state: MobileSessionState)?
    private var pendingStoreReleaseBarriers: [
        WebsiteDataStoreReleaseBarrier
    ] = []
    /// The avibe.bot page shown with this account's sign-in, while open.
    private weak var openAccountWebPage: WKWebView?

    private enum Phase: Equatable {
        case ready
        case operation(UUID)
        case resetting(UUID)
        case pushLogout(UUID, resetting: Bool)
    }

    /// Whether a store sweep may remove stores now: no view recorded at an
    /// account transition still holds one. A transition that rotates while
    /// such a view lives leaves the old store for a later sweep, and every
    /// sweep asks this before each removal.
    var canSweepStores: Bool {
        pendingStoreReleaseBarriers.allSatisfy(\.isReleased)
    }

    var isAccountSurfaceActive: Bool {
        transport != nil
    }

    var currentAccount: MobileAccount? {
        snapshot?.account
    }

    /// The account signed in, restored or confirmed, outside any sign-out,
    /// reset or change of account (which keeps the snapshot and selection
    /// while it revokes push).
    var settledAccountID: String? {
        guard authoritativeTransition == nil else { return nil }
        if case .resetting = phase { return nil }
        return snapshot?.account.id
    }

    var controlPlaneURL: URL {
        controlPlane.baseURL
    }

    var currentInstances: [MobileInstance] {
        snapshot?.instances ?? []
    }

    /// The signed-in account's stored selection, as the last session read
    /// lists it, available or not. `nil` when signed out, when nothing is
    /// selected, or when the selection is another account's or names an
    /// instance that is no longer listed at that address.
    var selectedInstance: MobileInstance? {
        guard
            let snapshot,
            let selection = storedSelection(),
            selection.accountID == snapshot.account.id
        else {
            return nil
        }
        return snapshot.instances.first {
            $0.id == selection.instanceID && $0.url == selection.url
        }
    }

    init(
        defaults: UserDefaults = .standard,
        controlPlane: MobileControlPlaneConfiguration = MobileControlPlaneConfiguration(),
        websiteDataStore: AccountWebsiteDataStore,
        transportFactory: @escaping TransportFactory = {
            MobileAuthTransport(controlPlaneURL: $0, websiteDataStore: $1, storeIdentifier: $2)
        },
        readStoreCookies: @escaping @MainActor (WKWebsiteDataStore) async -> [HTTPCookie]? = {
            await SignInGuard.liveCookies(in: $0)
        },
        passkeyAuthenticator: MobilePasskeyAuthenticating? = nil,
        webAuthenticator: MobileWebAuthenticating? = nil,
        appleAuthorizer: MobileAppleAuthorizing? = nil,
        onOpenRuntime: @escaping (MobileRuntimeContext) -> Void,
        onPrepareAccountTransition: @escaping () -> [
            WebsiteDataStoreReleaseBarrier
        ],
        onDetachActiveOwner: @escaping @MainActor () -> Bool = { true },
        onDetachActiveOwnerForAuthenticatedAccount: @escaping @MainActor (String) -> Bool = { _ in true },
        onAuthenticatedAccount: @escaping @MainActor (String) -> Bool = { _ in true },
        onHealthAccountEvent: @escaping @MainActor (HealthAccountEvent) -> Void = { _ in },
        onPreparePushLogout: @escaping @MainActor (PushRevokeReason) async -> Void = { _ in },
        onReconcileInstancePush: @escaping @MainActor (Set<String>, String) async -> Void = { _, _ in },
        onSelectionKeepingOperationEnded: @escaping @MainActor () -> Void = {},
        now: @escaping () -> Date = Date.init
    ) {
        self.defaults = defaults
        self.now = now
        self.lastAdvertisedProviders = defaults.stringArray(forKey: Self.advertisedProvidersKey)
            .map { names in MobileSignInProvider.allCases.filter { names.contains($0.rawValue) } }
        self.lastAdvertisedPasskey = defaults.bool(forKey: Self.advertisedPasskeyKey)
        self.controlPlane = controlPlane
        self.websiteDataStore = websiteDataStore
        self.transportFactory = transportFactory
        self.readStoreCookies = readStoreCookies
        self.passkeyAuthenticator = passkeyAuthenticator
            ?? MobilePasskeyAuthenticator()
        self.webAuthenticator = webAuthenticator ?? MobileWebAuthenticator()
        self.appleAuthorizer = appleAuthorizer ?? MobileAppleAuthorizer()
        self.onOpenRuntime = onOpenRuntime
        self.onPrepareAccountTransition = onPrepareAccountTransition
        self.onDetachActiveOwner = onDetachActiveOwner
        self.onDetachActiveOwnerForAuthenticatedAccount = onDetachActiveOwnerForAuthenticatedAccount
        self.onAuthenticatedAccount = onAuthenticatedAccount
        self.onPreparePushLogout = onPreparePushLogout
        self.onHealthAccountEvent = onHealthAccountEvent
        self.onReconcileInstancePush = onReconcileInstancePush
        self.onSelectionKeepingOperationEnded = onSelectionKeepingOperationEnded
        transport = nil
        // A build from before `pushAccountID` was recorded: the saved
        // selection's account is the one its push may be bound to. Record it
        // now, before any sign-in clears the selection.
        if defaults.object(forKey: Self.pushAccountKey) == nil {
            pushAccountID = storedSelection()?.accountID
        }
    }

    func activateAccountSurface() {
        if accountSurfaceLeaseID == nil {
            accountSurfaceLeaseID = UUID()
        }
        ensureTransport()
        // Every account page that appears refreshes the advertised sign-ins,
        // signed in or not, so a later sign-out shows a current list at once.
        _ = readAdvertisedProviders()
    }

    func deactivateAccountSurface() {
        accountSurfaceLeaseID = nil
        transportOperationToken = nil
        recordReleaseBarrier(transport?.invalidate())
        transport = nil
    }

    /// The account page is closing. An operation that owns the transport may
    /// finish it; a newly opened page gets a new lease and cancels that release.
    func leaveAccountSurface() {
        accountSurfaceLeaseID = nil
        guard transportOperationToken != nil else {
            deactivateAccountSurface()
            return
        }
    }

    /// The store an avibe.bot page shown with the account's sign-in uses
    /// (`AvibePage.accountDeletion`): the account's own, so the page is
    /// already signed in. Only a signed-in account gets it, and not while a
    /// sign-out or account change is under way.
    func accountWebPageDataStore() throws -> WKWebsiteDataStore {
        guard snapshot != nil else {
            throw MobileAccountError.signedOut
        }
        guard keepsSelection else {
            throw MobileAccountError.busy
        }
        return websiteDataStore.dataStore
    }

    /// A WebView on `accountWebPageDataStore()` is open. An account
    /// transition waits for it, as for the runtime's, before it rotates the
    /// store, and leaves the old store for a later sweep if it is still
    /// alive. Until `endAccountWebPage(_:)`, no instance can be selected
    /// (a notification tap included): the page's result decides first
    /// whether there is still an account to open it for.
    func beginAccountWebPage(_ webView: WKWebView) {
        openAccountWebPage = webView
        recordReleaseBarrier(WebsiteDataStoreReleaseBarrier(webViews: [webView]))
    }

    func endAccountWebPage(_ webView: WKWebView) {
        if openAccountWebPage === webView {
            openAccountWebPage = nil
        }
    }

    /// The one place a transport is made, and it is bound to the store it was made on. A
    /// transport is kept only while that store is still the account's current one; one on an older
    /// store is let go, whoever calls. While the current generation's rotation is in its release
    /// wait (`rotateWebsiteDataStore`) none is made at all: the store it would bind is about to be
    /// retired, and the rotation's caller makes the transport on the new store right after it. No
    /// other suspension separates that wait from the switch. Together with `requireTransport`, a
    /// sign-in therefore always runs in the account's current store.
    private func ensureTransport() {
        if let transport, transport.storeIdentifier == websiteDataStore.identifier {
            return
        }
        recordReleaseBarrier(transport?.invalidate())
        transport = nil
        guard !rotationBlocksTransport else {
            return
        }
        transport = transportFactory(
            controlPlane.baseURL, websiteDataStore.dataStore, websiteDataStore.identifier
        )
    }

    private func releaseTransportPreservingSurfaceLease() {
        // Store replacement belongs to the operation already in flight. Its
        // owner must follow the replacement transport until that operation
        // finishes; only a new reset may revoke that ownership.
        recordReleaseBarrier(transport?.invalidate())
        transport = nil
    }

    func bootstrap() async throws -> MobileSessionState {
        if let authoritativeTransition {
            return authoritativeTransition.state
        }
        if case .resetting = phase {
            // Reset authority was reserved before cleanup's first await.
            // Old internal account data may still be needed by push cleanup.
            return .signedOut
        }
        if let attempt = signInAttempt, snapshot == nil {
            return try await resumeSignIn(id: attempt.id, email: attempt.formEmail).state
        }
        if let snapshot {
            guard keepsSelection else {
                throw MobileAccountError.busy
            }
            return state(for: snapshot)
        }
        if signedOutStoreIsFresh {
            return .signedOut
        }
        return try await runExclusive {
            let requestGeneration = self.generation
            let discovery = try await self.requireTransport().fetchSession()
            try self.requireCurrentGeneration(requestGeneration)
            guard let discovery else {
                self.healthAuthorizationAvailable = false
                self.onHealthAccountEvent(.signedOut(explicit: false))
                try await self.preparePushLogout(
                    publishing: .signedOut, generation: requestGeneration,
                    reason: .sessionExpired
                )
                let transitionGeneration = self.beginAccountTransition(clearSelection: true)
                try await self.replaceWithFreshSignedOutStore(generation: transitionGeneration)
                return .signedOut
            }
            if let authenticatedAccountID = self.differentAuthenticatedAccountID(
                discovery
            ) {
                self.onHealthAccountEvent(.signedOut(explicit: false))
                let transitionGeneration = self.beginAccountTransition(
                    clearSelection: true
                )
                try self.detachScheduleOwner(
                    unlessAuthenticatedAccount: authenticatedAccountID
                )
                try await self.preparePushLogout(
                    publishing: .signedOut,
                    generation: transitionGeneration,
                    reason: .accountChanged
                )
                try await self.replaceWithFreshSignedOutStore(
                    generation: transitionGeneration
                )
                return .signedOut
            }
            self.signedOutStoreIsFresh = false
            try await self.settleKeptPush(
                for: discovery, generation: requestGeneration
            )
            return try self.state(for: discovery)
        }
    }

    func requestOTP(email: String) async throws -> Int {
        let normalized = email.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isValidEmail(normalized) else {
            throw MobileAccountError(
                code: "invalid_email",
                message: "A valid email address is required."
            )
        }
        return try await runExclusive {
            let requestGeneration = self.beginAccountTransition(
                clearSelection: true
            )
            if !self.signedOutStoreIsFresh {
                try await self.replaceWithFreshSignedOutStore(generation: requestGeneration)
            }
            try self.requireCurrentGeneration(requestGeneration)
            let cooldown = try await self.requireTransport().requestOTP(email: normalized)
            try self.requireCurrentGeneration(requestGeneration)
            return cooldown
        }
    }

    func verifyOTP(email: String, code: String, attemptID: UUID? = nil) async throws -> MobileSessionState {
        let normalizedEmail = email.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isValidEmail(normalizedEmail), code.range(of: #"^\d{6}$"#, options: .regularExpression) != nil else {
            throw MobileAccountError.invalidRequest
        }
        return try await runExclusive {
            let attempt = try await self.beginFirstFactor(id: attemptID, email: normalizedEmail)
            let loginGeneration = self.generation
            do {
                let verification = try await self.requireTransport().verifyOTP(
                    email: normalizedEmail,
                    code: code
                )
                try self.requireCurrentGeneration(loginGeneration)
                attempt?.evidence = MobileSignInEvidence(
                    accepted: true, accountCreated: verification.accountCreated, weakPasswordReasons: nil
                )
                try self.requireMatchingDiscovery(verification.discovery, attempt: attempt)
                #if DEBUG
                self.cookieProbeAfterSessionRead(verification.discovery, generation: loginGeneration)
                #endif
                try await self.guardSignIn(verification.discovery, generation: loginGeneration)
                return try await self.adoptSignInDiscovery(
                    verification.discovery, email: normalizedEmail, accountCreated: verification.accountCreated,
                    generation: loginGeneration, isSecondFactor: false
                )
            } catch {
                try await self.handleFirstFactorFailure(error, attempt: attempt, generation: loginGeneration)
                throw error
            }
        }
    }

    /// The last list avibe.bot advertised, persisted; `nil` until one was read.
    private(set) var lastAdvertisedProviders: [MobileSignInProvider]?
    /// Passkey sign-in's switch from that same read, persisted with it.
    private(set) var lastAdvertisedPasskey = false
    /// The read in flight, shared by everyone who asks meanwhile.
    private var advertisedProvidersRead: Task<MobileSignInMethods?, Never>?

    /// Starts a read of the advertised sign-ins, or joins the one in flight.
    /// A server answer, however late, becomes the last-known list (and passkey
    /// switch): one read of avibe.bot's public configuration carries both.
    private func readAdvertisedProviders() -> Task<MobileSignInMethods?, Never> {
        if let advertisedProvidersRead {
            return advertisedProvidersRead
        }
        guard transport != nil || rotationBlocksTransport else {
            return Task { nil }
        }
        let read = Task { @MainActor [weak self] () -> MobileSignInMethods? in
            var methods: MobileSignInMethods?
            // Asked while the store rotates, it is the transport made on the new store that
            // answers; a transport let go at a rotation answers nothing, so its successor is asked.
            for _ in 0..<2 {
                guard let transport = await self?.transportAfterPendingRotation() else { break }
                methods = await transport.signInMethods()
                guard methods == nil, let self, self.transport !== transport else { break }
            }
            guard let self else { return methods }
            self.advertisedProvidersRead = nil
            if let methods {
                self.lastAdvertisedProviders = methods.providers
                self.lastAdvertisedPasskey = methods.passkey
                self.defaults.set(methods.providers.map(\.rawValue), forKey: Self.advertisedProvidersKey)
                self.defaults.set(methods.passkey, forKey: Self.advertisedPasskeyKey)
            }
            return methods
        }
        advertisedProvidersRead = read
        return read
    }

    /// The ways in Welcome may offer: those avibe.bot advertises for the App
    /// now when that answers within `seconds`, otherwise the last ones it
    /// advertised (`nil` when none was ever read). A display gate only; the
    /// broker and avibe.bot still decide each attempt. The read never holds up
    /// the answer it decorates for longer than `seconds`, and a late answer
    /// still updates the last-known list.
    func signInMethods(within seconds: Double) async -> MobileSignInMethods? {
        let read = readAdvertisedProviders()
        final class Once { var settled = false }
        let once = Once()
        let fresh: MobileSignInMethods? = await withCheckedContinuation { continuation in
            Task { @MainActor in
                let methods = await read.value
                guard !once.settled else { return }
                once.settled = true
                continuation.resume(returning: methods)
            }
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
                guard !once.settled else { return }
                once.settled = true
                continuation.resume(returning: nil)
            }
        }
        return fresh ?? lastAdvertisedProviders.map {
            MobileSignInMethods(providers: $0, passkey: lastAdvertisedPasskey)
        }
    }

    /// The providers alone, as `signInMethods(within:)` finds them.
    func advertisedProviders(within seconds: Double) async -> [MobileSignInProvider]? {
        await signInMethods(within: seconds)?.providers
    }

    /// Whether the signed-in account was created by this generation's sign-in (provider exchange
    /// or email code). A hint for the empty state only: it decides nothing.
    var accountWasJustCreated: Bool {
        accountCreatedGeneration == generation && snapshot != nil
    }

    /// Google or GitHub in the system sign-in window, or Sign in with Apple's sheet, then the
    /// backend's one-time exchange into this store (contract: avibe-bot-backend's mobile
    /// provider exchange). A login transition like the
    /// email code's: it starts from a fresh signed-out store, and every attempt that does not
    /// sign in, a cancel included, rotates to a fresh one. The verifier, state, code and
    /// transaction never leave native memory and the transport's fixed scripts.
    func signInWithProvider(
        _ provider: MobileSignInProvider,
        presentationAnchor: ASPresentationAnchor
    ) async throws -> MobileSessionState {
        try await runExclusive {
            let loginGeneration = self.beginAccountTransition(clearSelection: true)
            do {
                if !self.signedOutStoreIsFresh {
                    try await self.replaceWithFreshSignedOutStore(generation: loginGeneration)
                }
                try self.requireCurrentGeneration(loginGeneration)
                let secrets = try MobileProviderSecrets.generate()
                let start = try await self.requireTransport().providerStart(
                    provider: provider,
                    challenge: secrets.challenge,
                    state: secrets.state
                )
                try self.requireCurrentGeneration(loginGeneration)
                // The store is in use from here: a cancel below still retires it.
                self.signedOutStoreIsFresh = false
                let exchange: MobileProviderExchange
                switch (provider, start) {
                case (.google, .browser(let transactionID, let url)),
                     (.github, .browser(let transactionID, let url)):
                    let code = try await self.authenticateInBrowser(
                        url: url,
                        state: secrets.state,
                        presentationAnchor: presentationAnchor,
                        generation: loginGeneration
                    )
                    exchange = try await self.requireTransport().providerExchange(
                        transactionID: transactionID,
                        code: code,
                        verifier: secrets.verifier
                    )
                case (.apple, .apple(let transactionID, let nonce)):
                    let credential = try await self.appleAuthorizer.authorize(
                        nonce: MobileAppleNonce.hashed(nonce),
                        state: secrets.state,
                        presentationAnchor: presentationAnchor
                    )
                    try self.requireCurrentGeneration(loginGeneration)
                    guard
                        let returnedState = credential.state,
                        MobileProviderRoute.constantTimeEqual(returnedState, secrets.state)
                    else {
                        throw MobileAccountError.invalidOrExpired
                    }
                    exchange = try await self.requireTransport().appleExchange(
                        transactionID: transactionID,
                        identityToken: credential.identityToken,
                        authorizationCode: credential.authorizationCode,
                        verifier: secrets.verifier
                    )
                default:
                    // The backend answered with the other provider class.
                    throw MobileAccountError.network
                }
                try self.requireCurrentGeneration(loginGeneration)
                // The exchange's material is single-use and no token reaches the App: no repeat.
                try await self.guardSignIn(exchange.discovery, generation: loginGeneration)
                self.clearStoredSelection()
                self.secondFactorEmail = nil
                if exchange.accountCreated {
                    self.accountCreatedGeneration = loginGeneration
                }
                return try self.state(for: exchange.discovery)
            } catch {
                if self.generation == loginGeneration {
                    try await self.replaceWithFreshSignedOutStore(generation: loginGeneration)
                }
                throw error
            }
        }
    }

    /// Google or GitHub: opens the answered browser address, if it is the control plane's launch
    /// route, and returns the one-time code from the exact callback.
    private func authenticateInBrowser(
        url: URL,
        state: String,
        presentationAnchor: ASPresentationAnchor,
        generation loginGeneration: Int
    ) async throws -> String {
        let controlPlane = self.controlPlane.baseURL
        guard
            MobileProviderRoute.isAllowedBrowserURL(url, controlPlane: controlPlane),
            let callbackHost = controlPlane.host
        else {
            throw MobileAccountError.network
        }
        let returned = try await webAuthenticator.authenticate(
            url: url,
            callbackHost: callbackHost,
            callbackPath: MobileProviderRoute.callbackPath,
            presentationAnchor: presentationAnchor
        )
        try requireCurrentGeneration(loginGeneration)
        switch MobileProviderRoute.callback(returned, controlPlane: controlPlane, state: state) {
        case .code(let code):
            return code
        case .cancelled:
            throw MobileAccountError.providerCancelled
        case .emailUnverified:
            throw MobileAccountError.providerEmailUnverified
        case .unavailable:
            throw MobileAccountError.providerUnavailable
        case .invalid:
            throw MobileAccountError.invalidOrExpired
        }
    }

    /// Signs in with the account's avibe.bot password. The answer is the same
    /// as `verifyOTP`'s, so it may owe the second factor.
    func signInWithPassword(
        email: String,
        password: String,
        attemptID: UUID? = nil
    ) async throws -> MobilePasswordSignInResult {
        let normalizedEmail = email.trimmingCharacters(in: .whitespacesAndNewlines)
        guard Self.isValidEmail(normalizedEmail), !password.isEmpty else {
            throw MobileAccountError.invalidRequest
        }
        return try await runExclusive {
            let attempt = try await self.beginFirstFactor(id: attemptID, email: normalizedEmail)
            let loginGeneration = self.generation
            do {
                var result = try await self.requireTransport().signInWithPassword(
                    email: normalizedEmail,
                    password: password
                )
                try self.requireCurrentGeneration(loginGeneration)
                attempt?.evidence = MobileSignInEvidence(
                    accepted: true, accountCreated: false, weakPasswordReasons: result.weakPasswordReasons
                )
                try self.requireMatchingDiscovery(result.discovery, attempt: attempt)
                #if DEBUG
                self.cookieProbeAfterSessionRead(result.discovery, generation: loginGeneration)
                #endif
                if case .signedIn = result.discovery {
                    result = try await self.guardPasswordSignIn(
                        result, email: normalizedEmail, password: password, generation: loginGeneration
                    )
                    try self.requireMatchingDiscovery(result.discovery, attempt: attempt)
                    attempt?.evidence = MobileSignInEvidence(
                        accepted: true, accountCreated: false, weakPasswordReasons: result.weakPasswordReasons
                    )
                }
                let state = try await self.adoptSignInDiscovery(
                    result.discovery, email: normalizedEmail, accountCreated: false,
                    generation: loginGeneration, isSecondFactor: false
                )
                return MobilePasswordSignInResult(state: state, weakPasswordReasons: result.weakPasswordReasons)
            } catch {
                try await self.handleFirstFactorFailure(error, attempt: attempt, generation: loginGeneration)
                if (error as? MobileAccountError)?.code == MobileAccountError.signedOut.code {
                    return MobilePasswordSignInResult(state: .signedOut, weakPasswordReasons: nil)
                }
                throw error
            }
        }
    }

    private func beginFirstFactor(id: UUID?, email: String) async throws -> SignInAttempt? {
        if let id, signInAttempt?.id == id {
            throw MobileAccountError.resultUncertain
        }
        // A new first factor must never reconcile against the previous account or challenge.
        let replaceStore = signInAttempt != nil || (id != nil && !signedOutStoreIsFresh)
        let loginGeneration = beginAccountTransition(clearSelection: true)
        if replaceStore {
            try await replaceWithFreshSignedOutStore(generation: loginGeneration)
        }
        guard let id else { return nil }
        let attempt = SignInAttempt(
            id: id, generation: loginGeneration, store: websiteDataStore.identifier,
            email: email, isSecondFactor: false
        )
        signInAttempt = attempt
        signedOutStoreIsFresh = false
        return attempt
    }

    private func handleFirstFactorFailure(
        _ error: Error, attempt: SignInAttempt?, generation: Int
    ) async throws {
        try requireCurrentGeneration(generation)
        if let attempt, markUncertain(error, attempt: attempt) {
            throw MobileAccountError.resultUncertain
        }
        try await replaceWithFreshSignedOutStore(generation: generation)
    }

    private func markUncertain(_ error: Error, attempt: SignInAttempt) -> Bool {
        guard let error = error as? MobileAccountError else { return false }
        if let evidence = error.signInEvidence {
            attempt.evidence = evidence
        }
        guard error.code == MobileAccountError.network.code
                || (error.code == MobileAccountError.signedOut.code && error.signInEvidence?.accepted == true)
        else { return false }
        attempt.needsReconciliation = true
        return true
    }

    func resumeSignIn(id: UUID, email: String?) async throws -> MobilePasswordSignInResult {
        try await runExclusive {
            guard let attempt = self.signInAttempt, attempt.id == id else {
                throw MobileAccountError.staleSession
            }
            try self.requireCurrentAttempt(attempt)
            guard Self.sameEmail(email?.trimmingCharacters(in: .whitespacesAndNewlines), attempt.formEmail) else {
                throw MobileAccountError.resumeAccountMismatch
            }
            let discovery: MobileSessionDiscovery?
            do {
                discovery = try await self.requireTransport().fetchSession()
            } catch {
                try self.requireCurrentAttempt(attempt)
                attempt.needsReconciliation = true
                throw MobileAccountError.resultUncertain
            }
            try self.requireCurrentAttempt(attempt)
            guard let discovery else {
                return try await self.endResumedSignIn(attempt)
            }
            if case .secondFactorRequired(let requirement) = discovery,
               requirement.email == nil, !attempt.isSecondFactor, attempt.evidence?.accepted != true {
                return try await self.endResumedSignIn(attempt)
            }
            try self.requireMatchingDiscovery(discovery, attempt: attempt)
            do {
                try await self.guardSignIn(discovery, generation: attempt.generation)
            } catch {
                try self.requireCurrentAttempt(attempt)
                attempt.needsReconciliation = true
                throw MobileAccountError.resultUncertain
            }
            let state = try await self.adoptSignInDiscovery(
                discovery, email: attempt.email, accountCreated: attempt.evidence?.accountCreated == true,
                generation: attempt.generation, isSecondFactor: attempt.isSecondFactor
            )
            attempt.needsReconciliation = false
            return MobilePasswordSignInResult(state: state, weakPasswordReasons: attempt.evidence?.weakPasswordReasons)
        }
    }

    private func requireCurrentAttempt(_ attempt: SignInAttempt) throws {
        guard signInAttempt === attempt, generation == attempt.generation,
              websiteDataStore.identifier == attempt.store else {
            throw MobileAccountError.staleSession
        }
    }

    private func endResumedSignIn(_ attempt: SignInAttempt) async throws -> MobilePasswordSignInResult {
        let state: MobileSessionState
        if attempt.isSecondFactor || snapshot != nil {
            state = try await expireSignIn(generation: attempt.generation)
        } else {
            try await replaceWithFreshSignedOutStore(generation: attempt.generation)
            state = .signedOut
        }
        return MobilePasswordSignInResult(state: state, weakPasswordReasons: nil)
    }

    private func requireMatchingDiscovery(_ discovery: MobileSessionDiscovery, attempt: SignInAttempt?) throws {
        guard let attempt else { return }
        // A second factor may start from an email-less challenge already read in this store.
        // The challenge and proof stay on this generation, and the first named result binds it.
        let discoveredEmail: String?
        switch discovery {
        case .signedIn(let fresh):
            if let accountID = attempt.accountID, accountID != fresh.account.id {
                throw MobileAccountError.resumeAccountMismatch
            }
            discoveredEmail = fresh.account.email
        case .secondFactorRequired(let requirement):
            discoveredEmail = requirement.email
        }
        if let discoveredEmail {
            if let email = attempt.email, !Self.sameEmail(discoveredEmail, email) {
                throw MobileAccountError.resumeAccountMismatch
            }
            attempt.email = discoveredEmail
        }
        if case .signedIn(let fresh) = discovery {
            attempt.accountID = fresh.account.id
        }
    }

    private static func sameEmail(_ left: String?, _ right: String?) -> Bool {
        guard let left, let right else { return left == nil && right == nil }
        return left.caseInsensitiveCompare(right) == .orderedSame
    }

    private func adoptSignInDiscovery(
        _ discovery: MobileSessionDiscovery, email: String?, accountCreated: Bool,
        generation: Int, isSecondFactor: Bool
    ) async throws -> MobileSessionState {
        try await settleKeptPush(for: discovery, generation: generation)
        if !isSecondFactor, snapshot == nil { clearStoredSelection() }
        if let email { secondFactorEmail = email }
        signedOutStoreIsFresh = false
        if accountCreated, case .signedIn = discovery {
            accountCreatedGeneration = generation
        } else {
            accountCreatedGeneration = nil
        }
        return try state(for: discovery)
    }

    func refresh() async throws -> MobileSessionState {
        if let attempt = signInAttempt, snapshot == nil {
            return try await resumeSignIn(id: attempt.id, email: attempt.formEmail).state
        }
        let keepsRuntime = snapshot != nil
        return try await runExclusive(keepingSelection: keepsRuntime) {
            // Refresh is also called by native runtime consumers after the
            // account page has closed. The operation owns this temporary
            // transport; opening a page is not required to fetch the session.
            self.ensureTransport()
            let previousAccountID = self.snapshot?.account.id
            // A cold start that opened before checking: an owed factor keeps
            // the selection, as a cold start that checked first does.
            let wasUnconfirmed = self.snapshotIsUnconfirmed
            let requestGeneration = self.generation
            let discovery = try await self.requireTransport().fetchSession()
            try self.requireCurrentGeneration(requestGeneration)
            guard let discovery else {
                self.healthAuthorizationAvailable = false
                self.onHealthAccountEvent(.signedOut(explicit: false))
                try await self.preparePushLogout(
                    publishing: .signedOut, generation: requestGeneration,
                    reason: .sessionExpired
                )
                let transitionGeneration = self.beginAccountTransition(clearSelection: true)
                try await self.replaceWithFreshSignedOutStore(generation: transitionGeneration)
                return .signedOut
            }
            switch discovery {
            case .signedIn(let fresh):
                if
                    let previousAccountID,
                    previousAccountID != fresh.account.id
                {
                    self.onHealthAccountEvent(.signedOut(explicit: false))
                    let transitionGeneration = self.beginAccountTransition(
                        clearSelection: true
                    )
                    try self.detachScheduleOwner(
                        unlessAuthenticatedAccount: fresh.account.id
                    )
                    try await self.preparePushLogout(
                        publishing: .signedOut,
                        generation: transitionGeneration,
                        reason: .accountChanged
                    )
                    try await self.replaceWithFreshSignedOutStore(
                        generation: transitionGeneration
                    )
                    return .signedOut
                }
                try await self.settleKeptPush(
                    for: discovery, generation: requestGeneration
                )
                // The account stays. Only instances that left the account's
                // list lose this device's notifications (reconciled once this
                // operation has ended); the runtime goes only when its own
                // instance is gone from the list at its address.
                if self.selectionMissing(from: fresh) != nil {
                    self.beginRuntimeInvalidation(with: fresh)
                }
                self.signedOutStoreIsFresh = false
                self.pushAccountID = fresh.account.id
                self.scheduleInstancePushReconcile(for: fresh)
                let nextState = self.state(for: fresh)
                // avibe.bot answered for this account.
                self.sessionWasConfirmed()
                self.healthAuthorizationAvailable = true
                self.onHealthAccountEvent(.authenticated(accountID: fresh.account.id, instanceIDs: fresh.instances.map(\.id)))
                return nextState
            case .secondFactorRequired:
                // Owing the second factor neither ends the session nor names
                // another account: push stays bound. Whichever account the
                // factor then lets in is settled against `pushAccountID`.
                self.healthAuthorizationAvailable = false
                self.onHealthAccountEvent(.authorizationUnavailable)
                if previousAccountID != nil {
                    // A live account lost its authorization. A cold launch
                    // that already owes a second factor has no runtime to
                    // revoke: keep its saved selection until the verified
                    // account can decide whether it still belongs to it.
                    self.beginAccountTransition(clearSelection: !wasUnconfirmed)
                }
                self.signedOutStoreIsFresh = false
                return try self.state(for: discovery)
            }
        }
    }

    /// Passes an authenticator or recovery code for the signed-in session that
    /// owes the second factor. A rejected code keeps the store: it is the same
    /// first-factor session either way.
    func verifySecondFactor(
        method: MobileSecondFactorCodeMethod,
        code: String,
        attemptID: UUID? = nil,
        email: String? = nil
    ) async throws -> MobileSessionState {
        let normalized = code.trimmingCharacters(in: .whitespacesAndNewlines)
        switch method {
        case .totp:
            guard normalized.range(of: #"^\d{6}$"#, options: .regularExpression) != nil else {
                throw MobileAccountError.invalidRequest
            }
        case .recovery:
            guard !normalized.isEmpty, normalized.count <= 32 else {
                throw MobileAccountError.secondFactorInvalid
            }
        }
        return try await runExclusive {
            let requestGeneration = self.generation
            var attempt: SignInAttempt?
            if let id = attemptID {
                if self.signInAttempt?.id == id { throw MobileAccountError.resultUncertain }
                if self.signInAttempt?.needsReconciliation == true { throw MobileAccountError.resultUncertain }
                guard let requirement = self.secondFactorRequirement, requirement.gate == .challenge else {
                    throw MobileAccountError.secondFactorInvalid
                }
                guard Self.sameEmail(requirement.email, email?.trimmingCharacters(in: .whitespacesAndNewlines)) else {
                    throw MobileAccountError.resumeAccountMismatch
                }
                attempt = SignInAttempt(
                    id: id, generation: requestGeneration, store: self.websiteDataStore.identifier,
                    email: requirement.email, isSecondFactor: true
                )
                attempt?.accountID = self.signInAttempt?.accountID
                self.signInAttempt = attempt
            }
            return try await self.completeSecondFactor(generation: requestGeneration, attempt: attempt) {
                try await self.requireTransport().verifySecondFactor(.code(method, normalized))
            }
        }
    }

    /// Passkey sign-in with no email first (avibe.bot's primary passkey). A login transition like
    /// the email code: a new generation, the selection cleared, and one fresh signed-out store
    /// kept through options, the system sheet, verify and the session read, so the binding cookie
    /// and the new session stay together. Any attempt that does not sign in rotates the store.
    /// Not the second-factor passkey (`verifyPasskey`), which needs a first factor already.
    func signInWithPasskey(
        presentationAnchor: ASPresentationAnchor
    ) async throws -> MobileSessionState {
        try await runExclusive {
            // avibe.bot already accepted this store's passkey sign-in and only its session read
            // failed: read it again in the same store, with no second sheet and no second verify.
            if let verified = self.verifiedPasskeyGeneration, verified == self.generation {
                do {
                    return try await self.readVerifiedPasskeySession(generation: verified)
                } catch {
                    if self.generation == verified, self.verifiedPasskeyGeneration != verified {
                        try await self.replaceWithFreshSignedOutStore(generation: verified)
                    }
                    throw error
                }
            }
            let loginGeneration = self.beginAccountTransition(clearSelection: true)
            do {
                if !self.signedOutStoreIsFresh {
                    try await self.replaceWithFreshSignedOutStore(generation: loginGeneration)
                }
                try self.requireCurrentGeneration(loginGeneration)
                let start = try await self.requireTransport().primaryPasskeyStart()
                try self.requireCurrentGeneration(loginGeneration)
                // The store holds the binding cookie from here: any ending below retires it.
                self.signedOutStoreIsFresh = false
                let assertion: MobilePasskeyAssertion
                do {
                    assertion = try await self.passkeyAuthenticator.assert(
                        start.request,
                        presentationAnchor: presentationAnchor
                    )
                } catch {
                    if self.generation == loginGeneration, let transport = try? self.requireTransport() {
                        await transport.primaryPasskeyCancel(flow: start.flow)
                    }
                    throw error
                }
                try self.requireCurrentGeneration(loginGeneration)
                try await self.requireTransport().primaryPasskeyVerify(
                    flow: start.flow,
                    response: assertion.authenticationResponseJSON
                )
                try self.requireCurrentGeneration(loginGeneration)
                // The store now holds the session avibe.bot issued (backend §6: never discard it
                // before it is read). A passing failure to read it keeps the store.
                self.verifiedPasskeyGeneration = loginGeneration
                return try await self.readVerifiedPasskeySession(generation: loginGeneration)
            } catch {
                if self.generation == loginGeneration, self.verifiedPasskeyGeneration != loginGeneration {
                    try await self.replaceWithFreshSignedOutStore(generation: loginGeneration)
                }
                throw error
            }
        }
    }

    /// Reads the session an accepted passkey sign-in left in this generation's store: one read,
    /// and one more after a passing failure, each with the session read's own deadline. Nothing
    /// is published until a read answers. `401` means the session did not hold: the store is
    /// no longer kept (the caller retires it). Any other failure keeps it for the next try.
    private func readVerifiedPasskeySession(generation: Int) async throws -> MobileSessionState {
        var failure = MobileAccountError.network
        for _ in 0..<2 {
            let discovery: MobileSessionDiscovery?
            do {
                discovery = try await self.requireTransport().fetchSession()
            } catch let error as MobileAccountError {
                try self.requireCurrentGeneration(generation)
                failure = error
                continue
            }
            try self.requireCurrentGeneration(generation)
            self.verifiedPasskeyGeneration = nil
            guard let discovery else {
                throw MobileAccountError.invalidOrExpired
            }
            // The assertion is single-use and no token reaches the App: no repeat. A failure is no
            // longer a verified passkey sign-in, so the caller retires the store.
            try await self.guardSignIn(discovery, generation: generation)
            self.clearStoredSelection()
            self.secondFactorEmail = nil
            return try self.state(for: discovery)
        }
        throw failure
    }

    /// Confirms with one of the account's passkeys: options from avibe.bot,
    /// the system passkey sheet, then the assertion back to avibe.bot. Neither
    /// side of the exchange reaches the bundled page.
    func verifyPasskey(
        presentationAnchor: ASPresentationAnchor
    ) async throws -> MobileSessionState {
        try await runExclusive {
            let requestGeneration = self.generation
            if self.signInAttempt?.needsReconciliation == true {
                throw MobileAccountError.resultUncertain
            }
            self.signInAttempt = nil
            return try await self.completeSecondFactor(
                generation: requestGeneration
            ) {
                let challenge = try await self.requireTransport().passkeyChallenge()
                try self.requireCurrentGeneration(requestGeneration)
                let assertion = try await self.passkeyAuthenticator.assert(
                    challenge.request,
                    presentationAnchor: presentationAnchor
                )
                try self.requireCurrentGeneration(requestGeneration)
                return try await self.requireTransport().verifySecondFactor(
                    .passkey(
                        token: challenge.token,
                        response: assertion.authenticationResponseJSON
                    )
                )
            }
        }
    }

    /// The instance list's open (`session.selectInstance`). When the account
    /// is held only by operations that keep the selection (push-management
    /// requests the App makes on its own, as on a return to the foreground,
    /// or a refresh of the signed-in account), it first waits for them, up
    /// to `bound` in all, then selects once. Any other operation, a reset or
    /// a sign-out still answers `busy` at once. An open that waited is
    /// dropped as `busy` if its page closed, another page opened, or the
    /// account or selection changed meanwhile. `selectInstance` itself and
    /// transport ownership are unchanged.
    func selectInstanceAfterSelectionKeepingOperation(
        id: String,
        waitingAtMost bound: Duration = .seconds(10)
    ) async throws -> MobileInstance {
        guard isHeldBySelectionKeepingOperation else {
            return try selectInstance(id: id)
        }
        let lease = accountSurfaceLeaseID
        let requestGeneration = generation
        let selection = storedSelection()
        await waitForSelectionKeepingOperations(atMost: bound)
        guard
            accountSurfaceLeaseID == lease,
            generation == requestGeneration,
            storedSelection() == selection
        else {
            throw MobileAccountError.busy
        }
        return try selectInstance(id: id)
    }

    /// Waits while only operations that keep the selection hold the
    /// account, up to `bound` in all; returns at once when nothing, or
    /// anything else, holds it.
    func waitForSelectionKeepingOperations(
        atMost bound: Duration = .seconds(10)
    ) async {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: bound)
        // Recovery can run such operations back to back, the next one
        // starting before this wait resumes.
        while isHeldBySelectionKeepingOperation, clock.now < deadline {
            await selectionKeepingOperationFinished(
                atMost: clock.now.duration(to: deadline)
            )
        }
    }

    /// The account is held only by an operation that keeps the selection: a
    /// push-management request the App makes on its own, or a refresh of
    /// the signed-in account.
    var isHeldBySelectionKeepingOperation: Bool {
        if case .operation(let token) = phase {
            return token == selectionKeepingOperation
        }
        return false
    }

    private func selectionKeepingOperationFinished(
        atMost bound: Duration
    ) async {
        let waiter = UUID()
        let timeout = Task { @MainActor [weak self] in
            try? await Task.sleep(for: bound)
            self?.selectionKeepingOperationWaiters
                .removeValue(forKey: waiter)?
                .resume()
        }
        await withCheckedContinuation { continuation in
            if isHeldBySelectionKeepingOperation {
                selectionKeepingOperationWaiters[waiter] = continuation
            } else {
                continuation.resume()
            }
        }
        timeout.cancel()
    }

    func selectInstance(id: String) throws -> MobileInstance {
        guard phase == .ready, openAccountWebPage == nil else {
            throw MobileAccountError.busy
        }
        guard
            let snapshot,
            let instance = snapshot.instances.first(where: { $0.id == id })
        else {
            throw MobileAccountError(
                code: "unauthorized_instance",
                message: "The selected instance is not in the authorized account list."
            )
        }
        guard instance.available else {
            throw MobileAccountError(
                code: "instance_offline",
                message: "The selected instance is currently unavailable."
            )
        }
        guard WebOrigin(url: instance.url) != nil else {
            throw MobileAccountError(
                code: "invalid_instance",
                message: "The selected instance does not have a valid HTTPS URL."
            )
        }
        storeSelection(
            StoredMobileSelection(
                accountID: snapshot.account.id,
                instanceID: instance.id,
                url: instance.url
            )
        )
        recordInstanceUse(accountID: snapshot.account.id, instanceID: instance.id)
        #if DEBUG
        cookieProbeAtTap()
        #endif
        deactivateAccountSurface()
        onOpenRuntime(
            MobileRuntimeContext(
                account: snapshot.account,
                instance: instance,
                generation: generation,
                websiteDataStoreIdentifier: websiteDataStore.identifier
            )
        )
        return instance
    }

    func logout() async throws -> MobileSessionState {
        // Reserve invalidation and phase authority BEFORE any await. An older
        // fetch cannot advance generation and strand this logout in cleanup.
        let borrowsCleanup: Bool
        // Only the account's own push cleanup can stand in for this one;
        // one instance's revoke cannot.
        if case .pushLogout = phase, accountPushCleanup == phase {
            borrowsCleanup = true
        } else {
            borrowsCleanup = false
        }
        // Capture in-process confirmed origins before resetting so explicit
        // sign-out can withdraw device links from their confirmed listed
        // origins without ever sending a credential for an unconfirmed snapshot.
        let confirmedBeforeLogout: (accountID: String, origins: [String: String])? = {
            guard healthAuthorizationAvailable, authoritativeTransition == nil, !snapshotIsUnconfirmed, let snapshot else {
                return nil
            }
            var origins: [String: String] = [:]
            for instance in snapshot.instances {
                if let origin = WebOrigin(url: instance.url, requiresHTTPS: false) {
                    origins[instance.id] = origin.serialized
                }
            }
            return (snapshot.account.id, origins)
        }()
        let resetToken = try beginReset()
        logoutConfirmedOrigins = confirmedBeforeLogout
        healthAuthorizationAvailable = false
        onHealthAccountEvent(.signedOut(explicit: true))
        defer {
            logoutConfirmedOrigins = nil
            finishReset(resetToken)
        }
        // Notify before the first await so the schedule slot loses authority
        // immediately. Its store retains pending durable revocation; a local
        // write failure must not keep the account snapshot authorized.
        _ = onDetachActiveOwner()
        let resetGeneration = generation
        try await preparePushLogout(
            publishing: .signedOut, generation: resetGeneration,
            reason: .signedOut,
            borrowingCleanup: borrowsCleanup
        )
        invalidateAccount(clearSelection: true, prepareRuntime: false)
        secondFactorEmail = nil
        pushAccountID = nil

        if let oldTransport = transport {
            await oldTransport.cancelAll()
            try requireCurrentGeneration(resetGeneration)
            try? await oldTransport.logout()
            try requireCurrentGeneration(resetGeneration)
        }
        releaseTransportPreservingSurfaceLease()

        try await rotateWebsiteDataStore(generation: resetGeneration)
        signedOutStoreIsFresh = true
        ensureTransport()
        return .signedOut
    }

    /// A push-management request holds the account as an operation that
    /// keeps the selection, except in two cases where it holds nothing: in a
    /// push logout, which already holds it, and signed out with nothing
    /// running, when only revokes a sign-out left owed are sent (with the
    /// installation's credential) and a sign-in started meanwhile must not be
    /// refused as busy. A sign-in that replaces the store ends such a
    /// request; the revoke stays owed.
    func pushManagementRequest(
        _ request: PushManagementRequest
    ) async throws -> PushManagementResponse {
        if case .pushLogout = phase {
            return try await pushManagementRequestHoldingNothing(request)
        }
        if snapshot == nil, phase == .ready {
            return try await pushManagementRequestHoldingNothing(request)
        }
        return try await runExclusive(keepingSelection: true) {
            let requestGeneration = self.generation
            self.ensureTransport()
            let response = try await self.requireTransport().pushManagementRequest(
                request
            )
            try self.requireCurrentGeneration(requestGeneration)
            return response
        }
    }

    private func pushManagementRequestHoldingNothing(
        _ request: PushManagementRequest
    ) async throws -> PushManagementResponse {
        let requestGeneration = generation
        let operationToken = transportOperationToken ?? UUID()
        let ownsTransport = transportOperationToken == nil
        ensureTransport()
        if ownsTransport {
            transportOperationToken = operationToken
        }
        defer {
            if ownsTransport {
                finishTransportOperation(operationToken)
            }
        }
        let response = try await requireTransport().pushManagementRequest(
            request
        )
        try requireCurrentGeneration(requestGeneration)
        return response
    }

    private func completeSecondFactor(
        generation requestGeneration: Int,
        attempt: SignInAttempt? = nil,
        _ operation: () async throws -> MobileSessionDiscovery
    ) async throws -> MobileSessionState {
        do {
            let discovery = try await operation()
            try requireCurrentGeneration(requestGeneration)
            try requireMatchingDiscovery(discovery, attempt: attempt)
            try await guardSignIn(discovery, generation: requestGeneration)
            return try await adoptSignInDiscovery(
                discovery, email: attempt?.email, accountCreated: false, generation: requestGeneration, isSecondFactor: true
            )
        } catch {
            try requireCurrentGeneration(requestGeneration)
            if let attempt {
                if markUncertain(error, attempt: attempt) || error as? MobileAccountError == .resumeAccountMismatch {
                    attempt.needsReconciliation = true
                    throw MobileAccountError.resultUncertain
                }
                signInAttempt = nil
            }
            if (error as? MobileAccountError)?.code == MobileAccountError.signedOut.code {
                return try await expireSignIn(generation: requestGeneration)
            }
            throw error
        }
    }

    private func expireSignIn(generation requestGeneration: Int) async throws -> MobileSessionState {
        healthAuthorizationAvailable = false
        onHealthAccountEvent(.signedOut(explicit: false))
        try await preparePushLogout(
            publishing: .signedOut, generation: requestGeneration, reason: .sessionExpired
        )
        let transitionGeneration = beginAccountTransition(clearSelection: true)
        try await replaceWithFreshSignedOutStore(generation: transitionGeneration)
        return .signedOut
    }

    private func detachScheduleOwner(
        unlessAuthenticatedAccount accountID: String? = nil
    ) throws {
        let detached = if let accountID {
            onDetachActiveOwnerForAuthenticatedAccount(accountID)
        } else {
            onDetachActiveOwner()
        }
        guard detached else {
            throw MobileAccountError(
                code: "local_state_unavailable",
                message: "Avibe can't read its saved alarm and reminder records on this iPhone. Update Avibe, then try again."
            )
        }
    }

    private func preparePushLogout(
        publishing state: MobileSessionState,
        generation requestGeneration: Int,
        reason: PushRevokeReason,
        borrowingCleanup: Bool = false
    ) async throws {
        try requireCurrentGeneration(requestGeneration)
        let publicationID = UUID()
        authoritativeTransition = (publicationID, state)
        defer {
            if authoritativeTransition?.id == publicationID {
                authoritativeTransition = nil
            }
        }
        if !borrowingCleanup {
            await preparePushLogout(reason: reason)
        }
        // Push cleanup can be superseded by logout and even a new login.
        // Transport ownership alone does not authorize the old state write.
        try requireCurrentGeneration(requestGeneration)
    }

    private func preparePushLogout(reason: PushRevokeReason) async {
        await runPushCleanup {
            // Committed from here: the push coordinator keeps its own pending
            // revoke. Clearing first means a cleanup that finishes after a
            // newer sign-in cannot erase that account's record.
            self.pushAccountID = nil
            let cleanup = self.phase
            self.accountPushCleanup = cleanup
            defer {
                if self.accountPushCleanup == cleanup {
                    self.accountPushCleanup = nil
                }
            }
            await self.onPreparePushLogout(reason)
        }
    }

    /// Runs push work that must reach avibe.bot while this operation holds
    /// the account (`pushManagementRequest` passes during `.pushLogout`).
    private func runPushCleanup(_ body: () async -> Void) async {
        let resumePhase = phase
        let cleanupPhase: Phase
        switch resumePhase {
        case .operation(let owner):
            cleanupPhase = .pushLogout(owner, resetting: false)
        case .resetting(let owner):
            cleanupPhase = .pushLogout(owner, resetting: true)
        case .ready, .pushLogout:
            return
        }
        phase = cleanupPhase
        defer {
            // Always release a phase we still own, even when the caller's
            // generation became stale. Never restore somebody else's phase.
            if phase == cleanupPhase {
                phase = resumePhase
            }
        }
        await body()
    }

    /// The `.pushLogout` phase of the account push cleanup running now. A
    /// sign-out borrows only that phase, never an instance revoke's, even
    /// while an older, superseded cleanup is still finishing.
    private var accountPushCleanup: Phase?

    /// The account this device's push may still be bound to ("" once its
    /// cleanup has run; `init` records it on a first launch of this build).
    private var pushAccountID: String? {
        get {
            let recorded = defaults.string(forKey: Self.pushAccountKey) ?? ""
            return recorded.isEmpty ? nil : recorded
        }
        set { defaults.set(newValue ?? "", forKey: Self.pushAccountKey) }
    }

    /// Push is revoked on two definite answers only: the session ended, or
    /// another account. A session that owes its second factor keeps it, and
    /// so does any check that failed. Once a session names its account
    /// again, a different one than `pushAccountID` first gets the sign-out
    /// push cleanup, before it is published; the same one keeps its push.
    private func settleKeptPush(
        for discovery: MobileSessionDiscovery,
        generation requestGeneration: Int
    ) async throws {
        guard
            let known = pushAccountID,
            case .signedIn(let fresh) = discovery,
            fresh.account.id != known
        else {
            return
        }
        try await preparePushLogout(
            publishing: .signedIn(
                snapshot: orderedByUse(fresh, current: nil),
                selectedInstanceID: nil
            ),
            generation: requestGeneration,
            reason: .accountChanged
        )
    }

    private func differentAuthenticatedAccountID(
        _ discovery: MobileSessionDiscovery
    ) -> String? {
        guard
            case .signedIn(let fresh) = discovery,
            let selection = storedSelection(),
            selection.accountID != fresh.account.id
        else {
            return nil
        }
        return fresh.account.id
    }

    private func beginRuntimeInvalidation(
        with snapshot: MobileSessionSnapshot
    ) {
        generation += 1
        // A sign-in window or sheet still open belongs to the generation that just ended.
        webAuthenticator.cancel()
        appleAuthorizer.cancel()
        authoritativeTransition = nil
        clearStoredSelection()
        self.snapshot = snapshot
        pendingStoreReleaseBarriers.append(
            contentsOf: onPrepareAccountTransition()
        )
        ensureTransport()
    }

    /// Once the current operation has ended, revokes this device's
    /// registrations for the account's instance origins it no longer lists,
    /// as ordinary push requests that keep the selection. The push side
    /// works from its own records and stages each revoke durably, so a pass
    /// that cannot run is repeated by the next one. Only while this account
    /// is still the one signed in.
    private func scheduleInstancePushReconcile(for fresh: MobileSessionSnapshot) {
        let accountID = fresh.account.id
        let live = Set(fresh.instances.compactMap { WebOrigin(url: $0.url)?.serialized })
        Task { @MainActor [weak self] in
            guard
                let self,
                self.currentAccount?.id == accountID,
                self.pushAccountID == accountID
            else {
                return
            }
            await self.onReconcileInstancePush(live, accountID)
        }
    }

    /// The stored selection when the refreshed list no longer has it at the
    /// same address (same account as before).
    private func selectionMissing(
        from fresh: MobileSessionSnapshot
    ) -> StoredMobileSelection? {
        guard
            let previous = snapshot,
            previous.account.id == fresh.account.id,
            let selection = storedSelection(),
            selection.accountID == fresh.account.id,
            !fresh.instances.contains(where: {
                $0.id == selection.instanceID && $0.url == selection.url
            })
        else {
            return nil
        }
        return selection
    }

    private func state(
        for discovery: MobileSessionDiscovery
    ) throws -> MobileSessionState {
        switch discovery {
        case .signedIn(let fresh):
            guard onAuthenticatedAccount(fresh.account.id) else {
                throw MobileAccountError(
                    code: "local_state_unavailable",
                    message: "Avibe can't read its saved alarm and reminder records on this iPhone. Update Avibe, then try again."
                )
            }
            let nextState = state(for: fresh)
            sessionWasConfirmed()
            pushAccountID = fresh.account.id
            scheduleInstancePushReconcile(for: fresh)
            healthAuthorizationAvailable = true
            onHealthAccountEvent(.authenticated(accountID: fresh.account.id, instanceIDs: fresh.instances.map(\.id)))
            return nextState
        case .secondFactorRequired(let requirement):
            healthAuthorizationAvailable = false
            onHealthAccountEvent(.authorizationUnavailable)
            snapshot = nil
            let boundRequirement = requirement.withEmail(fallback: secondFactorEmail)
            secondFactorRequirement = boundRequirement
            return .twoFactorRequired(boundRequirement)
        }
    }

    private func state(for snapshot: MobileSessionSnapshot) -> MobileSessionState {
        secondFactorEmail = nil
        secondFactorRequirement = nil
        guard
            let selection = storedSelection(),
            selection.accountID == snapshot.account.id,
            let selected = snapshot.instances.first(where: {
                $0.id == selection.instanceID && $0.url == selection.url
            })
        else {
            clearStoredSelection()
            let ordered = orderedByUse(snapshot, current: nil)
            self.snapshot = ordered
            return .signedIn(snapshot: ordered, selectedInstanceID: nil)
        }
        let ordered = orderedByUse(snapshot, current: selected.id)
        self.snapshot = ordered
        return .signedIn(snapshot: ordered, selectedInstanceID: selected.id)
    }

    /// The account's instances as the instance list shows them: the current
    /// one first, then the ones opened on this device, most recent first,
    /// then the rest in the order avibe.bot sent them (pinned, then newest).
    private func orderedByUse(
        _ snapshot: MobileSessionSnapshot,
        current: String?
    ) -> MobileSessionSnapshot {
        let uses = instanceUses(accountID: snapshot.account.id)
        let serverOrder = Dictionary(
            uniqueKeysWithValues: snapshot.instances.enumerated().map {
                ($0.element.id, $0.offset)
            }
        )
        let instances = snapshot.instances.sorted { left, right in
            if (left.id == current) != (right.id == current) {
                return left.id == current
            }
            let leftUse = uses[left.id]
            let rightUse = uses[right.id]
            switch (leftUse, rightUse) {
            case let (leftUse?, rightUse?) where leftUse != rightUse:
                return leftUse > rightUse
            case (_?, nil):
                return true
            case (nil, _?):
                return false
            default:
                return serverOrder[left.id, default: 0] < serverOrder[right.id, default: 0]
            }
        }
        return MobileSessionSnapshot(account: snapshot.account, instances: instances)
    }

    private func instanceUses(accountID: String) -> [String: Double] {
        let all = defaults.dictionary(forKey: Self.instanceUseKey) as? [String: [String: Double]]
        return all?[accountID] ?? [:]
    }

    private func recordInstanceUse(accountID: String, instanceID: String) {
        var all = defaults.dictionary(forKey: Self.instanceUseKey) as? [String: [String: Double]] ?? [:]
        all[accountID, default: [:]][instanceID] = Date().timeIntervalSince1970
        defaults.set(all, forKey: Self.instanceUseKey)
    }

    /// Whether this device has an instance selected from before: a cold
    /// start will try to open it, so its skeleton may show meanwhile.
    var hasStoredSelection: Bool {
        storedSelection() != nil
    }

    /// A cold start's first step: the last session avibe.bot confirmed, for
    /// the account the stored selection belongs to, so the App can open that
    /// instance at once. The session is then checked with `refresh()`, whose
    /// answer decides as for any refresh. Nil when there is nothing to open
    /// first (no selection, another account's session, or a selected
    /// instance that cannot open), or once this process holds a session.
    /// `opensOffline` as in `restorableRuntime(from:opensOffline:)`.
    func restoreLastGoodSession(
        opensOffline: (MobileRuntimeContext) -> Bool = { _ in false }
    ) -> MobileSessionState? {
        guard
            phase == .ready,
            snapshot == nil,
            authoritativeTransition == nil,
            // Past the confirmation's lifetime the stored session opens
            // nothing: this launch asks avibe.bot first.
            sessionConfirmationIsCurrent,
            let selection = storedSelection(),
            let data = defaults.data(forKey: Self.lastGoodSessionKey),
            let stored = try? JSONDecoder().decode(MobileSessionSnapshot.self, from: data),
            stored.account.id == selection.accountID,
            stored.instances.contains(where: {
                $0.id == selection.instanceID && $0.url == selection.url
            })
        else {
            return nil
        }
        // The account's local records must be readable, as a check-first
        // launch requires before it opens (otherwise that launch's check
        // reports it).
        guard onAuthenticatedAccount(stored.account.id) else {
            return nil
        }
        restoringLastGoodSession = true
        defer { restoringLastGoodSession = false }
        snapshot = stored
        let restored = state(for: stored)
        // Only a selection that opens is worth opening first; otherwise this
        // launch checks the session before anything, as without one.
        guard restorableRuntime(from: restored, opensOffline: opensOffline) != nil else {
            snapshot = nil
            return nil
        }
        snapshotIsUnconfirmed = true
        signedOutStoreIsFresh = false
        return restored
    }

    private func persistLastGoodSession() {
        // Only what opening needs: no other person's email (a shared
        // instance's owner).
        guard
            let snapshot,
            let data = try? JSONEncoder().encode(MobileSessionSnapshot(
                account: snapshot.account,
                instances: snapshot.instances.map {
                    MobileInstance(
                        id: $0.id, name: $0.name, host: $0.host, url: $0.url,
                        relationship: $0.relationship, ownerEmail: nil,
                        available: $0.available, version: $0.version
                    )
                }
            ))
        else {
            defaults.removeObject(forKey: Self.lastGoodSessionKey)
            defaults.removeObject(forKey: MobileSessionConfirmation.key)
            return
        }
        defaults.set(data, forKey: Self.lastGoodSessionKey)
    }

    /// avibe.bot answered, signed in, for this account: the session is
    /// confirmed as of now. Nothing else dates it: not reading it back from
    /// the device, not a read that failed.
    private func sessionWasConfirmed() {
        snapshotIsUnconfirmed = false
        defaults.set(now().timeIntervalSince1970, forKey: MobileSessionConfirmation.key)
    }

    /// Whether avibe.bot confirmed the stored session within its lifetime
    /// (`MobileSessionConfirmation`).
    var sessionConfirmationIsCurrent: Bool {
        MobileSessionConfirmation.isCurrent(in: defaults, now: now())
    }

    /// Whether that confirmation is old enough to ask avibe.bot again.
    var sessionConfirmationIsDueForRenewal: Bool {
        MobileSessionConfirmation.isDueForRenewal(in: defaults, now: now())
    }

    /// The selected instance to open from `state`: listed available, or
    /// listed offline when `opensOffline` says the App can still show it
    /// (its last page, from the App's cache).
    func restorableRuntime(
        from state: MobileSessionState,
        opensOffline: (MobileRuntimeContext) -> Bool = { _ in false }
    ) -> MobileRuntimeContext? {
        guard
            phase == .ready,
            case .signedIn(let snapshot, let selectedInstanceID) = state,
            self.snapshot == snapshot,
            let selectedInstanceID,
            let selected = snapshot.instances.first(where: {
                $0.id == selectedInstanceID
                    && WebOrigin(url: $0.url) != nil
            })
        else {
            return nil
        }
        let runtime = MobileRuntimeContext(
            account: snapshot.account,
            instance: selected,
            generation: generation,
            websiteDataStoreIdentifier: websiteDataStore.identifier
        )
        guard isCurrentRuntime(runtime), selected.available || opensOffline(runtime) else {
            return nil
        }
        return runtime
    }

    func isCurrentRuntime(_ runtime: MobileRuntimeContext) -> Bool {
        phase == .ready && isSelectedRuntime(runtime)
    }

    /// Whether `runtime` is the current runtime, or the only thing running
    /// is an exclusive operation that keeps the selection: a
    /// push-management request, which the App makes on its own while it
    /// opens, or a refresh of the signed-in account. Any other operation, a
    /// reset, a sign-out, or an account change does not keep it, and neither
    /// does a changed generation, store, or stored selection. The open path
    /// asks this (the open, route preparation, the release of a held open,
    /// and the runtime WebView's registration), and so does the direct path
    /// (its preference, a plan at its commit, the page for its rendezvous
    /// request): a request of the App's own to the control plane does not
    /// hold back the way to the instance.
    func keepsSelectedRuntime(_ runtime: MobileRuntimeContext) -> Bool {
        keepsSelection && isSelectedRuntime(runtime)
    }

    /// Whether `runtime` is still this account's selected instance, whatever
    /// ordinary exclusive operation runs meanwhile (a push-management request
    /// keeps the account, the store, and the selection as they are). Once a
    /// sign-out or an account change has begun (push logout, a reset), it is
    /// not: the account is on its way out.
    func isSelectedRuntime(_ runtime: MobileRuntimeContext) -> Bool {
        switch phase {
        case .ready, .operation:
            break
        case .resetting, .pushLogout:
            return false
        }
        guard
            runtime.generation == generation,
            runtime.websiteDataStoreIdentifier == websiteDataStore.identifier,
            let snapshot,
            snapshot.instances.contains(where: {
                $0.id == runtime.instance.id && $0.url == runtime.instance.url
            }),
            let selection = storedSelection(),
            selection.accountID == snapshot.account.id,
            selection.instanceID == runtime.instance.id,
            selection.url == runtime.instance.url
        else {
            return false
        }
        return true
    }

    private func finishTransportOperation(_ token: UUID) {
        guard transportOperationToken == token else {
            return
        }
        transportOperationToken = nil
        if accountSurfaceLeaseID == nil {
            deactivateAccountSurface()
        }
    }

    private func runExclusive<T>(
        keepingSelection: Bool = false,
        _ operation: () async throws -> T
    ) async throws -> T {
        guard phase == .ready else {
            throw MobileAccountError.busy
        }
        let token = UUID()
        phase = .operation(token)
        if keepingSelection {
            selectionKeepingOperation = token
        }
        // Every exclusive operation may lazily acquire or replace transport.
        // Keep its ownership token even if there was no transport on entry.
        transportOperationToken = token
        defer {
            let keptSelection = selectionKeepingOperation == token
            if keptSelection {
                selectionKeepingOperation = nil
            }
            if transportOperationToken == token {
                finishTransportOperation(token)
            }
            let returnedToReady = phase == .operation(token)
            if returnedToReady {
                phase = .ready
            }
            if keptSelection {
                let waiters = selectionKeepingOperationWaiters.values
                selectionKeepingOperationWaiters = [:]
                for waiter in waiters {
                    waiter.resume()
                }
                if returnedToReady, phase == .ready {
                    onSelectionKeepingOperationEnded()
                }
            }
        }
        return try await operation()
    }

    /// Whether the signed-in session may be read now: no operation is
    /// running, or only one that keeps the account, its store and the
    /// selection (a push-management request, which the App makes on its own
    /// at launch and in the background). The account page opened over the
    /// runtime reads it, and must not fail on that request.
    private var keepsSelection: Bool {
        switch phase {
        case .ready:
            return true
        case .operation(let token):
            return token == selectionKeepingOperation
        case .resetting, .pushLogout:
            return false
        }
    }

    @discardableResult
    private func beginAccountTransition(
        clearSelection: Bool
    ) -> Int {
        generation += 1
        signInAttempt = nil
        secondFactorRequirement = nil
        verifiedPasskeyGeneration = nil
        // A sign-in window or sheet still open belongs to the generation that just ended.
        webAuthenticator.cancel()
        appleAuthorizer.cancel()
        authoritativeTransition = nil
        invalidateAccount(clearSelection: clearSelection)
        return generation
    }

    private func invalidateAccount(
        clearSelection: Bool,
        prepareRuntime: Bool = true
    ) {
        healthAuthorizationAvailable = false
        onHealthAccountEvent(.authorizationUnavailable)
        snapshot = nil
        if clearSelection {
            clearStoredSelection()
        }
        if prepareRuntime {
            pendingStoreReleaseBarriers.append(
                contentsOf: onPrepareAccountTransition()
            )
        }
        // An account page over a live runtime starts no transport; the
        // runtime is released by now, so the transition's requests can run.
        ensureTransport()
    }

    private func beginReset() throws -> UUID {
        switch phase {
        case .resetting, .pushLogout(_, resetting: true):
            // A duplicate never revokes the accepted reset's authority.
            throw MobileAccountError.busy
        default:
            break
        }
        let token = UUID()
        phase = .resetting(token)
        generation += 1
        signInAttempt = nil
        secondFactorRequirement = nil
        // A sign-in window or sheet still open belongs to the generation that just ended.
        webAuthenticator.cancel()
        appleAuthorizer.cancel()
        authoritativeTransition = nil
        pendingStoreReleaseBarriers.append(
            contentsOf: onPrepareAccountTransition()
        )
        // Reset is now the sole owner across cleanup and store replacement;
        // an old operation's defer cannot release its replacement transport.
        transportOperationToken = token
        return token
    }

    private func finishReset(_ token: UUID) {
        if phase == .resetting(token) {
            finishTransportOperation(token)
            phase = .ready
        }
    }

    private func requireCurrentGeneration(_ expected: Int) throws {
        guard generation == expected else {
            throw MobileAccountError.staleSession
        }
    }

    private func requireTransport() throws -> MobileAuthTransporting {
        // A transport bound to a store that is no longer current is never handed out.
        guard let transport, transport.storeIdentifier == websiteDataStore.identifier else {
            throw MobileAccountError(
                code: "inactive",
                message: "The account surface is not active."
            )
        }
        return transport
    }

    private func storedSelection() -> StoredMobileSelection? {
        guard let data = defaults.data(forKey: Self.selectionKey) else {
            return nil
        }
        return try? JSONDecoder().decode(StoredMobileSelection.self, from: data)
    }

    private func storeSelection(_ selection: StoredMobileSelection) {
        guard let data = try? JSONEncoder().encode(selection) else {
            return
        }
        defaults.set(data, forKey: Self.selectionKey)
    }

    private func clearStoredSelection() {
        defaults.removeObject(forKey: Self.selectionKey)
    }

    private func replaceWithFreshSignedOutStore(
        generation requestGeneration: Int
    ) async throws {
        try requireCurrentGeneration(requestGeneration)
        let publicationID = UUID()
        authoritativeTransition = (publicationID, .signedOut)
        defer {
            if authoritativeTransition?.id == publicationID {
                authoritativeTransition = nil
            }
        }
        releaseTransportPreservingSurfaceLease()
        signInAttempt = nil
        secondFactorRequirement = nil
        snapshot = nil
        secondFactorEmail = nil
        clearStoredSelection()
        try await rotateWebsiteDataStore(generation: requestGeneration)
        signedOutStoreIsFresh = true
        ensureTransport()
    }

    private var rotationBlocksTransport: Bool {
        pendingRotationGenerations.contains(generation)
    }

    /// The transport, once the current generation's rotation (if one is waiting) has switched the
    /// store and its caller has made the transport on the new store. `nil` when there is none.
    private func transportAfterPendingRotation() async -> MobileAuthTransporting? {
        while transport == nil, rotationBlocksTransport {
            await withCheckedContinuation { storeRotationWaiters.append($0) }
        }
        return transport
    }

    /// The sign-in guard, between the session read that answered a sign-in and its publication:
    /// a signed-in answer is published only when the account's current store holds avibe.bot's
    /// session (`SignInGuard.holdsSession`) and the transport is bound to that store. One read of
    /// the store's cookies, names and domains only; no wait beyond it. Otherwise it throws
    /// `network`, the ordinary sign-in failure, and the caller's failure path cleans the store as
    /// for any failed sign-in. Logs one `SignInGuard` line either way.
    private func guardSignIn(
        _ discovery: MobileSessionDiscovery,
        generation requestGeneration: Int
    ) async throws {
        guard case .signedIn = discovery else {
            return
        }
        let read = try await readSessionBack(generation: requestGeneration)
        SignInGuard.emit(verified: read.state == .held, repeated: false, took: read.took)
        guard read.state == .held else {
            throw MobileAccountError.network
        }
    }

    /// `guardSignIn` for a password sign-in, whose credential is still in the call: when the store
    /// was read and does not hold the session, the sign-in is made once more, on a transport bound
    /// to the current store, and read back again. Nothing new is kept for it. A read that did not
    /// answer, or a transport on another store, fails without a repeat; so does any failure of the
    /// repeat itself, as the ordinary `network` failure.
    private func guardPasswordSignIn(
        _ first: MobilePasswordSignInDiscovery,
        email: String,
        password: String,
        generation requestGeneration: Int
    ) async throws -> MobilePasswordSignInDiscovery {
        let read = try await readSessionBack(generation: requestGeneration)
        guard read.state == .absent else {
            SignInGuard.emit(verified: read.state == .held, repeated: false, took: read.took)
            guard read.state == .held else {
                throw MobileAccountError.network
            }
            return first
        }
        var took = read.took
        var verified = false
        defer { SignInGuard.emit(verified: verified, repeated: true, took: took) }
        ensureTransport()
        let again: MobilePasswordSignInDiscovery
        do {
            again = try await requireTransport().signInWithPassword(email: email, password: password)
        } catch {
            try requireCurrentGeneration(requestGeneration)
            throw MobileAccountError.network
        }
        try requireCurrentGeneration(requestGeneration)
        if case .signedIn = again.discovery {
            let second = try await readSessionBack(generation: requestGeneration)
            took += second.took
            verified = second.state == .held
        }
        guard verified else {
            throw MobileAccountError.network
        }
        return again
    }

    /// What the guard read back from the account's current store.
    private enum SessionReadBack {
        /// The store holds avibe.bot's session.
        case held
        /// The store answered, without the session.
        case absent
        /// No answer within the bound, or the transport is on another store (no read is made).
        case unknown
    }

    /// Reads the account's current store's cookies, names and domains only, and says whether it
    /// holds avibe.bot's session; with how long the read took.
    private func readSessionBack(
        generation requestGeneration: Int
    ) async throws -> (state: SessionReadBack, took: Duration) {
        let identifier = websiteDataStore.identifier
        guard let transport, transport.storeIdentifier == identifier else {
            return (.unknown, .zero)
        }
        let clock = ContinuousClock()
        let started = clock.now
        let cookies = await readStoreCookies(websiteDataStore.dataStore)
        let took = started.duration(to: clock.now)
        try requireCurrentGeneration(requestGeneration)
        guard let cookies, websiteDataStore.identifier == identifier else {
            return (.unknown, took)
        }
        let held = SignInGuard.holdsSession(cookies, controlPlaneHost: controlPlane.baseURL.host)
        return (held ? .held : .absent, took)
    }

    private func recordReleaseBarrier(
        _ barrier: WebsiteDataStoreReleaseBarrier?
    ) {
        guard let barrier, !barrier.isReleased else {
            return
        }
        pendingStoreReleaseBarriers.append(barrier)
    }

    private func rotateWebsiteDataStore(generation requestGeneration: Int) async throws {
        // Reads waiting for this rotation go on once its caller has made the new transport: they
        // run at the caller's next suspension, after it.
        defer {
            let waiters = storeRotationWaiters
            storeRotationWaiters = []
            waiters.forEach { $0.resume() }
        }
        // Waiters borrow barriers, never take them out of the shared registry.
        // Every concurrent rotation must still see all retained views.
        pendingRotationGenerations.append(requestGeneration)
        _ = await WebsiteDataStoreReleaseBarrier.waitForRelease(
            of: pendingStoreReleaseBarriers
        )
        if let index = pendingRotationGenerations.firstIndex(of: requestGeneration) {
            pendingRotationGenerations.remove(at: index)
        }
        pendingStoreReleaseBarriers.removeAll(where: \.isReleased)
        try requireCurrentGeneration(requestGeneration)
        await websiteDataStore.rotate(
            sweepOwnedStores: pendingStoreReleaseBarriers.isEmpty,
            // The sweep runs behind the rotation, possibly after a newer
            // transition: it removes only stores no longer current, so a
            // newer account is no reason to skip it (its store is the current
            // one). What still stops it is a view still holding a store:
            // every transition records its views here as it begins.
            canSweep: { [weak self] in
                guard let self else { return false }
                return self.pendingStoreReleaseBarriers.allSatisfy(\.isReleased)
            }
        )
        try requireCurrentGeneration(requestGeneration)
    }

    private static func isValidEmail(_ email: String) -> Bool {
        email.range(
            of: #"^[^\s@]+@[^\s@]+\.[^\s@]+$"#,
            options: .regularExpression
        ) != nil
    }
}

enum MobileExternalURLPolicy {
    private static let allowedURLs: Set<String> = [
        "https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI.md",
        "https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI_ZH.md",
        // The empty-state desktop app card opens the avibe.bot download section.
        "https://avibe.bot/#install",
        // Where an account that must turn on two-step verification sets it up.
        "https://avibe.bot/app/account/security",
    ]

    /// Source links on the bundled Open-source licenses page: exactly the
    /// URLs its generated `licenses.json` lists, nothing else on those hosts.
    private static let licenseSourceURLs: Set<String> = {
        guard
            let url = Bundle.main.resourceURL?
                .appendingPathComponent("MobileApp", isDirectory: true)
                .appendingPathComponent("licenses.json"),
            let data = try? Data(contentsOf: url)
        else { return [] }
        return licenseSourceURLs(from: data)
    }()

    static func allows(_ url: URL) -> Bool {
        allows(url, licenseSources: licenseSourceURLs)
    }

    static func allows(_ url: URL, licenseSources: Set<String>) -> Bool {
        allowedURLs.contains(url.absoluteString)
            || licenseSources.contains(url.absoluteString)
    }

    /// The crates.io archives and upstream sources of the page's MPL-2.0 offer.
    static func licenseSourceURLs(from data: Data) -> Set<String> {
        guard
            let object = try? JSONSerialization.jsonObject(with: data),
            let root = object as? [String: Any],
            let sources = root["sources"] as? [[String: Any]]
        else { return [] }
        var urls: [String] = []
        for source in sources {
            if let upstream = source["upstream"] as? String {
                urls.append(upstream)
            }
            for crate in source["crates"] as? [[String: Any]] ?? [] {
                if let registry = crate["registry"] as? String {
                    urls.append(registry)
                }
            }
        }
        return Set(urls.filter { raw in
            guard let url = URL(string: raw), url.scheme == "https", url.user == nil,
                  url.query == nil, url.fragment == nil
            else { return false }
            return url.host == "static.crates.io" || url.host == "github.com"
        })
    }
}

/// Removals of this App's WebKit stores that took longer than
/// `AccountWebsiteDataStore.slowRemoval`, in milliseconds, kept until an
/// answered rendezvous request has carried them
/// (`DirectRendezvous.requestBody`), so the instance's log says how often a
/// removal waits on a phone. Numbers only; at most `limit`, the newest.
@MainActor
final class SlowStoreRemovals {
    static let shared = SlowStoreRemovals()
    nonisolated static let limit = 5

    struct Entry: Equatable {
        let id: Int
        let milliseconds: Int
    }

    private(set) var pending: [Entry] = []
    private var nextID = 0

    func record(_ took: Duration) {
        let (seconds, attoseconds) = took.components
        let milliseconds = Int(clamping: seconds) &* 1_000 &+ Int(attoseconds / 1_000_000_000_000_000)
        pending.append(Entry(id: nextID, milliseconds: max(0, milliseconds)))
        nextID &+= 1
        if pending.count > Self.limit {
            pending.removeFirst(pending.count - Self.limit)
        }
    }

    /// A request that carried `sent` was answered.
    func answered(_ sent: [Entry]) {
        let ids = Set(sent.map(\.id))
        pending.removeAll { ids.contains($0.id) }
    }
}

/// This launch's cold start of a restored instance, measured on every such
/// launch and kept until an answered rendezvous request has carried it
/// (`DirectRendezvous.requestBody`, `startup`), so the instance's log says
/// how long the listener's first bind and the first visible frame take on a
/// phone. Numbers and a flag only; at most `limit` entries, the newest.
///
/// - `bindMs`: the listener's first bind, from its start to its
///   confirmation (`DirectPathController`).
/// - `late`: that confirmation came after the host's first load had gone
///   ahead without its route (the late route).
/// - `visibleMs`: from `didFinishLaunching` to the first frame that
///   uncovers the instance: its cached page shown uncovered, or its live
///   document loaded, whichever came first.
/// - `visible`: which of the two it was.
///
/// One entry per launch whose bootstrap opened a restored instance, made
/// only when both times were measured, for that open attempt and the
/// process's first listener: no bind (Cloudflare tunnel only, no transport,
/// a first bind that failed or was retired) or an attempt that ended or was
/// replaced before it uncovered anything records nothing. A launch from a
/// notification tap or a shortcut is no restored open.
@MainActor
final class ColdStartTimings {
    static let shared = ColdStartTimings()
    nonisolated static let limit = 5

    enum Visible: String, Equatable {
        case cached
        case live
    }

    struct Entry: Equatable {
        let id: Int
        let bindMs: Int
        let visibleMs: Int
        let late: Bool
        let visible: Visible

        /// Exactly the four keys the instance accepts, in a fixed order.
        var json: String {
            "{\"bind_ms\":\(bindMs),\"visible_ms\":\(visibleMs),\"late\":\(late),\"visible\":\"\(visible.rawValue)\"}"
        }
    }

    private(set) var pending: [Entry] = []
    private var nextID = 0
    private let clock = ContinuousClock()
    private var launchedAt: ContinuousClock.Instant?
    /// The open attempt the bootstrap started for the restored instance.
    private var restoredAttemptID: Int?
    private var bind: (ms: Int, late: Bool)?
    private var shown: (ms: Int, visible: Visible)?
    /// This launch's entry was made, or can no longer be.
    private var settled = false

    /// `didFinishLaunching`. Once per process.
    func launched() {
        guard launchedAt == nil else { return }
        launchedAt = clock.now
    }

    /// The bootstrap opened the instance restored from the last session, as
    /// this attempt.
    func openedRestoredInstance(attemptID: Int) {
        guard !settled, launchedAt != nil, restoredAttemptID == nil else { return }
        restoredAttemptID = attemptID
        complete()
    }

    /// The restored open attempt ended or was replaced: if it uncovered
    /// nothing, this launch records nothing.
    func openEnded(attemptID: Int) {
        guard !settled, attemptID == restoredAttemptID, shown == nil else { return }
        settled = true
    }

    /// The listener's first bind in this process was confirmed.
    func firstBindConfirmed(took: Duration, late: Bool) {
        guard !settled, bind == nil else { return }
        bind = (Self.milliseconds(took), late)
        complete()
    }

    /// The first frame that uncovers the restored open attempt. Another
    /// attempt's frame is not this launch's.
    func firstVisible(_ visible: Visible, attemptID: Int) {
        guard !settled, shown == nil, let launchedAt, attemptID == restoredAttemptID else { return }
        shown = (Self.milliseconds(launchedAt.duration(to: clock.now)), visible)
        complete()
    }

    /// A request that carried `sent` was answered.
    func answered(_ sent: [Entry]) {
        let ids = Set(sent.map(\.id))
        pending.removeAll { ids.contains($0.id) }
    }

    private func complete() {
        guard restoredAttemptID != nil, let bind, let shown else { return }
        settled = true
        pending.append(Entry(id: nextID, bindMs: bind.ms, visibleMs: shown.ms, late: bind.late, visible: shown.visible))
        nextID &+= 1
        if pending.count > Self.limit {
            pending.removeFirst(pending.count - Self.limit)
        }
    }

    nonisolated static func milliseconds(_ took: Duration) -> Int {
        let (seconds, attoseconds) = took.components
        // Within the instance's bound (0 ..< 2^31).
        return min(max(0, Int(clamping: seconds) &* 1_000 &+ Int(attoseconds / 1_000_000_000_000_000)), Int(Int32.max))
    }
}

#if DEBUG
/// The cookie probes' sign-in and tap points (`CookieProbes`, off unless `-AvibeCookieProbes 1`).
extension MobileSessionCoordinator {
    /// After `/api/mobile/session` answered a signed-in session, before the sign-in guard.
    fileprivate func cookieProbeAfterSessionRead(
        _ discovery: MobileSessionDiscovery,
        generation loginGeneration: Int
    ) {
        guard case .signedIn = discovery else {
            return
        }
        CookieProbes.probe(.signin, controlPlaneHost: controlPlane.baseURL.host) { [weak self] in
            guard let self, self.generation == loginGeneration else {
                return nil
            }
            return self.websiteDataStore.dataStore
        }
    }

    /// The tap on an instance, before the hidden sign-in view is torn down.
    fileprivate func cookieProbeAtTap() {
        let tapGeneration = generation
        CookieProbes.probe(.tap, controlPlaneHost: controlPlane.baseURL.host) { [weak self] in
            guard let self, self.generation == tapGeneration else {
                return nil
            }
            return self.websiteDataStore.dataStore
        }
    }
}
#endif
