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

    func testParserUnnamedRelayShowsMakerOrOtherNeverAddress() throws {
        let sourcesJSON: [String: Any] = [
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
        ]
        let sourcesData = try JSONSerialization.data(withJSONObject: sourcesJSON)
        let agentsData = try JSONSerialization.data(withJSONObject: ["agents": []])
        let result = AIServiceDiscoveryParser.parse(
            sourcesData: sourcesData,
            agentsData: agentsData,
            instanceID: "inst-42"
        )

        XCTAssertFalse(result.usedFallback)
        XCTAssertEqual(result.services.count, 2)
        XCTAssertEqual(result.services[0], .vendor("openai", displayName: "OpenAI"))
        XCTAssertTrue(result.services[1].isFallbackOther)
        XCTAssertEqual(result.services[1].key, "fallback:inst-42")
        for service in result.services {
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
        XCTAssertEqual(unreadable.services.map(\.key), [
            "vendor:anthropic",
            "vendor:openai",
            "vendor:google",
            "fallback:inst-unreadable",
            "speech:organization",
        ])
    }

    func testVoiceObservationParsingPersonalOrgDeclinedAndOlderHome() throws {
        let personalSession = try JSONSerialization.data(withJSONObject: ["instance_kind": "personal"])
        let orgSession = try JSONSerialization.data(withJSONObject: ["instance_kind": "organization"])

        let notAsked = try JSONSerialization.data(withJSONObject: ["available": true, "consent": NSNull()])
        let obs1 = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: notAsked, sessionData: personalSession)
        XCTAssertTrue(obs1.showsSpeechRow)
        XCTAssertTrue(obs1.needsServerGrantWrite)
        XCTAssertEqual(AIServiceDiscoveryParser.speechEntry(for: obs1), .personalSpeech())

        let obsOrg = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: notAsked, sessionData: orgSession)
        XCTAssertTrue(obsOrg.showsSpeechRow)
        XCTAssertEqual(AIServiceDiscoveryParser.speechEntry(for: obsOrg), .organizationSpeech())

        let declined = try JSONSerialization.data(withJSONObject: ["available": true, "consent": "declined"])
        let obsDeclined = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: declined, sessionData: personalSession)
        XCTAssertFalse(obsDeclined.showsSpeechRow)
        XCTAssertFalse(obsDeclined.needsServerGrantWrite)

        let older = try JSONSerialization.data(withJSONObject: ["available": true])
        let obsOlder = AIServiceDiscoveryParser.parseVoiceObservation(asrStatusData: older, sessionData: personalSession)
        XCTAssertFalse(obsOlder.showsSpeechRow)
        XCTAssertFalse(obsOlder.needsServerGrantWrite)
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
                .custom(displayName: "New Relay"),
            ],
            usedFallback: false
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

        // 5. Selecting instance-2 (only already-accepted OpenAI) opens without prompting.
        _ = try appModel.mobileSessionCoordinator.selectInstance(id: "instance-2")
        try await waitUntil {
            if case .browser(let runtime) = appModel.route { return runtime.instance.id == "instance-2" }
            return false
        }
        XCTAssertNil(appModel.aiConsentPrompt)
    }

    func testAppModelAccountHealthOlderHomeStagesDraftWithoutSending() async throws {
        let discovery = StubAIServiceDiscovery()
        discovery.resultsByInstance["instance-1"] = AIServiceDiscoveryResult(
            services: [.vendor("openai", displayName: "OpenAI")],
            usedFallback: false
        )
        let healthAPI = StubHealthAccountAPI()
        healthAPI.connectOutcome = .olderHome

        let appModel = try await makeConsentAppModel(
            discovery: discovery,
            healthAPI: healthAPI,
            healthDataAvailable: true
        )
        appModel.aiConsentStore.recordConsent(
            accountID: "account-1",
            instanceID: "instance-1",
            result: discovery.resultsByInstance["instance-1"]!
        )

        let status = appModel.healthAccountStatus()
        XCTAssertTrue(status.available)
        XCTAssertFalse(status.connected)
        XCTAssertTrue(status.canConnect)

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
        XCTAssertEqual(healthAPI.connectCalls.count, 1)
        XCTAssertEqual(healthAPI.draftCalls.count, 1)
        XCTAssertEqual(healthAPI.draftCalls.first?.target.instanceID, "instance-1")
        XCTAssertFalse(healthAPI.draftCalls.first?.text.isEmpty ?? true)
    }

    private func makeConsentAppModel(
        discovery: StubAIServiceDiscovery,
        healthAPI: StubHealthAccountAPI = StubHealthAccountAPI(),
        healthDataAvailable: Bool = false,
        onGranted: @escaping @MainActor (String, String) async -> Void = { _, _ in }
    ) async throws -> AppModel {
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
                        }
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
            aiServiceDiscovery: discovery,
            aiConsentDiscoveryTimeout: .milliseconds(500),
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
        nil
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
    var releaseBarrier: WebsiteDataStoreReleaseBarrier? = nil
    var failures: [String] = []
    var dictationID: String = "test-dictation-id"
    var dedupeWindow: TimeInterval? = 3600

    func status() async throws -> VoiceCaptureInstanceClient.Status {
        statusCalls += 1
        return VoiceCaptureInstanceClient.Status(available: true, consent: .granted, dedupeWindow: 3600)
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
