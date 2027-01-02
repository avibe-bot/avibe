import Foundation

/// How an Avibe instance is deployed (from `GET /api/session` `instance_kind`).
enum AIInstanceKind: String, Codable, Equatable, Sendable {
    case personal
    case organization
    case unknown
}

/// The account's speech-consent state as reported by `GET /api/asr/status`.
enum ServerVoiceConsentState: String, Codable, Equatable, Sendable {
    case granted
    case declined
    case notAsked
    /// The instance predates the voice-consent field (`consent` absent).
    case olderAvibe
    /// Speech is unavailable on this Avibe, or the caller is a viewer (403),
    /// or `/api/asr/status` could not be read.
    case unavailable
}

/// Observation of speech availability & consent from `GET /api/asr/status` + `GET /api/session`.
struct AIVoiceObservation: Codable, Equatable, Sendable {
    let available: Bool
    let consent: ServerVoiceConsentState
    let instanceKind: AIInstanceKind

    static let unavailable = AIVoiceObservation(
        available: false,
        consent: .unavailable,
        instanceKind: .unknown
    )

    /// True when the sheet should include the speech service row and mention voice.
    /// Unavailable, viewer 403, older Avibes (which ask in the page as today), and
    /// accounts that explicitly declined speech in Settings omit the speech row.
    var showsSpeechRow: Bool {
        guard available else { return false }
        switch consent {
        case .notAsked, .granted:
            return true
        case .declined, .olderAvibe, .unavailable:
            return false
        }
    }

    /// True when accepting the sheet should write `PUT /api/asr/consent` (`{"choice":"granted"}`).
    /// Never writes over `"declined"`, never writes when already `"granted"`, and never
    /// writes to an older Avibe without the route.
    var needsServerGrantWrite: Bool {
        available && consent == .notAsked
    }
}

/// One third-party AI or speech service shown on the native "Before you start" sheet.
struct AIServiceEntry: Codable, Equatable, Hashable, Identifiable, Sendable {
    enum Role: String, Codable, Equatable, Hashable, Sendable {
        case model
        case speech
        case other
    }

    /// Stable deduplication and consent-storage identity:
    /// - `"vendor:<canonical>"` for a known official AI maker
    /// - `"custom:<lowercased sanitized display_name>"` for an owner-named relay/source
    /// - `"speech:alibaba_model_studio"` or `"speech:organization"` for speech services
    /// - `"fallback:<instanceID>"` for "or another service set up on this Avibe"
    let key: String
    /// Human-readable display name for model/relay rows; localized via `kind` for speech/other.
    let displayName: String
    /// Canonical lowercase vendor identifier when a brand mark is known.
    let vendorID: String?
    let role: Role
    /// True only for the generic "or another service set up on this Avibe" row.
    let isFallbackOther: Bool
    /// True only for the organization speech row (no vendor name shown).
    let isOrganizationSpeech: Bool

    var id: String { key }

    init(
        key: String,
        displayName: String,
        vendorID: String?,
        role: Role = .model,
        isFallbackOther: Bool = false,
        isOrganizationSpeech: Bool = false
    ) {
        self.key = key
        self.displayName = displayName
        self.vendorID = vendorID
        self.role = role
        self.isFallbackOther = isFallbackOther
        self.isOrganizationSpeech = isOrganizationSpeech
    }

    static func vendor(_ vendorID: String, displayName: String) -> AIServiceEntry {
        AIServiceEntry(
            key: "vendor:\(vendorID)",
            displayName: displayName,
            vendorID: vendorID,
            role: .model
        )
    }

    static func custom(displayName: String) -> AIServiceEntry {
        AIServiceEntry(
            key: "custom:\(displayName.lowercased())",
            displayName: displayName,
            vendorID: nil,
            role: .model
        )
    }

    static func personalSpeech() -> AIServiceEntry {
        AIServiceEntry(
            key: "speech:alibaba_model_studio",
            displayName: "Alibaba Cloud Model Studio",
            vendorID: nil,
            role: .speech,
            isFallbackOther: false,
            isOrganizationSpeech: false
        )
    }

    static func organizationSpeech() -> AIServiceEntry {
        AIServiceEntry(
            key: "speech:organization",
            displayName: "organization",
            vendorID: nil,
            role: .speech,
            isFallbackOther: false,
            isOrganizationSpeech: true
        )
    }

    static func otherServices(instanceID: String) -> AIServiceEntry {
        AIServiceEntry(
            key: "fallback:\(instanceID)",
            displayName: "other",
            vendorID: nil,
            role: .other,
            isFallbackOther: true
        )
    }
}

/// The outcome of asking an Avibe instance which AI & speech services it uses.
struct AIServiceDiscoveryResult: Equatable, Sendable {
    let services: [AIServiceEntry]
    /// True only when neither model list could be read (timeout, network error, viewer 403),
    /// so the three-maker fallback list was substituted.
    let usedFallback: Bool
    let voice: AIVoiceObservation

    init(
        services: [AIServiceEntry],
        usedFallback: Bool,
        voice: AIVoiceObservation = .unavailable
    ) {
        self.services = services
        self.usedFallback = usedFallback
        self.voice = voice
    }

    var includesSpeech: Bool {
        services.contains { $0.role == .speech }
    }
}

/// Data model for the native pre-open "Before you start" disclosure prompt.
struct AIConsentPrompt: Identifiable, Equatable, Sendable {
    let id: UUID
    let accountID: String
    let instanceID: String
    let instanceName: String
    let result: AIServiceDiscoveryResult

    var services: [AIServiceEntry] { result.services }
    var usedFallback: Bool { result.usedFallback }
    var includesSpeech: Bool { result.includesSpeech }
}

/// Parses `GET /api/models/sources`, `GET /api/models/agents`, `GET /api/asr/status`, and
/// `GET /api/session` into the exact list of AI & speech services shown on the consent sheet.
///
/// Disclosure rules (Product 85992, iOS lead 85986 & 85995, Gate Deputy 84962):
/// - Official vendor sources (empty `base_url` OR `base_url` matching that vendor's official
///   host) show the maker name.
/// - Custom or relay sources (non-official `base_url` or `vendor == "custom"`) show sanitized
///   `display_name` alone — never `base_url`, `account_label`, or billing/plan.
/// - An unnamed source with a known vendor falls back to its maker; an unnamed custom source
///   appends "or another service set up on this Avibe".
/// - Direct-mode backends with `cli_present != true` are skipped.
/// - Direct-mode `claude`, `codex`, and `antigravity` name the service behind the backend
///   (Anthropic, OpenAI, Google), never the model makers in their catalog (a Claude model
///   served through Antigravity goes to Google, not Anthropic).
/// - Direct-mode open backends (e.g. `opencode`) inspect `catalog_models[].models_dev_id`;
///   any model whose maker is not in our table sets `needsOther`.
/// - When either `sources` or `agents` could not be read, `needsOther` is set.
/// - When both lists were read and nothing is connected, show only "other services" (plus the
///   speech row if available) — never invent the three makers.
/// - When neither list could be read, return Anthropic, OpenAI, Google, plus "other services"
///   (and the speech row if available).
enum AIServiceDiscoveryParser {
    private static let majorOrder: [String: Int] = [
        "anthropic": 0,
        "openai": 1,
        "google": 2,
    ]

    /// Direct-mode backends whose upstream service is fixed by the backend itself.
    private static let directBackendMaker: [String: (id: String, name: String)] = [
        "claude": ("anthropic", "Anthropic"),
        "codex": ("openai", "OpenAI"),
        "antigravity": ("google", "Google"),
    ]

    /// Known canonical maker names by vendor / models.dev provider prefix.
    private static let vendorCatalog: [String: (id: String, name: String)] = [
        "anthropic": ("anthropic", "Anthropic"),
        "claude": ("anthropic", "Anthropic"),
        "openai": ("openai", "OpenAI"),
        "codex": ("openai", "OpenAI"),
        "chatgpt": ("openai", "OpenAI"),
        "google": ("google", "Google"),
        "gemini": ("google", "Google"),
        "google-vertex": ("google", "Google"),
        "google-vertex-anthropic": ("google", "Google"),
        "vertex": ("google", "Google"),
        "antigravity": ("google", "Google"),
        "deepseek": ("deepseek", "DeepSeek"),
        "xai": ("xai", "xAI"),
        "openrouter": ("openrouter", "OpenRouter"),
        "zhipu": ("zhipu", "Zhipu AI"),
        "zhipuai": ("zhipu", "Zhipu AI"),
        "zai": ("zhipu", "Zhipu AI"),
        "z-ai": ("zhipu", "Zhipu AI"),
        "moonshot": ("kimi", "Moonshot AI"),
        "moonshotai": ("kimi", "Moonshot AI"),
        "moonshotai-cn": ("kimi", "Moonshot AI"),
        "kimi": ("kimi", "Moonshot AI"),
        "minimax": ("minimax", "MiniMax"),
        "qwen": ("qwen", "Alibaba Cloud"),
        "alibaba": ("qwen", "Alibaba Cloud"),
        "alibaba-cn": ("qwen", "Alibaba Cloud"),
        "dashscope": ("qwen", "Alibaba Cloud"),
        "mistral": ("mistral", "Mistral AI"),
        "cohere": ("cohere", "Cohere"),
        "groq": ("groq", "Groq"),
        "perplexity": ("perplexity", "Perplexity"),
        "together": ("together", "Together AI"),
        "togetherai": ("together", "Together AI"),
        "fireworks": ("fireworks", "Fireworks AI"),
        "fireworks-ai": ("fireworks", "Fireworks AI"),
        "bedrock": ("bedrock", "Amazon Bedrock"),
        "amazon-bedrock": ("bedrock", "Amazon Bedrock"),
        "azure": ("azure", "Microsoft Azure"),
        "azure-openai": ("azure", "Microsoft Azure"),
        "github-copilot": ("github-copilot", "GitHub Copilot"),
        "stepfun": ("stepfun", "StepFun"),
        "volcengine": ("volcengine", "ByteDance"),
        "doubao": ("volcengine", "ByteDance"),
        "siliconflow": ("siliconflow", "SiliconFlow"),
        "siliconflow-cn": ("siliconflow", "SiliconFlow"),
        "cerebras": ("cerebras", "Cerebras"),
        "ollama": ("ollama", "Ollama"),
        "lmstudio": ("lmstudio", "LM Studio"),
    ]

    /// Official HTTPS hosts per canonical vendor ID (`vibe/data/api_key_vendors.json`).
    /// Used internally only to tell an official endpoint apart from a custom relay;
    /// the address itself is never shown or logged.
    private static let officialHostsByVendor: [String: Set<String>] = [
        "openai": ["api.openai.com"],
        "anthropic": ["api.anthropic.com"],
        "google": ["generativelanguage.googleapis.com"],
        "xai": ["api.x.ai"],
        "deepseek": ["api.deepseek.com"],
        "qwen": ["dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"],
        "kimi": ["api.moonshot.cn", "api.moonshot.ai"],
        "openrouter": ["openrouter.ai"],
        "zhipu": ["open.bigmodel.cn", "api.z.ai"],
        "siliconflow": ["api.siliconflow.cn", "api.siliconflow.com"],
        "volcengine": ["ark.cn-beijing.volces.com"],
        "minimax": ["api.minimax.cn", "api.minimax.io", "api.minimaxi.com"],
        "mistral": ["api.mistral.ai"],
        "groq": ["api.groq.com"],
        "together": ["api.together.xyz"],
        "fireworks": ["api.fireworks.ai"],
    ]

    static func isOfficialBaseURL(_ rawBaseURL: String, forVendor vendorID: String) -> Bool {
        let trimmed = rawBaseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "https",
              let host = components.host?.lowercased(),
              components.user == nil,
              components.password == nil,
              components.port == nil || components.port == 443,
              let officialHosts = officialHostsByVendor[vendorID]
        else {
            return false
        }
        return officialHosts.contains(host)
    }

    static func fallback(
        instanceID: String,
        voice: AIVoiceObservation = .unavailable
    ) -> AIServiceDiscoveryResult {
        var services: [AIServiceEntry] = [
            .vendor("anthropic", displayName: "Anthropic"),
            .vendor("openai", displayName: "OpenAI"),
            .vendor("google", displayName: "Google"),
            .otherServices(instanceID: instanceID),
        ]
        if let speech = speechEntry(for: voice) {
            services.append(speech)
        }
        return AIServiceDiscoveryResult(
            services: services,
            usedFallback: true,
            voice: voice
        )
    }

    static func speechEntry(for voice: AIVoiceObservation) -> AIServiceEntry? {
        guard voice.showsSpeechRow else { return nil }
        switch voice.instanceKind {
        case .personal:
            return .personalSpeech()
        case .organization, .unknown:
            // When `instance_kind` is `"organization"` (or unreadable from `/api/session`),
            // never claim Alibaba Cloud Model Studio.
            return .organizationSpeech()
        }
    }

    static func canonicalVendor(_ raw: String?) -> (id: String, name: String)? {
        guard let raw else { return nil }
        let normalized = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !normalized.isEmpty, normalized != "custom" else { return nil }
        return vendorCatalog[normalized]
    }

    /// Sanitizes an owner-typed source `display_name`: drops control/format scalars (bidi marks,
    /// zero-width), collapses whitespace to single spaces, trims, and caps at 64 graphemes.
    static func safeName(_ raw: String?) -> String? {
        guard let raw else { return nil }
        var kept = String.UnicodeScalarView()
        for scalar in raw.unicodeScalars {
            if scalar.properties.isWhitespace {
                kept.append(" ")
            } else if scalar.properties.generalCategory != .control,
                      scalar.properties.generalCategory != .format
            {
                kept.append(scalar)
            }
        }
        let collapsed = String(kept)
            .split(separator: " ", omittingEmptySubsequences: true)
            .joined(separator: " ")
        guard !collapsed.isEmpty else { return nil }
        guard collapsed.count > 64 else { return collapsed }
        return String(collapsed.prefix(64)).trimmingCharacters(in: .whitespaces) + "\u{2026}"
    }

    static func parseVoiceObservation(
        asrStatusData: Data?,
        sessionData: Data?
    ) -> AIVoiceObservation {
        let instanceKind = parseInstanceKind(sessionData: sessionData)
        guard let asrStatusData,
              let body = try? JSONSerialization.jsonObject(with: asrStatusData) as? [String: Any]
        else {
            return AIVoiceObservation(available: false, consent: .unavailable, instanceKind: instanceKind)
        }
        let available = body["available"] as? Bool == true
        guard body.keys.contains("consent") else {
            return AIVoiceObservation(available: available, consent: .olderAvibe, instanceKind: instanceKind)
        }
        let consent: ServerVoiceConsentState
        switch body["consent"] as? String {
        case "granted": consent = .granted
        case "declined": consent = .declined
        default: consent = .notAsked
        }
        return AIVoiceObservation(available: available, consent: consent, instanceKind: instanceKind)
    }

    static func parseInstanceKind(sessionData: Data?) -> AIInstanceKind {
        guard let sessionData,
              let body = try? JSONSerialization.jsonObject(with: sessionData) as? [String: Any],
              let raw = body["instance_kind"] as? String
        else {
            return .unknown
        }
        switch raw.lowercased() {
        case "personal": return .personal
        case "organization": return .organization
        default: return .unknown
        }
    }

    static func parse(
        sourcesData: Data?,
        agentsData: Data?,
        instanceID: String,
        voice: AIVoiceObservation = .unavailable
    ) -> AIServiceDiscoveryResult {
        var byKey: [String: AIServiceEntry] = [:]
        var needsOther = false
        var sourcesParsed = false
        var agentsParsed = false

        if let sourcesData,
           let root = try? JSONSerialization.jsonObject(with: sourcesData) as? [String: Any],
           let sources = root["sources"] as? [[String: Any]]
        {
            sourcesParsed = true
            for source in sources {
                // Search tools are not AI model providers.
                if (source["protocol"] as? String)?.lowercased() == "search" {
                    continue
                }
                let rawVendor = (source["vendor"] as? String)?
                    .trimmingCharacters(in: .whitespacesAndNewlines)
                    .lowercased() ?? ""
                let rawBaseURL = (source["base_url"] as? String)?
                    .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                let maker = canonicalVendor(rawVendor)
                let displayName = safeName(source["display_name"] as? String)

                // A known vendor with an empty base_url OR an official vendor base_url shows its maker.
                let isOfficialVendor: Bool
                if let maker {
                    isOfficialVendor = rawBaseURL.isEmpty || isOfficialBaseURL(rawBaseURL, forVendor: maker.id)
                } else {
                    isOfficialVendor = false
                }

                if isOfficialVendor, let maker {
                    let entry = AIServiceEntry.vendor(maker.id, displayName: maker.name)
                    byKey[entry.key] = entry
                } else {
                    // Custom source or non-official relay: display_name alone; never base_url,
                    // account_label, or billing/plan.
                    if let displayName {
                        let entry = AIServiceEntry.custom(displayName: displayName)
                        byKey[entry.key] = entry
                    } else if let maker {
                        // Unnamed source with a known vendor falls back to its maker.
                        let entry = AIServiceEntry.vendor(maker.id, displayName: maker.name)
                        byKey[entry.key] = entry
                    } else {
                        // Unnamed custom source: never show its address.
                        needsOther = true
                    }
                }
            }
        }

        if let agentsData,
           let root = try? JSONSerialization.jsonObject(with: agentsData) as? [String: Any],
           let agents = root["agents"] as? [[String: Any]]
        {
            agentsParsed = true
            for agent in agents {
                if let enabled = agent["backend_enabled"] as? Bool, !enabled {
                    continue
                }
                let mode = (agent["mode"] as? String)?.lowercased() ?? "hub"
                let backend = (agent["backend"] as? String)?.lowercased() ?? ""
                let cliPresent = agent["cli_present"] as? Bool ?? false

                if mode == "direct" {
                    // A direct backend with cli_present == false has nothing installed; skip it.
                    guard cliPresent else { continue }
                    // Direct claude, codex, and antigravity name the service behind the backend,
                    // not the maker of each model in their catalog (e.g. Claude through
                    // Antigravity goes to Google, not Anthropic).
                    if let fixedMaker = directBackendMaker[backend] {
                        let entry = AIServiceEntry.vendor(fixedMaker.id, displayName: fixedMaker.name)
                        byKey[entry.key] = entry
                        continue
                    }
                    // Open-ended direct backend (e.g. opencode): inspect catalog_models.
                    if let models = agent["catalog_models"] as? [[String: Any]], !models.isEmpty {
                        for model in models {
                            let devID = model["models_dev_id"] as? String
                            let prefix = devID?.split(separator: "/", maxSplits: 1).first.map(String.init)
                            if let maker = canonicalVendor(prefix) {
                                let entry = AIServiceEntry.vendor(maker.id, displayName: maker.name)
                                byKey[entry.key] = entry
                            } else {
                                // Unrecognized direct model maker: never drop silently.
                                needsOther = true
                            }
                        }
                    } else {
                        needsOther = true
                    }
                } else if !sourcesParsed {
                    // Partial read where `sources` could not be read: inspect Hub catalog_models
                    // as a best-effort list (`needsOther` is also set below).
                    if let models = agent["catalog_models"] as? [[String: Any]] {
                        for model in models {
                            let devID = model["models_dev_id"] as? String
                            let prefix = devID?.split(separator: "/", maxSplits: 1).first.map(String.init)
                            if let maker = canonicalVendor(prefix) {
                                let entry = AIServiceEntry.vendor(maker.id, displayName: maker.name)
                                byKey[entry.key] = entry
                            }
                        }
                    }
                }
            }
        }

        // Neither endpoint answered: return the three-maker fallback + speech (if any) + other.
        if !sourcesParsed && !agentsParsed {
            return fallback(instanceID: instanceID, voice: voice)
        }

        // Partial read (either `sources` or `agents` could not be read): append "other services"
        // so direct backends or relays from the unread list are never silently omitted.
        if !sourcesParsed || !agentsParsed {
            needsOther = true
        }

        // Both lists read cleanly, and nothing is connected: do NOT invent the three makers;
        // show only "other services" (and the speech row if available).
        if byKey.isEmpty {
            needsOther = true
        }

        var ordered = byKey.values.sorted { lhs, rhs in
            let lMajor = lhs.vendorID.flatMap { majorOrder[$0] }
            let rMajor = rhs.vendorID.flatMap { majorOrder[$0] }
            switch (lMajor, rMajor) {
            case let (l?, r?): return l < r
            case (_?, nil): return true
            case (nil, _?): return false
            case (nil, nil):
                let lKnown = lhs.vendorID != nil
                let rKnown = rhs.vendorID != nil
                if lKnown != rKnown { return lKnown }
                return lhs.displayName.localizedCaseInsensitiveCompare(rhs.displayName) == .orderedAscending
            }
        }
        if needsOther {
            ordered.append(.otherServices(instanceID: instanceID))
        }
        if let speech = speechEntry(for: voice) {
            ordered.append(speech)
        }
        return AIServiceDiscoveryResult(
            services: ordered,
            usedFallback: false,
            voice: voice
        )
    }
}

/// Persistence boundary for per-account AI-service consent, per-instance last-known services,
/// and per-instance speech-consent write state.
protocol AIConsentStoring: AnyObject {
    func needsConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) -> Bool
    func hasCachedConsent(accountID: String, instanceID: String) -> Bool
    func recordConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult)
    func updateLastKnownServices(accountID: String, instanceID: String, result: AIServiceDiscoveryResult)
    func noteAlreadyConsented(accountID: String, instanceID: String, result: AIServiceDiscoveryResult)

    /// Records that `PUT /api/asr/consent` (`{"choice":"granted"}`) succeeded for this Avibe.
    func markVoiceConsentWritten(accountID: String, instanceID: String)
    /// Records that `PUT /api/asr/consent` failed after user accepted; retry once at next open
    /// only while the home still says `consent: null`.
    func markVoiceConsentPendingWrite(accountID: String, instanceID: String)
    /// Clears a pending retry (e.g. when the home now says `"granted"` or `"declined"`).
    func clearVoiceConsentPendingWrite(accountID: String, instanceID: String)
    func hasPendingVoiceConsentWrite(accountID: String, instanceID: String) -> Bool
    func wasVoiceConsentWritten(accountID: String, instanceID: String) -> Bool
}

/// Persists per-account accepted AI/speech service keys, per-(account, instance) last-known
/// services, and per-(account, instance) speech-consent write status.
final class AIConsentStore: AIConsentStoring {
    static let standard = AIConsentStore()

    static let acceptedServicesKey = "avibe.aiConsent.acceptedServices.v1"
    static let lastKnownServicesKey = "avibe.aiConsent.lastKnownServices.v1"
    static let voiceWrittenKey = "avibe.aiConsent.voiceWritten.v1"
    static let voicePendingWriteKey = "avibe.aiConsent.voicePendingWrite.v1"
    static let voiceDisclosureRaisedKey = "avibe.aiConsent.voiceDisclosureRaised.v1"

    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    func acceptedKeys(forAccount accountID: String) -> Set<String> {
        guard let map = defaults.dictionary(forKey: Self.acceptedServicesKey) as? [String: [String]],
              let list = map[accountID]
        else {
            return []
        }
        return Set(list)
    }

    func needsConsent(accountID: String, services: [AIServiceEntry]) -> Bool {
        guard !services.isEmpty else { return true }
        let accepted = acceptedKeys(forAccount: accountID)
        return services.contains { !accepted.contains($0.key) }
    }

    func needsConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) -> Bool {
        if needsConsent(accountID: accountID, services: result.services) {
            return true
        }
        // The App's voice consent was previously written to this home, yet the home now reports
        // `consent: null` again — its disclosure revision was raised. Ask once more.
        if result.voice.needsServerGrantWrite && wasVoiceConsentWritten(accountID: accountID, instanceID: instanceID) {
            return true
        }
        if isVoiceDisclosureRaised(accountID: accountID, instanceID: instanceID) && result.includesSpeech {
            return true
        }
        return false
    }

    func lastKnownServices(accountID: String, instanceID: String) -> [AIServiceEntry]? {
        guard let data = defaults.data(forKey: Self.lastKnownServicesKey),
              let map = try? JSONDecoder().decode([String: [AIServiceEntry]].self, from: data),
              let list = map[Self.instanceKey(accountID: accountID, instanceID: instanceID)],
              !list.isEmpty
        else {
            return nil
        }
        return list
    }

    /// True when this Avibe has a previously recorded service list, every service on it has
    /// already been accepted by `accountID`, and the home's voice disclosure has not been raised.
    func hasCachedConsent(accountID: String, instanceID: String) -> Bool {
        guard !isVoiceDisclosureRaised(accountID: accountID, instanceID: instanceID),
              let known = lastKnownServices(accountID: accountID, instanceID: instanceID)
        else {
            return false
        }
        return !needsConsent(accountID: accountID, services: known)
    }

    /// Records the user's explicit acceptance of all services shown for `(accountID, instanceID)`.
    func recordConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {
        var acceptedMap = (defaults.dictionary(forKey: Self.acceptedServicesKey) as? [String: [String]]) ?? [:]
        var keys = Set(acceptedMap[accountID] ?? [])
        for entry in result.services {
            keys.insert(entry.key)
        }
        acceptedMap[accountID] = keys.sorted()
        defaults.set(acceptedMap, forKey: Self.acceptedServicesKey)
        setFlag(false, forKey: Self.voiceDisclosureRaisedKey, accountID: accountID, instanceID: instanceID)
        saveLastKnown(accountID: accountID, instanceID: instanceID, services: result.services)
    }

    /// Updates the cached service list after a quiet background refresh.
    /// Never overwrites a known list with a transient fallback result.
    /// Also notices when a home whose voice consent was previously written now says `consent: null`
    /// (disclosure revision raised) so the next opening asks once more.
    func updateLastKnownServices(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {
        if result.voice.needsServerGrantWrite && wasVoiceConsentWritten(accountID: accountID, instanceID: instanceID) {
            setFlag(true, forKey: Self.voiceDisclosureRaisedKey, accountID: accountID, instanceID: instanceID)
            setFlag(false, forKey: Self.voiceWrittenKey, accountID: accountID, instanceID: instanceID)
        }
        guard !result.usedFallback, !result.services.isEmpty else { return }
        saveLastKnown(accountID: accountID, instanceID: instanceID, services: result.services)
    }

    /// Records the last-known services when all of them were already consented on another Avibe
    /// under the same account, so subsequent opens of this Avibe take the zero-latency fast path.
    func noteAlreadyConsented(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {
        guard !result.services.isEmpty else { return }
        saveLastKnown(accountID: accountID, instanceID: instanceID, services: result.services)
    }

    func markVoiceConsentWritten(accountID: String, instanceID: String) {
        setFlag(true, forKey: Self.voiceWrittenKey, accountID: accountID, instanceID: instanceID)
        setFlag(false, forKey: Self.voicePendingWriteKey, accountID: accountID, instanceID: instanceID)
        setFlag(false, forKey: Self.voiceDisclosureRaisedKey, accountID: accountID, instanceID: instanceID)
    }

    func markVoiceConsentPendingWrite(accountID: String, instanceID: String) {
        setFlag(true, forKey: Self.voicePendingWriteKey, accountID: accountID, instanceID: instanceID)
    }

    func clearVoiceConsentPendingWrite(accountID: String, instanceID: String) {
        setFlag(false, forKey: Self.voicePendingWriteKey, accountID: accountID, instanceID: instanceID)
    }

    func hasPendingVoiceConsentWrite(accountID: String, instanceID: String) -> Bool {
        flag(forKey: Self.voicePendingWriteKey, accountID: accountID, instanceID: instanceID)
    }

    func wasVoiceConsentWritten(accountID: String, instanceID: String) -> Bool {
        flag(forKey: Self.voiceWrittenKey, accountID: accountID, instanceID: instanceID)
    }

    private func isVoiceDisclosureRaised(accountID: String, instanceID: String) -> Bool {
        flag(forKey: Self.voiceDisclosureRaisedKey, accountID: accountID, instanceID: instanceID)
    }

    private func flag(forKey key: String, accountID: String, instanceID: String) -> Bool {
        let list = defaults.stringArray(forKey: key) ?? []
        return list.contains(Self.instanceKey(accountID: accountID, instanceID: instanceID))
    }

    private func setFlag(_ value: Bool, forKey key: String, accountID: String, instanceID: String) {
        var set = Set(defaults.stringArray(forKey: key) ?? [])
        let token = Self.instanceKey(accountID: accountID, instanceID: instanceID)
        if value {
            set.insert(token)
        } else {
            set.remove(token)
        }
        defaults.set(set.sorted(), forKey: key)
    }

    private func saveLastKnown(accountID: String, instanceID: String, services: [AIServiceEntry]) {
        var map: [String: [AIServiceEntry]] = [:]
        if let data = defaults.data(forKey: Self.lastKnownServicesKey),
           let decoded = try? JSONDecoder().decode([String: [AIServiceEntry]].self, from: data)
        {
            map = decoded
        }
        map[Self.instanceKey(accountID: accountID, instanceID: instanceID)] = services
        if let encoded = try? JSONEncoder().encode(map) {
            defaults.set(encoded, forKey: Self.lastKnownServicesKey)
        }
    }

    private static func instanceKey(accountID: String, instanceID: String) -> String {
        "\(accountID)|\(instanceID)"
    }
}
