import Foundation
import XCTest
@testable import Avibe

@MainActor
final class HealthAccountStateTests: XCTestCase {
    private func makeInstance(
        id: String,
        name: String,
        host: String,
        relationship: String = "owner",
        available: Bool = true
    ) -> MobileInstance {
        MobileInstance(
            id: id,
            name: name,
            host: host,
            url: URL(string: "https://\(host)")!,
            relationship: relationship,
            ownerEmail: relationship == "owner" ? nil : "owner@example.com",
            available: available
        )
    }

    func testOwnerNotConnectedResolvesToOwnerNotConnectedForm() {
        let home = makeInstance(id: "inst-1", name: "Mac Studio", host: "home.avibe.bot", relationship: "owner")
        let (status, form) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-1",
                instances: [home],
                selectedInstanceID: "inst-1",
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )

        XCTAssertTrue(status.available)
        XCTAssertFalse(status.connected)
        XCTAssertNil(status.syncedInstanceID)
        XCTAssertNil(status.syncedInstanceName)
        XCTAssertTrue(status.canConnect)
        XCTAssertEqual(
            form,
            .ownerNotConnected(
                target: HealthConnectionTarget(
                    accountID: "acct-1",
                    instanceID: "inst-1",
                    name: "Mac Studio",
                    origin: "https://home.avibe.bot"
                ),
                metrics: HealthQueryWindow.metrics
            )
        )
    }

    func testOwnerConnectedResolvesToConnectedFormEvenWhenAnotherInstanceIsSelected() {
        let home = makeInstance(id: "inst-1", name: "Mac Studio", host: "home.avibe.bot", relationship: "owner")
        let team = makeInstance(id: "inst-2", name: "Team Avibe", host: "team.avibe.bot", relationship: "shared")
        let pairing = HealthAccountSnapshot.ConnectedPairing(
            accountID: "acct-1",
            instanceID: "inst-1",
            origin: "https://home.avibe.bot",
            confirmedMetrics: ["steps", "sleep"]
        )

        let (status, form) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-1",
                instances: [home, team],
                selectedInstanceID: "inst-2",
                connectedPairing: pairing,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )

        XCTAssertTrue(status.available)
        XCTAssertTrue(status.connected)
        XCTAssertEqual(status.syncedInstanceID, "inst-1")
        XCTAssertEqual(status.syncedInstanceName, "Mac Studio")
        XCTAssertEqual(
            form,
            .ownerConnected(
                target: HealthConnectionTarget(
                    accountID: "acct-1",
                    instanceID: "inst-1",
                    name: "Mac Studio",
                    origin: "https://home.avibe.bot"
                ),
                metrics: ["steps", "sleep"]
            )
        )
    }

    func testMemberResolvesToMemberFormWithCanConnectFalse() {
        let team = makeInstance(id: "inst-2", name: "Team Avibe", host: "team.avibe.bot", relationship: "shared")
        let (status, form) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-member",
                instances: [team],
                selectedInstanceID: "inst-2",
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )

        XCTAssertTrue(status.available)
        XCTAssertFalse(status.connected)
        XCTAssertFalse(status.canConnect)
        XCTAssertEqual(
            form,
            .member(
                target: HealthConnectionTarget(
                    accountID: "acct-member",
                    instanceID: "inst-2",
                    name: "Team Avibe",
                    origin: "https://team.avibe.bot"
                ),
                metrics: HealthQueryWindow.metrics
            )
        )
    }

    func testMemberSelectedStillPrefersOwnedAvibeWhenUserOwnsAnother() {
        let team = makeInstance(id: "inst-team", name: "Team Avibe", host: "team.avibe.bot", relationship: "shared")
        let own = makeInstance(id: "inst-own", name: "My Mac", host: "own.avibe.bot", relationship: "owner")
        let (status, form) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-reviewer",
                instances: [team, own],
                selectedInstanceID: "inst-team",
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )

        XCTAssertTrue(status.available)
        XCTAssertFalse(status.connected)
        XCTAssertTrue(status.canConnect)
        XCTAssertEqual(
            form,
            .ownerNotConnected(
                target: HealthConnectionTarget(
                    accountID: "acct-reviewer",
                    instanceID: "inst-own",
                    name: "My Mac",
                    origin: "https://own.avibe.bot"
                ),
                metrics: HealthQueryWindow.metrics
            )
        )
    }

    func testOfflineOwnedAvibeIsExcludedAndOnlineOwnedAvibeIsSelected() {
        let team = makeInstance(id: "inst-team", name: "Team", host: "team.avibe.bot", relationship: "shared", available: true)
        let offlineOwn = makeInstance(id: "inst-off", name: "Offline Mac", host: "off.avibe.bot", relationship: "owner", available: false)
        let onlineOwn = makeInstance(id: "inst-on", name: "Online Mac", host: "on.avibe.bot", relationship: "owner", available: true)

        let (s1, f1) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-1",
                instances: [team, offlineOwn, onlineOwn],
                selectedInstanceID: "inst-team",
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )
        XCTAssertTrue(s1.available && s1.canConnect)
        if case .ownerNotConnected(let target, _) = f1 {
            XCTAssertEqual(target.instanceID, "inst-on")
        } else {
            XCTFail("Expected online owned Avibe, got \(String(describing: f1))")
        }

        // When every owned Avibe is offline, the Apple Health row MUST remain visible on Account
        // with the owner sheet so Health functionality stays clearly indicated in the UI.
        let (s2, f2) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-1",
                instances: [offlineOwn],
                selectedInstanceID: "inst-off",
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )
        XCTAssertTrue(s2.available)
        XCTAssertFalse(s2.connected)
        XCTAssertTrue(s2.canConnect)
        if case .ownerNotConnected(let target, _) = f2 {
            XCTAssertEqual(target.instanceID, "inst-off")
        } else {
            XCTFail("Expected ownerNotConnected for offline owned Avibe, got \(String(describing: f2))")
        }
    }

    func testConnectedPairingFromAnotherAccountDoesNotLeak() {
        let home = makeInstance(id: "inst-1", name: "Mac Studio", host: "home.avibe.bot", relationship: "owner")
        let otherAccountPairing = HealthAccountSnapshot.ConnectedPairing(
            accountID: "acct-other",
            instanceID: "inst-1",
            origin: "https://home.avibe.bot",
            confirmedMetrics: ["steps"]
        )

        let (status, form) = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-current",
                instances: [home],
                selectedInstanceID: "inst-1",
                connectedPairing: otherAccountPairing,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )

        XCTAssertFalse(status.connected)
        XCTAssertNil(status.syncedInstanceName)
        if case .ownerNotConnected = form {
            // Expected
        } else {
            XCTFail("Expected ownerNotConnected, got \(String(describing: form))")
        }
    }

    func testUnavailableHealthKitOrEmptyInstancesYieldsUnavailable() {
        let home = makeInstance(id: "inst-1", name: "Mac Studio", host: "home.avibe.bot")
        let unavailable = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: false,
                accountID: "acct-1",
                instances: [home],
                selectedInstanceID: "inst-1",
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )
        XCTAssertFalse(unavailable.status.available)
        XCTAssertNil(unavailable.form)

        let empty = HealthAccountResolver.resolve(
            HealthAccountSnapshot(
                healthDataAvailable: true,
                accountID: "acct-1",
                instances: [],
                selectedInstanceID: nil,
                connectedPairing: nil,
                supportedMetrics: HealthQueryWindow.metrics
            )
        )
        XCTAssertFalse(empty.status.available)
        XCTAssertNil(empty.form)
    }

    func testHealthDraftStagingPreservesExistingDraftAndAvoidsDuplicates() {
        XCTAssertEqual(
            HealthDraftStaging.mergedDraft(existing: nil, prompt: "Connect Apple Health"),
            "Connect Apple Health"
        )
        XCTAssertEqual(
            HealthDraftStaging.mergedDraft(existing: "   ", prompt: "帮我连接 Apple 健康"),
            "帮我连接 Apple 健康"
        )
        XCTAssertEqual(
            HealthDraftStaging.mergedDraft(existing: "Check my calendar", prompt: "Connect Apple Health"),
            "Check my calendar\nConnect Apple Health"
        )
        XCTAssertEqual(
            HealthDraftStaging.mergedDraft(
                existing: "Check my calendar\nConnect Apple Health",
                prompt: "Connect Apple Health"
            ),
            "Check my calendar\nConnect Apple Health"
        )
        XCTAssertEqual(HealthDraftStaging.localizedConnectPrompt(language: "zh-Hans"), "帮我连接 Apple 健康")
        XCTAssertEqual(HealthDraftStaging.localizedConnectPrompt(language: "en"), "Connect Apple Health")
    }

    func testClassifySelfHealthConnectResponses() {
        let okReq = VoiceCaptureInstanceClient.Response(
            status: 200,
            json: ["request": ["id": "dreq_abc123"]],
            redirected: false
        )
        XCTAssertEqual(
            LiveAIServiceDiscoveryClient.classifySelfHealthConnect(okReq),
            .request(id: "dreq_abc123")
        )

        let already = VoiceCaptureInstanceClient.Response(
            status: 200,
            json: ["connected": true, "already_connected": true],
            redirected: false
        )
        XCTAssertEqual(
            LiveAIServiceDiscoveryClient.classifySelfHealthConnect(already),
            .alreadyConnected
        )

        let older404 = VoiceCaptureInstanceClient.Response(status: 404, json: nil, redirected: false)
        XCTAssertEqual(LiveAIServiceDiscoveryClient.classifySelfHealthConnect(older404), .olderHome)

        let older405 = VoiceCaptureInstanceClient.Response(status: 405, json: nil, redirected: false)
        XCTAssertEqual(LiveAIServiceDiscoveryClient.classifySelfHealthConnect(older405), .olderHome)

        let forbidden = VoiceCaptureInstanceClient.Response(status: 403, json: nil, redirected: false)
        XCTAssertEqual(LiveAIServiceDiscoveryClient.classifySelfHealthConnect(forbidden), .forbidden)

        let signIn = VoiceCaptureInstanceClient.Response(status: 401, json: nil, redirected: false)
        XCTAssertEqual(LiveAIServiceDiscoveryClient.classifySelfHealthConnect(signIn), .signInRequired)

        let unavailable = VoiceCaptureInstanceClient.Response(
            status: 409,
            json: ["code": "device_unavailable"],
            redirected: false
        )
        XCTAssertEqual(
            LiveAIServiceDiscoveryClient.classifySelfHealthConnect(unavailable),
            .unavailable(code: "device_unavailable")
        )
    }

    func testHealthSyncCoordinatorAccountStatusLinkOnlyGrantAndLegacyDevice() throws {
        let home = makeInstance(id: "inst-1", name: "Mac Studio", host: "home.avibe.bot", relationship: "owner")

        // 1. Link-only device WITHOUT a committed grant (e.g. after ambiguous consent response) -> NOT connected.
        do {
            let dir = FileManager.default.temporaryDirectory
                .appendingPathComponent("HealthStatusLinkNoGrant.\(UUID().uuidString)", isDirectory: true)
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: dir) }
            let store = try HealthDeviceStore(directory: dir)
            try store.update {
                $0.channelLink = "dev_1#epoch1"
                $0.channelGrant = nil
                $0.confirmedMetrics = []
            }
            let creds = HealthMemoryCredentials()
            creds.identity = HealthDeviceIdentity.linkOnly(
                installationID: "install-1",
                accountID: "acct-1",
                instanceID: "inst-1",
                instanceName: "Mac Studio",
                origin: "https://home.avibe.bot",
                deviceID: "dev_1",
                websiteDataStoreID: UUID()
            )
            let coordinator = HealthSyncCoordinator(credentials: creds, reader: HealthFakeReader(), directory: dir)
            let (status, form) = coordinator.accountStatus(
                accountID: "acct-1",
                instances: [home],
                selectedInstanceID: "inst-1",
                healthDataAvailable: true
            )
            XCTAssertTrue(status.available)
            XCTAssertFalse(status.connected)
            XCTAssertNil(status.syncedInstanceName)
            XCTAssertTrue(status.canConnect)
            if case .ownerNotConnected(let target, _) = form {
                XCTAssertEqual(target.instanceID, "inst-1")
            } else {
                XCTFail("Expected ownerNotConnected for ungranted link-only device, got \(String(describing: form))")
            }
        }

        // 2. Link-only device WITH a committed grant -> connected.
        do {
            let dir = FileManager.default.temporaryDirectory
                .appendingPathComponent("HealthStatusLinkGranted.\(UUID().uuidString)", isDirectory: true)
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: dir) }
            let store = try HealthDeviceStore(directory: dir)
            try store.update {
                $0.channelLink = "dev_1#epoch1"
                $0.channelGrant = "grant_committed_1"
                $0.confirmedMetrics = ["steps", "sleep"]
            }
            let creds = HealthMemoryCredentials()
            creds.identity = HealthDeviceIdentity.linkOnly(
                installationID: "install-1",
                accountID: "acct-1",
                instanceID: "inst-1",
                instanceName: "Mac Studio",
                origin: "https://home.avibe.bot",
                deviceID: "dev_1",
                websiteDataStoreID: UUID()
            )
            let coordinator = HealthSyncCoordinator(credentials: creds, reader: HealthFakeReader(), directory: dir)
            let (status, form) = coordinator.accountStatus(
                accountID: "acct-1",
                instances: [home],
                selectedInstanceID: "inst-1",
                healthDataAvailable: true
            )
            XCTAssertTrue(status.available)
            XCTAssertTrue(status.connected)
            XCTAssertEqual(status.syncedInstanceName, "Mac Studio")
            if case .ownerConnected(let target, let metrics) = form {
                XCTAssertEqual(target.instanceID, "inst-1")
                XCTAssertEqual(metrics, ["steps", "sleep"])
            } else {
                XCTFail("Expected ownerConnected for granted link-only device, got \(String(describing: form))")
            }
        }

        // 3. Old-style legacy device (`channelLink == nil`, released 4-metric nil scope) -> connected as today.
        do {
            let dir = FileManager.default.temporaryDirectory
                .appendingPathComponent("HealthStatusLegacy.\(UUID().uuidString)", isDirectory: true)
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: dir) }
            let store = try HealthDeviceStore(directory: dir)
            try store.update {
                $0.committedDeviceID = "dev_legacy"
                $0.channelLink = nil
                $0.channelGrant = nil
                $0.confirmedMetrics = nil
            }
            let creds = HealthMemoryCredentials()
            creds.identity = HealthDeviceIdentity(
                installationID: "install-legacy",
                accountID: "acct-1",
                instanceID: "inst-1",
                instanceName: "Mac Studio",
                origin: "https://home.avibe.bot",
                deviceID: "dev_legacy",
                credential: "legacy-bearer-token-value"
            )
            let coordinator = HealthSyncCoordinator(credentials: creds, reader: HealthFakeReader(), directory: dir)
            let (status, form) = coordinator.accountStatus(
                accountID: "acct-1",
                instances: [home],
                selectedInstanceID: "inst-1",
                healthDataAvailable: true
            )
            XCTAssertTrue(status.available)
            XCTAssertTrue(status.connected)
            XCTAssertEqual(status.syncedInstanceName, "Mac Studio")
            if case .ownerConnected(let target, let metrics) = form {
                XCTAssertEqual(target.instanceID, "inst-1")
                XCTAssertEqual(metrics, HealthQueryWindow.legacyMetrics)
            } else {
                XCTFail("Expected ownerConnected for legacy device, got \(String(describing: form))")
            }
        }
    }
}
