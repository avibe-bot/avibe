import ActivityKit
import Foundation
import UserNotifications
import XCTest
@testable import Avibe

@MainActor
final class AIConsentTests: XCTestCase {
    // MARK: - Parser (Product 85992, iOS lead 85986/85995/86131, Gate Deputy 84962)

    func testParserMapsOfficialVendorsAndSkipsSearchSources() throws {
        let sourcesJSON: [String: Any] = [
            "sources": [
                [
                    "id": "src_1",
                    "vendor": "openai",
                    "display_name": "ChatGPT Plus",
                    "protocol": "openai_responses",
                    "base_url": NSNull(),
                ],
                [
                    "id": "src_2",
                    "vendor": "anthropic",
                    "display_name": "Claude Max",
                    "protocol": "anthropic",
                    "base_url": NSNull(),
                ],
                [
                    "id": "src_3",
                    "vendor": "gemini",
                    "display_name": "Gemini API",
                    "protocol": "google",
                    "base_url": NSNull(),
                ],
                [
                    "id": "src_4",
                    "vendor": "deepseek",
                    "display_name": "DeepSeek Official",
                    "protocol": "openai_chat",
                    "base_url": NSNull(),
                ],
                [
                    "id": "src_5",
                    "vendor": "tavily",
                    "display_name": "Tavily Search",
                    "protocol": "search",
                    "base_url": NSNull(),
                ],
            ]
        ]
        let sourcesData = try JSONSerialization.data(withJSONObject: sourcesJSON)
        let agentsData = try JSONSerialization.data(withJSONObject: ["agents": []])
        let result = AIServiceDiscoveryParser.parse(
            sourcesData: sourcesData,
            agentsData: agentsData,
            instanceID: "inst-1"
        )

        XCTAssertFalse(result.usedFallback)
        XCTAssertEqual(result.services.map(\.displayName), ["Anthropic", "OpenAI", "Google", "DeepSeek"])
        XCTAssertEqual(result.services.map(\.key), [
            "vendor:anthropic",
            "vendor:openai",
            "vendor:google",
            "vendor:deepseek",
        ])
    }

    func testParserOfficialBaseURLShowsMakerWhileCustomRelayShowsDisplayNameOnly() throws {
        let sourcesJSON: [String: Any] = [
            "sources": [
                [
                    "id": "src_official_with_url",
                    "vendor": "openai",
                    "display_name": "Work Key",
                    "protocol": "openai_responses",
                    "base_url": "https://api.openai.com/v1",
                ],
                [
                    "id": "src_relay1",
                    "vendor": "custom",
                    "display_name": "  Company\u{202E} Gateway \n",
                    "protocol": "openai_chat",
                    "base_url": "https://secret-internal.corp.example/v1",
                    "account_label": "ceo@corp.example",
                    "billing": "monthly",
                ],
                [
                    "id": "src_relay2",
                    "vendor": "anthropic",
                    "display_name": "Team Relay",
                    "protocol": "anthropic",
                    "base_url": "https://relay.private.example/v1",
                ],
            ]
        ]
        let sourcesData = try JSONSerialization.data(withJSONObject: sourcesJSON)
        let agentsData = try JSONSerialization.data(withJSONObject: ["agents": []])
        let result = AIServiceDiscoveryParser.parse(
            sourcesData: sourcesData,
            agentsData: agentsData,
            instanceID: "inst-1"
        )

        XCTAssertFalse(result.usedFallback)
        // Official OpenAI URL shows maker ("OpenAI"), not "Work Key"; non-official relays show display_name only.
        XCTAssertEqual(result.services.map(\.displayName), ["OpenAI", "Company Gateway", "Team Relay"])
        XCTAssertEqual(result.services.map(\.vendorID), ["openai", nil, nil])
        for service in result.services {
            XCTAssertFalse(service.displayName.contains("secret-internal"))
            XCTAssertFalse(service.displayName.contains("relay.private"))
            XCTAssertFalse(service.displayName.contains("api.openai.com"))
            XCTAssertFalse(service.displayName.contains("ceo@"))
        }
    }

    func testParserUnnamedOrKnownMakerNamedRelayAlwaysAddsOtherServicesNeverMakerAlone() throws {
        // Case 1: vendor openai + foreign relay address + default seeded name "OpenAI"
        let seededRelay = try JSONSerialization.data(withJSONObject: [
            "sources": [
                [
                    "id": "src_seeded_relay",
                    "vendor": "openai",
                    "display_name": "OpenAI",
                    "protocol": "openai_responses",
                    "base_url": "https://third-party-relay.example/v1",
                ],
            ]
        ])
        let emptyAgents = try JSONSerialization.data(withJSONObject: ["agents": []])
        let seededResult = AIServiceDiscoveryParser.parse(
            sourcesData: seededRelay,
            agentsData: emptyAgents,
            instanceID: "inst-42"
        )
        XCTAssertFalse(seededResult.usedFallback)
        XCTAssertEqual(seededResult.services.count, 2)
        XCTAssertEqual(seededResult.services[0].displayName, "OpenAI")
        XCTAssertNil(seededResult.services[0].vendorID)
        XCTAssertEqual(seededResult.services[0].key, "custom:inst-42:openai")
        XCTAssertTrue(seededResult.services[1].isFallbackOther)
        XCTAssertEqual(seededResult.services[1].key, "fallback:inst-42")

        // Case 2: vendor openai + foreign relay address + NO display_name -> never maker alone, never URL.
        let unnamedRelay = try JSONSerialization.data(withJSONObject: [
            "sources": [
                [
                    "id": "src_unnamed_openai",
                    "vendor": "openai",
                    "display_name": "   ",
                    "protocol": "openai_responses",
                    "base_url": "https://never-show-me.example/v1",
                ],
                [
                    "id": "src_unnamed_custom",
                    "vendor": "custom",
                    "display_name": "",
                    "protocol": "openai_chat",
                    "base_url": "https://also-never-show.example/v1",
                ],
            ]
        ])
        let unnamedResult = AIServiceDiscoveryParser.parse(
            sourcesData: unnamedRelay,
            agentsData: emptyAgents,
            instanceID: "inst-42"
        )

        XCTAssertFalse(unnamedResult.usedFallback)
        XCTAssertEqual(unnamedResult.services.count, 2)
        XCTAssertEqual(unnamedResult.services[0].displayName, "OpenAI")
        XCTAssertNil(unnamedResult.services[0].vendorID)
        XCTAssertEqual(unnamedResult.services[0].key, "custom:inst-42:openai")
        XCTAssertTrue(unnamedResult.services[1].isFallbackOther)
        XCTAssertEqual(unnamedResult.services[1].key, "fallback:inst-42")
        for service in unnamedResult.services {
            XCTAssertFalse(service.displayName.contains("never-show"))
            XCTAssertFalse(service.displayName.contains("also-never-show"))
        }
    }

    func testParserDirectBackendsRespectCLIPresenceAndBackendMakerNotModelMaker() throws {
        let sourcesData = try JSONSerialization.data(withJSONObject: ["sources": []])
        let agentsJSON: [String: Any] = [
            "agents": [
                [
                    // Antigravity serving a Claude model routes through Google, NOT Anthropic.
                    "backend": "antigravity",
                    "mode": "direct",
                    "backend_enabled": true,
                    "cli_present": true,
                    "catalog_models": [
                        ["id": "claude-opus-5", "models_dev_id": "anthropic/claude-opus-5"],
                    ],
                ],
                [
                    // cli_present == false must be skipped even with catalog_models.
                    "backend": "codex",
                    "mode": "direct",
                    "backend_enabled": true,
                    "cli_present": false,
                    "catalog_models": [
                        ["id": "gpt-6.1-terra", "models_dev_id": "openai/gpt-6.1-terra"],
                    ],
                ],
                [
                    // backend_enabled == false must be skipped.
                    "backend": "claude",
                    "mode": "direct",
                    "backend_enabled": false,
                    "cli_present": true,
                    "catalog_models": [
                        ["id": "claude-opus", "models_dev_id": "anthropic/claude-opus"],
                    ],
                ],
            ]
        ]
        let agentsData = try JSONSerialization.data(withJSONObject: agentsJSON)
        let result = AIServiceDiscoveryParser.parse(
            sourcesData: sourcesData,
            agentsData: agentsData,
            instanceID: "inst-1"
        )

        XCTAssertFalse(result.usedFallback)
        XCTAssertEqual(result.services, [.vendor("google", displayName: "Google")])
    }

    func testParserDirectOpenCodeUnknownModelMakerSetsOtherServices() throws {
        let sourcesData = try JSONSerialization.data(withJSONObject: ["sources": []])
        let agentsJSON: [String: Any] = [
            "agents": [
                [
                    "backend": "opencode",
                    "mode": "direct",
                    "backend_enabled": true,
                    "cli_present": true,
                    "catalog_models": [
                        ["id": "gpt-6", "models_dev_id": "openai/gpt-6"],
                        ["id": "mystery-model", "models_dev_id": "unknownvendor/mystery-1"],
                    ],
                ],
            ]
        ]
        let agentsData = try JSONSerialization.data(withJSONObject: agentsJSON)
        let result = AIServiceDiscoveryParser.parse(
            sourcesData: sourcesData,
            agentsData: agentsData,
            instanceID: "inst-7"
        )

        XCTAssertFalse(result.usedFallback)
        XCTAssertEqual(result.services.count, 2)
        XCTAssertEqual(result.services[0], .vendor("openai", displayName: "OpenAI"))
        XCTAssertTrue(result.services[1].isFallbackOther)
    }

    func testParserPartialReadSetsOtherServicesWhenEitherListMissing() throws {
        let sourcesData = try JSONSerialization.data(withJSONObject: [
            "sources": [
                ["id": "s1", "vendor": "anthropic", "display_name": "Claude", "protocol": "anthropic", "base_url": NSNull()],
            ]
        ])
        let agentsMissing = AIServiceDiscoveryParser.parse(
            sourcesData: sourcesData,
            agentsData: nil,
            instanceID: "inst-8"
        )
        XCTAssertFalse(agentsMissing.usedFallback)
        XCTAssertEqual(agentsMissing.services.count, 2)
        XCTAssertEqual(agentsMissing.services[0], .vendor("anthropic", displayName: "Anthropic"))
        XCTAssertTrue(agentsMissing.services[1].isFallbackOther)

        let agentsData = try JSONSerialization.data(withJSONObject: [
            "agents": [
                [
                    "backend": "vibey",
                    "mode": "hub",
                    "backend_enabled": true,
                    "catalog_models": [
                        ["id": "gpt-6.1-terra", "models_dev_id": "openai/gpt-6.1-terra"],
                    ],
                ],
            ]
        ])
        let sourcesMissing = AIServiceDiscoveryParser.parse(
            sourcesData: nil,
            agentsData: agentsData,
            instanceID: "inst-9"
        )
        XCTAssertFalse(sourcesMissing.usedFallback)
        XCTAssertEqual(sourcesMissing.services.count, 2)
        XCTAssertEqual(sourcesMissing.services[0], .vendor("openai", displayName: "OpenAI"))
        XCTAssertTrue(sourcesMissing.services[1].isFallbackOther)
    }

    func testParserBothEmptyShowsOnlyOtherAndSpeechNeverThreeMakers() throws {
        let emptySources = try JSONSerialization.data(withJSONObject: ["sources": []])
        let emptyAgents = try JSONSerialization.data(withJSONObject: ["agents": []])
        let personalVoice = AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .personal)

        let emptyResult = AIServiceDiscoveryParser.parse(
            sourcesData: emptySources,
            agentsData: emptyAgents,
            instanceID: "inst-empty",
            voice: personalVoice
        )
        XCTAssertFalse(emptyResult.usedFallback)
        // Order: other services first, speech service LAST — and NO invented 3 makers.
        XCTAssertEqual(emptyResult.services.map(\.key), [
            "fallback:inst-empty",
            "speech:alibaba_model_studio",
        ])

        // Neither list readable -> three makers + other + speech LAST.
        let orgVoice = AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .organization)
        let unreadable = AIServiceDiscoveryParser.parse(
            sourcesData: nil,
            agentsData: nil,
            instanceID: "inst-unreadable",
            voice: orgVoice
        )
        XCTAssertTrue(unreadable.usedFallback)
        XCTAssertFalse(unreadable.isComplete)
        XCTAssertEqual(unreadable.services.map(\.key), [
            "vendor:anthropic",
            "vendor:openai",
            "vendor:google",
            "fallback:inst-unreadable",
            "speech:organization:inst-unreadable",
        ])
    }

    func testVoiceObservationParsingPersonalOrgDeclinedAndOlderHome() throws {
        let personalSession = try JSONSerialization.data(withJSONObject: ["instance_kind": "personal"])
        let orgSession = try JSONSerialization.data(withJSONObject: ["instance_kind": "organization"])

        let notAsked = try JSONSerialization.data(withJSONObject: ["available": true, "consent": NSNull()])
        let obs1 = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: notAsked, sessionData: personalSession)
        XCTAssertTrue(obs1.showsSpeechRow(acceptedKeys: [], instanceID: "inst-1"))
        XCTAssertTrue(obs1.needsServerGrantWrite(speechKeyWasAlreadyAccepted: false))
        XCTAssertEqual(AIServiceDiscoveryParser.speechEntry(for: obs1, instanceID: "inst-1"), .personalSpeech())

        let obsOrg = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: notAsked, sessionData: orgSession)
        XCTAssertTrue(obsOrg.showsSpeechRow(acceptedKeys: [], instanceID: "inst-org"))
        XCTAssertEqual(
            AIServiceDiscoveryParser.speechEntry(for: obsOrg, instanceID: "inst-org"),
            .organizationSpeech(instanceID: "inst-org")
        )

        // Declined on home: shown & written when the speech key is NEW to this account;
        // omitted & untouched when already accepted earlier (turned off in Settings).
        let declined = try JSONSerialization.data(withJSONObject: ["available": true, "consent": "declined"])
        let obsDeclined = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: declined, sessionData: personalSession)
        XCTAssertTrue(obsDeclined.showsSpeechRow(acceptedKeys: [], instanceID: "inst-1"))
        XCTAssertTrue(obsDeclined.needsServerGrantWrite(speechKeyWasAlreadyAccepted: false))
        XCTAssertFalse(obsDeclined.showsSpeechRow(acceptedKeys: [AIServiceEntry.personalSpeech().key], instanceID: "inst-1"))
        XCTAssertFalse(obsDeclined.needsServerGrantWrite(speechKeyWasAlreadyAccepted: true))

        let older = try JSONSerialization.data(withJSONObject: ["available": true])
        let obsOlder = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: older, sessionData: personalSession)
        XCTAssertFalse(obsOlder.showsSpeechRow(acceptedKeys: [], instanceID: "inst-1"))
        XCTAssertFalse(obsOlder.needsServerGrantWrite(speechKeyWasAlreadyAccepted: false))

        // Unreadable `/api/session` (`.unknown`) must NEVER show "your organization's speech service"
        // or write speech consent; the page asks as today.
        let obsUnknown = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: notAsked, sessionData: nil)
        XCTAssertEqual(obsUnknown.instanceKind, .unknown)
        XCTAssertFalse(obsUnknown.showsSpeechRow(acceptedKeys: [], instanceID: "inst-1"))
        XCTAssertFalse(obsUnknown.needsServerGrantWrite(speechKeyWasAlreadyAccepted: false))
        XCTAssertNil(AIServiceDiscoveryParser.speechEntry(for: obsUnknown, instanceID: "inst-1"))
    }

    func testSignOutClearsAllStoredAIConsentAndSourceNames() {
        let suite = "AIConsentSignOutTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        let res = AIServiceDiscoveryResult(
            services: [
                .vendor("openai", displayName: "OpenAI"),
                .custom(displayName: "Someone Elses Private Relay", instanceID: "inst-shared"),
            ],
            usedFallback: false,
            isComplete: true
        )
        store.recordConsent(accountID: "acct-1", instanceID: "inst-shared", result: res)
        store.markVoiceConsentWritten(accountID: "acct-1", instanceID: "inst-shared")
        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-1", instanceID: "inst-shared"))

        store.clearAccount("acct-1")
        XCTAssertFalse(store.hasCachedConsent(accountID: "acct-1", instanceID: "inst-shared"))
        XCTAssertTrue(store.acceptedKeys(forAccount: "acct-1").isEmpty)
        XCTAssertNil(store.lastKnownServices(accountID: "acct-1", instanceID: "inst-shared"))
        XCTAssertFalse(store.wasVoiceConsentWritten(accountID: "acct-1", instanceID: "inst-shared"))
        XCTAssertNil(defaults.object(forKey: AIConsentStore.acceptedServicesKey))
        XCTAssertNil(defaults.object(forKey: AIConsentStore.lastKnownServicesKey))
        XCTAssertNil(defaults.object(forKey: AIConsentStore.voiceWrittenKey))
    }

    func testCustomRelayAndOrganizationSpeechKeysAreScopedPerAvibe() {
        let suite = "AIConsentScopingTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        let avibe1 = AIServiceDiscoveryResult(
            services: [
                .vendor("openai", displayName: "OpenAI"),
                .custom(displayName: "Relay", instanceID: "inst-1"),
                .organizationSpeech(instanceID: "inst-1"),
            ],
            usedFallback: false,
            isComplete: true
        )
        store.recordConsent(accountID: "acct-1", instanceID: "inst-1", result: avibe1)

        // Same maker on inst-2 does not ask again.
        let avibe2MakerOnly = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        XCTAssertFalse(store.needsConsent(accountID: "acct-1", instanceID: "inst-2", result: avibe2MakerOnly))

        // Same relay name on inst-2 IS another company -> must ask again.
        let avibe2Relay = AIServiceDiscoveryResult(
            services: [.custom(displayName: "Relay", instanceID: "inst-2")],
            usedFallback: false,
            isComplete: true
        )
        XCTAssertTrue(store.needsConsent(accountID: "acct-1", instanceID: "inst-2", result: avibe2Relay))

        // Another organization's speech service on inst-2 -> must ask again.
        let avibe2OrgSpeech = AIServiceDiscoveryResult(
            services: [.organizationSpeech(instanceID: "inst-2")],
            usedFallback: false,
            isComplete: true
        )
        XCTAssertTrue(store.needsConsent(accountID: "acct-1", instanceID: "inst-2", result: avibe2OrgSpeech))
    }

    func testPartialBackgroundRefreshDoesNotRevokeCachedConsentOrSideButton() {
        let suite = "AIConsentPartialRefreshTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        let complete = AIServiceDiscoveryResult(
            services: [.vendor("anthropic", displayName: "Anthropic"), .vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        store.recordConsent(accountID: "acct-1", instanceID: "inst-1", result: complete)
        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-1", instanceID: "inst-1"))

        // Partial read (`sources` ok, `agents` failed -> isComplete == false, carries fallback:<inst-1>):
        // must NOT overwrite lastKnownServices or break cached consent.
        let partial = AIServiceDiscoveryResult(
            services: [.vendor("anthropic", displayName: "Anthropic"), .otherServices(instanceID: "inst-1")],
            usedFallback: false,
            isComplete: false
        )
        store.updateLastKnownServices(accountID: "acct-1", instanceID: "inst-1", result: partial)
        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-1", instanceID: "inst-1"))
        XCTAssertEqual(store.lastKnownServices(accountID: "acct-1", instanceID: "inst-1"), complete.services)
    }

    // MARK: - Store (per account, per service name, per-Avibe fallback, disclosure revision)

    func testConsentStoreIsScopedByAccountAndServiceNameAndDetectsRaisedVoiceDisclosure() {
        let suite = "AIConsentStoreTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        let voiceNotAsked = AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .personal)
        let avibe1 = AIServiceDiscoveryResult(
            services: [
                .vendor("anthropic", displayName: "Anthropic"),
                .vendor("openai", displayName: "OpenAI"),
                .personalSpeech(),
            ],
            usedFallback: false,
            voice: voiceNotAsked
        )
        XCTAssertFalse(store.hasCachedConsent(accountID: "acct-a", instanceID: "inst-1"))
        XCTAssertTrue(store.needsConsent(accountID: "acct-a", instanceID: "inst-1", result: avibe1))

        store.recordConsent(accountID: "acct-a", instanceID: "inst-1", result: avibe1)
        store.markVoiceConsentWritten(accountID: "acct-a", instanceID: "inst-1")
        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-a", instanceID: "inst-1"))

        // If the home later reports `consent: null` again after it was written, its disclosure
        // revision was raised — ask once more!
        XCTAssertTrue(store.needsConsent(accountID: "acct-a", instanceID: "inst-1", result: avibe1))

        // Background refresh observing raised disclosure invalidates cached fast path for next open.
        store.updateLastKnownServices(accountID: "acct-a", instanceID: "inst-1", result: avibe1)
        XCTAssertFalse(store.hasCachedConsent(accountID: "acct-a", instanceID: "inst-1"))

        // Another account must still consent independently.
        XCTAssertFalse(store.hasCachedConsent(accountID: "acct-b", instanceID: "inst-1"))
    }

    func testFallbackConsentIsPerAvibeAndBackgroundRefreshUpdatesForNextOpen() {
        let suite = "AIConsentStoreFallbackTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        let fallback1 = AIServiceDiscoveryParser.fallback(instanceID: "inst-1")
        let fallback2 = AIServiceDiscoveryParser.fallback(instanceID: "inst-2")
        store.recordConsent(accountID: "acct-a", instanceID: "inst-1", result: fallback1)

        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-a", instanceID: "inst-1"))
        XCTAssertTrue(store.needsConsent(accountID: "acct-a", instanceID: "inst-2", result: fallback2))

        let refreshedWithRelay = AIServiceDiscoveryResult(
            services: [
                .vendor("openai", displayName: "OpenAI"),
                .custom(displayName: "New Relay", instanceID: "inst-1"),
            ],
            usedFallback: false,
            isComplete: true
        )
        store.updateLastKnownServices(accountID: "acct-a", instanceID: "inst-1", result: refreshedWithRelay)
        XCTAssertFalse(store.hasCachedConsent(accountID: "acct-a", instanceID: "inst-1"))

        // A later transient fallback refresh must never wipe the known concrete services.
        store.updateLastKnownServices(accountID: "acct-a", instanceID: "inst-1", result: fallback1)
        XCTAssertEqual(
            store.lastKnownServices(accountID: "acct-a", instanceID: "inst-1"),
            refreshedWithRelay.services
        )
    }

    // MARK: - VoiceCaptureController side-button outbox preservation

    func testVoiceCaptureParksTakeWhenAIConsentIsRequiredAndSendsAfterConsent() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("VoiceAIConsentTests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        var aiConsentNeeded = true
        let fakeInstance = StubVoiceInstance()
        let fakeAudio = try StubVoiceAudio(directory: tempDir)
        let outbox = VoiceCaptureOutbox(directory: tempDir.appendingPathComponent("outbox", isDirectory: true))
        var presentedUnsentCount = 0
        let target = VoiceCaptureTarget(
            accountID: "acct-1",
            instanceID: "inst-1",
            origin: WebOrigin.parseConfigured("https://home.avibe.bot")!,
            storeIdentifier: UUID()
        )
        var now = Date(timeIntervalSince1970: 1_800_000_000)

        let env = VoiceCaptureEnvironment(
            target: { target },
            makeInstance: { _, _ in fakeInstance },
            makeAudio: { _ in fakeAudio },
            microphoneAllowed: { true },
            activitiesEnabled: { true },
            requestActivity: { _ in StubVoiceActivity() },
            existingActivities: { [] },
            discardLeftoverAudio: {},
            postFailureNotice: { _ in },
            pressContext: { "background cold" },
            isInFront: { false },
            untilActive: {},
            captureStarted: { _ in },
            presentInFront: { _, _ in },
            endProcessAfterBackgroundCapture: { false },
            processEverShown: { false },
            otherWorkInFlight: { nil },
            waitBeforeEnding: {},
            holdWhileEnding: { {} },
            endProcess: {},
            noteEndDecision: { _ in },
            holdWhileRetrying: { {} },
            noteEarlier: { _ in },
            earlier: { [] },
            dropEarlier: { _ in },
            outbox: outbox,
            scheduleUnsentNotice: { _ in },
            presentUnsent: { _, _, _ in presentedUnsentCount += 1 },
            unsentAlertIsShown: { false },
            sayInFront: { _ in },
            now: { now },
            sleep: { _ in },
            waitsForConfirmation: { false },
            aiConsentRequired: { _ in aiConsentNeeded }
        )

        let controller = VoiceCaptureController(environment: env)
        _ = await controller.beginPress()
        let started = await controller.startTake(inFront: false)
        XCTAssertEqual(started, .started)

        XCTAssertEqual(fakeInstance.statusCalls, 0)
        XCTAssertEqual(fakeInstance.transcribeCalls, 0)
        XCTAssertEqual(fakeInstance.postCalls, 0)

        now = now.addingTimeInterval(3)
        let kept = await controller.finish(send: true)
        XCTAssertTrue(kept)
        XCTAssertEqual(fakeInstance.statusCalls, 0)
        XCTAssertEqual(fakeInstance.transcribeCalls, 0)
        XCTAssertEqual(fakeInstance.postCalls, 0)
        XCTAssertEqual(outbox.entries().count, 1)
        XCTAssertEqual(outbox.entries().first?.reason, VoiceCaptureAttributes.Reason.aiConsent.rawValue)

        await controller.activated()
        XCTAssertEqual(presentedUnsentCount, 0)
        XCTAssertEqual(outbox.entries().count, 1)
        XCTAssertEqual(fakeInstance.postCalls, 0)

        aiConsentNeeded = false
        await controller.aiConsentGranted(accountID: "acct-1", instanceID: "inst-1")
        XCTAssertEqual(fakeInstance.statusCalls, 1)
        XCTAssertEqual(fakeInstance.transcribeCalls, 1)
        XCTAssertEqual(fakeInstance.postCalls, 1)
        XCTAssertEqual(outbox.entries().count, 0)
    }

    func testVoiceRetrySkipsUnconsentedInstanceAndSendsEligibleOtherInstanceTake() async throws {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("VoiceRetryOtherInstance-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }

        let outbox = VoiceCaptureOutbox(directory: tempDir.appendingPathComponent("outbox", isDirectory: true))
        let targetA = VoiceCaptureTarget(
            accountID: "acct-1",
            instanceID: "inst-unconsented",
            origin: WebOrigin.parseConfigured("https://a.avibe.bot")!,
            storeIdentifier: UUID()
        )
        let targetB = VoiceCaptureTarget(
            accountID: "acct-1",
            instanceID: "inst-consented",
            origin: WebOrigin.parseConfigured("https://b.avibe.bot")!,
            storeIdentifier: UUID()
        )
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let audioA = tempDir.appendingPathComponent("a.m4a")
        let audioB = tempDir.appendingPathComponent("b.m4a")
        try Data([0x01, 0x02]).write(to: audioA)
        try Data([0x03, 0x04]).write(to: audioB)
        try outbox.add(
            VoiceOutboxEntry(
                id: UUID(), sequence: 1, createdAt: now.addingTimeInterval(-3600),
                spokenAt: now.addingTimeInterval(-3600),
                accountID: targetA.accountID, instanceID: targetA.instanceID,
                origin: targetA.origin.serialized, storeIdentifier: targetA.storeIdentifier,
                dictationID: "dict-a", capture: "0", timing: "", inBackground: true,
                reason: VoiceCaptureAttributes.Reason.aiConsent.rawValue
            ),
            movingAudioFrom: audioA
        )
        try outbox.add(
            VoiceOutboxEntry(
                id: UUID(), sequence: 2, createdAt: now.addingTimeInterval(-3500),
                spokenAt: now.addingTimeInterval(-3500),
                accountID: targetB.accountID, instanceID: targetB.instanceID,
                origin: targetB.origin.serialized, storeIdentifier: targetB.storeIdentifier,
                dictationID: "dict-b", capture: "0", timing: "", inBackground: true,
                reason: VoiceCaptureAttributes.Reason.offline.rawValue
            ),
            movingAudioFrom: audioB
        )

        let instanceA = StubVoiceInstance()
        let instanceB = StubVoiceInstance()
        let env = VoiceCaptureEnvironment(
            target: { targetB },
            makeInstance: { target, _ in target.instanceID == "inst-unconsented" ? instanceA : instanceB },
            makeAudio: { _ in try StubVoiceAudio(directory: tempDir) },
            microphoneAllowed: { true },
            activitiesEnabled: { true },
            requestActivity: { _ in StubVoiceActivity() },
            existingActivities: { [] },
            discardLeftoverAudio: {},
            postFailureNotice: { _ in },
            pressContext: { "front warm" },
            isInFront: { true },
            untilActive: {},
            captureStarted: { _ in },
            presentInFront: { _, _ in },
            endProcessAfterBackgroundCapture: { false },
            processEverShown: { true },
            otherWorkInFlight: { nil },
            waitBeforeEnding: {},
            holdWhileEnding: { {} },
            endProcess: {},
            noteEndDecision: { _ in },
            holdWhileRetrying: { {} },
            noteEarlier: { _ in },
            earlier: { [] },
            dropEarlier: { _ in },
            outbox: outbox,
            scheduleUnsentNotice: { _ in },
            presentUnsent: { _, _, answer in answer(true) },
            unsentAlertIsShown: { false },
            sayInFront: { _ in },
            now: { now },
            sleep: { _ in },
            waitsForConfirmation: { false },
            aiConsentRequired: { $0.instanceID == "inst-unconsented" }
        )

        let controller = VoiceCaptureController(environment: env)
        await controller.restoreOutbox()
        await controller.sendKept(.retry, showSending: true)

        // Take A stays parked untouched; take B sends cleanly.
        XCTAssertEqual(instanceA.postCalls, 0)
        XCTAssertEqual(instanceB.postCalls, 1)
        XCTAssertEqual(outbox.entries().map(\.instanceID), ["inst-unconsented"])
    }

    func testSideButtonAfterDecliningInSettingsDiscardsWithConsentReasonNotParked() async throws {
        let suite = "VoiceDeclinedRealStore.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        // 1. User agreed to models + speech on this phone.
        let initial = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI"), .personalSpeech()],
            usedFallback: false,
            isComplete: true,
            voice: AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .personal)
        )
        store.recordConsent(accountID: "acct-1", instanceID: "inst-1", result: initial)
        store.markVoiceConsentWritten(accountID: "acct-1", instanceID: "inst-1")

        // 2. Later, user turns speech off in Settings (home reports `consent: "declined"`),
        //    and a background refresh saves the models-only list without the speech row.
        let afterDecline = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true,
            voice: AIVoiceObservation(available: true, consent: .declined, instanceKind: .personal)
        )
        store.updateLastKnownServices(accountID: "acct-1", instanceID: "inst-1", result: afterDecline)
        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-1", instanceID: "inst-1"))

        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("VoiceDeclinedTest-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let outbox = VoiceCaptureOutbox(directory: tempDir.appendingPathComponent("outbox", isDirectory: true))
        let fakeInstance = StubVoiceInstance()
        fakeInstance.consentAnswer = .declined
        let fakeAudio = try StubVoiceAudio(directory: tempDir)
        let activity = StubVoiceActivity()
        let target = VoiceCaptureTarget(
            accountID: "acct-1",
            instanceID: "inst-1",
            origin: WebOrigin.parseConfigured("https://home.avibe.bot")!,
            storeIdentifier: UUID()
        )
        var now = Date(timeIntervalSince1970: 1_800_000_000)

        let env = VoiceCaptureEnvironment(
            target: { target },
            makeInstance: { _, _ in fakeInstance },
            makeAudio: { _ in fakeAudio },
            microphoneAllowed: { true },
            activitiesEnabled: { true },
            requestActivity: { _ in activity },
            existingActivities: { [] },
            discardLeftoverAudio: {},
            postFailureNotice: { _ in },
            pressContext: { "background cold" },
            isInFront: { false },
            untilActive: {},
            captureStarted: { _ in },
            presentInFront: { _, _ in },
            endProcessAfterBackgroundCapture: { false },
            processEverShown: { false },
            otherWorkInFlight: { nil },
            waitBeforeEnding: {},
            holdWhileEnding: { {} },
            endProcess: {},
            noteEndDecision: { _ in },
            holdWhileRetrying: { {} },
            noteEarlier: { _ in },
            earlier: { [] },
            dropEarlier: { _ in },
            outbox: outbox,
            scheduleUnsentNotice: { _ in },
            presentUnsent: { _, _, _ in },
            unsentAlertIsShown: { false },
            sayInFront: { _ in },
            now: { now },
            sleep: { _ in },
            waitsForConfirmation: { false },
            aiConsentRequired: { !store.hasCachedConsent(accountID: $0.accountID, instanceID: $0.instanceID) }
        )

        let controller = VoiceCaptureController(environment: env)
        _ = await controller.beginPress()
        let started = await controller.startTake(inFront: false)
        XCTAssertEqual(started, .started)
        now = now.addingTimeInterval(2)
        _ = await controller.finish(send: true)

        // Ends with reason `.consent`, keeps NOTHING in outbox, never parked as `.aiConsent`.
        try await waitUntil { activity.currentState?.reason == .consent }
        XCTAssertEqual(activity.currentState?.reason, .consent)
        XCTAssertEqual(outbox.entries().count, 0)
        XCTAssertEqual(fakeInstance.transcribeCalls, 0)
        XCTAssertEqual(fakeInstance.postCalls, 0)
    }

    func testSideButtonStillSendsAfterBackgroundRefreshWhereOnlyASRStatusFailed() async throws {
        let suite = "VoiceASRFailRealStore.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = AIConsentStore(defaults: defaults)

        // 1. User agreed to all (models + speech).
        let initial = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI"), .personalSpeech()],
            usedFallback: false,
            isComplete: true,
            voice: AIVoiceObservation(available: true, consent: .granted, instanceKind: .personal)
        )
        store.recordConsent(accountID: "acct-1", instanceID: "inst-1", result: initial)
        store.markVoiceConsentWritten(accountID: "acct-1", instanceID: "inst-1")

        // 2. Background refresh reads both model lists cleanly (`isComplete: true`) while
        //    only `/api/asr/status` fails (`voice: .unavailable`), saving models without speech.
        let asrFailedRefresh = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true,
            voice: .unavailable
        )
        store.updateLastKnownServices(accountID: "acct-1", instanceID: "inst-1", result: asrFailedRefresh)
        XCTAssertTrue(store.hasCachedConsent(accountID: "acct-1", instanceID: "inst-1"))

        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("VoiceASRFailTest-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tempDir) }
        let outbox = VoiceCaptureOutbox(directory: tempDir.appendingPathComponent("outbox", isDirectory: true))
        let fakeInstance = StubVoiceInstance()
        let fakeAudio = try StubVoiceAudio(directory: tempDir)
        let target = VoiceCaptureTarget(
            accountID: "acct-1",
            instanceID: "inst-1",
            origin: WebOrigin.parseConfigured("https://home.avibe.bot")!,
            storeIdentifier: UUID()
        )
        var now = Date(timeIntervalSince1970: 1_800_000_000)

        let env = VoiceCaptureEnvironment(
            target: { target },
            makeInstance: { _, _ in fakeInstance },
            makeAudio: { _ in fakeAudio },
            microphoneAllowed: { true },
            activitiesEnabled: { true },
            requestActivity: { _ in StubVoiceActivity() },
            existingActivities: { [] },
            discardLeftoverAudio: {},
            postFailureNotice: { _ in },
            pressContext: { "background cold" },
            isInFront: { false },
            untilActive: {},
            captureStarted: { _ in },
            presentInFront: { _, _ in },
            endProcessAfterBackgroundCapture: { false },
            processEverShown: { false },
            otherWorkInFlight: { nil },
            waitBeforeEnding: {},
            holdWhileEnding: { {} },
            endProcess: {},
            noteEndDecision: { _ in },
            holdWhileRetrying: { {} },
            noteEarlier: { _ in },
            earlier: { [] },
            dropEarlier: { _ in },
            outbox: outbox,
            scheduleUnsentNotice: { _ in },
            presentUnsent: { _, _, _ in },
            unsentAlertIsShown: { false },
            sayInFront: { _ in },
            now: { now },
            sleep: { _ in },
            waitsForConfirmation: { false },
            aiConsentRequired: { !store.hasCachedConsent(accountID: $0.accountID, instanceID: $0.instanceID) }
        )

        let controller = VoiceCaptureController(environment: env)
        _ = await controller.beginPress()
        let started = await controller.startTake(inFront: false)
        XCTAssertEqual(started, .started)
        now = now.addingTimeInterval(2)
        _ = await controller.finish(send: true)

        XCTAssertEqual(fakeInstance.statusCalls, 1)
        XCTAssertEqual(fakeInstance.transcribeCalls, 1)
        XCTAssertEqual(fakeInstance.postCalls, 1)
        XCTAssertEqual(outbox.entries().count, 0)
    }

    // MARK: - AppModel pre-open gate, voice-consent write, retry & never-over-declined

    func testAppModelGatesOpenWritesVoiceConsentOnceAndNeverOverwritesDeclined() async throws {
        let discovery = StubAIServiceDiscovery()
        let voiceNotAsked = AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .personal)
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [
                .vendor("anthropic", displayName: "Anthropic"),
                .vendor("openai", displayName: "OpenAI"),
                .personalSpeech(),
            ],
            usedFallback: false,
            voice: voiceNotAsked
        )
        discovery.resultsByInstance["instance-2"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false
        )

        var grantedEvents: [(String, String)] = []
        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            onGranted: { accountID, instanceID in
                grantedEvents.append((accountID, instanceID))
            }
        )

        // 1. Selecting instance-1 keeps the list visible and opens the consent prompt.
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil { appModel.aiConsentPrompt != nil }
        XCTAssertEqual(appModel.aiConsentPrompt?.instanceName, "One")
        XCTAssertTrue(appModel.aiConsentPrompt?.includesSpeech == true)
        XCTAssertEqual(appModel.route, .onboarding(.instances))
        XCTAssertEqual(appModel.runtimeIdentity, 0)

        // 2. "Not Now" writes NOTHING to `/api/asr/consent` and loads nothing.
        appModel.answerAIConsent(false)
        XCTAssertNil(appModel.aiConsentPrompt)
        XCTAssertEqual(discovery.voiceGrantCalls.count, 0)
        XCTAssertEqual(appModel.route, .onboarding(.instances))

        // 3. Re-opening and saying "Agree and Continue" when voice write fails marks pending write
        //    and still opens the runtime cleanly.
        discovery.grantVoiceShouldSucceed = false
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(true)
        try await waitUntil {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-1" }
            return false
        }
        XCTAssertEqual(discovery.voiceGrantCalls, ["instance-1"])
        XCTAssertTrue(appModel.aiConsentStore.hasPendingVoiceConsentWrite(accountID: "account-1", instanceID: "instance-1"))
        try await waitUntil { grantedEvents.count == 1 }

        // 4. Next open when home reports `consent: "declined"` (user turned speech off in Settings)
        //    must NEVER retry `PUT /api/asr/consent` and clears pending write.
        discovery.grantVoiceShouldSucceed = true
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [
                .vendor("anthropic", displayName: "Anthropic"),
                .vendor("openai", displayName: "OpenAI"),
            ],
            usedFallback: false,
            voice: AIVoiceObservation(available: true, consent: .declined, instanceKind: .personal)
        )
        let callsBeforeDeclined = discovery.calls.count
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil {
            discovery.calls.count > callsBeforeDeclined
                && !appModel.aiConsentStore.hasPendingVoiceConsentWrite(accountID: "account-1", instanceID: "instance-1")
        }
        XCTAssertEqual(discovery.voiceGrantCalls, ["instance-1"])

        // 5. Selecting instance-2 (only already-accepted OpenAI) opens without prompting
        //    and still releases any parked voice takes for instance-2.
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-2")
        try await waitUntil {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-2" }
            return false
        }
        XCTAssertNil(appModel.aiConsentPrompt)
        try await waitUntil { grantedEvents.contains { $0.1 == "instance-2" } }
    }

    func testAgreeOpensImmediatelyWithoutWaitingForHangingVoiceDelivery() async throws {
        let discovery = StubAIServiceDiscovery()
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        var voiceTaskStarted = false
        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            onGranted: { _, _ in
                voiceTaskStarted = true
                // Simulate a voice delivery that hangs indefinitely.
                try? await Task.sleep(for: .seconds(60))
            }
        )

        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(true)

        // The Avibe must open immediately rather than waiting behind voice delivery.
        try await waitUntil(timeout: .seconds(2)) {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-1" }
            return false
        }
        try await waitUntil(timeout: .seconds(2)) { voiceTaskStarted }
    }

    func testDeclinedSpeechNewToAccountWritesOnAgreeAndSuccessfulRetryDoesNotLookLikeRaisedDisclosure() async throws {
        let discovery = StubAIServiceDiscovery()
        // Home starts with consent: "declined", and this account has NEVER accepted speech on this phone.
        let declinedVoice = AIVoiceObservation(available: true, consent: .declined, instanceKind: .personal)
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true,
            voice: declinedVoice
        )
        let appModel = try await makeConsentAppModel(discovery: discovery)

        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil { appModel.aiConsentPrompt != nil }
        XCTAssertTrue(appModel.aiConsentPrompt?.includesSpeech == true)
        appModel.answerAIConsent(true)
        try await waitUntil {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-1" }
            return false
        }
        // Accepting a sheet whose speech row was NEW to the account writes grant even over declined.
        XCTAssertEqual(discovery.voiceGrantCalls, ["instance-1"])

        // Now test Codex finding 3: failed initial write -> successful background retry on next open
        // must NOT mark disclosure raised!
        discovery.grantVoiceShouldSucceed = false
        let notAskedVoice = AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .personal)
        discovery.resultsByInstance["instance-2"] = AIServiceDiscoveryResult(
            services: [.vendor("anthropic", displayName: "Anthropic"), .personalSpeech()],
            usedFallback: false,
            isComplete: true,
            voice: notAskedVoice
        )
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-2")
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(true)
        try await waitUntil {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-2" }
            return false
        }
        XCTAssertTrue(appModel.aiConsentStore.hasPendingVoiceConsentWrite(accountID: "account-1", instanceID: "instance-2"))

        // Second open triggers background retry which succeeds; cached consent must remain TRUE.
        discovery.grantVoiceShouldSucceed = true
        let callsBefore = discovery.calls.count
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-2")
        try await waitUntil {
            discovery.calls.count > callsBefore
                && appModel.aiConsentStore.wasVoiceConsentWritten(accountID: "account-1", instanceID: "instance-2")
        }
        XCTAssertTrue(appModel.aiConsentStore.hasCachedConsent(accountID: "account-1", instanceID: "instance-2"))
    }

    func testNotificationAndShortcutGateNotNowLoadsNothingAndAgreePreservesConversationPath() async throws {
        let discovery = StubAIServiceDiscovery()
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI"), .personalSpeech()],
            usedFallback: false,
            isComplete: true,
            voice: AIVoiceObservation(available: true, consent: .notAsked, instanceKind: .personal)
        )
        let appModel = try await makeConsentAppModel(discovery: discovery)

        // 1. Notification tap -> Not Now -> list in view, nothing loaded, zero writes.
        NotificationCenter.default.post(
            name: .avibePushNotificationTapped,
            object: nil,
            userInfo: [
                "payload": [
                    "avibe": [
                        "account_id": "account-1",
                        "instance_origin": "https://instance-one.example",
                        "url": "/chat/ses_from_push",
                    ]
                ]
            ]
        )
        try await waitUntil { appModel.aiConsentPrompt != nil }
        XCTAssertEqual(appModel.route, .onboarding(.instances))
        XCTAssertEqual(appModel.runtimeIdentity, 0)
        appModel.answerAIConsent(false)
        XCTAssertEqual(appModel.route, .onboarding(.instances))
        XCTAssertEqual(appModel.runtimeIdentity, 0)
        XCTAssertTrue(discovery.voiceGrantCalls.isEmpty)

        // 2. App Shortcut (Open Main Bot) -> Not Now -> list in view, nothing loaded, zero writes.
        appModel.openSelectedInstance(path: OpenMainBotIntent.path)
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(false)
        XCTAssertEqual(appModel.route, .onboarding(.instances))
        XCTAssertEqual(appModel.runtimeIdentity, 0)
        XCTAssertTrue(discovery.voiceGrantCalls.isEmpty)

        // 3. Shortcut again -> Agree -> opens `.browser` with runtimeIdentity == 1 (matching
        //    pendingPushOpened's reserved identity) and writes speech consent once.
        appModel.openSelectedInstance(path: OpenMainBotIntent.path)
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(true)
        try await waitUntil {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-1" }
            return false
        }
        XCTAssertEqual(appModel.runtimeIdentity, 1)
        XCTAssertEqual(discovery.voiceGrantCalls, ["instance-1"])
    }

    func testAccountHealthBeforeFirstOpenContinuesOnceLinkArrivesAndNotNowForgetsIt() async throws {
        // Verify draft revision extraction (both nested `draft` and top-level shapes).
        let nested = LiveAIServiceDiscoveryClient.extractDraftState(
            from: ["draft": ["text": "hello", "updated_at": "2027-01-02T12:00:00Z"]]
        )
        XCTAssertEqual(nested.text, "hello")
        XCTAssertEqual(nested.updatedAt, "2027-01-02T12:00:00Z")

        let discovery = StubAIServiceDiscovery()
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        let healthAPI = StubHealthAccountAPI()
        let requestID = "dreq_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        let displayID = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        let linkEpoch = "cccccccccccccccccccccccccccccccc"
        healthAPI.connectOutcome = .request(id: requestID)

        let linkStore = MemoryDeviceLinkStore()
        let channel = FakeDeviceChannel()
        // A held poll takes time; answered at once, the poll loop never leaves the main actor.
        channel.latency = .milliseconds(100)
        let deadline = ISO8601DateFormatter().string(from: Date().addingTimeInterval(600))
        let leaseExpires = ISO8601DateFormatter().string(from: Date().addingTimeInterval(60))
        channel.respond = { request in
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: ["device_channel": 1, "device_id": "dev_1", "link_epoch": linkEpoch],
                    retryAfter: nil
                )
            case .claim:
                if request.body?["request_id"] as? String == requestID {
                    return DeviceChannelResponse(
                        status: 200,
                        body: [
                            "device_channel": 1,
                            "requests": [
                                [
                                    "id": requestID,
                                    "operation": "health.connect",
                                    "instance_id": "instance-1",
                                    "device_id": "dev_1",
                                    "link_epoch": linkEpoch,
                                    "generation": 1,
                                    "lease_token": "lease-token-first-0123456789abcdef",
                                    "deadline_at": deadline,
                                    "lease_expires_at": leaseExpires,
                                    "display_id": displayID,
                                    "args": [
                                        "metrics": ["steps", "sleep"],
                                        "confirmed_metrics": [] as [String],
                                        "replaces_device_name": "Previous iPhone",
                                    ],
                                ]
                            ],
                        ],
                        retryAfter: nil
                    )
                }
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "requests": []], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "ok": true], retryAfter: nil)
            }
        }
        let healthDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("HealthFirstOpenTest.\(UUID().uuidString)", isDirectory: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: healthDir) }
        let healthSync = HealthSyncCoordinator(directory: healthDir)

        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            healthAPI: healthAPI,
            healthSync: healthSync,
            deviceLinkStore: linkStore,
            deviceChannelClient: channel,
            healthDataAvailable: true
        )

        // Part A: No link at Allow -> opens Avibe -> user taps "Not Now" at "Before you start"
        // -> pending Health connect is FORGOTTEN; a later open + link asks NOTHING of Health.
        let open1 = Task { @MainActor in await appModel.openHealthFromAccount() }
        try await waitUntil { appModel.accountHealthSheet != nil }
        appModel.confirmAccountHealthConnect()
        _ = await open1.value
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(false)
        XCTAssertEqual(healthAPI.connectCalls.count, 0)

        // Later open + link arrival must ask NOTHING of Health since Not Now forgot it.
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(true)
        try await waitUntil {
            if case .browser(let rt) = appModel.route { return rt.instance.id == "instance-1" }
            return false
        }
        linkStore.records = [
            DeviceLinkRecord(
                accountID: "account-1",
                instanceID: "instance-1",
                origin: "https://instance-one.example",
                installationID: "install-first-open",
                current: DeviceLinkCredential(
                    bearer: "bearer-first-open-AAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    deviceID: "dev_1",
                    linkEpoch: linkEpoch,
                    shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]
        NotificationCenter.default.post(name: UIApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertEqual(healthAPI.connectCalls.count, 0)

        // Part B: Clear link & consent so we start before first opening again; tap Allow,
        // agree at "Before you start", then link becomes usable -> exactly ONE
        // `requestSelfHealthConnect` goes out and claims it.
        linkStore.records = []
        appModel.aiConsentStore.clearAccount("account-1")
        appModel.showInstances()
        let open2 = Task { @MainActor in await appModel.openHealthFromAccount() }
        try await waitUntil { appModel.accountHealthSheet != nil }
        appModel.confirmAccountHealthConnect()
        _ = await open2.value
        try await waitUntil { appModel.aiConsentPrompt != nil }
        appModel.answerAIConsent(true)
        try await waitUntil {
            if case .browser(let rt) = appModel.route { return rt.instance.id == "instance-1" }
            return false
        }
        // Now the phone's device link to instance-1 becomes usable and sends its manifest.
        linkStore.records = [
            DeviceLinkRecord(
                accountID: "account-1",
                instanceID: "instance-1",
                origin: "https://instance-one.example",
                installationID: "install-first-open",
                current: DeviceLinkCredential(
                    bearer: "bearer-first-open-AAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    deviceID: "dev_1",
                    linkEpoch: linkEpoch,
                    shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]
        NotificationCenter.default.post(name: UIApplication.didBecomeActiveNotification, object: nil)
        try await waitUntil(timeout: .seconds(5)) {
            healthAPI.connectCalls.count == 1 && healthSync.consent?.replacesName == "Previous iPhone"
        }
        XCTAssertEqual(healthAPI.connectCalls.count, 1)
        healthSync.answerConsent(false)
    }

    func testAccountHealthOverOpenAvibeDismissesAccountAndShowsReplacementSheet() async throws {
        let discovery = StubAIServiceDiscovery()
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        let healthAPI = StubHealthAccountAPI()
        let requestID = "dreq_0123456789abcdef0123456789abcdef"
        let displayID = "0123456789abcdef0123456789abcdef"
        let linkEpoch = "fedcba9876543210fedcba9876543210"
        healthAPI.connectOutcome = .request(id: requestID)

        let linkStore = MemoryDeviceLinkStore()
        linkStore.records = [
            DeviceLinkRecord(
                accountID: "account-1",
                instanceID: "instance-1",
                origin: "https://instance-one.example",
                installationID: "install-health-replace",
                current: DeviceLinkCredential(
                    bearer: "bearer-replace-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    deviceID: "dev_1",
                    linkEpoch: linkEpoch,
                    shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]
        let channel = FakeDeviceChannel()
        // A held poll takes time; answered at once, the poll loop never leaves the main actor.
        channel.latency = .milliseconds(100)
        let deadline = ISO8601DateFormatter().string(from: Date().addingTimeInterval(600))
        let leaseExpires = ISO8601DateFormatter().string(from: Date().addingTimeInterval(60))
        channel.respond = { request in
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: ["device_channel": 1, "device_id": "dev_1", "link_epoch": linkEpoch],
                    retryAfter: nil
                )
            case .claim:
                if request.body?["request_id"] as? String == requestID {
                    return DeviceChannelResponse(
                        status: 200,
                        body: [
                            "device_channel": 1,
                            "requests": [
                                [
                                    "id": requestID,
                                    "operation": "health.connect",
                                    "instance_id": "instance-1",
                                    "device_id": "dev_1",
                                    "link_epoch": linkEpoch,
                                    "generation": 1,
                                    "lease_token": "lease-token-replace-0123456789abcdef",
                                    "deadline_at": deadline,
                                    "lease_expires_at": leaseExpires,
                                    "display_id": displayID,
                                    "args": [
                                        "metrics": ["steps", "sleep"],
                                        "confirmed_metrics": [] as [String],
                                        "replaces_device_name": "Old iPhone 15",
                                    ],
                                ]
                            ],
                        ],
                        retryAfter: nil
                    )
                }
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "requests": []], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "ok": true], retryAfter: nil)
            }
        }

        let healthDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("HealthReplaceAccountTest.\(UUID().uuidString)", isDirectory: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: healthDir) }
        let healthSync = HealthSyncCoordinator(directory: healthDir)

        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            healthAPI: healthAPI,
            healthSync: healthSync,
            deviceLinkStore: linkStore,
            deviceChannelClient: channel,
            healthDataAvailable: true
        )
        appModel.aiConsentStore.recordConsent(
            accountID: "account-1",
            instanceID: "instance-1",
            result: discovery.resultsByInstance["instance-1"]!
        )

        // Open instance-1, then present Account over it (as tapping the avatar does).
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-1")
        try await waitUntil {
            if case .browser(let rt) = appModel.route { return rt.instance.id == "instance-1" }
            return false
        }
        appModel.showAccount()
        XCTAssertTrue(appModel.route.coversRuntime)

        // Open Apple Health from Account and tap Allow and Continue.
        let openTask = Task { @MainActor in
            await appModel.openHealthFromAccount()
        }
        try await waitUntil { appModel.accountHealthSheet != nil }
        appModel.confirmAccountHealthConnect()

        // The Account sheet must dismiss so RootView's HealthConsentHost is uncovered,
        // and the second sheet naming the replaced phone ("Old iPhone 15") must appear.
        try await waitUntil(timeout: .seconds(5)) {
            !appModel.route.coversRuntime && healthSync.consent?.replacesName == "Old iPhone 15"
        }
        XCTAssertEqual(healthSync.consent?.replacesName, "Old iPhone 15")
        XCTAssertFalse(appModel.route.coversRuntime)

        // Declining the replacement sheet settles cleanly and finishes the account open task.
        healthSync.answerConsent(false)
        _ = await openTask.value
    }

    func testAccountHealthSourceChangedPreservesContextForSecondClaimAndShowsSheetThenCleansUp() async throws {
        let discovery = StubAIServiceDiscovery()
        let openaiOnly = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        discovery.resultsByInstance["instance-1"] = openaiOnly
        discovery.resultsByInstance["instance-shared"] = openaiOnly

        let healthAPI = StubHealthAccountAPI()
        let requestID = "dreq_11223344556677889900aabbccddeeff"
        let displayID1 = "11111111111111111111111111111111"
        let displayID2 = "22222222222222222222222222222222"
        let linkEpoch = "33333333333333333333333333333333"
        healthAPI.connectOutcome = .request(id: requestID)
        healthAPI.approvalAnswers = [.sourceChanged]

        let linkStore = MemoryDeviceLinkStore()
        linkStore.records = [
            DeviceLinkRecord(
                accountID: "account-1",
                instanceID: "instance-1",
                origin: "https://instance-one.example",
                installationID: "install-source-changed",
                current: DeviceLinkCredential(
                    bearer: "bearer-source-changed-AAAAAAAAAAAAAAAAAAAAAAAA",
                    deviceID: "dev_1",
                    linkEpoch: linkEpoch,
                    shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]

        let channel = FakeDeviceChannel()
        // A held poll takes time; answered at once, the poll loop never leaves the main actor.
        channel.latency = .milliseconds(100)
        let deadline = ISO8601DateFormatter().string(from: Date().addingTimeInterval(600))
        let leaseExpires = ISO8601DateFormatter().string(from: Date().addingTimeInterval(60))
        var claimCount = 0
        channel.respond = { request in
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: ["device_channel": 1, "device_id": "dev_1", "link_epoch": linkEpoch],
                    retryAfter: nil
                )
            case .claim:
                if request.body?["request_id"] as? String == requestID || claimCount == 1 {
                    claimCount += 1
                    let isSecond = claimCount >= 2
                    let args: [String: Any] = isSecond
                        ? [
                            "metrics": ["steps", "sleep"],
                            "confirmed_metrics": [] as [String],
                            "replaces_device_name": "Updated iPhone",
                        ]
                        : [
                            "metrics": ["steps", "sleep"],
                            "confirmed_metrics": [] as [String],
                        ]
                    return DeviceChannelResponse(
                        status: 200,
                        body: [
                            "device_channel": 1,
                            "requests": [
                                [
                                    "id": requestID,
                                    "operation": "health.connect",
                                    "instance_id": "instance-1",
                                    "device_id": "dev_1",
                                    "link_epoch": linkEpoch,
                                    "generation": claimCount,
                                    "lease_token": "lease-token-sc-\(claimCount)-0123456789abcdef",
                                    "deadline_at": deadline,
                                    "lease_expires_at": leaseExpires,
                                    "display_id": isSecond ? displayID2 : displayID1,
                                    "args": args,
                                ]
                            ],
                        ],
                        retryAfter: nil
                    )
                }
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "requests": []], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "ok": true], retryAfter: nil)
            }
        }

        let healthDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("HealthSourceChangedTest.\(UUID().uuidString)", isDirectory: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: healthDir) }
        let healthSync = HealthSyncCoordinator(
            credentials: HealthMemoryCredentials(),
            reader: HealthFakeReader(),
            directory: healthDir
        )

        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            healthAPI: healthAPI,
            healthSync: healthSync,
            deviceLinkStore: linkStore,
            deviceChannelClient: channel,
            healthDataAvailable: true,
            includeSharedInstance: true
        )
        appModel.aiConsentStore.recordConsent(accountID: "account-1", instanceID: "instance-1", result: openaiOnly)
        appModel.aiConsentStore.recordConsent(accountID: "account-1", instanceID: "instance-shared", result: openaiOnly)

        // Select the SHARED Avibe so selectedInstance != owned instance-1.
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-shared")
        try await waitUntil {
            if case .browser(let rt) = appModel.route { return rt.instance.id == "instance-shared" }
            return false
        }
        appModel.showAccount()

        // Account resolves owned instance-1 even while instance-shared is selected.
        let openTask = Task { @MainActor in await appModel.openHealthFromAccount() }
        try await waitUntil { appModel.accountHealthSheet != nil }
        appModel.confirmAccountHealthConnect()

        // 1st claim skips the sheet (pre-approved), gets `source_changed` from approval,
        // and triggers `.claimAgain`. The Account context stays alive so the 2nd claim
        // targets owned `instance-1` (NOT `instance-shared`) and shows the refreshed sheet.
        try await waitUntil(timeout: .seconds(5)) {
            healthSync.consent?.target.instanceID == "instance-1"
                && healthSync.consent?.displayID == displayID2
        }
        XCTAssertEqual(healthSync.consent?.target.instanceID, "instance-1")
        XCTAssertEqual(healthSync.consent?.replacesName, "Updated iPhone")
        XCTAssertEqual(healthAPI.approvalCalls.count, 1)

        // Once the 2nd claim finishes, the Account context is cleared and targetProvider
        // returns the selected shared Avibe again.
        healthSync.answerConsent(false)
        _ = await openTask.value
        try await waitUntil(timeout: .seconds(5)) {
            healthSync.targetProvider?()?.instanceID == "instance-shared"
        }
        XCTAssertEqual(healthSync.targetProvider?()?.instanceID, "instance-shared")
    }

    func testAppModelAccountHealthOlderHomeStagesDraftWithoutSending() async throws {
        let discovery = StubAIServiceDiscovery()
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false,
            isComplete: true
        )
        let healthAPI = StubHealthAccountAPI()
        healthAPI.connectOutcome = .olderHome
        let linkStore = MemoryDeviceLinkStore()
        linkStore.records = [
            DeviceLinkRecord(
                accountID: "account-1",
                instanceID: "instance-1",
                origin: "https://instance-one.example",
                installationID: "install-older-home",
                current: DeviceLinkCredential(
                    bearer: "bearer-older-home-AAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    deviceID: "dev_1",
                    linkEpoch: "11111111111111111111111111111111",
                    shellVersion: "2.0 (100)"
                ),
                candidate: nil
            )
        ]

        // The home confirms the kept link: only a confirmed one is asked over.
        let channel = FakeDeviceChannel()
        channel.latency = .milliseconds(100)
        channel.respond = { request in
            switch request.path {
            case .manifest:
                return DeviceChannelResponse(
                    status: 200,
                    body: [
                        "device_channel": 1,
                        "device_id": "dev_1",
                        "link_epoch": "11111111111111111111111111111111",
                    ],
                    retryAfter: nil
                )
            case .claim:
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "requests": []], retryAfter: nil)
            default:
                return DeviceChannelResponse(status: 200, body: ["device_channel": 1, "ok": true], retryAfter: nil)
            }
        }

        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            healthAPI: healthAPI,
            deviceLinkStore: linkStore,
            deviceChannelClient: channel,
            healthDataAvailable: true
        )
        try await waitUntil { channel.requests.contains { $0.path == .manifest } }
        try await Task.sleep(for: .milliseconds(300))
        appModel.aiConsentStore.recordConsent(
            accountID: "account-1",
            instanceID: "instance-1",
            result: discovery.resultsByInstance["instance-1"]!
        )

        let status = appModel.healthAccountStatus()
        XCTAssertTrue(status.available)
        XCTAssertFalse(status.connected)
        XCTAssertTrue(status.canConnect)

        // 1. Account-page Health connect on an older home stages the draft and opens Main Bot.
        let openTask = Task { @MainActor in
            await appModel.openHealthFromAccount()
        }
        try await waitUntil { appModel.accountHealthSheet != nil }
        if case .ownerNotConnected(let target, _) = appModel.accountHealthSheet {
            XCTAssertEqual(target.instanceID, "instance-1")
        } else {
            XCTFail("Expected ownerNotConnected sheet, got \(String(describing: appModel.accountHealthSheet))")
        }

        appModel.confirmAccountHealthConnect()
        _ = await openTask.value
        try await waitUntil { healthAPI.draftCalls.count == 1 }
        XCTAssertEqual(healthAPI.draftCalls.count, 1)
        XCTAssertEqual(healthAPI.draftCalls.first?.target.instanceID, "instance-1")
        XCTAssertFalse(healthAPI.draftCalls.first?.text.isEmpty ?? true)
    }

    private func makeConsentAppModel(
        discovery: StubAIServiceDiscovery,
        healthAPI: StubHealthAccountAPI? = nil,
        healthSync: HealthSyncCoordinator? = nil,
        deviceLinkStore: DeviceLinkStoring? = nil,
        deviceChannelClient: DeviceChannelRequesting? = nil,
        healthDataAvailable: Bool = false,
        includeSharedInstance: Bool = false,
        onGranted: @escaping @MainActor (String, String) async -> Void = { _, _ in }
    ) async throws -> AppModel {
        let healthAPI = healthAPI ?? StubHealthAccountAPI()
        let sharedJSON = includeSharedInstance
            ? """
                        ,
                        {
                          "id": "instance-shared",
                          "name": "Shared Team",
                          "host": "shared.example",
                          "url": "https://shared.example",
                          "relationship": "shared",
                          "owner_email": "teammate@example.com",
                          "available": true
                        }
            """
            : ""
        let server = try LocalHTTPServer { request in
            switch (request.method, request.path) {
            case ("GET", "/api/config/auth"):
                return .json("{}")
            case ("GET", "/api/mobile/session"):
                return .json(
                    """
                    {
                      "account": {
                        "id": "account-1",
                        "email": "max@example.com"
                      },
                      "instances": [
                        {
                          "id": "instance-1",
                          "name": "One",
                          "host": "instance-one.example",
                          "url": "https://instance-one.example",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        },
                        {
                          "id": "instance-2",
                          "name": "Two",
                          "host": "instance-two.example",
                          "url": "https://instance-two.example",
                          "relationship": "owner",
                          "owner_email": "max@example.com",
                          "available": true
                        }\(sharedJSON)
                      ]
                    }
                    """
                )
            default:
                return .status(404)
            }
        }
        let baseURL = try await server.start()
        addTeardownBlock { server.stop() }
        let suite = "AIConsentAppModelTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        addTeardownBlock { defaults.removePersistentDomain(forName: suite) }
        let scheduleDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("AIConsentSchedule.\(UUID().uuidString)", isDirectory: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: scheduleDir) }
        let appModel = AppModel(
            defaults: defaults,
            controlPlane: MobileControlPlaneConfiguration(testBaseURL: baseURL),
            pushKeychain: InMemoryPushKeychainStore(),
            pushGenerationStore: InMemoryPushGenerationStore(),
            pushInstallationMarker: InMemoryPushInstallationMarkerStore(),
            pushNotificationCenter: AIConsentTestNotificationCenter(),
            systemScheduleStore: FileSystemSystemScheduleStore(
                fileURL: scheduleDir.appendingPathComponent("ledger.json")
            ),
            runtimeOpenTiming: WebKitReadiness.LaunchTolerantTiming(),
            badgeCenter: AIConsentTestBadgeCenter(),
            healthSync: healthSync,
            deviceLinkStore: deviceLinkStore,
            deviceChannelClient: deviceChannelClient,
            deviceResultStore: DeviceResultMemoryStore(),
            deviceChannelEnabled: deviceChannelClient != nil,
            aiServiceDiscovery: discovery,
            aiConsentFirstDiscoveryTimeout: .milliseconds(500),
            aiConsentDiscoveryTimeout: .milliseconds(500),
            accountSheetDismissDelay: .zero,
            onAIConsentGranted: onGranted,
            healthAccountAPI: healthAPI,
            healthDataAvailable: { healthDataAvailable }
        )
        try await waitUntil(timeout: WebKitReadiness.launchedTransportOperation) {
            appModel.mobileSessionCoordinator.currentAccount?.id == "account-1"
                && appModel.route == .onboarding(.instances)
        }
        return appModel
    }

    private func waitUntil(
        timeout: Duration = .seconds(5),
        condition: @escaping @MainActor () -> Bool
    ) async throws {
        let deadline = ContinuousClock.now.advanced(by: timeout)
        while !condition() {
            if ContinuousClock.now >= deadline {
                XCTFail("Timed out waiting for condition")
                return
            }
            try await Task.sleep(for: .milliseconds(25))
        }
    }
}

@MainActor
private final class StubAIServiceDiscovery: AIServiceDiscovering {
    var resultsByInstance: [String: AIServiceDiscoveryResult] = [:]
    var calls: [(accountID: String, instanceID: String, allowSessionBootstrap: Bool)] = []
    var voiceGrantCalls: [String] = []
    var grantVoiceShouldSucceed = true

    func discover(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        allowSessionBootstrap: Bool,
        prepareRoute: (@MainActor () async -> Void)?,
        timeout: Duration
    ) async -> AIServiceDiscoveryResult {
        calls.append((accountID, instanceID, allowSessionBootstrap))
        return resultsByInstance[instanceID] ?? AIServiceDiscoveryParser.fallback(instanceID: instanceID)
    }

    func grantVoiceConsent(
        accountID: String,
        instanceID: String,
        origin: WebOrigin,
        storeIdentifier: UUID,
        timeout: Duration
    ) async -> Bool {
        voiceGrantCalls.append(instanceID)
        return grantVoiceShouldSucceed
    }
}

@MainActor
private final class StubHealthAccountAPI: HealthAccountAPIClient {
    var connectOutcome: SelfHealthConnectOutcome = .olderHome
    var connectCalls: [VoiceCaptureTarget] = []
    var draftCalls: [(target: VoiceCaptureTarget, text: String)] = []
    var approvalAnswers: [HealthPageAnswer?] = []
    var approvalCalls: [(id: String, displayID: String)] = []

    func requestSelfHealthConnect(
        target: VoiceCaptureTarget,
        timeout: TimeInterval
    ) async -> SelfHealthConnectOutcome {
        connectCalls.append(target)
        return connectOutcome
    }

    func requestSelfHealthApproval(
        target: VoiceCaptureTarget,
        id: String,
        metrics: [String],
        displayID: String,
        timeout: TimeInterval
    ) async -> HealthPageAnswer? {
        approvalCalls.append((id, displayID))
        if !approvalAnswers.isEmpty {
            return approvalAnswers.removeFirst()
        }
        return nil
    }

    func stageMainBotHealthDraft(
        target: VoiceCaptureTarget,
        text: String,
        timeout: TimeInterval
    ) async -> Bool {
        draftCalls.append((target, text))
        return true
    }
}

private final class AIConsentTestNotificationCenter: PushNotificationCentering {
    func authorizationStatus() async -> UNAuthorizationStatus { .notDetermined }
    func deliveredNotifications() async -> [PushNotificationCenterEntry] { [] }
    func pendingNotificationRequests() async -> [PushNotificationCenterEntry] { [] }
    func removeDeliveredNotifications(withIdentifiers identifiers: [String]) {}
    func removePendingNotificationRequests(withIdentifiers identifiers: [String]) {}
}

private final class AIConsentTestBadgeCenter: AppBadgeCentering {
    func badgeAllowed() async -> Bool { false }
    func setBadgeCount(_ count: Int) async throws {}
}

@MainActor
private final class StubVoiceInstance: VoiceCaptureInstance {
    var statusCalls = 0
    var transcribeCalls = 0
    var postCalls = 0
    var consentAnswer: VoiceCaptureInstanceClient.Status.Consent = .granted
    var releaseBarrier: WebsiteDataStoreReleaseBarrier? = nil
    var failures: [String] = []
    var dictationID: String = "test-dictation-id"
    var dedupeWindow: TimeInterval? = 3600

    func status() async throws -> VoiceCaptureInstanceClient.Status {
        statusCalls += 1
        return VoiceCaptureInstanceClient.Status(available: true, consent: consentAnswer, dedupeWindow: 3600)
    }

    func transcribe(audio: Data, name: String, mime: String) async throws -> String {
        transcribeCalls += 1
        return "Hello from side button"
    }

    func mainBotMessagesPath() async throws -> String {
        "/api/sessions/ses_main/messages"
    }

    func postMessage(
        _ text: String,
        to sessionPath: String,
        capture: String?,
        timing: String?,
        earlier: String?,
        spokenAt: String?
    ) async throws {
        postCalls += 1
    }

    func close() {}
}

private final class StubVoiceAudio: VoiceCaptureAudio {
    let url: URL
    let firstAudioAt: Date? = Date()
    let firstAudioLate = false
    let report: String? = "rec[stub]"
    var onInputLost: (() -> Void)?

    init(directory: URL) throws {
        url = directory.appendingPathComponent("take.m4a")
        try Data([0x01, 0x02, 0x03, 0x04]).write(to: url)
    }

    func prepare(_ candidate: VoiceCaptureSessionCandidate) throws {}
    func start() throws {}
    func stop() -> TimeInterval { 2.5 }
    func discard() { try? FileManager.default.removeItem(at: url) }
}

@MainActor
private final class StubVoiceActivity: VoiceCaptureActivityHandle {
    let id = UUID().uuidString
    var currentState: VoiceCaptureAttributes.ContentState?

    func update(_ state: VoiceCaptureAttributes.ContentState) async {
        currentState = state
    }

    func end(
        _ state: VoiceCaptureAttributes.ContentState?,
        dismissal: ActivityUIDismissalPolicy
    ) async {
        currentState = state
    }
}
