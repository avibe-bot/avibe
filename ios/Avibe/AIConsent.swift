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

    /// Stable consent key for this observation's speech service (personal stays per account;
    /// organization is scoped by `instanceID`; `.unknown` never claims an organization speech
    /// service or personal speech service and lets the page ask as today).
    func speechServiceKey(instanceID: String) -> String? {
        guard available else { return nil }
        switch consent {
        case .olderAvibe, .unavailable:
            return nil
        case .notAsked, .granted, .declined:
            switch instanceKind {
            case .personal:
                return AIServiceEntry.personalSpeech().key
            case .organization:
                return AIServiceEntry.organizationSpeech(instanceID: instanceID).key
            case .unknown:
                return nil
            }
        }
    }

    /// True when the speech row should appear for an account whose previously accepted keys are
    /// `acceptedKeys` on `instanceID`.
    /// - Unavailable, viewer 403, older Avibes, or unreadable `/api/session` (`.unknown`) omit it.
    /// - `.notAsked` and `.granted` include it.
    /// - `.declined` includes it ONLY when this speech service's key was NOT accepted before.
    func showsSpeechRow(acceptedKeys: Set<String> = [], instanceID: String = "") -> Bool {
        guard available, instanceKind != .unknown else { return false }
        switch consent {
        case .notAsked, .granted:
            return true
        case .declined:
            guard let key = speechServiceKey(instanceID: instanceID) else { return false }
            return !acceptedKeys.contains(key)
        case .olderAvibe, .unavailable:
            return false
        }
    }

    /// True when accepting the sheet should write `PUT /api/asr/consent` (`{"choice":"granted"}`).
    /// - Never writes when `instanceKind == .unknown` (no speech row was shown).
    /// - Always true for `.notAsked` with known `instanceKind`.
    /// - True for `.declined` ONLY when this speech service's key was NOT accepted before.
    /// - Never true for `.granted`, `.olderAvibe`, or `.unavailable`.
    func needsServerGrantWrite(speechKeyWasAlreadyAccepted: Bool = false) -> Bool {
        guard available, instanceKind != .unknown else { return false }
        switch consent {
        case .notAsked:
            return true
        case .declined:
            return !speechKeyWasAlreadyAccepted
        case .granted, .olderAvibe, .unavailable:
            return false
        }
    }

    /// True only when the home explicitly reports `consent: null` with a known `instanceKind`.
    var isServerNotAsked: Bool {
        available && instanceKind != .unknown && consent == .notAsked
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
    /// - `"vendor:<canonical>"` for a known official AI maker (per account)
    /// - `"custom:<instanceID>:<lowercased sanitized display_name>"` for an owner-named relay/source (per Avibe)
    /// - `"speech:alibaba_model_studio"` for personal speech (per account)
    /// - `"speech:organization:<instanceID>"` for organization speech (per Avibe)
    /// - `"fallback:<instanceID>"` for "or another service set up on this Avibe" (per Avibe)
    let key: String
    /// Human-readable display name for model/relay rows; localized via `role`/`isOrganizationSpeech` for speech/other.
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

    static func custom(displayName: String, instanceID: String) -> AIServiceEntry {
        AIServiceEntry(
            key: "custom:\(instanceID):\(displayName.lowercased())",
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

    static func organizationSpeech(instanceID: String) -> AIServiceEntry {
        AIServiceEntry(
            key: "speech:organization:\(instanceID)",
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
    /// True only when BOTH `GET /api/models/sources` and `GET /api/models/agents` answered.
    /// Background refresh only replaces `lastKnownServices` when `isComplete` is true so a
    /// partial hiccup never inserts `fallback:<instance>` and breaks cached consent / side button.
    let isComplete: Bool
    let voice: AIVoiceObservation

    init(
        services: [AIServiceEntry],
        usedFallback: Bool,
        isComplete: Bool? = nil,
        voice: AIVoiceObservation = .unavailable
    ) {
        self.services = services
        self.usedFallback = usedFallback
        self.isComplete = isComplete ?? !usedFallback
        self.voice = voice
    }

    var includesSpeech: Bool {
        services.contains { $0.role == .speech }
    }

    /// Returns a copy adjusted for `acceptedKeys` on `instanceID`: if the home reports
    /// `voice.consent == .declined` and this account has NOT previously accepted the speech key,
    /// appends the speech row (at the end) so accepting the sheet turns speech on. If the account
    /// already accepted the speech key earlier and turned it off in Settings, leaves speech out.
    func resolvedForAccount(
        acceptedKeys: Set<String>,
        instanceID: String
    ) -> AIServiceDiscoveryResult {
        guard voice.available, voice.consent == .declined else {
            return self
        }
        let showsSpeech = voice.showsSpeechRow(acceptedKeys: acceptedKeys, instanceID: instanceID)
        var updated = services.filter { $0.role != .speech }
        if showsSpeech,
           let entry = AIServiceDiscoveryParser.speechEntry(
               for: voice,
               instanceID: instanceID,
               acceptedKeys: acceptedKeys
           )
        {
            updated.append(entry)
        }
        return AIServiceDiscoveryResult(
            services: updated,
            usedFallback: usedFallback,
            isComplete: isComplete,
            voice: voice
        )
    }

    func withVoiceConsent(_ consent: ServerVoiceConsentState) -> AIServiceDiscoveryResult {
        AIServiceDiscoveryResult(
            services: services,
            usedFallback: usedFallback,
            isComplete: isComplete,
            voice: AIVoiceObservation(
                available: voice.available,
                consent: consent,
                instanceKind: voice.instanceKind
            )
        )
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
/// Disclosure rules (Product 85992, iOS lead 85986/85995/86131/86598, Gate Deputy 84962):
/// - Official vendor sources (empty `base_url` OR `base_url` matching that vendor's official
///   host) show the maker name.
/// - Custom or relay sources (non-official `base_url` or `vendor == "custom"`) show sanitized
///   `display_name` alone — never `base_url`, `account_label`, or billing/plan.
/// - An unnamed source with a known vendor falls back to its maker; an unnamed custom source
///   appends "or another service set up on this Avibe".
/// - Direct-mode backends with `cli_present != true` are skipped.
/// - Direct-mode `claude`, `codex`, and `antigravity` name the service behind the backend
///   (Anthropic, OpenAI, Google), never the model makers in their catalog.
/// - Direct-mode open backends (e.g. `opencode`) inspect `catalog_models[].models_dev_id`;
///   any model whose maker is not in our table sets `needsOther`.
/// - When either `sources` or `agents` could not be read, `needsOther` is set and `isComplete` is false.
/// - When both lists were read and nothing is connected, show only "other services" (plus the
///   speech row if available) — never invent the three makers.
/// - Order: models, then "or another service set up on this Avibe" (if applicable), then the
///   speech service LAST.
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
        voice: AIVoiceObservation = .unavailable,
        acceptedKeys: Set<String> = []
    ) -> AIServiceDiscoveryResult {
        var services: [AIServiceEntry] = [
            .vendor("anthropic", displayName: "Anthropic"),
            .vendor("openai", displayName: "OpenAI"),
            .vendor("google", displayName: "Google"),
            .otherServices(instanceID: instanceID),
        ]
        if let speech = speechEntry(for: voice, instanceID: instanceID, acceptedKeys: acceptedKeys) {
            services.append(speech)
        }
        return AIServiceDiscoveryResult(
            services: services,
            usedFallback: true,
            isComplete: false,
            voice: voice
        )
    }

    /// Normalized labels of known makers (matched against owner-typed source display names
    /// on non-official relays so a default seeded name like "OpenAI" or "Anthropic" on a
    /// foreign relay URL never appears alone as the official maker).
    private static let knownMakerLabels: Set<String> = {
        var labels = Set<String>()
        for (key, value) in vendorCatalog {
            labels.insert(key)
            labels.insert(value.id)
            labels.insert(value.name.lowercased())
        }
        // Catalog Chinese/English preset labels (`vibe/data/api_key_vendors.json`).
        labels.formUnion([
            "深度求索",
            "通义千问",
            "月之暗面",
            "智谱",
            "硅基流动",
            "火山方舟·豆包",
            "volcengine ark",
            "together",
            "fireworks",
            "mistral",
            "google gemini",
            "claude",
        ])
        return labels
    }()

    static func matchesKnownMakerName(_ name: String) -> Bool {
        let normalized = name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !normalized.isEmpty else { return false }
        if canonicalVendor(normalized) != nil { return true }
        return knownMakerLabels.contains(normalized)
    }

    static func speechEntry(
        for voice: AIVoiceObservation,
        instanceID: String,
        acceptedKeys: Set<String> = []
    ) -> AIServiceEntry? {
        guard voice.showsSpeechRow(acceptedKeys: acceptedKeys, instanceID: instanceID) else {
            return nil
        }
        switch voice.instanceKind {
        case .personal:
            return .personalSpeech()
        case .organization:
            return .organizationSpeech(instanceID: instanceID)
        case .unknown:
            return nil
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
        voice: AIVoiceObservation = .unavailable,
        acceptedKeys: Set<String> = []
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
                    // account_label, or billing/plan. Keyed by instanceID so the same name on
                    // another owner's Avibe asks again.
                    // Gate deputy ruling (87343): when the address is NOT official AND the
                    // source has no name OR its name matches a known maker (e.g. default seeded
                    // "OpenAI" on a relay), NEVER show the maker alone — show that name (if
                    // present) AND append "or another service set up on this Avibe".
                    if let displayName {
                        if matchesKnownMakerName(displayName) {
                            let entry = AIServiceEntry.custom(displayName: displayName, instanceID: instanceID)
                            byKey[entry.key] = entry
                            needsOther = true
                        } else {
                            let entry = AIServiceEntry.custom(displayName: displayName, instanceID: instanceID)
                            byKey[entry.key] = entry
                        }
                    } else if let maker {
                        let entry = AIServiceEntry.custom(displayName: maker.name, instanceID: instanceID)
                        byKey[entry.key] = entry
                        needsOther = true
                    } else {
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
                    // not the maker of each model in their catalog.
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
                                needsOther = true
                            }
                        }
                    } else {
                        needsOther = true
                    }
                } else if !sourcesParsed {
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

        // Neither endpoint answered: return the three-maker fallback + other + speech LAST.
        if !sourcesParsed && !agentsParsed {
            return fallback(instanceID: instanceID, voice: voice, acceptedKeys: acceptedKeys)
        }

        let isComplete = sourcesParsed && agentsParsed
        if !isComplete {
            needsOther = true
        }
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
        if let speech = speechEntry(for: voice, instanceID: instanceID, acceptedKeys: acceptedKeys) {
            ordered.append(speech)
        }
        return AIServiceDiscoveryResult(
            services: ordered,
            usedFallback: false,
            isComplete: isComplete,
            voice: voice
        )
    }
}

/// Persistence boundary for per-account AI-service consent, per-instance last-known services,
/// and per-instance speech-consent write state.
protocol AIConsentStoring: AnyObject {
    func acceptedKeys(forAccount accountID: String) -> Set<String>
    func lastKnownServices(accountID: String, instanceID: String) -> [AIServiceEntry]?
    func needsConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) -> Bool
    func hasCachedConsent(accountID: String, instanceID: String) -> Bool
    func hasCachedSpeechConsent(accountID: String, instanceID: String) -> Bool
    func recordConsent(accountID: String, instanceID: String, result: AIServiceDiscoveryResult)
    func updateLastKnownServices(accountID: String, instanceID: String, result: AIServiceDiscoveryResult)
    func noteAlreadyConsented(accountID: String, instanceID: String, result: AIServiceDiscoveryResult)

    func markVoiceConsentWritten(accountID: String, instanceID: String)
    func markVoiceConsentPendingWrite(accountID: String, instanceID: String)
    func clearVoiceConsentPendingWrite(accountID: String, instanceID: String)
    func hasPendingVoiceConsentWrite(accountID: String, instanceID: String) -> Bool
    func wasVoiceConsentWritten(accountID: String, instanceID: String) -> Bool
    /// Removes all persisted consent, cached service lists, and voice flags for `accountID`.
    func clearAccount(_ accountID: String)
    /// Removes all persisted consent, cached service lists, and voice flags for every account.
    func clearAll()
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
        let accepted = acceptedKeys(forAccount: accountID)
        let resolved = result.resolvedForAccount(acceptedKeys: accepted, instanceID: instanceID)
        if needsConsent(accountID: accountID, services: resolved.services) {
            return true
        }
        // The App's voice consent was previously written to this home, yet the home now reports
        // `consent: null` again — its disclosure revision was raised. Ask once more.
        if resolved.voice.isServerNotAsked && wasVoiceConsentWritten(accountID: accountID, instanceID: instanceID) {
            return true
        }
        if isVoiceDisclosureRaised(accountID: accountID, instanceID: instanceID) && resolved.includesSpeech {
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

    func hasCachedConsent(accountID: String, instanceID: String) -> Bool {
        guard !isVoiceDisclosureRaised(accountID: accountID, instanceID: instanceID),
              let known = lastKnownServices(accountID: accountID, instanceID: instanceID)
        else {
            return false
        }
        return !needsConsent(accountID: accountID, services: known)
    }

    /// True only when `hasCachedConsent` holds AND this account has explicitly accepted a
    /// speech-service entry for `(accountID, instanceID)` on this phone. Prevents a model-only
    /// sheet (e.g. when `/api/asr/status` failed) from releasing side-button voice uploads.
    func hasCachedSpeechConsent(accountID: String, instanceID: String) -> Bool {
        guard hasCachedConsent(accountID: accountID, instanceID: instanceID),
              let known = lastKnownServices(accountID: accountID, instanceID: instanceID)
        else {
            return false
        }
        let accepted = acceptedKeys(forAccount: accountID)
        return known.contains { $0.role == .speech && accepted.contains($0.key) }
    }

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
    /// Saves ONLY when BOTH `sources` and `agents` answered (`result.isComplete && !result.usedFallback`),
    /// so a partial hiccup never inserts `fallback:<instance>` and revokes the cached fast path / side button.
    func updateLastKnownServices(accountID: String, instanceID: String, result: AIServiceDiscoveryResult) {
        if result.voice.isServerNotAsked && wasVoiceConsentWritten(accountID: accountID, instanceID: instanceID) {
            setFlag(true, forKey: Self.voiceDisclosureRaisedKey, accountID: accountID, instanceID: instanceID)
            setFlag(false, forKey: Self.voiceWrittenKey, accountID: accountID, instanceID: instanceID)
        }
        guard result.isComplete, !result.usedFallback, !result.services.isEmpty else { return }
        let accepted = acceptedKeys(forAccount: accountID)
        let resolved = result.resolvedForAccount(acceptedKeys: accepted, instanceID: instanceID)
        saveLastKnown(accountID: accountID, instanceID: instanceID, services: resolved.services)
    }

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

    func clearAccount(_ accountID: String) {
        if var acceptedMap = defaults.dictionary(forKey: Self.acceptedServicesKey) as? [String: [String]] {
            acceptedMap.removeValue(forKey: accountID)
            if acceptedMap.isEmpty {
                defaults.removeObject(forKey: Self.acceptedServicesKey)
            } else {
                defaults.set(acceptedMap, forKey: Self.acceptedServicesKey)
            }
        }
        let prefix = "\(accountID)|"
        if let data = defaults.data(forKey: Self.lastKnownServicesKey),
           var map = try? JSONDecoder().decode([String: [AIServiceEntry]].self, from: data)
        {
            map = map.filter { !$0.key.hasPrefix(prefix) }
            if map.isEmpty {
                defaults.removeObject(forKey: Self.lastKnownServicesKey)
            } else if let encoded = try? JSONEncoder().encode(map) {
                defaults.set(encoded, forKey: Self.lastKnownServicesKey)
            }
        }
        for flagKey in [Self.voiceWrittenKey, Self.voicePendingWriteKey, Self.voiceDisclosureRaisedKey] {
            if let list = defaults.stringArray(forKey: flagKey) {
                let remaining = list.filter { !$0.hasPrefix(prefix) }
                if remaining.isEmpty {
                    defaults.removeObject(forKey: flagKey)
                } else {
                    defaults.set(remaining, forKey: flagKey)
                }
            }
        }
    }

    func clearAll() {
        for key in [
            Self.acceptedServicesKey,
            Self.lastKnownServicesKey,
            Self.voiceWrittenKey,
            Self.voicePendingWriteKey,
            Self.voiceDisclosureRaisedKey,
        ] {
            defaults.removeObject(forKey: key)
        }
    }

    /// Retains only `accountID`'s entries and removes any other account's stored consent/names.
    func retainOnlyAccount(_ accountID: String) {
        if var acceptedMap = defaults.dictionary(forKey: Self.acceptedServicesKey) as? [String: [String]] {
            let otherAccounts = acceptedMap.keys.filter { $0 != accountID }
            for other in otherAccounts {
                acceptedMap.removeValue(forKey: other)
            }
            if acceptedMap.isEmpty {
                defaults.removeObject(forKey: Self.acceptedServicesKey)
            } else {
                defaults.set(acceptedMap, forKey: Self.acceptedServicesKey)
            }
        }
        let prefix = "\(accountID)|"
        if let data = defaults.data(forKey: Self.lastKnownServicesKey),
           let map = try? JSONDecoder().decode([String: [AIServiceEntry]].self, from: data)
        {
            let kept = map.filter { $0.key.hasPrefix(prefix) }
            if kept.isEmpty {
                defaults.removeObject(forKey: Self.lastKnownServicesKey)
            } else if let encoded = try? JSONEncoder().encode(kept) {
                defaults.set(encoded, forKey: Self.lastKnownServicesKey)
            }
        }
        for flagKey in [Self.voiceWrittenKey, Self.voicePendingWriteKey, Self.voiceDisclosureRaisedKey] {
            if let list = defaults.stringArray(forKey: flagKey) {
                let kept = list.filter { $0.hasPrefix(prefix) }
                if kept.isEmpty {
                    defaults.removeObject(forKey: flagKey)
                } else {
                    defaults.set(kept, forKey: flagKey)
                }
            }
        }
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
