import Darwin
import Foundation
import HealthKit
import Security
import SwiftUI
import WebKit
import XCTest
@testable import Avibe

/// All credentials are in memory, all files belong to mkdtemp, and HTTP only
/// reaches the existing loopback fixture. No HealthKit store is constructed.
final class HealthSyncTests: XCTestCase {
    // Contract: sequence and pending payloads survive process death together.
    // Regression: an in-memory counter reuses a sequence after relaunch; the
    // aggregation tests cannot exercise the durable device/outbox boundary.
    func testSequenceAndOutboxSurviveReopenAndAreExcludedFromBackup() throws {
        let directory = try temporaryDirectory()
        let store = try HealthDeviceStore(directory: directory)
        XCTAssertEqual(try store.nextSequence(), 1)
        let id = try store.enqueue(["device_seq": 1, "items": [], "failures": []])
        let reopened = try HealthDeviceStore(directory: directory)
        XCTAssertEqual(reopened.state.sequence, 1)
        XCTAssertEqual(reopened.state.uploads, [id])
        XCTAssertTrue(FileManager.default.fileExists(atPath: reopened.file(id).path))
        XCTAssertEqual(
            try directory.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup,
            true
        )
        XCTAssertEqual(try reopened.nextSequence(), 2)
        XCTAssertEqual(try HealthDeviceStore(directory: directory).state.sequence, 2)
        try reopened.removeUpload(id)
        XCTAssertTrue(try HealthDeviceStore(directory: directory).state.uploads.isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: reopened.file(id).path))
        try reopened.clear()
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.path))
        XCTAssertEqual(reopened.state.sequence, 0)
        XCTAssertTrue(reopened.state.completed.isEmpty)
    }

    func testExhaustedSequenceAndOversizedPayloadDoNotMutateDurableState() throws {
        let directory = try temporaryDirectory()
        let store = try HealthDeviceStore(directory: directory)
        try store.update { $0.sequence = Int64.max }
        XCTAssertThrowsError(try store.nextSequence()) {
            XCTAssertEqual($0 as? HealthSyncError, .code("sequence_exhausted"))
        }
        XCTAssertThrowsError(try store.enqueue(["padding": String(repeating: "x", count: 256 * 1024)])) {
            XCTAssertEqual($0 as? HealthSyncError, .code("invalid_payload"))
        }
        let reopened = try HealthDeviceStore(directory: directory)
        XCTAssertEqual(reopened.state.sequence, Int64.max)
        XCTAssertTrue(reopened.state.uploads.isEmpty)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: directory.path), ["state.json"])
    }

    // Contract: a reopened ledger always sees the payload dependency or the
    // consumed ACK, never a completed result detached from an unacked upload.
    // Regression: persisting those transitions in separate writes permits a
    // crash to report success early; the sequence-only test cannot detect it.
    func testEnqueueAndAckPersistTheResultDependencyInTheSameStateTransition() throws {
        let directory = try temporaryDirectory()
        let store = try HealthDeviceStore(directory: directory)
        try store.update {
            $0.completed["request-1"] = pendingResult()
        }
        let id = try store.enqueue(["device_seq": 1, "items": [], "failures": []]) { state, uploadID in
            state.completed["request-1"]?.uploadID = uploadID
            state.completed["request-1"]?.ready = true
            state.completed["request-1"]?.outcome = "succeeded"
        }
        let pending = try HealthDeviceStore(directory: directory)
        XCTAssertEqual(pending.state.uploads, [id])
        XCTAssertEqual(pending.state.completed["request-1"]?.uploadID, id)
        XCTAssertEqual(pending.state.completed["request-1"]?.ready, true)
        try pending.removeUpload(id) { state in
            state.completed["request-1"]?.uploadID = nil
            state.initialBackfillPending = false
        }
        let acknowledged = try HealthDeviceStore(directory: directory)
        XCTAssertTrue(acknowledged.state.uploads.isEmpty)
        XCTAssertNil(acknowledged.state.completed["request-1"]?.uploadID)
        XCTAssertFalse(acknowledged.state.initialBackfillPending)
        XCTAssertEqual(acknowledged.state.completed["request-1"]?.acknowledged, false)
    }

    // Contract: health secrets and the stable installation identifier stay in
    // the app's private, non-synchronizing ThisDeviceOnly items. The push
    // keychain tests do not cover health's independently constructed queries.
    func testCredentialItemsArePrivateDeviceOnlyAndLogoutKeepsOnlyInstallationIdentity() throws {
        let access = HealthMemoryKeychainAccess()
        let store = HealthCredentialStore(itemAccess: access)
        XCTAssertNil(try store.load())
        let installation = try store.installationID()
        XCTAssertNotNil(UUID(uuidString: installation))
        XCTAssertEqual(try store.installationID(), installation)
        let identity = HealthDeviceIdentity(
            installationID: installation, accountID: "account-1", instanceID: "instance-1",
            instanceName: "Fixture", origin: "https://health-fixture.invalid",
            deviceID: "device-1", credential: "memory-only"
        )
        try store.save(identity)
        XCTAssertEqual(try store.load(), identity)
        try store.save(identity)
        try store.clear()
        XCTAssertNil(try store.load())
        XCTAssertEqual(try store.installationID(), installation)
        XCTAssertEqual(Set(access.insertions.compactMap { $0[kSecAttrService as String] as? String }), [
            "bot.avibe.ios.health.device", "bot.avibe.ios.health.installation",
        ])
        for query in access.queries {
            XCTAssertEqual(query[kSecClass as String] as? String, kSecClassGenericPassword as String)
            XCTAssertEqual(query[kSecAttrSynchronizable as String] as? Bool, false)
            XCTAssertNil(query[kSecAttrAccessGroup as String])
            XCTAssertEqual(query[kSecAttrAccount as String] as? String, "device")
        }
        for attributes in access.insertions + access.updates {
            XCTAssertEqual(
                attributes[kSecAttrAccessible as String] as? String,
                kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly as String
            )
        }
        XCTAssertEqual(access.deletions.compactMap { $0[kSecAttrService as String] as? String }, [
            "bot.avibe.ios.health.device",
        ])
    }

    // Contract: only an absolute instance origin and a device-scoped path can
    // receive credentials. Prefix-only checks miss encoded and literal escape.
    func testDeviceTargetsRejectRemoteHTTPOriginComponentsAndEscapingPaths() throws {
        let path = "/api/mobile/device/v1/manifest"
        for origin in [
            "http://example.com", "ftp://example.com", "//example.com",
            "https:///manifest", "https://", "https://user:password@example.com",
            "https://example.com/base", "https://example.com/?token=x",
            "https://example.com/#fragment",
        ] {
            XCTAssertThrowsError(try HealthDeviceClient.url(origin: origin, path: path)) {
                XCTAssertEqual($0 as? HealthSyncError, .code("invalid_target"))
            }
        }
        for invalidPath in [
            "/api/mobile/session", "//other.example/api/mobile/device/v1/manifest",
            "/api/mobile/device/v1/../session", "/api/mobile/device/v1/./manifest",
            "/api/mobile/device/v1/%2e%2e/session",
            "/api/mobile/device/v1/%252e%252e/session",
            "/api/mobile/device/v1/%2f..%2fsession",
            "/api/mobile/device/v1/manifest?cookie=x",
            "/api/mobile/device/v1/manifest#fragment",
            "/api/mobile/device/v1/..\\session",
        ] {
            XCTAssertThrowsError(try HealthDeviceClient.url(origin: "https://example.com", path: invalidPath)) {
                XCTAssertEqual($0 as? HealthSyncError, .code("invalid_target"))
            }
        }
        for origin in ["https://example.com", "https://example.com/", "http://127.0.0.1:12345", "http://localhost:12345"] {
            let url = try HealthDeviceClient.url(origin: origin, path: path)
            XCTAssertEqual(url.path, path)
            XCTAssertNil(url.query)
            XCTAssertNil(url.fragment)
        }
    }

    // Contract: HTTP status and retry policy remain observable to the owner;
    // malformed/unauthorized replies must not become a successful empty result.
    func testDeviceResponsesPreserveUnauthorizedAndRetryAfter() throws {
        let url = URL(string: "http://127.0.0.1/api/mobile/device/v1/manifest")!
        for (status, body, delay, expected) in [
            (401, #"{"error":{"code":"device_unauthorized"}}"#, nil, HealthSyncError.http(401, "device_unauthorized", nil)),
            (429, #"{"code":"rate_limited"}"#, "17", .http(429, "rate_limited", 17)),
            (503, #"{"error":{"code":"retry_later"}}"#, "31", .http(503, "retry_later", 31)),
            (500, "not json", nil, .http(500, "internal", nil)),
        ] as [(Int, String, String?, HealthSyncError)] {
            let response = try XCTUnwrap(HTTPURLResponse(
                url: url, statusCode: status, httpVersion: nil,
                headerFields: delay.map { ["Retry-After": $0] }
            ))
            XCTAssertThrowsError(try HealthDeviceClient.response(data: Data(body.utf8), response: response)) {
                XCTAssertEqual($0 as? HealthSyncError, expected)
            }
        }
        let success = try XCTUnwrap(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil))
        XCTAssertEqual(
            try HealthDeviceClient.response(data: Data(#"{"accepted_seq":2}"#.utf8), response: success)["accepted_seq"] as? Int,
            2
        )
        XCTAssertThrowsError(try HealthDeviceClient.response(data: Data(), response: nil))
        let now = Date(timeIntervalSince1970: 0)
        XCTAssertEqual(HealthDeviceClient.retryDelay("Thu, 01 Jan 1970 00:01:00 GMT", now: now), 60)
        XCTAssertEqual(HealthDeviceClient.retryDelay("Thu, 01 Jan 1970 00:00:00 GMT", now: now.addingTimeInterval(5)), 0)
        XCTAssertNil(HealthDeviceClient.retryDelay("not-a-date", now: now))
    }

    @MainActor
    func testLegacyHealthPairAndBearerRequestsWaitForTheSecureRoute() async throws {
        let client = HealthDeviceClient(transport: DeviceChannelClient())
        for (method, path, credential) in [("POST", "pair", nil), ("PUT", "health/days", "fixture"),
                                           ("PUT", "manifest", "fixture")] as [(String, String, String?)] {
            do {
                _ = try await client.request(origin: "https://instance.example.invalid", credential: credential,
                    method: method, path: "/api/mobile/device/v1/" + path, body: ["fixture": true])
                XCTFail("Health requests must wait for a secure connection")
            } catch let error as HealthSyncError {
                XCTAssertEqual(error.code, "secure_connection_required")
            }
        }
    }

    // Exercise the actual Health request encoder and the shared secure session
    // with a synthetic HTTP peer. Routing itself is covered at the controller.
    @MainActor
    func testDeviceClientUsesJSONBearerWithoutCookiesAndDoesNotFollowRedirects() async throws {
        HealthHTTPPeer.reset()
        let baseURL = URL(string: "https://health-fixture.invalid")!
        let client = HealthDeviceClient(transport: DeviceChannelClient(protocolClasses: [HealthHTTPPeer.self]))
        let route = DeviceSecureProxyRoute(port: 4711) { true }
        client.secureRoute = { _ in .secureListener(route) }
        let pair = try await client.request(
            origin: baseURL.absoluteString, credential: nil, method: "POST",
            path: "/api/mobile/device/v1/pair",
            body: ["pairing_code": "one-use", "installation_id": "installation-1",
                   "platform": "ios", "device_name": "Fixture", "app_version": "1",
                   "metrics": ["steps", "activity", "workouts", "sleep"]]
        )
        XCTAssertEqual(pair["device_id"] as? String, "device-1")
        _ = try await client.request(
            origin: baseURL.absoluteString, credential: "memory-only", method: "PUT",
            path: "/api/mobile/device/v1/manifest",
            body: ["contract": 1, "app_version": "1", "os_version": "fixture",
                   "timezone": "UTC", "metrics": ["steps", "activity", "workouts", "sleep"],
                   "background_delivery": true, "push_wake": false]
        )
        do {
            _ = try await client.request(
                origin: baseURL.absoluteString, credential: "memory-only", method: "PUT",
                path: "/api/mobile/device/v1/redirect", body: [:]
            )
            XCTFail("A redirect must not be treated as an acknowledged device request.")
        } catch {
            XCTAssertEqual(error as? HealthSyncError, .http(307, "internal", nil))
        }
        let requests = HealthHTTPPeer.snapshot()
        XCTAssertEqual(requests.map(\.method), ["POST", "PUT", "PUT"])
        XCTAssertEqual(requests.map(\.path), [
            "/api/mobile/device/v1/pair", "/api/mobile/device/v1/manifest", "/api/mobile/device/v1/redirect",
        ])
        XCTAssertTrue(requests.allSatisfy { $0.headers["cookie"] == nil })
        XCTAssertTrue(requests.allSatisfy { $0.headers["content-type"] == "application/json" })
        XCTAssertNil(requests.first?.headers["authorization"])
        XCTAssertEqual(requests.dropFirst().map { $0.headers["authorization"] }, ["Bearer memory-only", "Bearer memory-only"])
        let pairBody = try object(try XCTUnwrap(requests.first).body)
        XCTAssertEqual(pairBody["pairing_code"] as? String, "one-use")
        XCTAssertEqual(pairBody["platform"] as? String, "ios")
        XCTAssertEqual(pairBody["installation_id"] as? String, "installation-1")
        let manifest = try object(requests[1].body)
        XCTAssertEqual(manifest["contract"] as? Int, 1)
        XCTAssertEqual(manifest["metrics"] as? [String], ["steps", "activity", "workouts", "sleep"])
        XCTAssertEqual(manifest["push_wake"] as? Bool, false)
        XCTAssertTrue(requests.allSatisfy { $0.host == "health-fixture.invalid" })
    }

    // Contract: every instance document, including Show Pages, only gets state.
    // Regression: a legacy read bridge or a child frame bypass exposes health
    // data; parser-only tests do not exercise WebKit's actual frame policy.
    @MainActor
    func testInstanceAndShowPageBridgeOnlyExposeConnectStateAndRejectSubframes() async throws {
        let server = try LocalHTTPServer { _ in
            .html(#"<!doctype html><iframe id="child" srcdoc="<p>child</p>"></iframe>"#)
        }
        let baseURL = try await server.start()
        addTeardownBlock { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        var calls: [(String, String, WebOrigin)] = []
        for path in ["session/test", "show/health-fixture"] {
            // Each document starts from about:blank, so readiness cannot
            // accidentally accept the previous page during a navigation.
            let webView = WKWebView(frame: .zero, configuration: NativeBridgeConfiguration.make(
                instanceOrigin: origin,
                websiteDataStore: .nonPersistent(),
                setOuterScrollLocked: { _, _ in false },
                healthConnect: { requestID, code, source, _ in
                    calls.append((requestID, code, source))
                    return "connected"
                }
            ))
            webView.load(URLRequest(url: baseURL.appendingPathComponent(path)))
            try await WebKitReadiness.waitForDocument(in: webView)
            let raw = try await webView.callAsyncJavaScript(
                """
                const info = await window.avibeNative.call("app.info");
                const connected = await window.avibeNative.call("health.connect", {
                  requestId: "request-1", pairingCode: "one-use"
                });
                const unsupported = {};
                for (const method of ["health.read", "health.refresh", "health.status",
                    "health.query", "health.disconnect", "health.revoke", "health.summary",
                    "health.authorize", "health.requestAuthorization", "health.sync", "app.showHealth"]) {
                  try { await window.avibeNative.call(method); unsupported[method] = "ok"; }
                  catch (error) { unsupported[method] = error.code; }
                }
                const invalid = [];
                for (const params of [{}, {requestId:"r"}, {requestId:"r",pairingCode:""},
                    {requestId:"r",pairingCode:"c",metrics:["steps"]}]) {
                  try { await window.avibeNative.call("health.connect", params); invalid.push("ok"); }
                  catch (error) { invalid.push(error.code); }
                }
                const child = await document.querySelector("#child").contentWindow.webkit
                  .messageHandlers.avibeNative.postMessage({
                    method:"health.connect", params:{requestId:"child",pairingCode:"child"}
                  });
                return JSON.stringify({path:location.pathname, capability:info.capabilities.health,
                  connected, unsupported, invalid, child});
                """,
                arguments: [:], in: nil, contentWorld: .page
            )
            let payload = try object(Data(try XCTUnwrap(raw as? String).utf8))
            XCTAssertEqual(payload["path"] as? String, "/" + path)
            XCTAssertEqual(payload["capability"] as? Int, 2)
            let connected = try XCTUnwrap(payload["connected"] as? [String: String])
            XCTAssertEqual(connected, ["state": "connected"])
            let unsupported = try XCTUnwrap(payload["unsupported"] as? [String: String])
            XCTAssertEqual(unsupported.count, 11)
            XCTAssertTrue(unsupported.values.allSatisfy { $0 == "unsupported" })
            XCTAssertEqual(payload["invalid"] as? [String], Array(repeating: "invalid_argument", count: 4))
            let child = try XCTUnwrap(payload["child"] as? [String: Any])
            XCTAssertEqual(child["ok"] as? Bool, false)
            XCTAssertEqual((child["error"] as? [String: Any])?["code"] as? String, "forbidden")
        }
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls.allSatisfy { $0.0 == "request-1" && $0.1 == "one-use" && $0.2 == origin })
    }

    // Coordinator contracts have no previous coverage: authorization ordering,
    // ACK-gated completion, cancellation and durable deduplication are outside
    // the reader's aggregation and the bridge's parsing responsibilities.
    @MainActor
    func testPreviouslyDeterminedAuthorizationCanConnectWithEmptyReadResults() async throws {
        let fixture = try coordinatorFixture()
        fixture.uploader.autoAcknowledge = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.reader.authorizations, 1)
        XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "succeeded")
        let result = try XCTUnwrap(fixture.client.results[0]["result"] as? [String: Any])
        XCTAssertEqual(result["metrics"] as? [String: String], ["steps": "empty"])
    }

    @MainActor
    func testFirstConnectionOffersOptionalHelpOnlyForACompleteEmptyStepWindow() async throws {
        for scenario in ["empty", "older-sample", "zero", "sample", "missing-day", "query-error", "locked"] {
            let fixture = try coordinatorFixture()
            fixture.uploader.autoAcknowledge = true
            var calendar = Calendar(identifier: .gregorian)
            calendar.timeZone = TimeZone(secondsFromGMT: 0)!
            let now = Date()
            let aggregation = try HealthDayAggregation(days: 30, now: now, calendar: calendar)
            let sampleDay = scenario == "older-sample" ? aggregation.days[0] : aggregation.days.last!
            let quantities: [Date: HealthDayAggregation.Quantity] = ["zero", "sample", "older-sample"].contains(scenario)
                ? [sampleDay.start: .init(value: scenario == "zero" ? 0 : 10, latestSampleEnd: sampleDay.start)] : [:]
            var items = aggregation.steps(quantities, queriedAt: now)
            if scenario == "missing-day" { items.removeLast() }
            fixture.reader.window = HealthQueryWindow(
                computedAt: now, from: aggregation.days.first!.name, to: aggregation.days.last!.name,
                items: items, failures: scenario == "query-error" ? [["metric": "steps", "code": "protected_data_unavailable"]] : [],
                metricStates: ["steps": scenario == "query-error" ? "protected_data_unavailable" : quantities.isEmpty ? "empty" : "ok",
                               "sleep": "empty", "activity": "empty", "workouts": "empty"])
            fixture.coordinator.protectedDataAvailable = { scenario != "locked" }
            let operation = fixture.connect()
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(true)
            let state = await operation.value
            XCTAssertEqual(state, "connected", scenario)
            try await eventually { !fixture.uploader.uploads.isEmpty }
            XCTAssertEqual(fixture.coordinator.notice == "health.no_recent_steps",
                           ["empty", "older-sample"].contains(scenario), scenario)
            fixture.coordinator.dismissNotice()
            await fixture.reader.observer?()
            XCTAssertNil(fixture.coordinator.notice, "Help must not repeat for this connection: \(scenario)")
            XCTAssertEqual(fixture.credentials.identity?.deviceID, "device-1")
        }
    }

    @MainActor
    func testHealthAuthorizationWaitsForTheActualConsentSheetDismissal() async throws {
        let fixture = try coordinatorFixture()
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        let id = try XCTUnwrap(fixture.coordinator.consent?.id)
        fixture.coordinator.answerConsent(true, afterDismissal: true)
        XCTAssertNil(fixture.coordinator.consent)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        fixture.coordinator.consentDismissed(id: UUID())
        XCTAssertEqual(fixture.reader.authorizations, 0)
        fixture.coordinator.consentDismissed(id: id)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        XCTAssertEqual(fixture.reader.authorizations, 1)
    }

    @MainActor
    func testPresentedConsentHostDismissesBeforeAuthorizingHealth() async throws {
        let fixture = try coordinatorFixture()
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let previous = scene.windows.first { $0.isKeyWindow }
        let window = UIWindow(windowScene: scene)
        let host = UIHostingController(rootView: Color.clear.modifier(HealthConsentHost(health: fixture.coordinator)))
        window.rootViewController = host
        window.makeKeyAndVisible()
        defer { window.isHidden = true; previous?.makeKey() }
        let operation = fixture.connect()
        try await eventually { host.presentedViewController?.view.window != nil }
        fixture.coordinator.answerConsent(true, afterDismissal: true)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        XCTAssertNil(host.presentedViewController)
        XCTAssertEqual(fixture.reader.authorizations, 1)
    }

    /// The production SwiftUI view, rendered on the simulator, without an
    /// HKHealthStore, real account or instance. XCTest keeps both theme images.
    @MainActor
    func testHealthConsentAppearanceInBothThemes() async throws {
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let previous = scene.windows.first { $0.isKeyWindow }
        for (scope, metrics) in [("new", HealthQueryWindow.metrics), ("expansion", HealthQueryWindow.heartMetrics)] {
        for (name, style) in [("light", UIUserInterfaceStyle.light), ("dark", .dark)] {
            let window = UIWindow(windowScene: scene)
            window.overrideUserInterfaceStyle = style
            let target = HealthConnectionTarget(accountID: "synthetic-account", instanceID: "synthetic-instance",
                                                name: "max", origin: "https://max.example.invalid")
            let host = UIHostingController(rootView: HealthConsentView(request: HealthConsentRequest(target: target, metrics: metrics),
                                                                       answer: { _ in }))
            window.rootViewController = host
            window.makeKeyAndVisible()
            defer { window.isHidden = true; previous?.makeKey() }
            try await eventually { host.view.window != nil && !host.view.bounds.isEmpty }
            host.view.layoutIfNeeded()
            let image = UIGraphicsImageRenderer(bounds: host.view.bounds).image { _ in
                XCTAssertTrue(host.view.drawHierarchy(in: host.view.bounds, afterScreenUpdates: true))
            }
            let attachment = XCTAttachment(image: image)
            attachment.name = "health-consent-\(Locale.preferredLanguages.first ?? "unknown")-\(scope)-\(name)"
            attachment.lifetime = .keepAlways
            add(attachment)
        }
        }
    }

    /// Consume both notices through the real sheet/alert host. The help stays
    /// connected, and neither notice offers a misleading Settings shortcut.
    @MainActor
    func testConnectionNoticesHaveOneDismissActionInBothThemes() async throws {
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let previous = scene.windows.first { $0.isKeyWindow }
        for (name, style) in [("light", UIUserInterfaceStyle.light), ("dark", .dark)] {
            for timeout in [true, false] {
                // Only the timeout arm needs its deadline to expire; the other
                // must connect, sheet dismissal included, whatever the load.
                let fixture = try coordinatorFixture(connectionTimeout: timeout ? .seconds(1) : .seconds(90))
                fixture.reader.holdAuthorization = timeout
                fixture.uploader.autoAcknowledge = true
                var calendar = Calendar(identifier: .gregorian)
                calendar.timeZone = TimeZone(secondsFromGMT: 0)!
                let now = Date()
                let days = try HealthDayAggregation(days: 30, now: now, calendar: calendar)
                fixture.reader.window = HealthQueryWindow(
                    computedAt: now, from: days.days.first!.name, to: days.days.last!.name,
                    items: days.steps([:], queriedAt: now), failures: [],
                    metricStates: ["steps": "empty", "activity": "empty", "sleep": "empty", "workouts": "empty"])
                let window = UIWindow(windowScene: scene)
                window.overrideUserInterfaceStyle = style
                let host = UIHostingController(rootView: Color(uiColor: .systemGroupedBackground)
                    .modifier(HealthConsentHost(health: fixture.coordinator)))
                window.rootViewController = host
                window.makeKeyAndVisible()
                defer { window.isHidden = true; previous?.makeKey() }
                let operation = fixture.connect()
                // A controller can acquire a window before its presentation
                // and SwiftUI appearance have finished. A user acts on the
                // presented sheet, not that intermediate controller state.
                try await eventually {
                    guard let sheet = host.presentedViewController else { return false }
                    return sheet.view.window != nil && !sheet.isBeingPresented
                }
                fixture.coordinator.answerConsent(true, afterDismissal: true)
                let result = await operation.value
                XCTAssertEqual(result, timeout ? "failed" : "connected")
                let key = timeout ? "health.connection_timed_out" : "health.no_recent_steps"
                try await eventually { host.presentedViewController is UIAlertController }
                let alert = try XCTUnwrap(host.presentedViewController as? UIAlertController)
                try await eventually {
                    alert.view.window != nil && !alert.isBeingPresented && alert.transitionCoordinator == nil
                }
                XCTAssertEqual(alert.message, String(localized: String.LocalizationValue(key)))
                XCTAssertEqual(alert.actions.count, 1)
                XCTAssertEqual(fixture.credentials.identity != nil, !timeout)
                let image = UIGraphicsImageRenderer(bounds: window.bounds).image { _ in
                    XCTAssertTrue(window.drawHierarchy(in: window.bounds, afterScreenUpdates: true))
                }
                let attachment = XCTAttachment(image: image)
                attachment.name = "health-\(timeout ? "timeout" : "empty-steps")-\(Locale.preferredLanguages.first ?? "unknown")-\(name)"
                attachment.lifetime = .keepAlways
                add(attachment)
                fixture.reader.releaseAuthorization()
                fixture.coordinator.dismissNotice()
                try await eventually { host.presentedViewController == nil }
            }
        }
    }

    /// The Health consent sheet follows the instance's resolved Avibe color
    /// scheme via `.preferredColorScheme` inside the sheet, and falls back to
    /// iOS when no scheme is known.
    @MainActor
    func testHealthConsentSheetFollowsAvibePageColorScheme() async throws {
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let previous = scene.windows.first { $0.isKeyWindow }

        struct CaseSpec {
            let name: String
            let iosStyle: UIUserInterfaceStyle
            let avibeScheme: PageColorScheme?
            let expectLight: Bool
        }

        let cases: [CaseSpec] = [
            CaseSpec(name: "light-on-ios-dark", iosStyle: .dark, avibeScheme: .light, expectLight: true),
            CaseSpec(name: "dark-on-ios-light", iosStyle: .light, avibeScheme: .dark, expectLight: false),
            CaseSpec(name: "nil-on-ios-dark", iosStyle: .dark, avibeScheme: nil, expectLight: false),
        ]

        for testCase in cases {
            let fixture = try coordinatorFixture(connectionTimeout: .seconds(90))
            let window = UIWindow(windowScene: scene)
            window.overrideUserInterfaceStyle = testCase.iosStyle
            var requestedInstanceID: String?
            let host = UIHostingController(
                rootView: Color(uiColor: .systemGroupedBackground)
                    .modifier(
                        HealthConsentHost(
                            health: fixture.coordinator,
                            pageColorScheme: { instanceID in
                                requestedInstanceID = instanceID
                                return testCase.avibeScheme
                            }
                        )
                    )
            )
            window.rootViewController = host
            window.makeKeyAndVisible()
            defer {
                window.isHidden = true
                window.rootViewController = nil
                previous?.makeKeyAndVisible()
            }

            let operation = fixture.connect()
            try await eventually {
                guard let sheet = host.presentedViewController else { return false }
                return sheet.view.window != nil && !sheet.isBeingPresented
            }
            let sheet = try XCTUnwrap(host.presentedViewController)
            sheet.view.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(200))
            sheet.view.layoutIfNeeded()

            XCTAssertFalse(
                (requestedInstanceID ?? "").isEmpty,
                "\(testCase.name): expected HealthConsentHost to resolve scheme for the request's instanceID"
            )

            let bounds = sheet.view.bounds
            let width = max(1, Int(bounds.width.rounded(.down)))
            let height = max(1, Int(bounds.height.rounded(.down)))
            let format = UIGraphicsImageRendererFormat()
            format.scale = 1
            format.opaque = true
            let image = UIGraphicsImageRenderer(bounds: bounds, format: format).image { _ in
                XCTAssertTrue(sheet.view.drawHierarchy(in: bounds, afterScreenUpdates: true))
            }
            let cgImage = try XCTUnwrap(image.cgImage)
            var pixels = [UInt8](repeating: 0, count: width * height * 4)
            let context = try XCTUnwrap(CGContext(
                data: &pixels,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width * 4,
                space: CGColorSpaceCreateDeviceRGB(),
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ))
            context.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))

            // Sample the Form's grouped left gutter across three vertical positions.
            let sampleX = min(6, width - 1)
            let sampleYs = [height * 35 / 100, height * 45 / 100, height * 55 / 100]
            let luminances = sampleYs.map { y -> Int in
                let offset = (y * width + sampleX) * 4
                return (Int(pixels[offset]) + Int(pixels[offset + 1]) + Int(pixels[offset + 2])) / 3
            }
            let medianLuminance = luminances.sorted()[1]
            if testCase.expectLight {
                XCTAssertGreaterThanOrEqual(
                    medianLuminance,
                    200,
                    "\(testCase.name): expected light Health consent sheet background; luminances=\(luminances)"
                )
            } else {
                XCTAssertLessThanOrEqual(
                    medianLuminance,
                    60,
                    "\(testCase.name): expected dark Health consent sheet background; luminances=\(luminances)"
                )
            }

            fixture.coordinator.answerConsent(false, afterDismissal: true)
            let result = await operation.value
            XCTAssertEqual(result, "declined")
            try await eventually { host.presentedViewController == nil }
        }
    }

    @MainActor
    func testUnreturnedConsentDismissalFailsWithoutClaimingUserDeclined() async throws {
        let fixture = try coordinatorFixture(connectionTimeout: .milliseconds(60))
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        let id = try XCTUnwrap(fixture.coordinator.consent?.id)
        fixture.coordinator.answerConsent(true, afterDismissal: true)
        let state = await operation.value
        XCTAssertEqual(state, "failed")
        fixture.coordinator.consentDismissed(id: id)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("/pair") })
    }

    @MainActor
    func testLateAuthorizationCannotPairAfterTheSetupDeadline() async throws {
        let fixture = try coordinatorFixture(connectionTimeout: .milliseconds(60))
        fixture.reader.holdAuthorization = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.reader.authorizationHeld }
        let state = await operation.value
        XCTAssertEqual(state, "failed")
        XCTAssertEqual(fixture.coordinator.notice, "health.connection_timed_out")
        fixture.reader.releaseAuthorization()
        await Task.yield()
        XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("/pair") })
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertEqual(fixture.reader.starts, 0)
    }

    @MainActor
    func testExpiredAuthorizationCannotPairAheadOfTheQueuedTimeoutCallback() async throws {
        let fixture = try coordinatorFixture(connectionTimeout: .milliseconds(60))
        // Simulate an actor that cannot run its timer until the system callback
        // returns. Checking only whether the timer ran is insufficient.
        fixture.reader.authorizationWork = { Thread.sleep(forTimeInterval: 0.1) }
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let state = await operation.value
        XCTAssertEqual(state, "failed")
        XCTAssertEqual(fixture.coordinator.notice, "health.connection_timed_out")
        XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("/pair") })
        XCTAssertNil(fixture.credentials.identity)
    }

    @MainActor
    func testSystemCleanupWaitsAreBoundedAndLateCompletionCannotPair() async throws {
        for barrier in ["background-delivery", "url-session-tasks"] {
            let fixture = try coordinatorFixture(connectionTimeout: .milliseconds(100))
            fixture.reader.holdDisableAfter = barrier == "background-delivery" ? 1 : nil
            fixture.uploader.holdCancellation = barrier == "url-session-tasks"
            let operation = fixture.connect()
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(true)
            let state = await operation.value
            XCTAssertEqual(state, "failed", barrier)
            XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending, barrier)
            XCTAssertNil(fixture.credentials.identity, barrier)
            XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("/pair") }, barrier)
            fixture.reader.releaseDisable()
            fixture.uploader.releaseCancellation()
            // resume consumes the existing cleanup owner before permitting work.
            await fixture.coordinator.resume(foreground: false)
            XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("/pair") }, barrier)
            XCTAssertEqual(fixture.reader.starts, 0, barrier)
        }
    }

    @MainActor
    func testRollbackWithAHeldSystemCallbackReturnsFailureAndKeepsCleanupPending() async throws {
        let fixture = try coordinatorFixture(connectionTimeout: .milliseconds(100))
        fixture.client.manifestError = HealthSyncError.http(500, "fixture_failure", nil)
        fixture.reader.holdDisableAfter = 2
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.reader.disableHeld }
        let state = await operation.value
        XCTAssertEqual(state, "failed")
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertEqual(fixture.reader.starts, 0)
        fixture.reader.releaseDisable()
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
    }

    @MainActor
    func testLatePairResponseCannotCommitOrClearAReplacementConnection() async throws {
        // One coordinator runs both connections, and its setup deadline is
        // fixed when it is made: the first must expire it (its pair is held),
        // the second must finish within it (consent, authorization, pair and
        // commit, on the real clock). So the deadline is one the second cannot
        // miss for reasons of load, and the first waits it out.
        let fixture = try coordinatorFixture(connectionTimeout: .seconds(3))
        fixture.client.holdPair = true
        let first = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.client.pairContinuation != nil }
        let firstState = await first.value
        XCTAssertEqual(firstState, "failed")
        fixture.client.holdPair = false
        fixture.client.pairedDeviceID = "replacement-device"
        let second = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let secondState = await second.value
        XCTAssertEqual(secondState, "connected")
        let currentIdentity = fixture.credentials.identity
        fixture.client.releasePair(deviceID: "retired-device", credential: "retired-credential")
        try await eventually { fixture.client.calls.contains { $0.method == "DELETE" } }
        XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" && $0.credential == "retired-credential" })
        XCTAssertEqual(fixture.credentials.identity, currentIdentity)
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "replacement-device")
    }

    @MainActor
    func testDecliningNativeConsentDoesNotAuthorizeReadOrPair() async throws {
        let fixture = try coordinatorFixture()
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        XCTAssertTrue(fixture.client.calls.isEmpty)
        fixture.coordinator.answerConsent(false)
        let state = await operation.value
        XCTAssertEqual(state, "declined")
        XCTAssertEqual(fixture.reader.authorizations, 0)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertTrue(fixture.client.calls.isEmpty)
        XCTAssertNil(try fixture.credentials.load())
    }

    @MainActor
    func testSuccessWaitsForUploadAckAndReportsOnlyClaimedMetricStates() async throws {
        let fixture = try coordinatorFixture()
        fixture.client.claims = [[claim(token: "claim-1", metrics: ["steps", "sleep"])]]
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.uploader.uploads.count == 1 }
        XCTAssertTrue(fixture.client.results.isEmpty)
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        let before = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertEqual(before.state.uploads, [upload.id])
        XCTAssertEqual(before.state.completed["request-1"]?.uploadID, upload.id)
        XCTAssertEqual(before.state.completed["request-1"]?.ready, true)
        await fixture.uploader.acknowledge(upload)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        try await eventually { !fixture.client.results.isEmpty }
        for result in fixture.client.results {
            XCTAssertEqual(Set(result.keys), ["claim_token", "outcome", "result"])
            XCTAssertEqual(result["outcome"] as? String, "succeeded")
            let envelope = try XCTUnwrap(result["result"] as? [String: Any])
            XCTAssertEqual(Set(envelope.keys), ["metrics"])
            XCTAssertEqual(envelope["metrics"] as? [String: String], ["steps": "empty", "sleep": "empty"])
        }
        XCTAssertEqual(fixture.reader.days, [30])
        let after = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertTrue(after.state.uploads.isEmpty)
        XCTAssertNil(after.state.completed["request-1"]?.uploadID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: upload.file.path))
        XCTAssertEqual(after.state.completed["request-1"]?.acknowledged, true)
    }

    // Observable contract: an ACK naming another sequence clears nothing; the
    // entry and the result's dependency on it stay until a valid ACK, and the
    // next wake sends it again, even a wake whose pass was already under way
    // when that ACK came in. Credible regression: the failure decided a turn
    // later, so that pass still found the entry in flight and skipped it, and
    // in the background nothing sent it again before the following wake.
    @MainActor
    func testMismatchedUploadAckKeepsTheDurableDependencyUntilAValidAck() async throws {
        let fixture = try coordinatorFixture()
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.uploader.uploads.count == 1 }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        XCTAssertTrue(fixture.client.results.isEmpty)
        // The connect's own pass is over (the setup manifest, then its own).
        try await eventually { fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2 }
        // A background wake's pass waits on its manifest; the reply is in, and
        // the mismatched ACK arrives before that pass goes on.
        fixture.client.holdManifest = true
        let wake = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        fixture.client.holdManifest = false
        fixture.client.releaseManifest()
        await fixture.uploader.onComplete?(upload.id, .success(["accepted_seq": upload.sequence.int64Value + 1]))
        await wake.value
        let retained = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertEqual(retained.state.uploads, [upload.id])
        XCTAssertEqual(retained.state.completed["request-1"]?.uploadID, upload.id)
        XCTAssertTrue(FileManager.default.fileExists(atPath: upload.file.path))
        XCTAssertEqual(fixture.uploader.uploads.map(\.id), [upload.id, upload.id])
        XCTAssertTrue(fixture.client.results.isEmpty)
        await fixture.uploader.acknowledge(upload)
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.results.first?["outcome"] as? String, "succeeded")
        XCTAssertEqual(fixture.reader.days, [30])
    }

    @MainActor
    func testLogoutClearsCredentialsFilesAndCancelsUnacknowledgedUpload() async throws {
        let fixture = try coordinatorFixture()
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.uploader.uploads.count == 1 }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        XCTAssertNotNil(try fixture.credentials.load())
        let cancellations = fixture.uploader.cancellations
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        XCTAssertTrue(fixture.client.results.isEmpty)
        await fixture.coordinator.logout()
        XCTAssertNil(try fixture.credentials.load())
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        XCTAssertGreaterThan(fixture.uploader.cancellations, cancellations)
        XCTAssertNil(fixture.reader.observer)
        XCTAssertTrue(fixture.client.results.isEmpty)
        await fixture.uploader.acknowledge(upload)
        await Task.yield()
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        XCTAssertNil(try fixture.credentials.load())
    }

    @MainActor
    func testLogoutDuringPairDoesNotRestoreCredentialsWhenTheResponseArrives() async throws {
        let fixture = try coordinatorFixture()
        fixture.client.holdPair = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.client.pairContinuation != nil }
        await fixture.coordinator.logout()
        fixture.client.releasePair()
        let state = await operation.value
        XCTAssertEqual(state, "failed")
        XCTAssertNil(try fixture.credentials.load())
        XCTAssertEqual(fixture.credentials.saves, 0)
        // Native can settle as soon as logout retires its authority. The late
        // pair response independently owns revoking the credential it returns.
        try await eventually { fixture.client.calls.contains { $0.method == "DELETE" && $0.credential == "memory-only" } }
        XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" && $0.credential == "memory-only" })
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
    }

    @MainActor
    func testUnauthorizedDeviceClearsLocalStateWithoutTryingToRevokeAgain() async throws {
        let directory = try temporaryDirectory()
        let store = try HealthDeviceStore(directory: directory)
        _ = try store.enqueue(["device_seq": 1, "items": [], "failures": []])
        let fixture = try coordinatorFixture(directory: directory, savedIdentity: true)
        fixture.client.manifestError = HealthSyncError.http(401, "internal", nil)
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(try fixture.credentials.load())
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.path))
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertNil(fixture.reader.observer)
        XCTAssertEqual(fixture.uploader.cancellations, 1)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testUnknownAccountNeverRestoresAndLaterAccountWithoutSelectionRejectsOldCredentials() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var accountID: String?
        fixture.coordinator.accountIDProvider = { accountID }
        fixture.coordinator.targetProvider = { nil }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertTrue(fixture.client.calls.isEmpty)
        XCTAssertNil(fixture.reader.observer)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        accountID = "account-2"
        await fixture.coordinator.resume(foreground: true)
        XCTAssertNil(try fixture.credentials.load())
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("manifest") || $0.path.hasSuffix("claim") })
    }

    @MainActor
    func testBootstrapRevalidatesAlreadyLoadedIdentityWhileEarlierResumeIsSuspended() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var accountID = "account-1"
        fixture.coordinator.accountIDProvider = { accountID }
        fixture.coordinator.targetProvider = { nil }
        fixture.client.holdManifest = true
        let early = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        accountID = "account-2"
        await fixture.coordinator.resume(foreground: true)
        XCTAssertNil(try fixture.credentials.load())
        XCTAssertNil(fixture.reader.observer)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        fixture.client.releaseManifest()
        await early.value
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        XCTAssertFalse(fixture.client.calls.contains { $0.path.hasSuffix("claim") })
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
    }

    private static let offer: [String: Any] = ["version": 1, "from": NSNull(), "complete": false, "accepted_seq": 0]

    private func localDay(_ name: String) throws -> Date {
        try XCTUnwrap(HealthHistory.day(name, calendar: HealthHistory.calendar()))
    }

    // Observable contract (health-data.md §4 amendment): the next history slice
    // ends the day before the frontier, spans at most 30 days, never goes past
    // the oldest sample's day, and is complete once it reaches that day. With
    // nothing older, the first history upload is the completion-only envelope;
    // later ones send the one queried day, since the instance takes that
    // envelope only first.
    func testHistorySlicesWalkBackToTheOldestSample() throws {
        let calendar = HealthHistory.calendar()
        let from = try localDay("2026-11-11")
        XCTAssertEqual(HealthHistory.next(from: from, oldest: try localDay("2026-01-01"), sent: false, calendar: calendar),
                       .window(through: try localDay("2026-11-10"), days: 30, complete: false))
        XCTAssertEqual(HealthHistory.next(from: from, oldest: try localDay("2026-11-01"), sent: true, calendar: calendar),
                       .window(through: try localDay("2026-11-10"), days: 10, complete: true))
        XCTAssertEqual(HealthHistory.next(from: from, oldest: try localDay("2026-10-12"), sent: true, calendar: calendar),
                       .window(through: try localDay("2026-11-10"), days: 30, complete: true))
        XCTAssertEqual(HealthHistory.next(from: from, oldest: nil, sent: false, calendar: calendar), .completionOnly)
        XCTAssertEqual(HealthHistory.next(from: from, oldest: from, sent: false, calendar: calendar), .completionOnly)
        XCTAssertEqual(HealthHistory.next(from: from, oldest: nil, sent: true, calendar: calendar),
                       .window(through: try localDay("2026-11-10"), days: 1, complete: true))
        XCTAssertEqual(HealthHistory.next(from: from, oldest: try localDay("2026-01-01"), sent: true, limit: 7, calendar: calendar),
                       .window(through: try localDay("2026-11-10"), days: 7, complete: false))
    }

    // Observable contract: state written before history existed still decodes.
    func testStateWrittenBeforeHistoryDecodes() throws {
        let released = Data(#"{"sequence":3,"completed":{},"uploads":[],"initialBackfillPending":false,"suspended":false,"cleanupPending":false}"#.utf8)
        let state = try JSONDecoder().decode(HealthSyncState.self, from: released)
        XCTAssertNil(state.history)
        XCTAssertEqual(try JSONDecoder().decode(HealthHistoryState.self, from: Data("{}".utf8)), HealthHistoryState())
    }

    // Observable contract: an instance without the offer gets exactly the
    // shipped uploads: the 30-day first read on the background session, no
    // `stream` key.
    @MainActor
    func testConnectWithoutHistoryKeepsTheShippedFirstSync() async throws {
        let fixture = try coordinatorFixture()
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        try await eventually { !fixture.uploader.uploads.isEmpty }
        XCTAssertEqual(fixture.reader.days.first, 30)
        XCTAssertNil(fixture.uploader.payload(fixture.uploader.uploads[0])["stream"])
        XCTAssertTrue(fixture.client.uploadCalls.isEmpty)
    }

    // Observable contract: on the device link, from the instance's frontier the
    // phone sends one earlier slice at a time on the history sequence, moves on
    // only from the ACK's progress, and stops once a slice is complete. Each
    // slice is read once, even when its predecessor's ACK is in before the send
    // that carried it has returned, and a link manifest carrying that same
    // progress arrives while the next slice is being read. Credible regression:
    // that earlier step, ending after it began the next slice's read, released
    // the next one's handle, so a later pass read the same slice again, queued it
    // twice and sent the third slice on device_seq 4 (the same days uploaded twice).
    @MainActor
    func testHistoryWalksBackOneAcknowledgedSliceAtATime() async throws {
        let answer = LinkAnswer(offer: ["version": 1, "from": "2026-11-11", "complete": false, "accepted_seq": 0])
        let fixture = try await linkedHistoryFixture(answer: answer, oldest: "2026-09-01", holdUploads: true)
        var expected: [(to: String, from: String, complete: Bool)] = [
            ("2026-11-10", "2026-10-12", false), ("2026-10-11", "2026-09-12", false), ("2026-09-11", "2026-09-01", true),
        ]
        var sequence = 1
        while !expected.isEmpty {
            let next = expected.removeFirst()
            try await eventually { fixture.uploader.uploads.count == sequence }
            let upload = fixture.uploader.uploads[sequence - 1]
            let body = fixture.uploader.payload(upload)
            XCTAssertEqual(body["stream"] as? String, "history")
            XCTAssertEqual(body["device_seq"] as? Int, sequence)
            XCTAssertEqual(body["complete"] as? Bool, next.complete)
            XCTAssertEqual(body["grant_id"] as? String, Self.grantA)
            let window = try XCTUnwrap(body["window"] as? [String: Any])
            XCTAssertEqual(window["to"] as? String, next.to)
            XCTAssertEqual(window["from"] as? String, next.from)
            guard sequence == 1 else {
                await fixture.uploader.acknowledgeHistory(upload, from: next.from, complete: next.complete)
                sequence += 1
                continue
            }
            // Slice 1's send has not returned when its ACK is in.
            try await eventually { fixture.uploader.uploadHeld }
            fixture.reader.holdQueries = true
            await fixture.uploader.acknowledgeHistory(upload, from: next.from, complete: next.complete)
            // The send returns: its step begins slice 2's read, then ends.
            fixture.uploader.releaseUpload()
            try await eventually { fixture.reader.slices.count == 2 }
            // The link's manifest, carrying that progress, arrives while that read is under way.
            answer.offer = ["version": 1, "from": next.from, "complete": false, "accepted_seq": 1]
            let refresh = Task {
                await fixture.coordinator.channelManifest(
                    accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized,
                    link: Self.historyLink, grantID: Self.grantA, history: answer.offer
                )
            }
            for _ in 0..<50 { await Task.yield() }
            XCTAssertEqual(fixture.reader.slices.count, 2, "a slice being read is not read again")
            fixture.reader.holdQueries = false
            fixture.reader.releaseQuery()
            await refresh.value
            sequence += 1
        }
        for _ in 0..<50 { await Task.yield() }
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.uploader.uploads.count, 3, "a complete walk sends nothing more")
        XCTAssertEqual(fixture.reader.slices.count, 3, "one read per slice")
        let history = try XCTUnwrap(try HealthDeviceStore(directory: fixture.directory).state.history)
        XCTAssertEqual(history.from, "2026-09-01")
        XCTAssertTrue(history.complete)
    }

    private static let grantA = String(repeating: "a", count: 32)
    private static let grantB = String(repeating: "b", count: 32)

    // Observable contract (device-channel.md, Health uploads): an upload
    // carries the grant current when its query started; an ACK clears it only
    // when it echoes that grant; a change of grant drops entries stamped with
    // another, failing their waiters, and nothing is relabelled.
    @MainActor
    func testUploadsCarryTheirGrantAndOnlyAMatchingAckClearsThem() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        fixture.coordinator.currentGrantID = Self.grantA
        let observer = try XCTUnwrap(fixture.reader.observer)
        await observer()
        try await eventually { fixture.uploader.uploads.count == 1 }
        let first = fixture.uploader.uploads[0]
        XCTAssertEqual(fixture.uploader.payload(first)["grant_id"] as? String, Self.grantA)
        // The wake's own pass is over: a pass still to run after the answer
        // below would send the kept entry again.
        try await eventually { !fixture.coordinator.hasWorkInFlight }
        // An ACK for another incarnation is no ACK.
        await fixture.uploader.onComplete?(first.id, .success(["accepted_seq": first.sequence, "grant_id": Self.grantB]))
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.contains(first.id))
        // A new grant drops the old entry locally; it is never sent relabelled.
        fixture.coordinator.currentGrantID = Self.grantB
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.uploads.contains(first.id))
        await observer()
        try await eventually { fixture.uploader.uploads.count == 2 }
        XCTAssertEqual(fixture.uploader.payload(fixture.uploader.uploads[1])["grant_id"] as? String, Self.grantB)
        await fixture.uploader.acknowledge(fixture.uploader.uploads[1])
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty) == true }
    }

    // Observable contract: `409 grant_retired` ends that one entry, never the
    // link, and the data is read again under the current grant.
    @MainActor
    func testGrantRetiredDropsTheEntryAndReadsAgain() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        fixture.coordinator.currentGrantID = Self.grantA
        let observer = try XCTUnwrap(fixture.reader.observer)
        await observer()
        try await eventually { fixture.uploader.uploads.count == 1 }
        var manifestsAsked = 0
        fixture.coordinator.onGrantRetired = { manifestsAsked += 1 }
        // A second entry queued under the same grant waits behind the head.
        await observer()
        let queued = try HealthDeviceStore(directory: fixture.directory).state.uploads
        XCTAssertEqual(queued.count, 2)
        let reads = fixture.reader.days.count
        await fixture.uploader.fail(fixture.uploader.uploads[0], HealthSyncError.http(409, "grant_retired", nil))
        try await eventually { manifestsAsked == 1 }
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty,
                      "everything queued under the refused grant is dropped, not sent")
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.uploads.contains(fixture.uploader.uploads[0].id))
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.reader.days.count, reads, "never read again under the refused grant")
        fixture.coordinator.currentGrantID = Self.grantB
        try await eventually { fixture.uploader.uploads.count == 2 }
        XCTAssertGreaterThan(fixture.reader.days.count, reads)
        XCTAssertEqual(fixture.uploader.payload(fixture.uploader.uploads[1])["grant_id"] as? String, Self.grantB)
        XCTAssertNil(fixture.coordinator.notice, "the link is untouched")
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.suspended)
        XCTAssertNotNil(fixture.credentials.identity)
    }

    // Observable contract: on the device link, a history slice refused with
    // `grant_retired` is not sliced again under that grant (nothing keeps going
    // after access is withdrawn); the walk resumes once the link names a new grant.
    @MainActor
    func testHistoryEntryWaitsForTheNextForegroundSecureConnection() async throws {
        let answer = LinkAnswer(offer: ["version": 1, "from": "2026-11-11", "complete": false, "accepted_seq": 0])
        let fixture = try await linkedHistoryFixture(answer: answer, oldest: "2026-10-12")
        try await eventually { !fixture.uploader.uploads.isEmpty }
        let original = try XCTUnwrap(fixture.uploader.uploads.first)
        let queued = try XCTUnwrap(HealthDeviceStore(directory: fixture.directory).state.history?.uploads)
        XCTAssertEqual(queued, [original.id])
        await fixture.uploader.fail(original, HealthSyncError.code("secure_connection_required"))
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.history?.uploads, queued)
        XCTAssertTrue(FileManager.default.fileExists(atPath: original.file.path))
        let resume = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.uploader.uploads.filter { $0.id == original.id }.count == 2 }
        await fixture.uploader.acknowledgeHistory(original, from: "2026-10-12", complete: true)
        fixture.uploader.autoAcknowledge = true
        for pending in fixture.uploader.uploads where pending.id != original.id && FileManager.default.fileExists(atPath: pending.file.path) {
            await fixture.uploader.acknowledge(pending)
        }
        await resume.value
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.history?.uploads.isEmpty) == true }
    }

    @MainActor
    func testARetiredGrantStopsTheHistoryWalkUntilANewGrant() async throws {
        let offer: [String: Any] = ["version": 1, "from": "2026-11-11", "complete": false, "accepted_seq": 0]
        let answer = LinkAnswer(offer: offer)
        let fixture = try await linkedHistoryFixture(answer: answer, oldest: "2026-01-01")
        var asked = 0
        fixture.coordinator.onGrantRetired = { asked += 1 }
        try await eventually { fixture.uploader.uploads.count == 1 }
        await fixture.uploader.fail(fixture.uploader.uploads[0], HealthSyncError.http(409, "grant_retired", nil))
        try await eventually { asked == 1 }
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(fixture.uploader.uploads.count, 1, "no slice again under the refused grant")
        XCTAssertEqual(fixture.reader.slices.count, 1)
        answer.grant = Self.grantB
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized,
            link: Self.historyLink, grantID: Self.grantB, history: offer
        )
        // The refused data is read again under the new grant (a recent upload);
        // once it is acknowledged the walk resumes, stamped with the new grant.
        try await eventually { fixture.uploader.uploads.count == 2 }
        XCTAssertEqual(fixture.uploader.payload(fixture.uploader.uploads[1])["grant_id"] as? String, Self.grantB)
        await fixture.uploader.acknowledge(fixture.uploader.uploads[1])
        try await eventually { fixture.uploader.uploads.contains { fixture.uploader.payload($0)["stream"] as? String == "history"
            && fixture.uploader.payload($0)["grant_id"] as? String == Self.grantB } }
    }

    private static let historyLink = "dev_1#3"

    /// What the instance's link manifest answers in `linkedHistoryFixture`.
    @MainActor
    private final class LinkAnswer {
        var grant: String? = HealthSyncTests.grantA
        var offer: [String: Any]
        init(offer: [String: Any]) { self.offer = offer }
    }

    // Observable contract: a history slice the instance refuses (422) is
    // dropped alone; the walk is neither suspended nor read again in the same
    // wake (where it would be refused again at once); the next wake reads it.
    @MainActor
    func testARefusedHistorySliceIsReadAgainInTheNextWakeNotThisOne() async throws {
        let offer: [String: Any] = ["version": 1, "from": "2026-11-11", "complete": false, "accepted_seq": 0]
        let fixture = try await linkedHistoryFixture(answer: LinkAnswer(offer: offer), oldest: "2026-01-01")
        try await eventually { fixture.uploader.uploads.count == 1 }
        XCTAssertEqual(fixture.uploader.payload(fixture.uploader.uploads[0])["stream"] as? String, "history")
        await fixture.uploader.fail(fixture.uploader.uploads[0], HealthSyncError.http(422, "invalid_payload", nil))
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(fixture.uploader.uploads.count, 1, "not again in this wake")
        XCTAssertEqual(fixture.reader.slices.count, 1)
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.suspended)
        XCTAssertNotNil(fixture.reader.observer)
        await fixture.coordinator.resume(foreground: false)
        try await eventually { fixture.uploader.uploads.count == 2 }
        XCTAssertEqual(fixture.reader.slices.count, 2)
    }

    /// Health's device already on the link of its instance (grant A named, no
    /// adoption owed), restored; the link's manifest hook answers with `answer`
    /// as the App's hook does (the convergence pass asks for it before any
    /// history is read), so the history walk starts as in a shipped build.
    @MainActor
    private func linkedHistoryFixture(
        answer: LinkAnswer, oldest: String, holdUploads: Bool = false
    ) async throws -> HealthCoordinatorFixture {
        let fixture = try coordinatorFixture(savedIdentity: true, history: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.coordinator.protectedDataAvailable = { true }
        fixture.reader.oldest = try localDay(oldest)
        fixture.uploader.holdUploads = holdUploads
        let origin = fixture.origin.serialized
        fixture.coordinator.onChannelManifestDue = { [weak coordinator = fixture.coordinator] in
            await coordinator?.channelManifest(
                accountID: "account-1", instanceID: "instance-1", origin: origin,
                link: Self.historyLink, grantID: answer.grant, history: answer.offer
            ) ?? false
        }
        try HealthDeviceStore(directory: fixture.directory).update {
            $0.channelLink = Self.historyLink
            $0.channelGrant = Self.grantA
        }
        await fixture.coordinator.resume(foreground: false)
        return fixture
    }

    // Observable contract: a refusal names the refused entry's own stamp. An
    // unstamped legacy upload refused while grant A is current does not block
    // A: the data is read again under A at once.
    @MainActor
    func testARefusedLegacyUploadReadsAgainUnderTheCurrentGrant() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let store = try HealthDeviceStore(directory: fixture.directory)
        _ = try store.enqueue(["device_seq": 7, "window": [:], "items": [], "failures": []])
        try store.update { $0.sequence = 7 }
        fixture.coordinator.currentGrantID = Self.grantA
        await fixture.coordinator.resume(foreground: false)
        try await eventually { fixture.uploader.uploads.count == 1 }
        await fixture.uploader.fail(fixture.uploader.uploads[0], HealthSyncError.http(409, "grant_retired", nil))
        try await eventually { fixture.uploader.uploads.count == 2 }
        XCTAssertEqual(fixture.uploader.payload(fixture.uploader.uploads[1])["grant_id"] as? String, Self.grantA)
    }

    // Observable contract: persisted entries stamped with an older grant are
    // all dropped before sending, even when the grant was set before the
    // store loaded (a drain keeps removing foreign heads).
    @MainActor
    func testEveryForeignHeadIsDroppedBeforeSending() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let store = try HealthDeviceStore(directory: fixture.directory)
        _ = try store.enqueue(["device_seq": 3, "grant_id": Self.grantB, "window": [:], "items": [], "failures": []])
        _ = try store.enqueue(["device_seq": 4, "grant_id": Self.grantB, "window": [:], "items": [], "failures": []])
        try store.update { $0.sequence = 4 }
        fixture.coordinator.currentGrantID = Self.grantA
        await fixture.coordinator.resume(foreground: false)
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty) == true }
        XCTAssertTrue(fixture.uploader.uploads.isEmpty, "no foreign-grant payload is sent")
    }

    // Observable contract: a read in flight when its grant is refused never
    // enqueues or sends its result under that grant.
    @MainActor
    func testAReadInFlightWhenItsGrantIsRefusedSendsNothing() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        fixture.coordinator.currentGrantID = Self.grantA
        let observer = try XCTUnwrap(fixture.reader.observer)
        await observer()
        try await eventually { fixture.uploader.uploads.count == 1 }
        fixture.reader.holdQueries = true
        let reads = fixture.reader.days.count
        let pending = Task { @MainActor in await observer() }
        try await eventually { fixture.reader.days.count == reads + 1 }
        await fixture.uploader.fail(fixture.uploader.uploads[0], HealthSyncError.http(409, "grant_retired", nil))
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty) == true }
        fixture.reader.holdQueries = false
        fixture.reader.releaseQuery()
        await pending.value
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty)
    }

    @MainActor
    func testBeforeTheGrantIsKnownAStampedOutboxIsKept() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let store = try HealthDeviceStore(directory: fixture.directory)
        let id = try store.enqueue(["device_seq": 50, "grant_id": Self.grantB, "window": [:], "items": [], "failures": []])
        try store.update { $0.sequence = 50 }
        await fixture.coordinator.resume(foreground: false)
        try await eventually { fixture.uploader.uploads.contains { $0.id == id } }
    }

    // Observable contract (device-channel.md, switch §5): after adoption the
    // whole legacy outbox is discarded and its waiters fail (nothing succeeds
    // by migration); one fresh recent window goes out on a sequence above the
    // App's own last one.
    @MainActor
    func testReconcileAfterAdoptionDiscardsTheLegacyOutboxAndSendsOneFreshWindow() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        let observer = try XCTUnwrap(fixture.reader.observer)
        await observer()
        try await eventually { fixture.uploader.uploads.count == 1 }
        let legacy = fixture.uploader.uploads[0]
        fixture.coordinator.currentGrantID = Self.grantA
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.contains(legacy.id),
                      "an unstamped legacy entry waits for reconciliation")
        try fixture.coordinator.reconcileAfterAdoption()
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.uploads.contains(legacy.id))
        try await eventually { fixture.uploader.uploads.count == 2 }
        let fresh = fixture.uploader.uploads[1]
        XCTAssertGreaterThan(fresh.sequence.int64Value, legacy.sequence.int64Value)
        XCTAssertEqual(fixture.uploader.payload(fresh)["grant_id"] as? String, Self.grantA)
        // A late ACK for the discarded upload changes nothing.
        await fixture.uploader.acknowledge(legacy)
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.contains(fresh.id))
    }

    // Observable contract (Product, 11-29): with history, iOS 27+ shows the
    // line about the system sheet's "how much data" choice and the released
    // first sentence; older iOS keeps the "earlier records" clause and no
    // line; with the release switch off, neither changes.
    @MainActor
    func testHistoryConsentWordingFollowsTheSystemSheet() {
        let released = String(localized: "health.explanation")
        XCTAssertEqual(HealthConsentView.explanation(history: true, asksHowMuchData: true), released)
        XCTAssertEqual(HealthConsentView.explanation(history: true, asksHowMuchData: false),
                       String(localized: "health.explanation.history"))
        XCTAssertEqual(HealthConsentView.explanation(history: false, asksHowMuchData: false), released)
        XCTAssertEqual(HealthConsentView.dataAmountHint(history: true, asksHowMuchData: true),
                       String(localized: "health.data_amount_hint"))
        XCTAssertNil(HealthConsentView.dataAmountHint(history: true, asksHowMuchData: false))
        XCTAssertNil(HealthConsentView.dataAmountHint(history: false, asksHowMuchData: true))
    }

    // Observable contract: an App built with the channel's release switch off
    // (`historyEnabled: false`, the seam; the shipped build has it on) gives an
    // instance that offers history exactly the released behaviour: the 30-day
    // first read on the background session, no `stream` key, no history walk,
    // and the released consent wording.
    @MainActor
    func testWhileTheReleaseSwitchIsOffAnOfferChangesNothing() async throws {
        let fixture = try coordinatorFixture(history: false)
        XCTAssertFalse(fixture.coordinator.historyEnabled)
        fixture.coordinator.protectedDataAvailable = { true }
        fixture.client.historyOffer = ["version": 1, "from": "2026-11-11", "complete": false, "accepted_seq": 0]
        fixture.reader.oldest = try localDay("2026-01-01")
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        try await eventually { !fixture.uploader.uploads.isEmpty }
        XCTAssertEqual(fixture.reader.days.first, 30)
        XCTAssertNil(fixture.uploader.payload(fixture.uploader.uploads[0])["stream"])
        XCTAssertTrue(fixture.client.uploadCalls.isEmpty)
        await fixture.uploader.acknowledge(fixture.uploader.uploads[0])
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.reader.oldestQueries, 0, "no history walk")
        XCTAssertTrue(fixture.reader.slices.isEmpty)
        XCTAssertNil(fixture.coordinator.historyAdvertisement)
        let target = HealthConnectionTarget(accountID: "account-1", instanceID: "instance-1", name: "Fixture", origin: fixture.origin.serialized)
        let offView = HealthConsentView(request: HealthConsentRequest(target: target, metrics: ["steps"]), answer: { _ in })
        XCTAssertFalse(offView.history)
        XCTAssertEqual(HealthConsentView.explanation(history: false), String(localized: "health.explanation"))
    }

    // Observable contract: the sheet words the history the instance will invite
    // only for a claim over the device link; a page-driven connect (an instance
    // without the channel, or one that offers history only in its legacy reply)
    // gets the released wording and no line about choosing all recorded data.
    @MainActor
    func testOnlyALinkRequestsConsentSheetWordsTheHistory() throws {
        let target = HealthConnectionTarget(accountID: "account-1", instanceID: "instance-1", name: "Fixture", origin: "https://instance-one.example")
        let legacy = HealthConsentView(request: HealthConsentRequest(target: target, metrics: ["steps"]), answer: { _ in })
        XCTAssertFalse(legacy.history)
        XCTAssertEqual(HealthConsentView.explanation(history: legacy.history, asksHowMuchData: false), String(localized: "health.explanation"))
        XCTAssertNil(HealthConsentView.dataAmountHint(history: legacy.history, asksHowMuchData: true))
        var linked = HealthConsentRequest(target: target, metrics: ["steps"])
        linked.offersHistory = true
        let link = HealthConsentView(request: linked, answer: { _ in })
        XCTAssertTrue(link.history)
        XCTAssertEqual(HealthConsentView.explanation(history: link.history, asksHowMuchData: false),
                       String(localized: "health.explanation.history"))
        XCTAssertEqual(HealthConsentView.dataAmountHint(history: link.history, asksHowMuchData: true),
                       String(localized: "health.data_amount_hint"))
    }

    // Observable contract: a page-driven connect ignores an instance's history
    // offer (a connection on the old page channel carries no history), so a
    // 3.2.10-era instance that offers history in its pairing reply gets only the
    // 30-day first read the sheet promised: no walk, no history upload, and
    // the sheet it showed was the released one. Credible regression: accepting
    // the offer after consent uploads more than the person was told.
    @MainActor
    func testAPageDrivenConnectIgnoresAnInstancesHistoryOffer() async throws {
        let fixture = try coordinatorFixture(history: true)
        fixture.coordinator.protectedDataAvailable = { true }
        fixture.client.historyOffer = Self.offer
        fixture.reader.oldest = try localDay("2026-01-01")
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        XCTAssertEqual(fixture.coordinator.consent?.offersHistory, false)
        fixture.coordinator.answerConsent(true)
        let state = await operation.value
        XCTAssertEqual(state, "connected")
        try await eventually { !fixture.uploader.uploads.isEmpty }
        XCTAssertEqual(fixture.reader.days.first, 30)
        XCTAssertNil(fixture.uploader.payload(fixture.uploader.uploads[0])["stream"])
        XCTAssertTrue(fixture.client.uploadCalls.isEmpty)
        await fixture.uploader.acknowledge(fixture.uploader.uploads[0])
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.reader.oldestQueries, 0, "no history walk")
        XCTAssertTrue(fixture.reader.slices.isEmpty)
        XCTAssertNil(fixture.coordinator.historyAdvertisement)
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.history)
    }

    // Observable contract: a device on the link takes the instance's history
    // offer with no help from the legacy test seam.
    @MainActor
    func testADeviceOnTheLinkTakesTheHistoryOfferWithoutTheLegacySeam() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true, history: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.coordinator.protectedDataAvailable = { true }
        await fixture.coordinator.resume(foreground: false)
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: String(repeating: "a", count: 32),
            history: ["version": 1, "from": "2026-11-11", "complete": false, "accepted_seq": 0]
        )
        XCTAssertTrue(fixture.coordinator.isOnLink)
        XCTAssertNotNil(fixture.coordinator.historyAdvertisement)
    }

    // Observable contract: observer wakes that arrive while a query runs are
    // all answered by one fresh query that starts after them, not one each in
    // a row. HealthKit fires every observer once at registration (nine types),
    // and each serial full query delayed the connect's own sync behind them.
    // Credible regression: every waiting plain sync runs its own query again.
    @MainActor
    func testObserverWakesDuringAQueryShareOneFollowUpQuery() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        let observer = try XCTUnwrap(fixture.reader.observer)
        let before = fixture.reader.days.count
        fixture.reader.holdQueries = true
        let first = Task { @MainActor in await observer() }
        try await eventually { fixture.reader.days.count == before + 1 }
        let later = (0..<5).map { _ in Task { @MainActor in await observer() } }
        for _ in 0..<20 { await Task.yield() }
        fixture.reader.releaseQuery()
        try await eventually { fixture.reader.days.count == before + 2 }
        for _ in 0..<20 { await Task.yield() }
        fixture.reader.holdQueries = false
        fixture.reader.releaseQuery()
        await first.value
        for task in later { await task.value }
        XCTAssertEqual(fixture.reader.days.count, before + 2, "five waiting wakes need one fresh query")
    }

    @MainActor
    func testFailedLogoutCleanupCannotRestoreEvenForTheSameAccountAfterRelaunch() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        let observer = try XCTUnwrap(fixture.reader.observer)
        await observer()
        let payload = try XCTUnwrap(fixture.uploader.uploads.first).file
        fixture.credentials.clearError = HealthSyncError.code("credential_unavailable")
        await fixture.coordinator.logout()
        XCTAssertNotNil(try fixture.credentials.load())
        XCTAssertFalse(FileManager.default.fileExists(atPath: payload.path))
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending)
        let queries = fixture.reader.days.count
        let calls = fixture.client.calls.count
        let restarted = HealthSyncCoordinator(
            credentials: fixture.credentials, reader: fixture.reader, client: fixture.client,
            uploader: fixture.uploader, directory: fixture.directory
        )
        restarted.accountIDProvider = { "account-1" }
        await restarted.resume(foreground: true)
        XCTAssertEqual(fixture.reader.days.count, queries)
        XCTAssertFalse(fixture.client.calls.dropFirst(calls).contains { $0.path.hasSuffix("manifest") || $0.path.hasSuffix("claim") })
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending)
        fixture.credentials.clearError = nil
        await restarted.resume(foreground: false)
        XCTAssertNil(try fixture.credentials.load())
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
    }

    /// A refusal (422) never silences the phone: it keeps observing and the
    /// next wake asks again. Only a 426 (update required) suspends.
    @MainActor
    func testA422IsTriedAgainAtTheNextWakeWhileA426StillSuspends() async throws {
        for status in [422, 426] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.client.manifestError = HealthSyncError.http(status, "future_server_code", nil)
            await fixture.coordinator.resume(foreground: false)
            let calls = fixture.client.calls.count
            XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.suspended, status == 426)
            XCTAssertEqual(fixture.reader.observer == nil, status == 426)
            XCTAssertEqual(fixture.coordinator.notice, status == 426 ? "health.update_required" : "health.connection_failed")
            await fixture.coordinator.resume(foreground: true)
            if status == 426 {
                XCTAssertEqual(fixture.client.calls.count, calls)
                XCTAssertTrue(fixture.reader.days.isEmpty)
            } else {
                XCTAssertTrue(fixture.client.calls.dropFirst(calls).contains { $0.path.hasSuffix("manifest") })
                XCTAssertFalse(fixture.reader.days.isEmpty)
            }
        }
    }

    /// The owner's phone (rc4, 78.1): its fractional steps were refused, and
    /// that dropped upload suspended Health for good. Now the upload alone is
    /// dropped; its request reads failed with each metric's real read state;
    /// the phone keeps observing and the next delivery uploads again.
    @MainActor
    func testARefusedUploadIsDroppedAloneAndTheNextDeliveryUploadsAgain() async throws {
        let fixture = try coordinatorFixture()
        let connecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        _ = await connecting.value
        try await eventually { fixture.uploader.uploads.count == 1 }
        await fixture.uploader.fail(fixture.uploader.uploads[0], HealthSyncError.http(422, "invalid_payload", nil))
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "failed")
        XCTAssertEqual((fixture.client.results[0]["error"] as? [String: Any])?["code"] as? String, "internal")
        let result = try XCTUnwrap(fixture.client.results[0]["result"] as? [String: Any])
        XCTAssertEqual(result["metrics"] as? [String: String], ["steps": "empty"], "the state it was read with")
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertFalse(state.suspended)
        XCTAssertTrue(state.uploads.isEmpty)
        XCTAssertEqual(fixture.coordinator.notice, "health.connection_failed")
        let observer = try XCTUnwrap(fixture.reader.observer, "still observing")
        await observer()
        try await eventually { fixture.uploader.uploads.count == 2 }
    }

    /// The same on the legacy request route: a new `health.refresh` claim whose
    /// upload is refused keeps each metric's read state; only the top-level
    /// error says `internal`.
    @MainActor
    func testARefusedRefreshUploadOnTheLegacyRouteKeepsItsReadStates() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = [[[
            "id": "refresh-1", "operation": "health.refresh", "claim_token": "claim-r",
            "created_at": "2026-11-18T00:00:00Z", "expires_at": "2026-11-19T00:00:00Z",
            "requires_user": false, "metrics": ["steps"],
        ]]]
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        func refreshUpload() -> String? {
            try? HealthDeviceStore(directory: fixture.directory).state.completed["refresh-1"]?.uploadID
        }
        try await eventually { refreshUpload() != nil }
        let refresh = try XCTUnwrap(refreshUpload())
        // Entries queued ahead of it (the activation refresh) are acknowledged.
        var acknowledged = Set<String>()
        try await eventually(timeout: .seconds(10)) {
            for upload in fixture.uploader.uploads where upload.id != refresh && !acknowledged.contains(upload.id) {
                acknowledged.insert(upload.id)
                Task { await fixture.uploader.acknowledge(upload) }
            }
            return fixture.uploader.uploads.contains { $0.id == refresh }
        }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first { $0.id == refresh })
        await fixture.uploader.fail(upload, HealthSyncError.http(422, "invalid_payload", nil))
        try await eventually { fixture.client.results.contains { $0["claim_token"] as? String == "claim-r" } }
        try await Task.sleep(for: .milliseconds(200))
        let kept = try XCTUnwrap(try HealthDeviceStore(directory: fixture.directory).state.completed["refresh-1"])
        XCTAssertEqual(kept.states, ["steps": "empty"], "the state it was read with")
        XCTAssertEqual(kept.error, "internal")
        XCTAssertEqual(kept.outcome, "failed")
        for sent in fixture.client.results where sent["claim_token"] as? String == "claim-r" {
            XCTAssertEqual((sent["result"] as? [String: Any])?["metrics"] as? [String: String], ["steps": "empty"])
        }
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.suspended)
    }

    /// A phone an older build suspended on the device link for a refused
    /// upload (the only cause there) comes back by itself at its next launch.
    /// Off the link a suspension may be a 426 and stays until adoption
    /// (`testALinkThatNamesNoGrantAdoptsNothing`).
    @MainActor
    func testAnOnLinkSuspensionAnOlderBuildLeftIsLiftedAtTheNextLaunch() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        // What an older build left: adopted onto the link, then a refused upload.
        try HealthDeviceStore(directory: fixture.directory).update {
            $0.channelLink = "dev_1#3"
            $0.channelGrant = String(repeating: "b", count: 32)
            $0.suspended = true
        }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertTrue(fixture.coordinator.isOnLink)
        XCTAssertNotNil(fixture.reader.observer, "observing again")
        let observer = try XCTUnwrap(fixture.reader.observer)
        await observer()
        try await eventually { !fixture.uploader.uploads.isEmpty }
    }

    @MainActor
    func testRepeatedClaimsUseTheDurableResultWithoutQueryingAgain() async throws {
        let fixture = try coordinatorFixture()
        fixture.uploader.autoAcknowledge = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let connected = await operation.value
        XCTAssertEqual(connected, "connected")
        try await eventually { fixture.reader.days == [30] && !fixture.client.results.isEmpty }
        fixture.client.claims = [[claim(token: "claim-2")], [claim(token: "claim-3")]]
        await fixture.coordinator.resume(foreground: true)
        try await eventually { fixture.client.pendingClaims.count == 1 }
        // One routine foreground query is required independently of claims.
        XCTAssertEqual(fixture.reader.days, [30, 8])
        XCTAssertEqual(
            fixture.client.results.compactMap { $0["claim_token"] as? String },
            ["claim-1", "claim-2", "claim-3"]
        )
        XCTAssertEqual(fixture.uploader.uploads.count, 2)
        let reopened = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertEqual(reopened.state.completed["request-1"]?.claimToken, "claim-3")
        XCTAssertEqual(reopened.state.completed["request-1"]?.acknowledged, true)
    }

    @MainActor
    func testObserverChangesDuringAnActiveQueryWaitForAFreshDurablePayload() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        let observer = try XCTUnwrap(fixture.reader.observer)
        fixture.reader.holdQueries = true
        let first = Task { await observer() }
        try await eventually { fixture.reader.days.count == 1 }
        var secondCompleted = false
        let second = Task { await observer(); secondCompleted = true }
        await Task.yield()
        XCTAssertEqual(fixture.reader.days.count, 1)
        XCTAssertFalse(secondCompleted)
        fixture.reader.releaseQuery()
        try await eventually { fixture.reader.days.count == 2 }
        XCTAssertFalse(secondCompleted)
        let firstSnapshot = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertEqual(firstSnapshot.state.uploads.count, 1)
        fixture.reader.releaseQuery()
        await first.value
        await second.value
        let final = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertEqual(final.state.uploads.count, 2)
        XCTAssertEqual(final.state.sequence, 2)
        XCTAssertTrue(secondCompleted)
    }

    @MainActor
    func testRestoreQueriesAnInterruptedReservationAndWaitsForTheNewPayloadAck() async throws {
        let directory = try temporaryDirectory()
        let store = try HealthDeviceStore(directory: directory)
        try store.update { $0.completed["request-1"] = pendingResult() }
        let fixture = try coordinatorFixture(directory: directory, savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.reader.days, [30])
        XCTAssertTrue(fixture.client.results.isEmpty)
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        let pending = try HealthDeviceStore(directory: directory)
        XCTAssertEqual(pending.state.completed["request-1"]?.uploadID, upload.id)
        XCTAssertEqual(pending.state.completed["request-1"]?.ready, true)
        await fixture.uploader.acknowledge(upload)
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.results.first?["outcome"] as? String, "succeeded")
        XCTAssertEqual(fixture.reader.days, [30])
    }

    @MainActor
    func testRestoreReplaysDurablePayloadWithoutRequeryAndConsumesItsAck() async throws {
        let directory = try temporaryDirectory()
        let store = try HealthDeviceStore(directory: directory)
        _ = try store.nextSequence()
        try store.update { $0.completed["request-1"] = pendingResult() }
        let id = try store.enqueue(["device_seq": 1, "items": [], "failures": []]) { state, uploadID in
            state.completed["request-1"]?.ready = true
            state.completed["request-1"]?.outcome = "succeeded"
            state.completed["request-1"]?.states = ["steps": "empty"]
            state.completed["request-1"]?.error = nil
            state.completed["request-1"]?.uploadID = uploadID
        }
        let fixture = try coordinatorFixture(directory: directory, savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertTrue(fixture.client.results.isEmpty)
        XCTAssertEqual(fixture.uploader.uploads.map(\.id), [id])
        await fixture.uploader.acknowledge(try XCTUnwrap(fixture.uploader.uploads.first))
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.results.first?["outcome"] as? String, "succeeded")
        let reopened = try HealthDeviceStore(directory: directory)
        XCTAssertTrue(reopened.state.uploads.isEmpty)
        XCTAssertNil(reopened.state.completed["request-1"]?.uploadID)
        XCTAssertEqual(reopened.state.completed["request-1"]?.acknowledged, true)
        XCTAssertFalse(FileManager.default.fileExists(atPath: store.file(id).path))
    }

    @MainActor
    func testSetupFailuresRollbackBeforeObserversOrUpload() async throws {
        for status in [500, 426] {
            let fixture = try coordinatorFixture()
            fixture.client.manifestError = HealthSyncError.http(status, "fixture_failure", nil)
            let operation = fixture.connect()
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(true)
            let result = await operation.value
            XCTAssertEqual(result, "failed")
            XCTAssertNil(fixture.credentials.identity)
            XCTAssertNil(fixture.reader.observer)
            XCTAssertTrue(fixture.reader.days.isEmpty)
            XCTAssertTrue(fixture.uploader.uploads.isEmpty)
            XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" && $0.credential == "memory-only" })
            XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        }
    }

    @MainActor
    func testExactConnectClaimIsRequiredForCommit() async throws {
        for claims in [[], [["id": "other", "operation": "health.connect", "claim_token": "c", "metrics": ["steps"]]],
                       [["id": "request-1", "operation": "health.refresh", "claim_token": "c", "metrics": ["steps"]]]] {
            let fixture = try coordinatorFixture()
            fixture.client.claims = [claims]
            let operation = fixture.connect()
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(true)
            let result = await operation.value
            XCTAssertEqual(result, "failed")
            XCTAssertNil(fixture.credentials.identity)
            XCTAssertNil(fixture.reader.observer)
            XCTAssertTrue(fixture.reader.days.isEmpty)
            XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        }
    }

    @MainActor
    func testResumeDoesNotCleanActiveProvisionalConnect() async throws {
        let fixture = try coordinatorFixture()
        fixture.client.claims = []
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { !fixture.client.pendingClaims.isEmpty }
        await fixture.coordinator.resume(foreground: false)
        await fixture.coordinator.resume(foreground: true)
        XCTAssertNotNil(fixture.credentials.identity)
        XCTAssertNil(fixture.reader.observer)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertEqual(fixture.client.calls.filter { $0.method == "DELETE" }.count, 0)
        let continuation = fixture.client.pendingClaims.removeFirst()
        continuation.resume(returning: ["requests": [claim(token: "lease")]])
        let result = await operation.value
        XCTAssertEqual(result, "connected")
        try await eventually { !fixture.uploader.uploads.isEmpty }
    }

    @MainActor
    func testConnectedPrecedesUploadAckWithoutPrematureRequestSuccess() async throws {
        let fixture = try coordinatorFixture()
        fixture.reader.holdQueries = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let result = await operation.value
        XCTAssertEqual(result, "connected")
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.committedDeviceID, "device-1")
        XCTAssertEqual(state.completed["request-1"]?.ready, false)
        XCTAssertTrue(fixture.client.results.isEmpty)
        try await eventually { fixture.reader.days.count == 1 }
        fixture.reader.releaseQuery()
        try await eventually { fixture.uploader.uploads.count == 1 }
        XCTAssertTrue(fixture.client.results.isEmpty)
        await fixture.uploader.acknowledge(fixture.uploader.uploads[0])
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "succeeded")
    }

    @MainActor
    func testFailedSetupCleanupRetriesAfterRelaunch() async throws {
        let fixture = try coordinatorFixture()
        fixture.client.holdManifest = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.client.manifestContinuation != nil }
        // Keychain failure is injected before the failed setup rolls back.
        fixture.credentials.clearError = HealthSyncError.code("credential_unavailable")
        let heldManifest = fixture.client.manifestContinuation
        fixture.client.manifestContinuation = nil
        heldManifest?.resume(throwing: HealthSyncError.http(500, "fixture_failure", nil))
        _ = await operation.value
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending)
        fixture.credentials.clearError = nil
        let restarted = HealthSyncCoordinator(credentials: fixture.credentials, reader: fixture.reader,
            client: fixture.client, uploader: fixture.uploader, directory: fixture.directory)
        await restarted.resume(foreground: false)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        XCTAssertGreaterThan(fixture.reader.disables, 0)
    }

    @MainActor
    func testUncommittedAndDifferentWebsiteStoreCredentialsFailClosed() async throws {
        for committed in [false, true] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            if committed { fixture.coordinator.websiteDataStoreIDProvider = { UUID() } }
            else { try HealthDeviceStore(directory: fixture.directory).update { $0.committedDeviceID = nil } }
            await fixture.coordinator.resume(foreground: false)
            XCTAssertNil(fixture.credentials.identity)
            XCTAssertTrue(fixture.reader.days.isEmpty)
            XCTAssertNil(fixture.reader.observer)
            XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" })
        }
    }

    func testKeychainReadKeepsProtectionDistinctFromMissingAndOtherFailures() throws {
        let access = HealthMemoryKeychainAccess()
        let credentials = HealthCredentialStore(itemAccess: access)
        XCTAssertNil(try credentials.load())
        for status in [errSecInteractionNotAllowed, errSecNotAvailable] {
            access.readStatus = status
            XCTAssertThrowsError(try credentials.load()) { error in
                guard case HealthCredentialReadError.status(let actual) = error else {
                    return XCTFail("The original Keychain status must survive classification.")
                }
                XCTAssertEqual(actual, status)
            }
        }
    }

    @MainActor
    func testProtectedStartupWaitsForUnlockedAuthoritativeAccountBeforeBindingComparison() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.credentials.loadError = HealthCredentialReadError.status(errSecInteractionNotAllowed)
        fixture.coordinator.captureStartupReadiness()
        fixture.coordinator.websiteDataStoreIDProvider = { UUID() }
        fixture.coordinator.protectedDataAvailable = { false }
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertTrue(fixture.client.calls.isEmpty)
        XCTAssertNotNil(fixture.credentials.identity)
        fixture.credentials.loadError = nil
        fixture.coordinator.protectedDataAvailable = { true }
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testPausingSameAccountRetainsBindingAndCatalogRemovalTargetsPairedInstance() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        fixture.coordinator.accountEvent(.authorizationUnavailable)
        XCTAssertNotNil(fixture.credentials.identity)
        XCTAssertNil(fixture.reader.observer)
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: []))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNotNil(fixture.credentials.identity)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNotNil(fixture.credentials.identity)
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["other-instance"]))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testReadableCorruptStateClearsCapturedCredentialWithoutQuerying() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        try Data("{broken".utf8).write(to: fixture.directory.appendingPathComponent("state.json"))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testUnknown403RetainsCommittedOutboxAndCredential() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        await fixture.reader.observer?()
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        await fixture.uploader.onComplete?(upload.id, .failure(HealthSyncError.http(403, "internal", nil)))
        XCTAssertNotNil(fixture.credentials.identity)
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.uploads, [upload.id])
        XCTAssertFalse(state.suspended)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testPendingUploadStaysCommittedBeyondTheBoundedAttemptWithoutSuccess() async throws {
        let fixture = try coordinatorFixture()
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await operation.value
        XCTAssertEqual(reply, "connected")
        try await eventually { fixture.uploader.uploads.count == 1 }
        try await Task.sleep(for: .seconds(41))
        XCTAssertNotNil(fixture.credentials.identity)
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.committedDeviceID, "device-1")
        XCTAssertEqual(state.uploads.count, 1)
        XCTAssertFalse(state.completed["request-1"]?.acknowledged ?? true)
        XCTAssertTrue(fixture.client.results.isEmpty)
    }

    @MainActor
    func testOldSetupFailureCannotClearANewerCommittedConnection() async throws {
        let fixture = try coordinatorFixture()
        fixture.client.holdManifest = true
        let old = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.client.manifestContinuation != nil }
        let oldManifest = fixture.client.manifestContinuation
        fixture.client.manifestContinuation = nil
        await fixture.coordinator.logout()
        fixture.client.holdManifest = false
        let replacement = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let connected = await replacement.value
        XCTAssertEqual(connected, "connected")
        oldManifest?.resume(throwing: HealthSyncError.http(401, "device_revoked", nil))
        let failed = await old.value
        XCTAssertEqual(failed, "failed")
        XCTAssertNotNil(fixture.credentials.identity)
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "device-1")
        // A stale defer must not release another connect's generation or clear it.
        try await eventually { fixture.uploader.uploads.count == 1 }
    }

    @MainActor
    func testConcurrentResumeAndInitialWorkerReuseTheCommittedRequestPayload() async throws {
        let fixture = try coordinatorFixture()
        fixture.reader.holdQueries = true
        let operation = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let connected = await operation.value
        XCTAssertEqual(connected, "connected")
        try await eventually { fixture.reader.days.count == 1 }
        let resume = Task { await fixture.coordinator.resume(foreground: false) }
        await Task.yield()
        fixture.reader.releaseQuery()
        await resume.value
        XCTAssertEqual(fixture.reader.days, [30])
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads.count, 1)
    }

    @MainActor
    func testColdCleanupRetainsMarkerUntilSystemDeliveryDisableCompletes() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.reader.disableSucceeds = false
        await fixture.coordinator.logout()
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending)
        XCTAssertGreaterThan(fixture.reader.disables, 0)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        fixture.reader.disableSucceeds = true
        await fixture.coordinator.resume(foreground: false)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
    }

    @MainActor
    func testAcknowledgedUploadSurvivesAccountAuthorizationGatesWithoutRetransmission() async throws {
        for pause in [false, true] {
            let fixture = try coordinatorFixture()
            var accountID: String? = "account-1"
            fixture.coordinator.accountIDProvider = { accountID }
            let operation = fixture.connect()
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(true)
            let connected = await operation.value
            XCTAssertEqual(connected, "connected")
            try await eventually { fixture.uploader.uploads.count == 1 }
            let upload = fixture.uploader.uploads[0]
            accountID = nil
            if pause { fixture.coordinator.accountEvent(.authorizationUnavailable) }
            await fixture.uploader.acknowledge(upload)
            let acknowledged = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertTrue(acknowledged.uploads.isEmpty)
            XCTAssertNil(acknowledged.completed["request-1"]?.uploadID)
            XCTAssertFalse(acknowledged.completed["request-1"]?.acknowledged ?? true)
            XCTAssertTrue(fixture.client.results.isEmpty)
            accountID = "account-1"
            if pause {
                fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
            } else { await fixture.coordinator.resume(foreground: false) }
            try await eventually { fixture.client.results.count == 1 }
            XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "succeeded")
            XCTAssertEqual(fixture.uploader.uploads.count, 1)
        }
    }

    @MainActor
    func testOldConnectionAckCannotConsumeNewConnectionPayloadWithTheSameSequence() async throws {
        let fixture = try coordinatorFixture()
        let first = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        _ = await first.value
        try await eventually { fixture.uploader.uploads.count == 1 }
        let old = fixture.uploader.uploads[0]
        await fixture.coordinator.logout()
        fixture.client.pairedDeviceID = "device-2"
        fixture.client.claims = [[claim(token: "new-lease")]]
        let replacement = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        _ = await replacement.value
        try await eventually { fixture.uploader.uploads.count == 2 }
        let current = fixture.uploader.uploads[1]
        XCTAssertEqual(fixture.credentials.identity?.deviceID, "device-2")
        XCTAssertEqual(old.sequence, current.sequence)
        XCTAssertNotEqual(old.id, current.id)
        await fixture.uploader.acknowledge(old)
        let pending = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(pending.uploads, [current.id])
        XCTAssertEqual(pending.completed["request-1"]?.uploadID, current.id)
        XCTAssertTrue(fixture.client.results.isEmpty)
        await fixture.uploader.acknowledge(current)
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "succeeded")
    }

    @MainActor
    func testAuthenticatedEventRestartsPausedObserversOnlyOnce() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var accountID: String? = "account-1"
        fixture.coordinator.accountIDProvider = { accountID }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.reader.starts, 1)
        accountID = nil
        fixture.coordinator.accountEvent(.authorizationUnavailable)
        XCTAssertNil(fixture.reader.observer)
        accountID = "account-1"
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually { fixture.reader.starts == 2 && fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2 }
        XCTAssertNotNil(fixture.reader.observer)
        XCTAssertEqual(fixture.reader.starts, 2)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testInvalidatedRuntimeWebViewRejectsHealthConnectAfterAccountTransition() async throws {
        let server = try LocalHTTPServer { _ in .html("<!doctype html><title>Health fixture</title>") }
        let baseURL = try await server.start()
        addTeardownBlock { server.stop() }
        let origin = try XCTUnwrap(WebOrigin(url: baseURL, requiresHTTPS: false))
        var calls = 0
        let controller = WebViewController(instanceOrigin: origin, websiteDataStore: .nonPersistent(),
            healthConnect: { _, _, _, _ in calls += 1; return "connected" },
            didStartLoading: {}, didFinishLoading: {}, didFailLoading: {})
        controller.loadViewIfNeeded()
        let webView = try XCTUnwrap(controller.view.subviews.compactMap { $0 as? WKWebView }.first)
        webView.load(URLRequest(url: baseURL))
        try await WebKitReadiness.waitForDocument(in: webView)
        let script = "return await window.avibeNative.call('health.connect', {requestId:'request-1', pairingCode:'fixture'});"
        let before = try await webView.callAsyncJavaScript(script, arguments: [:], in: nil, contentWorld: .page)
        XCTAssertEqual((before as? [String: String])?["state"], "connected")
        XCTAssertEqual(calls, 1)
        _ = controller.invalidateForAccountTransition()
        let after = try await webView.callAsyncJavaScript(script, arguments: [:], in: nil, contentWorld: .page)
        XCTAssertEqual((after as? [String: String])?["state"], "failed")
        XCTAssertEqual(calls, 1)
    }

    @MainActor
    func testColdCompletionAccountsForTheDurableHeadWithoutAccountOrKeychain() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { nil }
        fixture.credentials.loadError = HealthCredentialReadError.status(errSecInteractionNotAllowed)
        let upload = try pendingUpload(in: fixture.directory)
        await fixture.uploader.acknowledge(upload)
        let reopened = try HealthDeviceStore(directory: fixture.directory)
        XCTAssertTrue(reopened.state.uploads.isEmpty)
        XCTAssertNil(reopened.state.completed["request-1"]?.uploadID)
        XCTAssertFalse(reopened.state.completed["request-1"]?.acknowledged ?? true)
        XCTAssertFalse(reopened.state.initialBackfillPending)
        XCTAssertFalse(FileManager.default.fileExists(atPath: upload.file.path))
        XCTAssertTrue(fixture.client.calls.isEmpty)
        XCTAssertTrue(fixture.reader.days.isEmpty)
        XCTAssertEqual(fixture.reader.starts, 0)
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        fixture.credentials.loadError = nil
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.resume(foreground: false)
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "succeeded")
    }

    @MainActor
    func testColdCompletionBeforeHeldManifestDoesNotRetransmitAfterRestoration() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let upload = try pendingUpload(in: fixture.directory)
        fixture.client.holdManifest = true
        let restoring = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        await fixture.uploader.acknowledge(upload)
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty)
        fixture.client.releaseManifest()
        await restoring.value
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        XCTAssertTrue(fixture.reader.days.isEmpty)
    }

    @MainActor
    func testColdCompletionRejectsUncommittedNonHeadWrongSequenceAnd409() async throws {
        for invalid in ["uncommitted", "cleanup", "nonHead", "sequence", "boolean", "stale"] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.coordinator.accountIDProvider = { nil }
            let upload = try pendingUpload(in: fixture.directory)
            let persisted = try HealthDeviceStore(directory: fixture.directory)
            if invalid == "uncommitted" { try persisted.update { $0.committedDeviceID = nil } }
            if invalid == "cleanup" { try persisted.update { $0.cleanupPending = true } }
            let id = invalid == "nonHead" ? UUID().uuidString : upload.id
            let result: Result<[String: Any], Error>
            if invalid == "stale" { result = .failure(HealthSyncError.http(409, "stale_seq", nil)) }
            else {
                let accepted: NSNumber = invalid == "boolean" ? NSNumber(value: true)
                    : NSNumber(value: invalid == "sequence" ? 2 : 1)
                result = .success(["accepted_seq": accepted])
            }
            await fixture.uploader.onComplete?(id, result)
            let state = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertEqual(state.uploads, [upload.id], invalid)
            XCTAssertEqual(state.completed["request-1"]?.uploadID, upload.id, invalid)
            XCTAssertTrue(fixture.client.results.isEmpty, invalid)
            XCTAssertTrue(fixture.reader.days.isEmpty, invalid)
        }
    }

    @MainActor
    func testColdCompletionWithUnavailableStorageKeepsTheOutbox() async throws {
        for blockRead in [true, false] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.coordinator.accountIDProvider = { nil }
            let upload = try pendingUpload(in: fixture.directory)
            let blocked = blockRead ? upload.file : fixture.directory
            try FileManager.default.setAttributes([.posixPermissions: 0o000], ofItemAtPath: blocked.path)
            await fixture.uploader.acknowledge(upload)
            try FileManager.default.setAttributes([.posixPermissions: blockRead ? 0o600 : 0o700], ofItemAtPath: blocked.path)
            let state = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertEqual(state.uploads, [upload.id])
            XCTAssertEqual(state.completed["request-1"]?.uploadID, upload.id)
            XCTAssertTrue(FileManager.default.fileExists(atPath: upload.file.path))
            XCTAssertTrue(fixture.client.calls.isEmpty)
        }
    }

    @MainActor
    func testRetiredBackgroundCompletionCannotAcknowledgeAQueuedUpload() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let upload = try pendingUpload(in: fixture.directory)
        let uploader = HealthBackgroundUploader()
        let coordinator = HealthSyncCoordinator(credentials: fixture.credentials, reader: fixture.reader,
            client: fixture.client, uploader: uploader, directory: fixture.directory)
        coordinator.accountIDProvider = { "account-1" }
        coordinator.websiteDataStoreIDProvider = fixture.coordinator.websiteDataStoreIDProvider
        fixture.client.holdManifest = true
        let restoring = Task { await coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        let server = try LocalHTTPServer { _ in .json(#"{"accepted_seq":1}"#) }
        let url = try await server.start()
        addTeardownBlock { server.stop() }
        let session = URLSession(configuration: .ephemeral)
        defer { session.invalidateAndCancel() }
        var task: URLSessionDataTask!
        let data: Data = try await withCheckedThrowingContinuation { continuation in
            task = session.dataTask(with: url) { data, _, error in
                if let error { continuation.resume(throwing: error) }
                else { continuation.resume(returning: data ?? Data()) }
            }
            task.taskDescription = upload.id
            task.resume()
        }
        var systemFinished = false
        uploader.systemCompletion = {
            XCTAssertEqual(try? HealthDeviceStore(directory: fixture.directory).state.uploads, [upload.id])
            systemFinished = true
        }
        uploader.urlSession(session, dataTask: task, didReceive: data)
        uploader.urlSession(session, task: task, didCompleteWithError: nil)
        uploader.urlSessionDidFinishEvents(forBackgroundURLSession: session)
        // Even a successful legacy response cannot dequeue the upload.
        try await eventually { systemFinished }
        XCTAssertNotNil(fixture.client.manifestContinuation)
        XCTAssertTrue(fixture.client.results.isEmpty)
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        XCTAssertTrue(FileManager.default.fileExists(atPath: upload.file.path))
        fixture.client.releaseManifest()
        await restoring.value
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads, [upload.id])
        XCTAssertTrue(fixture.client.results.isEmpty)
        await coordinator.logout()
    }

    @MainActor
    func testReopeningLegacySessionCancelsOutstandingTasks() async throws {
        let release = DispatchSemaphore(value: 0)
        let started = FixtureEvent(description: "legacy transfer in flight")
        let server = try LocalHTTPServer { _ in
            LocalHTTPResponse(status: 200, headers: [], body: Data(repeating: 0, count: 128 * 1024),
                              headersSentEvent: started, bodyRelease: release)
        }
        let url = try await server.start()
        defer { release.signal(); server.stop() }
        let legacy = URLSession(configuration: .ephemeral)
        defer { legacy.invalidateAndCancel() }
        var request = URLRequest(url: url)
        request.httpMethod = "PUT"
        let task = legacy.uploadTask(with: request, from: Data("fixture".utf8))
        task.taskDescription = "old-upload"
        task.resume()
        await fulfillment(of: [started.expectation], timeout: 5)
        let found = await HealthBackgroundUploader.retireLegacyTasks(in: legacy)
        XCTAssertTrue(found)
        try await eventually { task.state == .canceling || task.state == .completed }
    }

    @MainActor
    func testHealthOutboxWaitsForTheSecureConnectionAndResendsTheSameEntry() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let upload = try pendingUpload(in: fixture.directory)
        let identity = try XCTUnwrap(fixture.credentials.identity)
        let uploader = HealthBackgroundUploader()
        var available = false
        var sent: [[String: Any]] = []
        var completions: [(String, Result<[String: Any], Error>)] = []
        uploader.link = { _, _ in
            guard available else { return .waitingForSecureConnection }
            return .link(HealthLinkTransport(foreground: true, authorizes: { _ in true }, send: { body in
                sent.append(body)
                return DeviceChannelResponse(status: 200, body: ["accepted_seq": 1], retryAfter: nil)
            }))
        }
        uploader.onComplete = { id, result in completions.append((id, result)) }
        try await uploader.upload(id: upload.id, file: upload.file, identity: identity)
        try await eventually { completions.count == 1 }
        guard case .failure(let error) = completions[0].1 else { return XCTFail("must wait") }
        XCTAssertEqual(error as? HealthSyncError, .code("secure_connection_required"))
        XCTAssertTrue(sent.isEmpty)
        XCTAssertTrue(FileManager.default.fileExists(atPath: upload.file.path))
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads, [upload.id])
        available = true
        try await uploader.upload(id: upload.id, file: upload.file, identity: identity)
        try await eventually { completions.count == 2 }
        XCTAssertEqual(try completions[1].1.get()["accepted_seq"] as? Int, 1)
        XCTAssertEqual(completions.map { $0.0 }, [upload.id, upload.id])
        XCTAssertEqual(sent.count, 1)
    }

    @MainActor
    func testColdAuthenticationRestoresOnceAndCoalescesEventsDuringRestore() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var accountID: String?
        fixture.coordinator.accountIDProvider = { accountID }
        _ = try pendingUpload(in: fixture.directory)
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.reader.starts, 0)
        fixture.client.holdManifest = true
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        // The synchronous event consumer runs before snapshot publication.
        accountID = "account-1"
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually { fixture.client.manifestContinuation != nil }
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        fixture.client.holdManifest = false
        fixture.client.releaseManifest()
        try await eventually { fixture.uploader.uploads.count == 1 }
        XCTAssertEqual(fixture.reader.starts, 1)
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
    }

    @MainActor
    func testColdAuthenticationRetainsOnePassBehindActiveRestoreAndLogoutRetiresIt() async throws {
        for signOut in [false, true] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            var accountID: String? = "account-1"
            fixture.coordinator.accountIDProvider = { accountID }
            fixture.client.holdManifest = true
            let restoring = Task { await fixture.coordinator.resume(foreground: false) }
            try await eventually { fixture.client.manifestContinuation != nil }
            accountID = nil
            fixture.coordinator.accountEvent(.authorizationUnavailable)
            accountID = "account-1"
            fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
            if signOut {
                accountID = nil
                await fixture.coordinator.logout()
            }
            fixture.client.holdManifest = false
            fixture.client.releaseManifest()
            await restoring.value
            if signOut {
                XCTAssertNil(try fixture.credentials.load())
                XCTAssertNil(fixture.reader.observer)
            } else {
                try await eventually { fixture.reader.starts == 2 }
                XCTAssertNotNil(fixture.reader.observer)
            }
        }
    }

    @MainActor
    func testAuthenticationWaitsForActiveConsentAndCannotReviveCleanup() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let connecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        await Task.yield()
        XCTAssertNotNil(fixture.coordinator.consent)
        XCTAssertEqual(fixture.reader.starts, 0)
        fixture.coordinator.answerConsent(false)
        let declined = await connecting.value
        XCTAssertEqual(declined, "declined")
        try await eventually { fixture.reader.starts == 1 }
        fixture.reader.disableSucceeds = false
        await fixture.coordinator.logout()
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        await Task.yield()
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.cleanupPending)
        XCTAssertEqual(fixture.reader.starts, 1)
        XCTAssertNil(fixture.credentials.identity)
        fixture.reader.disableSucceeds = true
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.reader.observer)
        XCTAssertEqual(fixture.reader.starts, 1)
    }

    @MainActor
    func testStaleHTTPResponseNeverSynthesizesAnAckOrSuccessfulResult() async throws {
        let fixture = try coordinatorFixture()
        let connecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        _ = await connecting.value
        try await eventually { fixture.uploader.uploads.count == 1 }
        let upload = fixture.uploader.uploads[0]
        let response = try XCTUnwrap(HTTPURLResponse(url: URL(string: fixture.origin.serialized)!,
            statusCode: 409, httpVersion: nil, headerFields: nil))
        do {
            _ = try HealthDeviceClient.response(data: Data(#"{"accepted_seq":1,"error":{"code":"stale_seq"}}"#.utf8),
                response: response)
            XCTFail("409 cannot be an ACK even if its body contains a matching sequence")
        } catch {
            await fixture.uploader.onComplete?(upload.id, .failure(error))
        }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty) == true }
        // The retired payload's failed result is delivered by the same continuation.
        try await eventually { fixture.client.results.count == 1 }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.client.results.count, 1)
        XCTAssertEqual(fixture.client.results[0]["outcome"] as? String, "failed")
        XCTAssertFalse(fixture.client.results.contains { $0["outcome"] as? String == "succeeded" })
    }

    // MARK: Network continuation, cleanup and foreground recovery

    @MainActor
    func testTransientResultFailureRetriesOnceForTheResultAndTheNextPayload() async throws {
        let (fixture, second) = try await acknowledgedFirstOfTwo(
            resultError: HealthSyncError.http(503, "unavailable", 2), foreground: true)
        // Retry-After also holds the next payload; nothing is sent early.
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        try await eventually(timeout: .seconds(10)) {
            fixture.client.results.count == 2 && fixture.uploader.uploads.count == 2
        }
        XCTAssertEqual(fixture.uploader.uploads[1].id, second)
        XCTAssertEqual(fixture.client.results[1]["outcome"] as? String, "succeeded")
        try await Task.sleep(for: .seconds(1))
        XCTAssertEqual(fixture.client.results.count, 2)
        XCTAssertEqual(fixture.uploader.uploads.count, 2)
        fixture.reader.releaseQuery()
    }

    @MainActor
    func testTransientResultFailureWithAnEmptyOutboxStillRetriesTheResult() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        _ = try pendingUpload(in: fixture.directory)
        fixture.client.resultErrors = [HealthSyncError.http(429, "rate_limited", 1)]
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.uploader.uploads.count == 1 }
        await fixture.uploader.acknowledge(fixture.uploader.uploads[0])
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty)
        try await eventually(timeout: .seconds(10)) { fixture.client.results.count == 2 }
        XCTAssertEqual(fixture.client.results[1]["outcome"] as? String, "succeeded")
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        fixture.reader.releaseQuery()
    }

    // MARK: The account's instance list (synthetic data only)

    @MainActor
    func testAListedOriginOrAnUnknownListKeepsTheConnection() async throws {
        let origin = WebOrigin.parseConfigured("https://health-fixture.invalid")!.serialized
        // Listed at its origin; a list avibe.bot has not confirmed yet.
        let lists: [[String: String]?] = [["instance-1": origin, "instance-2": "https://other.invalid"], nil]
        for list in lists {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.coordinator.instancesProvider = { list }
            await fixture.coordinator.resume(foreground: false)
            XCTAssertNotNil(fixture.credentials.identity)
            XCTAssertNotNil(fixture.reader.observer)
            XCTAssertTrue(fixture.client.calls.contains { $0.path.hasSuffix("/manifest") })
            XCTAssertTrue(fixture.client.calls.allSatisfy { $0.origin == origin })
        }
    }

    @MainActor
    func testAnOriginTheConfirmedListNoLongerHasIsDisconnectedWithoutAnyRequest() async throws {
        let origin = WebOrigin.parseConfigured("https://health-fixture.invalid")!.serialized
        // Renamed (the same instance at another origin), no longer listed,
        // and an account avibe.bot confirms has no instance at all.
        let lists: [[String: String]] = [["instance-1": "https://renamed.invalid"], ["instance-2": origin], [:]]
        for list in lists {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.coordinator.instancesProvider = { list }
            await fixture.coordinator.resume(foreground: true)
            XCTAssertTrue(fixture.client.calls.isEmpty)
            XCTAssertTrue(fixture.uploader.uploads.isEmpty)
            XCTAssertTrue(fixture.reader.days.isEmpty)
            XCTAssertNil(fixture.reader.observer)
            XCTAssertNil(fixture.credentials.identity)
            XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
            XCTAssertNil(fixture.coordinator.notice)
        }
    }

    @MainActor
    func testAHealthKitWakeAfterTheOriginLeftTheListSendsNothing() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var list: [String: String]? = ["instance-1": fixture.origin.serialized]
        fixture.coordinator.instancesProvider = { list }
        await fixture.coordinator.resume(foreground: false)
        let observer = try XCTUnwrap(fixture.reader.observer)
        XCTAssertFalse(fixture.client.calls.isEmpty)
        let calls = fixture.client.calls.count
        let uploads = fixture.uploader.uploads.count
        let queries = fixture.reader.days.count

        list = ["instance-1": "https://renamed.invalid"]
        await observer()
        try await eventually { fixture.credentials.identity == nil }
        // The background session's own wake after it.
        await fixture.coordinator.resume(foreground: false)
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.calls.count, calls)
        XCTAssertEqual(fixture.uploader.uploads.count, uploads)
        XCTAssertEqual(fixture.reader.days.count, queries)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testTheForegroundPollStopsOnceTheOriginLeftTheList() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var list: [String: String]? = ["instance-1": fixture.origin.serialized]
        fixture.coordinator.instancesProvider = { list }
        fixture.client.claims = []
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually {
            fixture.client.pendingClaims.count == 1 && fixture.uploader.uploads.count == 1
                && fixture.client.calls.contains { $0.path.hasSuffix("/manifest") }
        }
        try await Task.sleep(for: .milliseconds(200))
        let calls = fixture.client.calls.count

        list = ["instance-1": "https://renamed.invalid"]
        fixture.client.releasePending()
        try await eventually { fixture.credentials.identity == nil }
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.calls.count, calls)
        XCTAssertTrue(fixture.client.pendingClaims.isEmpty)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testAnAccountLeftWithNoInstanceEndsAnIdleDeviceWithoutARevoke() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var list: [String: String]? = ["instance-1": fixture.origin.serialized]
        fixture.coordinator.instancesProvider = { list }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNotNil(fixture.credentials.identity)
        let calls = fixture.client.calls.count

        // The paired instance was deleted and was the account's only one:
        // avibe.bot answers an empty list, published after the event. Its
        // name may later belong to someone else, so nothing more goes there.
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: []))
        list = [:]
        try await eventually { fixture.credentials.identity == nil }

        fixture.coordinator.accountEvent(.signedOut(explicit: true))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.calls.count, calls)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testARenameAnsweredWhileIdleEndsTheDeviceBeforeASignOutCouldRevokeIt() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var list: [String: String]? = ["instance-1": fixture.origin.serialized]
        fixture.coordinator.instancesProvider = { list }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNotNil(fixture.credentials.identity)
        let calls = fixture.client.calls.count

        // avibe.bot answers with the instance renamed. Its list is published
        // after the event, as MobileSessionCoordinator does; the converged,
        // idle device has nothing else that would run the gate.
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        list = ["instance-1": "https://renamed.invalid"]
        try await eventually { fixture.credentials.identity == nil }

        fixture.coordinator.accountEvent(.signedOut(explicit: true))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.calls.count, calls)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testReconnectingReplacesADelistedDeviceWithoutRevokingItAtItsOldOrigin() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let saved = try XCTUnwrap(fixture.credentials.identity)
        fixture.credentials.identity = HealthDeviceIdentity(
            installationID: saved.installationID, accountID: saved.accountID, instanceID: saved.instanceID,
            instanceName: saved.instanceName, origin: "https://old-name.invalid", deviceID: saved.deviceID,
            credential: saved.credential, websiteDataStoreID: saved.websiteDataStoreID
        )
        fixture.coordinator.instancesProvider = { ["instance-1": fixture.origin.serialized] }
        let reconnecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await reconnecting.value
        XCTAssertEqual(reply, "connected")
        XCTAssertFalse(fixture.client.calls.isEmpty)
        XCTAssertTrue(fixture.client.calls.allSatisfy { $0.origin == fixture.origin.serialized })
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    @MainActor
    func testSyntheticInstanceEnforcesExpansionCodeAndExactManifestUnion() async throws {
        let client = HealthFakeClient()
        client.enableHeartInstance()
        let valid: [String: Any] = ["metrics": HealthQueryWindow.metrics,
                                   "request_id": "heart-request", "pairing_code": "heart-code"]
        for (body, expectedStatus) in [
            (["metrics": HealthQueryWindow.metrics] as [String: Any], 422),
            (["metrics": HealthQueryWindow.metrics, "request_id": "heart-request"] as [String: Any], 422),
            (valid.merging(["pairing_code": "wrong-code"]) { _, new in new }, 410),
            (valid.merging(["request_id": "wrong-request"]) { _, new in new }, 404),
            (valid.merging(["metrics": HealthQueryWindow.heartMetrics]) { _, new in new }, 422),
        ] {
            do {
                _ = try await client.request(origin: "https://health-fixture.invalid", credential: "synthetic",
                    method: "PUT", path: "/api/mobile/device/v1/manifest", body: body)
                XCTFail("Synthetic instance accepted a manifest the real instance rejects")
            } catch HealthSyncError.http(let status, _, _) { XCTAssertEqual(status, expectedStatus) }
        }
        for _ in 0..<2 { // Consent consumption and lost-response replay.
            let response = try await client.request(origin: "https://health-fixture.invalid", credential: "synthetic",
                method: "PUT", path: "/api/mobile/device/v1/manifest", body: valid)
            XCTAssertEqual(response["confirmed_metrics"] as? [String], HealthQueryWindow.metrics)
        }
    }

    @MainActor
    func testClaimReconcilesExpandedServerScopeBeforeQueryingIt() async throws {
        let fixture = try await connectedInFront()
        let manifests = fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count
        fixture.client.enableHeartInstance(confirmed: HealthQueryWindow.metrics)
        let pending = fixture.client.pendingClaims.removeFirst()
        pending.resume(returning: ["requests": [["id": "expanded-refresh", "operation": "health.refresh",
            "claim_token": "expanded-token", "metrics": HealthQueryWindow.metrics]]])
        try await eventually { fixture.client.results.contains { $0["claim_token"] as? String == "expanded-token" } }
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, manifests + 1)
        XCTAssertEqual(Set(fixture.reader.queriedMetrics.last ?? []), Set(HealthQueryWindow.metrics))
        XCTAssertEqual(fixture.reader.authorizations, 0, "Reconciliation after a lost response never prompts")
    }

    @MainActor
    func testHeartExpansionKeepsTheDeviceAndBackfillsOnlyNewMetrics() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        let before = fixture.credentials.identity
        fixture.client.enableHeartInstance()
        fixture.client.claims = [[[
            "id": "heart-request", "operation": "health.connect", "claim_token": "heart-claim",
            "metrics": HealthQueryWindow.heartMetrics, "requires_user": true,
        ]]]
        fixture.uploader.autoAcknowledge = true
        let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
            origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
        try await eventually { fixture.coordinator.consent != nil }
        XCTAssertEqual(fixture.coordinator.consent?.metrics, HealthQueryWindow.heartMetrics)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        fixture.coordinator.answerConsent(true)
        let reply = await expanding.value
        XCTAssertEqual(reply, "connected")
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.credentials.identity, before)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" || $0.path.hasSuffix("/pair") })
        XCTAssertEqual(fixture.reader.queriedMetrics.last, HealthQueryWindow.heartMetrics.sorted())
        XCTAssertEqual(fixture.reader.days.last, 30)
        let result = try XCTUnwrap(fixture.client.results.first?["result"] as? [String: Any])
        XCTAssertEqual(Set((result["metrics"] as? [String: String] ?? [:]).keys), Set(HealthQueryWindow.heartMetrics))
    }

    @MainActor
    func testDecliningHeartExpansionAndItsAuthorizationTimeoutKeepLegacySync() async throws {
        for approve in [false, true] {
            let fixture = try coordinatorFixture(savedIdentity: true, connectionTimeout: .milliseconds(100))
            await fixture.coordinator.resume(foreground: false)
            fixture.reader.holdAuthorization = approve
            let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
                origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                    requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(approve)
            let reply = await expanding.value
            XCTAssertEqual(reply, approve ? "failed" : "declined")
            fixture.reader.releaseAuthorization()
            XCTAssertNotNil(fixture.credentials.identity)
            XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" || $0.path.hasSuffix("/pair") })
            fixture.uploader.autoAcknowledge = true
            await fixture.reader.observer?()
            XCTAssertEqual(fixture.reader.queriedMetrics.last, HealthQueryWindow.legacyMetrics)
        }
    }

    @MainActor
    func testAccountDiscoveryInterruptionDuringHeartConsentPreservesTheExistingDeviceAndOutbox() async throws {
        for systemSheet in [false, true] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            let upload = try pendingUpload(in: fixture.directory)
            await fixture.coordinator.resume(foreground: false)
            let before = fixture.credentials.identity
            fixture.reader.holdAuthorization = systemSheet
            let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
                origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                    requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
            try await eventually { fixture.coordinator.consent != nil }
            if systemSheet {
                fixture.coordinator.answerConsent(true)
                try await eventually { fixture.reader.authorizations == 1 }
            }
            fixture.coordinator.accountIDProvider = { nil }
            fixture.coordinator.accountEvent(.authorizationUnavailable)
            let reply = await expanding.value
            XCTAssertEqual(reply, "failed")
            fixture.reader.releaseAuthorization()
            XCTAssertNil(fixture.coordinator.consent)
            XCTAssertEqual(fixture.credentials.identity, before)
            let paused = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertEqual(paused.uploads, [upload.id])
            XCTAssertEqual(paused.completed["request-1"]?.uploadID, upload.id)
            XCTAssertFalse(paused.cleanupPending)
            fixture.coordinator.accountIDProvider = { "account-1" }
            fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
            try await eventually { fixture.reader.observer != nil }
            XCTAssertEqual(fixture.credentials.identity, before)
            XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" || $0.path.hasSuffix("/pair") })
        }
    }

    @MainActor
    func testApprovedHeartExpansionRetriesWithoutResumeOrRestart() async throws {
        let fixture = try await connectedInFront()
        let before = fixture.credentials.identity
        fixture.client.manifestErrors = [HealthSyncError.http(503, "unavailable", 1)]
        fixture.client.enableHeartInstance()
        let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
            origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await expanding.value
        XCTAssertEqual(reply, "failed", "The failed immediate attempt remains retryable by convergence")
        XCTAssertNotNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
        // No resume, restart, observer delivery or second permission request drives recovery.
        try await eventually(timeout: .seconds(8)) {
            (try? HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics) == HealthQueryWindow.metrics
        }
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
        XCTAssertEqual(fixture.reader.authorizations, 1)
        XCTAssertEqual(fixture.credentials.identity, before)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" || $0.path.hasSuffix("/pair") })
    }

    @MainActor
    func testApprovedHeartExpansionHonorsTheSharedRetryDelayWithoutRetryAfter() async throws {
        let fixture = try await connectedInFront()
        let manifests = fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count
        fixture.client.manifestErrors = [HealthSyncError.http(500, "internal", nil)]
        fixture.client.enableHeartInstance()
        let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
            origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await expanding.value
        XCTAssertEqual(reply, "failed")
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, manifests + 1,
                       "The native failure reply must not start another pass before the shared retry")
        XCTAssertNotNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
        try await eventually(timeout: .seconds(35)) {
            (try? HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics) == HealthQueryWindow.metrics
        }
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
    }

    @MainActor
    func testApprovedHeartExpansionOutlivesTheNativeReplyDeadline() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true, connectionTimeout: .milliseconds(300))
        await fixture.coordinator.resume(foreground: false)
        let before = fixture.credentials.identity
        fixture.client.enableHeartInstance()
        fixture.client.holdManifest = true
        let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
            origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.client.manifestContinuation != nil }
        let reply = await expanding.value
        XCTAssertEqual(reply, "failed")
        try await Task.sleep(for: .milliseconds(50))
        XCTAssertNotNil(fixture.client.manifestContinuation, "Durable approval belongs to convergence, not the expired native reply")
        fixture.client.holdManifest = false
        fixture.client.releaseManifest()
        try await eventually {
            (try? HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics) == HealthQueryWindow.metrics
        }
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
        XCTAssertEqual(fixture.credentials.identity, before)
        XCTAssertEqual(fixture.reader.authorizations, 1)
    }

    @MainActor
    func testApprovedHeartExpansionSurvivesTemporaryAccountLossDuringManifest() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        await fixture.coordinator.resume(foreground: false)
        let before = fixture.credentials.identity
        fixture.client.enableHeartInstance()
        fixture.client.holdManifest = true
        let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
            origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually { fixture.client.manifestContinuation != nil }
        fixture.coordinator.accountIDProvider = { nil }
        fixture.coordinator.accountEvent(.authorizationUnavailable)
        let reply = await expanding.value
        XCTAssertEqual(reply, "failed")
        XCTAssertNotNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
        XCTAssertEqual(fixture.credentials.identity, before)
        try await eventually { fixture.client.manifestContinuation == nil }
        fixture.client.holdManifest = false
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually {
            (try? HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics) == HealthQueryWindow.metrics
        }
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.pendingConsent)
        XCTAssertEqual(fixture.credentials.identity, before)
        XCTAssertEqual(fixture.reader.authorizations, 1)
    }

    @MainActor
    func testApprovedHeartExpansionUsesExistingTerminalManifestPolicies() async throws {
        for status in [404, 410, 401, 422, 426] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            await fixture.coordinator.resume(foreground: false)
            let before = fixture.credentials.identity
            fixture.client.manifestErrors = [HealthSyncError.http(status, "synthetic_failure", nil)]
            let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
                origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                    requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
            try await eventually { fixture.coordinator.consent != nil }
            fixture.coordinator.answerConsent(true)
            let reply = await expanding.value
            XCTAssertEqual(reply, "failed")
            if status == 401 {
                XCTAssertNil(fixture.credentials.identity, "Revoked device authority must be removed")
            } else {
                XCTAssertEqual(fixture.credentials.identity, before)
                let state = try HealthDeviceStore(directory: fixture.directory).state
                XCTAssertEqual(state.confirmedMetrics ?? HealthQueryWindow.legacyMetrics, HealthQueryWindow.legacyMetrics)
                if status == 404 || status == 410 { XCTAssertNil(state.pendingConsent) }
                else {
                    XCTAssertEqual(state.suspended, status == 426, "Only an unsupported contract suspends existing sync")
                    XCTAssertEqual(fixture.coordinator.notice, status == 426 ? "health.update_required" : "health.connection_failed")
                }
            }
        }
    }

    @MainActor
    func testAnOlderManifestResponseCannotUndoApprovedHeartConsent() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.holdManifest = true
        let resuming = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        fixture.client.holdManifest = false
        fixture.client.enableHeartInstance()
        fixture.client.claims = [[]]
        let expanding = Task { await fixture.coordinator.connect(requestID: "heart-request", pairingCode: "heart-code",
            origin: fixture.origin, options: .init(supportedMetrics: HealthQueryWindow.metrics,
                requestedMetrics: HealthQueryWindow.heartMetrics, expansion: true)) }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        try await eventually {
            (try? HealthDeviceStore(directory: fixture.directory).state.pendingConsent) != nil
        }
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1,
                       "Approval coalesces behind the single convergence owner")
        fixture.client.releaseManifest(response: ["supported_metrics": HealthQueryWindow.metrics,
                                                  "confirmed_metrics": HealthQueryWindow.legacyMetrics])
        let reply = await expanding.value
        XCTAssertEqual(reply, "connected")
        await resuming.value
        let restored = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(restored.confirmedMetrics, HealthQueryWindow.metrics)
        XCTAssertEqual(Set(restored.backfillMetrics ?? []), Set(HealthQueryWindow.heartMetrics))
        XCTAssertNil(restored.pendingConsent)
    }

    @MainActor
    func testRestartReconcilesAnApprovedExpansionAfterItsManifestResponseWasLost() async throws {
        for serverAccepted in [false, true] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            let persisted = try HealthDeviceStore(directory: fixture.directory)
            try persisted.update {
                $0.sequence = 17
                $0.initialBackfillPending = false
                $0.pendingConsent = .init(requestID: "heart-request", pairingCode: "approved-code", metrics: HealthQueryWindow.heartMetrics)
            }
            fixture.client.enableHeartInstance(pairingCode: "approved-code")
            if serverAccepted {
                // Model an actual accepted HTTP request whose response never reached local state.
                _ = try await fixture.client.request(origin: fixture.origin.serialized, credential: "memory-only",
                    method: "PUT", path: "/api/mobile/device/v1/manifest",
                    body: ["metrics": HealthQueryWindow.metrics, "request_id": "heart-request", "pairing_code": "approved-code"])
            }
            await fixture.coordinator.resume(foreground: false)
            let restored = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertEqual(restored.sequence, 17)
            XCTAssertNil(restored.pendingConsent)
            XCTAssertEqual(restored.confirmedMetrics, HealthQueryWindow.metrics)
            XCTAssertEqual(Set(restored.backfillMetrics ?? []), Set(HealthQueryWindow.heartMetrics))
            XCTAssertEqual(fixture.reader.authorizations, 0, "Restart never presents a permission sheet")
            XCTAssertNotNil(fixture.credentials.identity)
            XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" || $0.path.hasSuffix("/pair") })
            XCTAssertEqual(fixture.client.calls.last { $0.path.hasSuffix("/manifest") }?.body?["pairing_code"] as? String, "approved-code")
        }
    }

    @MainActor
    func testOldInstanceCapabilityFallbackNeverUploadsHeartMetrics() async throws {
        let fixture = try coordinatorFixture()
        fixture.uploader.autoAcknowledge = true
        let connecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        XCTAssertEqual(fixture.coordinator.consent?.metrics, HealthQueryWindow.legacyMetrics)
        fixture.coordinator.answerConsent(true)
        let reply = await connecting.value
        XCTAssertEqual(reply, "connected")
        try await eventually { !fixture.uploader.uploads.isEmpty }
        XCTAssertEqual(fixture.reader.queriedMetrics.last, HealthQueryWindow.legacyMetrics)
        for call in fixture.client.calls where call.path.hasSuffix("/pair") || call.path.hasSuffix("/manifest") {
            XCTAssertEqual(call.body?["metrics"] as? [String], HealthQueryWindow.legacyMetrics)
        }
    }

    // MARK: The binding ticket for the Devices page (synthetic data only)

    /// A connected fixture in front: its poll is held, its first payload acknowledged.
    @MainActor
    private func connectedInFront(now: @escaping () -> Date = Date.init) async throws -> HealthCoordinatorFixture {
        let directory = try temporaryDirectory()
        let fixture = HealthCoordinatorFixture(directory: directory, savedIdentity: true, now: now)
        addTeardownBlock { @MainActor in
            await fixture.coordinator.logout()
            fixture.client.releasePending()
        }
        fixture.client.claims = []
        fixture.uploader.autoAcknowledge = true
        let resuming = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.client.pendingClaims.count == 1 && fixture.uploader.uploads.count == 1 }
        // Let the activation refresh finish, including its backfill check, so a
        // test's own scope change cannot race the tail of `resume`.
        await resuming.value
        return fixture
    }

    @MainActor
    private func ticket(_ fixture: HealthCoordinatorFixture, account: String = "account-1",
                        instance: String = "instance-1", origin: String? = nil) async -> String? {
        await fixture.coordinator.bindingTicket(
            accountID: account, instanceID: instance, origin: origin ?? fixture.origin.serialized
        )
    }

    @MainActor
    func testABindingTicketComesOnlyFromTheConnectedPairingInFront() async throws {
        // In the background: none, and nothing asked.
        let background = try coordinatorFixture(savedIdentity: true)
        await background.coordinator.resume(foreground: false)
        let backgroundTicket = await ticket(background)
        XCTAssertNil(backgroundTicket)
        XCTAssertTrue(background.client.ticketCalls.isEmpty)

        // Not connected: none.
        let unpaired = try coordinatorFixture()
        let unpairedTicket = await ticket(unpaired)
        XCTAssertNil(unpairedTicket)
        XCTAssertTrue(unpaired.client.ticketCalls.isEmpty)

        let fixture = try await connectedInFront()
        // Another account, instance or origin than the pairing's: none.
        let otherAccount = await ticket(fixture, account: "account-2")
        let otherInstance = await ticket(fixture, instance: "instance-2")
        let otherOrigin = await ticket(fixture, origin: "https://other.invalid")
        XCTAssertNil(otherAccount)
        XCTAssertNil(otherInstance)
        XCTAssertNil(otherOrigin)
        XCTAssertTrue(fixture.client.ticketCalls.isEmpty)

        let issued = await ticket(fixture)
        XCTAssertEqual(issued, HealthFakeClient.ticket)
        let call = try XCTUnwrap(fixture.client.ticketCalls.first)
        XCTAssertEqual(call.method, "POST")
        XCTAssertEqual(call.path, "/api/mobile/device/v1/binding-ticket")
        XCTAssertEqual(call.origin, fixture.origin.serialized)
        XCTAssertEqual(call.credential, "memory-only")
        XCTAssertEqual(call.body?.isEmpty, true)
        // At most one every 30 seconds.
        let again = await ticket(fixture)
        XCTAssertNil(again)
        XCTAssertEqual(fixture.client.ticketCalls.count, 1)
    }

    @MainActor
    func testNoTicketIsAskedForAPausedDelistedOrOtherAccountsPairing() async throws {
        let changes: [(HealthCoordinatorFixture) -> Void] = [
            // A second factor is owed: authority paused.
            { $0.coordinator.accountEvent(.authorizationUnavailable) },
            // The account's list has the instance at another origin.
            { $0.coordinator.instancesProvider = { ["instance-1": "https://renamed.invalid"] } },
            // Another account is current.
            { $0.coordinator.accountIDProvider = { "account-2" } },
        ]
        for change in changes {
            let fixture = try await connectedInFront()
            change(fixture)
            let none = await ticket(fixture)
            XCTAssertNil(none)
            XCTAssertTrue(fixture.client.ticketCalls.isEmpty)
        }
    }

    @MainActor
    func testNoTicketAnswerChangesTheHealthConnection() async throws {
        let failures: [Error] = [
            HealthSyncError.http(401, "device_unauthorized", nil),
            // An older tunneled instance's cookie gate: no code.
            HealthSyncError.http(401, "internal", nil),
            HealthSyncError.http(403, "device_revoked", nil),
            HealthSyncError.http(403, "instance_not_eligible", nil),
            HealthSyncError.http(404, "internal", nil),
            HealthSyncError.http(405, "internal", nil),
            HealthSyncError.http(413, "invalid_payload", nil),
            HealthSyncError.http(422, "invalid_payload", nil),
            HealthSyncError.http(426, "contract_unsupported", nil),
            HealthSyncError.http(429, "binding_ticket_rate_limited", 30),
            HealthSyncError.http(503, "private_storage_unavailable", 30),
            NSError(domain: NSURLErrorDomain, code: NSURLErrorNotConnectedToInternet),
        ]
        let malformed: [[String: Any]] = [
            [:],
            ["health_binding_ticket": "short", "expires_at": "2099-01-01T00:00:00Z"],
            HealthFakeClient.issuedTicket(expires: Date().addingTimeInterval(-1)),
        ]
        let answers = failures.map { Result<[String: Any], Error>.failure($0) }
            + malformed.map { Result<[String: Any], Error>.success($0) }
        for answer in answers {
            let fixture = try await connectedInFront()
            fixture.client.ticketAnswers = [answer]
            let none = await ticket(fixture)
            XCTAssertNil(none)
            XCTAssertEqual(fixture.client.ticketCalls.count, 1)
            XCTAssertNotNil(fixture.credentials.identity)
            XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.suspended)
            XCTAssertNil(fixture.coordinator.notice)
            // Sync is neither stopped nor delayed: a HealthKit delivery still uploads at once.
            let uploads = fixture.uploader.uploads.count
            await fixture.reader.observer?()
            try await eventually { fixture.uploader.uploads.count == uploads + 1 }
        }
    }

    @MainActor
    func testAnOlderInstanceIsNotAskedAgainWhileOtherFailuresAreAfterTheirWait() async throws {
        var clock = Date()
        // 404, and an older tunneled instance's code-less 401: not asked again in this process.
        for missing in [HealthSyncError.http(404, "internal", nil), HealthSyncError.http(401, "internal", nil)] {
            let older = try await connectedInFront(now: { clock })
            older.client.ticketAnswers = [.failure(missing)]
            _ = await ticket(older)
            clock = clock.addingTimeInterval(31)
            let later = await ticket(older)
            XCTAssertNil(later)
            XCTAssertEqual(older.client.ticketCalls.count, 1)
        }

        // 503: asked again after 30 seconds.
        let busy = try await connectedInFront(now: { clock })
        busy.client.ticketAnswers = [.failure(HealthSyncError.http(503, "private_storage_unavailable", nil))]
        _ = await ticket(busy)
        clock = clock.addingTimeInterval(31)
        let afterBusy = await ticket(busy)
        XCTAssertEqual(afterBusy, HealthFakeClient.ticket)

        // 429: not before its Retry-After.
        let limited = try await connectedInFront(now: { clock })
        limited.client.ticketAnswers = [.failure(HealthSyncError.http(429, "binding_ticket_rate_limited", 60))]
        _ = await ticket(limited)
        clock = clock.addingTimeInterval(31)
        let tooSoon = await ticket(limited)
        XCTAssertNil(tooSoon)
        XCTAssertEqual(limited.client.ticketCalls.count, 1)
        clock = clock.addingTimeInterval(30)
        let afterLimit = await ticket(limited)
        XCTAssertEqual(afterLimit, HealthFakeClient.ticket)
    }

    @MainActor
    func testATicketIsDroppedWhenItIsLateOrTheConnectionChangedOnTheWay() async throws {
        // Over the budget: the request is cancelled.
        let slow = try await connectedInFront()
        slow.coordinator.bindingTicketBudget = .milliseconds(100)
        slow.client.holdTicket = true
        let late = await ticket(slow)
        XCTAssertNil(late)
        XCTAssertNil(slow.client.ticketContinuation)
        XCTAssertNotNil(slow.credentials.identity)

        // Sent to the background, signed out, or the store changed while it was on its way.
        var binding = UUID(uuidString: "10000000-0000-0000-0000-000000000002")
        let changes: [(HealthCoordinatorFixture) -> Void] = [
            { $0.coordinator.setBackground() },
            { $0.coordinator.accountEvent(.signedOut(explicit: true)) },
            { _ in binding = UUID() },
            // The account's list now has the instance at another origin.
            { $0.coordinator.instancesProvider = { ["instance-1": "https://renamed.invalid"] } },
        ]
        for change in changes {
            let fixture = try await connectedInFront()
            binding = UUID(uuidString: "10000000-0000-0000-0000-000000000002")
            fixture.coordinator.websiteDataStoreIDProvider = { binding }
            fixture.client.holdTicket = true
            let pending = Task { await self.ticket(fixture) }
            try await eventually { fixture.client.ticketContinuation != nil }
            change(fixture)
            fixture.client.releaseTicket()
            let dropped = await pending.value
            XCTAssertNil(dropped)
        }
    }

    func testTheIssueAnswerMustCarryAWellFormedUnexpiredTicket() throws {
        let now = try XCTUnwrap(ISO8601DateFormatter().date(from: "2027-01-15T08:00:00Z"))
        let valid = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJ0123-_6"
        let later = "2027-01-15T08:02:00Z"
        XCTAssertEqual(valid.count, 43)
        XCTAssertEqual(HealthSyncCoordinator.bindingTicket(
            from: ["health_binding_ticket": valid, "expires_at": later], now: now), valid)
        XCTAssertEqual(HealthSyncCoordinator.bindingTicket(
            from: ["health_binding_ticket": valid, "expires_at": "2027-01-15T08:01:00.123Z"], now: now), valid)
        let broken: [[String: Any]] = [
            ["health_binding_ticket": String(valid.dropLast()), "expires_at": later],
            ["health_binding_ticket": valid + "A", "expires_at": later],
            ["health_binding_ticket": String(valid.dropLast()) + "+", "expires_at": later],
            ["health_binding_ticket": String(valid.dropLast()) + "=", "expires_at": later],
            ["health_binding_ticket": String(valid.dropLast()) + "é", "expires_at": later],
            ["health_binding_ticket": 7, "expires_at": later],
            ["health_binding_ticket": valid],
            ["health_binding_ticket": valid, "expires_at": "soon"],
            ["health_binding_ticket": valid, "expires_at": "2027-01-15T08:00:00Z"],
            ["health_binding_ticket": valid, "expires_at": "2027-01-15T07:59:59Z"],
            ["expires_at": later],
        ]
        for answer in broken {
            XCTAssertNil(HealthSyncCoordinator.bindingTicket(from: answer, now: now))
        }
    }

    @MainActor
    func testRevokedSuspendedPausedOrBackgroundContinuationsSendNothingFurther() async throws {
        let (revoked, _) = try await acknowledgedFirstOfTwo(
            resultError: HealthSyncError.http(401, "device_unauthorized", nil), foreground: true)
        let (suspended, _) = try await acknowledgedFirstOfTwo(
            resultError: HealthSyncError.http(426, "contract_unsupported", nil), foreground: true)
        let (paused, pausedSecond) = try await acknowledgedFirstOfTwo(
            resultError: HealthSyncError.http(503, "unavailable", 1), foreground: true)
        paused.coordinator.accountEvent(.authorizationUnavailable)
        let (background, _) = try await acknowledgedFirstOfTwo(
            resultError: HealthSyncError.http(503, "unavailable", 1), foreground: false)
        try await eventually { revoked.credentials.identity == nil }
        // Longer than the five-second minimum retry delay.
        try await Task.sleep(for: .milliseconds(6500))
        for fixture in [revoked, suspended, paused, background] {
            XCTAssertEqual(fixture.client.results.count, 1)
            XCTAssertEqual(fixture.uploader.uploads.count, 1)
        }
        XCTAssertFalse(revoked.client.calls.contains { $0.method == "DELETE" })
        XCTAssertTrue(try HealthDeviceStore(directory: suspended.directory).state.suspended)
        XCTAssertEqual(suspended.coordinator.notice, "health.update_required")

        // Reauthentication restores the paused connection once; it then sends the
        // result and the next payload.
        let manifests = paused.client.calls.filter { $0.path.hasSuffix("/manifest") }.count
        paused.reader.releaseQuery()
        paused.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually { paused.client.results.count == 2 && paused.uploader.uploads.count == 2 }
        XCTAssertEqual(paused.uploader.uploads[1].id, pausedSecond)
        XCTAssertEqual(paused.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, manifests + 1)
        for fixture in [revoked, suspended, paused] { fixture.reader.releaseQuery() }
    }

    @MainActor
    func testExplicitCleanupRemovesUndecodableStorageAndAllowsReconnection() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let payload = fixture.directory.appendingPathComponent(UUID().uuidString + ".json")
        try Data(#"{"device_seq":1}"#.utf8).write(to: payload)
        try Data("{broken".utf8).write(to: fixture.directory.appendingPathComponent("state.json"))
        await fixture.coordinator.resume(foreground: false)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.directory.path))
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertTrue(fixture.client.calls.contains { $0.method == "DELETE" && $0.credential == "memory-only" })
        XCTAssertNil(fixture.coordinator.notice)
        let reconnecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await reconnecting.value
        XCTAssertEqual(reply, "connected")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "device-1")
    }

    @MainActor
    func testExplicitCleanupOfUnreadableStorageCompletesOnlyOnceTheDirectoryIsGone() async throws {
        // Removable: cleanup completes without decoding the state.
        let removable = try coordinatorFixture(savedIdentity: true)
        try FileManager.default.setAttributes([.posixPermissions: 0o000],
            ofItemAtPath: removable.directory.appendingPathComponent("state.json").path)
        await removable.coordinator.logout()
        XCTAssertFalse(FileManager.default.fileExists(atPath: removable.directory.path))
        XCTAssertNil(removable.credentials.identity)
        XCTAssertNil(removable.coordinator.notice)

        // Not removable: cleanup stays pending, and the next resume retries it.
        let parent = try temporaryDirectory()
        let directory = parent.appendingPathComponent("HealthSync", isDirectory: true)
        let blocked = try coordinatorFixture(directory: directory, savedIdentity: true)
        try FileManager.default.setAttributes([.posixPermissions: 0o000],
            ofItemAtPath: directory.appendingPathComponent("state.json").path)
        try FileManager.default.setAttributes([.posixPermissions: 0o500], ofItemAtPath: parent.path)
        addTeardownBlock { try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: parent.path) }
        await blocked.coordinator.logout()
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.path))
        XCTAssertEqual(blocked.coordinator.notice, "health.cleanup_failed")
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: parent.path)
        await blocked.coordinator.resume(foreground: false)
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.path))
    }

    @MainActor
    func testCleanupOfAnAbsentDirectoryCompletes() async throws {
        let parent = try temporaryDirectory()
        let directory = parent.appendingPathComponent("HealthSync", isDirectory: true)
        let fixture = try coordinatorFixture(directory: directory)
        // The store cannot be created here, so cleanup must confirm absence itself.
        try FileManager.default.setAttributes([.posixPermissions: 0o500], ofItemAtPath: parent.path)
        addTeardownBlock { try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: parent.path) }
        await fixture.coordinator.logout()
        try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: parent.path)
        XCTAssertFalse(FileManager.default.fileExists(atPath: directory.path))
        XCTAssertNil(fixture.coordinator.notice)
    }

    @MainActor
    func testUnreadableStorageWithoutCleanupIntentIsRetained() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let payload = fixture.directory.appendingPathComponent(UUID().uuidString + ".json")
        try Data(#"{"device_seq":1}"#.utf8).write(to: payload)
        let state = fixture.directory.appendingPathComponent("state.json")
        try FileManager.default.setAttributes([.posixPermissions: 0o000], ofItemAtPath: state.path)
        await fixture.coordinator.resume(foreground: false)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: state.path)
        XCTAssertTrue(FileManager.default.fileExists(atPath: payload.path))
        XCTAssertNotNil(fixture.credentials.identity)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "device-1")
    }

    @MainActor
    func testALaterResumeKeepsPollingOnlyWhenItCarriesTheRealForegroundState() async throws {
        func claims(_ fixture: HealthCoordinatorFixture) -> Int {
            fixture.client.calls.filter { $0.path.hasSuffix("/requests/claim") }.count
        }
        // A later launch or background-session resume while restoration runs.
        for laterForeground in [true, false] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.client.claims = []
            fixture.reader.holdQueries = true
            _ = Task { await fixture.coordinator.resume(foreground: true) }
            try await eventually { fixture.client.pendingClaims.count == 1 }
            await fixture.coordinator.resume(foreground: laterForeground)
            let before = claims(fixture)
            fixture.client.releasePending()
            if laterForeground {
                try await eventually { claims(fixture) == before + 1 }
            } else {
                try await Task.sleep(for: .milliseconds(300))
                XCTAssertEqual(claims(fixture), before)
            }
            fixture.reader.releaseQuery()
        }
        // A background launch does not poll.
        let background = try coordinatorFixture(savedIdentity: true)
        background.client.claims = []
        await background.coordinator.resume(foreground: false)
        XCTAssertEqual(claims(background), 0)
    }

    @MainActor
    func testAHeldManifestHoldsTheOutboxOfItsPass() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        _ = try pendingUpload(in: fixture.directory)
        fixture.client.holdManifest = true
        let restoring = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertTrue(fixture.uploader.uploads.isEmpty)
        fixture.client.holdManifest = false
        fixture.client.releaseManifest()
        await restoring.value
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
    }

    @MainActor
    func testATransientManifestFailureStillDeliversResultsAndRetriesOnceAtTheEndOfThePass() async throws {
        func manifests(_ fixture: HealthCoordinatorFixture) -> Int {
            fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count
        }
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        try HealthDeviceStore(directory: fixture.directory).update {
            var result = self.pendingResult()
            result.ready = true
            $0.completed[result.id] = result
        }
        // 500 sets no Retry-After, so later device requests in the pass are allowed.
        fixture.client.manifestErrors = [HealthSyncError.http(500, "internal", nil)]
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(manifests(fixture), 1)
        // One retry, at the 30-second default delay, resends only the manifest.
        try await eventually(timeout: .seconds(40)) { manifests(fixture) == 2 }
        try await Task.sleep(for: .seconds(1))
        XCTAssertEqual(manifests(fixture), 2)
        XCTAssertEqual(fixture.client.results.count, 1)
        fixture.reader.releaseQuery()
    }

    // MARK: Foreground liveness: one convergence owner

    @MainActor
    func testForegroundRestorationPollsDespiteTheManifestAndRetriesAFailedManifest() async throws {
        func manifests(_ fixture: HealthCoordinatorFixture) -> Int {
            fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count
        }
        // A held manifest does not keep claims from starting.
        let held = try coordinatorFixture(savedIdentity: true)
        held.client.claims = []
        held.reader.holdQueries = true
        held.client.holdManifest = true
        _ = Task { await held.coordinator.resume(foreground: true) }
        try await eventually { held.client.manifestContinuation != nil && held.client.pendingClaims.count == 1 }
        held.client.holdManifest = false
        held.client.releaseManifest()

        // A transient manifest failure: claims start after Retry-After and one retry resends it.
        let failing = try coordinatorFixture(savedIdentity: true)
        failing.client.claims = []
        failing.reader.holdQueries = true
        failing.client.manifestErrors = [HealthSyncError.http(503, "unavailable", 1)]
        _ = Task { await failing.coordinator.resume(foreground: true) }
        try await eventually(timeout: .seconds(10)) {
            failing.client.pendingClaims.count == 1 && manifests(failing) == 2
        }
        try await Task.sleep(for: .seconds(1))
        XCTAssertEqual(manifests(failing), 2)
        held.reader.releaseQuery()
        failing.reader.releaseQuery()
    }

    @MainActor
    func testConnectionPollsAfterItsFirstSyncFails() async throws {
        let fixture = try coordinatorFixture()
        // Foreground without a saved device.
        await fixture.coordinator.resume(foreground: true)
        fixture.reader.queryErrors = [NSError(domain: "HealthFixture", code: 1)]
        let connecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await connecting.value
        XCTAssertEqual(reply, "connected")
        try await eventually { fixture.client.pendingClaims.count == 1 }
        try await eventually {
            (try? HealthDeviceStore(directory: fixture.directory).state.completed["request-1"]?.ready) == true
        }
        XCTAssertEqual(fixture.reader.days, [30, 30])
    }

    @MainActor
    func testARevokedDeviceReconnectedInTheSameForegroundPollsAgain() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.client.claimErrors = [HealthSyncError.http(401, "device_unauthorized", nil)]
        fixture.reader.holdQueries = true
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.credentials.identity == nil }
        fixture.reader.holdQueries = false
        fixture.reader.releaseQuery()
        fixture.client.claims = [[claim(token: "claim-2")]]
        let reconnecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await reconnecting.value
        XCTAssertEqual(reply, "connected")
        try await eventually { fixture.client.pendingClaims.count == 1 }
    }

    @MainActor
    func testATransientUploadFailureWithoutRetryAfterDoesNotRetransmitImmediately() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        let upload = try pendingUpload(in: fixture.directory)
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.uploader.uploads.count == 1 }
        await fixture.uploader.onComplete?(upload.id, .failure(HealthSyncError.http(500, "internal", nil)))
        try await Task.sleep(for: .seconds(5))
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads, [upload.id])
        fixture.reader.releaseQuery()
    }

    @MainActor
    func testColdRestorationWithAnEarlyAckAndObserverSendsTheManifestOnce() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let upload = try pendingUpload(in: fixture.directory)
        fixture.client.holdManifest = true
        let restoring = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        await fixture.uploader.acknowledge(upload)
        await fixture.reader.observer?()
        fixture.client.holdManifest = false
        fixture.client.releaseManifest()
        await restoring.value
        try await eventually { fixture.client.results.count == 1 }
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
    }

    @MainActor
    func testPausingDuringAHeldManifestLetsTheNextEpochConvergeAfterReauthentication() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        var accountID: String? = "account-1"
        fixture.coordinator.accountIDProvider = { accountID }
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        fixture.client.holdManifest = true
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.client.manifestContinuation != nil }
        accountID = nil
        fixture.coordinator.accountEvent(.authorizationUnavailable)
        fixture.client.holdManifest = false
        accountID = "account-1"
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually {
            fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2
                && fixture.client.calls.filter { $0.path.hasSuffix("/requests/claim") }.count >= 1
                && fixture.reader.starts == 2
        }
        fixture.reader.releaseQuery()
    }

    @MainActor
    func testEveryForegroundEntrySendsTheManifestAgain() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
        fixture.reader.holdQueries = true
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2 }
        fixture.reader.releaseQuery()
    }

    @MainActor
    func testHealthKitDeliveryConvergesAnUnfinishedRestoration() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.manifestErrors = [NSError(domain: "HealthFixture", code: 2)]
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
        await fixture.reader.observer?()
        try await eventually { fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2 }
    }

    @MainActor
    func testAuthenticationFinishesAStalledRestorationOnlyWhileItIsUnconverged() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.manifestErrors = [NSError(domain: "HealthFixture", code: 3)]
        await fixture.coordinator.resume(foreground: false)
        XCTAssertEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 1)
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually { fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2 }
        let calls = fixture.client.calls.count
        // A converged identity triggers no network.
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.calls.count, calls)
    }

    @MainActor
    func testEnteringTheBackgroundCancelsAPendingRetry() async throws {
        let (fixture, _) = try await acknowledgedFirstOfTwo(
            resultError: HealthSyncError.http(503, "unavailable", 1), foreground: true)
        fixture.coordinator.setBackground()
        // Longer than the five-second minimum retry delay.
        try await Task.sleep(for: .milliseconds(6500))
        XCTAssertEqual(fixture.client.results.count, 1)
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        fixture.reader.releaseQuery()
    }

    @MainActor
    func testAResumeArrivingDuringRestorationStillConverges() async throws {
        func manifests(_ fixture: HealthCoordinatorFixture) -> Int {
            fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count
        }
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        fixture.client.holdManifest = true
        let first = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.client.manifestContinuation != nil }
        // A foreground entry while the background restoration still runs.
        await fixture.coordinator.resume(foreground: true)
        fixture.client.holdManifest = false
        fixture.client.releaseManifest()
        try await eventually { manifests(fixture) == 2 && fixture.client.pendingClaims.count == 1 }
        fixture.reader.releaseQuery()
        _ = first
    }

    @MainActor
    func testTheManifestFollowsBackgroundDeliveryEnabledAfterAnEarlyColdAck() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        let upload = try pendingUpload(in: fixture.directory)
        fixture.reader.holdStartObserving = true
        let restoring = Task { await fixture.coordinator.resume(foreground: false) }
        try await eventually { fixture.reader.startObservingHeld }
        // A background-session completion delivered while observers are being registered.
        await fixture.uploader.acknowledge(upload)
        fixture.reader.releaseStartObserving()
        await restoring.value
        let manifests = fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }
        XCTAssertEqual(manifests.last?.body?["background_delivery"] as? Bool, true)
    }

    @MainActor
    func testATransientPollingFailureRetriesThePendingResult() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        try HealthDeviceStore(directory: fixture.directory).update {
            var result = self.pendingResult()
            result.ready = true
            $0.completed[result.id] = result
        }
        // A terminal result failure leaves it unacknowledged without scheduling a retry.
        fixture.client.resultErrors = [HealthSyncError.http(409, "conflict", nil)]
        fixture.reader.queryErrors = [NSError(domain: "HealthFixture", code: 4)]
        await fixture.coordinator.resume(foreground: true)
        try await eventually { fixture.client.results.count == 1 && fixture.client.pendingClaims.count == 1 }
        fixture.client.claimErrors = [HealthSyncError.http(503, "unavailable", 1)]
        fixture.client.releasePending()
        try await eventually(timeout: .seconds(10)) { fixture.client.results.count == 2 }
    }

    @MainActor
    func testATransientHealthKitDeliveryFailureRetriesThePendingResult() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        try HealthDeviceStore(directory: fixture.directory).update {
            var result = self.pendingResult()
            result.ready = true
            $0.completed[result.id] = result
        }
        fixture.client.resultErrors = [HealthSyncError.http(409, "conflict", nil)]
        // The activation refresh fails locally; the delivery fails transiently.
        fixture.reader.queryErrors = [
            NSError(domain: "HealthFixture", code: 5), HealthSyncError.http(503, "unavailable", 1),
        ]
        await fixture.coordinator.resume(foreground: true)
        XCTAssertEqual(fixture.client.results.count, 1)
        await fixture.reader.observer?()
        try await eventually(timeout: .seconds(10)) { fixture.client.results.count == 2 }
    }

    @MainActor
    func testASuspendedDeviceReconnectedInTheSameForegroundPollsAgain() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.client.manifestErrors = [HealthSyncError.http(426, "contract_unsupported", nil)]
        await fixture.coordinator.resume(foreground: true)
        XCTAssertTrue(try HealthDeviceStore(directory: fixture.directory).state.suspended)
        let claimsBefore = fixture.client.pendingClaims.count
        fixture.client.claims = [[claim(token: "claim-2")]]
        let reconnecting = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true)
        let reply = await reconnecting.value
        XCTAssertEqual(reply, "connected")
        try await eventually { fixture.client.pendingClaims.count == claimsBefore + 1 }
    }

    /// A foreground fixture whose poll loop has claimed a refresh and is suspended in
    /// `synchronize` behind an upload that has not been acknowledged. Whichever sync
    /// (the activation refresh or the claim's) starts first owns the only upload.
    @MainActor
    private func pollLoopWaitingForAnUpload() async throws -> (HealthCoordinatorFixture, HealthFakeUploader.Upload) {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = [[[
            "id": "refresh-1", "operation": "health.refresh", "claim_token": "lease-1", "metrics": ["steps"],
        ]]]
        _ = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually {
            fixture.client.calls.contains { $0.path.hasSuffix("/requests/claim") } && fixture.uploader.uploads.count == 1
        }
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(fixture.uploader.uploads.count, 1)
        return (fixture, fixture.uploader.uploads[0])
    }

    @MainActor
    func testARetiredPollLoopCannotClearTheNextLoopsHandle() async throws {
        let (fixture, waiting) = try await pollLoopWaitingForAnUpload()
        // Background retires loop A while it still waits; foreground starts loop B.
        fixture.coordinator.setBackground()
        await fixture.coordinator.resume(foreground: true)
        try await eventually { fixture.client.pendingClaims.count == 1 }
        // Loop A wakes and exits. Authentication starts a pass only if no loop is tracked.
        await fixture.uploader.acknowledge(waiting)
        try await Task.sleep(for: .milliseconds(300))
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.pendingClaims.count, 1)
    }

    @MainActor
    func testAPausedPollLoopCannotClearTheNextEpochsHandle() async throws {
        let (fixture, _) = try await pollLoopWaitingForAnUpload()
        var accountID: String? = "account-1"
        fixture.coordinator.accountIDProvider = { accountID }
        accountID = nil
        fixture.coordinator.accountEvent(.authorizationUnavailable)
        accountID = "account-1"
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await eventually { fixture.client.pendingClaims.count == 1 }
        try await Task.sleep(for: .milliseconds(300))
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(fixture.client.pendingClaims.count, 1)
    }

    /// Restores two queued payloads, acknowledges the first and lets its result
    /// delivery fail once with `resultError`.
    @MainActor
    private func acknowledgedFirstOfTwo(
        resultError: Error, foreground: Bool
    ) async throws -> (HealthCoordinatorFixture, String) {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        let first = try pendingUpload(in: fixture.directory)
        let store = try HealthDeviceStore(directory: fixture.directory)
        _ = try store.nextSequence()
        let second = try store.enqueue(["device_seq": 2, "items": [], "failures": []])
        fixture.client.resultErrors = [resultError]
        if foreground {
            _ = Task { await fixture.coordinator.resume(foreground: true) }
        } else {
            await fixture.coordinator.resume(foreground: false)
        }
        try await eventually { fixture.uploader.uploads.count == 1 }
        XCTAssertEqual(fixture.uploader.uploads[0].id, first.id)
        await fixture.uploader.acknowledge(fixture.uploader.uploads[0])
        try await eventually { fixture.client.results.count == 1 }
        return (fixture, second)
    }

    private func pendingUpload(in directory: URL) throws -> HealthFakeUploader.Upload {
        let store = try HealthDeviceStore(directory: directory)
        _ = try store.nextSequence()
        let id = try store.enqueue(["device_seq": 1, "items": [], "failures": []]) { state, id in
            var result = self.pendingResult()
            result.ready = true
            result.outcome = "succeeded"
            result.error = nil
            result.states = ["steps": "empty"]
            result.uploadID = id
            state.completed[result.id] = result
        }
        return HealthFakeUploader.Upload(id: id, file: store.file(id), sequence: 1)
    }

    // MARK: Health requests on the device link (#4510 D7, part b)

    private static let linkGrant = String(repeating: "e", count: 32)
    private static let secondGrant = String(repeating: "f", count: 32)
    private static let linkDisplay = "fedcba9876543210fedcba9876543210"

    /// What a connect's hooks saw.
    @MainActor
    private final class LinkProbe {
        var presented = 0
        var asked: [String] = []
        var consents: [String] = []
        var expiries: [Date] = []
    }

    private func linkRequest(
        _ operation: DeviceRequestOperation = .healthConnect, id: String = "dreq_0123456789abcdef0123456789abcdef",
        metrics: [String] = ["steps", "sleep"], replaces: String? = nil, origin: String, lasts: TimeInterval = 600,
        confirmed: [String] = []
    ) -> HealthLinkRequest {
        HealthLinkRequest(
            id: id, operation: operation, leaseToken: "lease-1", metrics: metrics,
            displayID: operation == .healthConnect ? Self.linkDisplay : nil, replacesName: replaces,
            expiresAt: Date().addingTimeInterval(lasts), accountID: "account-1", instanceID: "instance-1", origin: origin, deviceID: "dev_1", link: "dev_1#3",
            confirmedMetrics: confirmed
        )
    }

    @MainActor
    private func linkHooks(
        _ probe: LinkProbe, approval: HealthPageAnswer? = .approval(HealthPageApproval(
            approval: "approval-1", expiresAt: Date().addingTimeInterval(120)
        )), consent: DeviceConsentOutcome = .granted(grantID: HealthSyncTests.linkGrant),
        isOpen: @escaping @MainActor () -> Bool = { true },
        retryFloor: @escaping @MainActor () -> Date? = { nil },
        whileAsked: @escaping @MainActor () -> Void = {}, whileConsenting: @escaping @MainActor () async -> Void = {},
        answers: [DeviceConsentOutcome] = [], isInFront: @escaping @MainActor () -> Bool = { true }
    ) -> HealthLinkHooks {
        HealthLinkHooks(
            presented: { probe.presented += 1 },
            approval: { display in
                probe.asked.append(display)
                whileAsked()
                return approval
            },
            consent: { page in
                probe.consents.append(page.approval)
                probe.expiries.append(page.expiresAt)
                await whileConsenting()
                // A script answers each attempt in turn, the last one for the rest.
                return answers.isEmpty ? consent : answers[min(probe.consents.count - 1, answers.count - 1)]
            },
            isOpen: isOpen,
            retryFloor: retryFloor,
            isInFront: isInFront
        )
    }

    /// Names the grant on the link's manifest, as the App's hook does.
    @MainActor
    private func answerManifests(_ fixture: HealthCoordinatorFixture, grant: String?, observed: @escaping @MainActor () -> Void = {}) {
        let origin = fixture.origin.serialized
        fixture.coordinator.onChannelManifestDue = { [weak coordinator = fixture.coordinator] in
            observed()
            return await coordinator?.channelManifest(
                accountID: "account-1", instanceID: "instance-1", origin: origin, link: "dev_1#3",
                grantID: grant, history: nil
            ) ?? false
        }
    }

    /// The sheet comes up, is shown, and the person answers it.
    @MainActor
    private func answerSheet(_ fixture: HealthCoordinatorFixture, allow: Bool) async throws -> HealthConsentRequest {
        try await eventually { fixture.coordinator.consent != nil }
        let sheet = try XCTUnwrap(fixture.coordinator.consent)
        fixture.coordinator.consentAppeared(id: sheet.id)
        fixture.coordinator.answerConsent(allow)
        return sheet
    }

    @MainActor
    private func runConnect(
        _ fixture: HealthCoordinatorFixture, _ request: HealthLinkRequest, _ hooks: HealthLinkHooks, allow: Bool = true
    ) async throws -> (outcome: HealthLinkOutcome, sheet: HealthConsentRequest) {
        let task = Task { @MainActor in await fixture.coordinator.connectOnLink(request, hooks: hooks) }
        let sheet = try await answerSheet(fixture, allow: allow)
        return (await task.value, sheet)
    }

    private func receipt(_ outcome: HealthLinkOutcome) -> [String: Any]? {
        if case .receipt(let value) = outcome { return value }
        return nil
    }

    private func isLeave(_ outcome: HealthLinkOutcome) -> Bool {
        if case .leave = outcome { return true }
        return false
    }

    private func isClaimAgain(_ outcome: HealthLinkOutcome) -> Bool {
        if case .claimAgain = outcome { return true }
        return false
    }

    /// The first connect with no prior pairing: the sheet (with the decision's
    /// id and the replaced phone's safe name), the system's authorization, the
    /// page's approval of that exact decision, the consent over the link, then
    /// the grant, its manifest and the recent window, receipted after its ACK.
    @MainActor
    func testAFirstConnectOnTheLinkMakesALinkOnlyDeviceAndReceiptsItsRecentWindow() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        answerManifests(fixture, grant: Self.linkGrant)
        let probe = LinkProbe()
        let request = linkRequest(replaces: "  Old\u{202E} iPhone\u{2028}of  Ann ", origin: fixture.origin.serialized)
        let (outcome, sheet) = try await runConnect(fixture, request, linkHooks(probe))

        XCTAssertEqual(sheet.displayID, Self.linkDisplay)
        XCTAssertEqual(sheet.replacesName, "Old iPhone of Ann")
        XCTAssertEqual(sheet.metrics, ["steps", "sleep"])
        XCTAssertEqual(probe.presented, 1, "reported once, when the sheet was shown")
        XCTAssertEqual(probe.asked, [Self.linkDisplay], "the page is asked for the decision that was shown")
        XCTAssertEqual(probe.consents, ["approval-1"])
        XCTAssertEqual(fixture.reader.authorizations, 1)
        let body = try XCTUnwrap(receipt(outcome))
        XCTAssertEqual(body["outcome"] as? String, "succeeded")
        XCTAssertEqual((body["result"] as? [String: Any])?["metrics"] as? [String: String], ["steps": "empty", "sleep": "empty"])
        XCTAssertNil(body["error"])
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.channelLink, "dev_1#3")
        XCTAssertEqual(state.channelGrant, Self.linkGrant)
        XCTAssertEqual(state.confirmedMetrics, ["steps", "sleep"])
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory), "the journal is cleared once the grant is in hand")
        XCTAssertNil(state.channelReconcilePending)
        XCTAssertNil(state.channelFreshWindowOwed)
        XCTAssertEqual(state.committedDeviceID, "dev_1")
        let identity = try XCTUnwrap(fixture.credentials.identity)
        XCTAssertTrue(identity.isLinkOnly)
        XCTAssertEqual(identity.deviceID, "dev_1")
        XCTAssertNotNil(identity.websiteDataStoreID)
        XCTAssertTrue(fixture.coordinator.isOnLink)
        XCTAssertEqual(fixture.coordinator.currentGrantID, Self.linkGrant)
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        XCTAssertEqual(upload.grant, Self.linkGrant, "the window was read and stamped under the grant")
        XCTAssertTrue(fixture.client.calls.isEmpty, "nothing went to the legacy paths")
    }

    /// An approval is for the decision the person was shown: declining sends
    /// nothing, asks no page and leaves no device.
    @MainActor
    func testDecliningTheSheetSettlesDeclinedAndLeavesNothing() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe), allow: false
        )
        let body = try XCTUnwrap(receipt(outcome))
        XCTAssertEqual(body["outcome"] as? String, "failed")
        XCTAssertEqual((body["error"] as? [String: Any])?["code"] as? String, "user_declined")
        XCTAssertTrue(probe.asked.isEmpty)
        XCTAssertTrue(probe.consents.isEmpty)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID)
    }

    /// No approval from the page, or one already past: nothing is sent and
    /// nothing stays; the request is left to its lease.
    @MainActor
    func testWithoutAUsablePageApprovalNothingIsSentAndNoDeviceStays() async throws {
        for approval in [nil, HealthPageAnswer.approval(HealthPageApproval(approval: "a", expiresAt: Date().addingTimeInterval(-1)))] {
            let fixture = try coordinatorFixture()
            fixture.coordinator.accountIDProvider = { "account-1" }
            let probe = LinkProbe()
            let (outcome, _) = try await runConnect(
                fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe, approval: approval)
            )
            XCTAssertTrue(isLeave(outcome))
            XCTAssertTrue(probe.consents.isEmpty)
            XCTAssertNil(fixture.credentials.identity)
            XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID)
        }
    }

    /// `409 source_changed`: the decision and the approval are dropped, no
    /// device made by this call stays, and the exact request is claimed
    /// again; any other refusal leaves it to its lease the same way.
    @MainActor
    func testAnOvertakenDecisionLeavesNoDeviceAndIsClaimedAgain() async throws {
        for (answer, again) in [
            (DeviceConsentOutcome.sourceChanged, true), (.refused, false), (.notSent, false),
        ] {
            let fixture = try coordinatorFixture()
            fixture.coordinator.accountIDProvider = { "account-1" }
            let probe = LinkProbe()
            let (outcome, _) = try await runConnect(
                fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe, consent: answer)
            )
            XCTAssertEqual(isClaimAgain(outcome), again, "\(answer)")
            XCTAssertEqual(isLeave(outcome), !again, "\(answer)")
            XCTAssertEqual(probe.consents, ["approval-1"])
            XCTAssertNil(fixture.credentials.identity, "\(answer)")
            let state = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertNil(state.committedDeviceID)
            XCTAssertNil(state.channelLink)
            XCTAssertNil(HealthConsentJournal.read(in: fixture.directory), "\(answer): nothing stays journaled")
            XCTAssertFalse(fixture.coordinator.isOnLink)
            XCTAssertTrue(fixture.client.calls.isEmpty, "removed locally, with no request")
        }
    }

    // MARK: The consent sent again by itself (#4510 D7)

    /// Short waits for the tests; the attempts are bounded as in the App.
    private static func fastRetry(
        waits: [Duration] = [.milliseconds(5)], maxAttempts: Int = 8,
        proofMargin: TimeInterval = 3, budget: Duration = .seconds(120)
    ) -> HealthConsentRetry {
        HealthConsentRetry(waits: waits, maxAttempts: maxAttempts, proofMargin: proofMargin, budget: budget)
    }

    /// After Allow the person has decided: a reply that was lost, then the
    /// same approval answered with the same grant, is one decision, one
    /// commit, one sheet and no notice.
    @MainActor
    func testALostConsentReplyIsSentAgainAndTheGrantIsCommittedOnce() async throws {
        let fixture = try coordinatorFixture(consentRetry: Self.fastRetry())
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        answerManifests(fixture, grant: Self.linkGrant)
        let probe = LinkProbe()
        let hooks = linkHooks(probe, answers: [.unavailable, .granted(grantID: Self.linkGrant)])
        let (outcome, _) = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), hooks)
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(probe.consents, ["approval-1", "approval-1"], "the same approval, twice")
        XCTAssertEqual(Set(probe.expiries).count, 1, "the very same proof")
        XCTAssertEqual(probe.asked.count, 1, "the page is asked once")
        XCTAssertEqual(probe.presented, 1, "one sheet")
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(fixture.coordinator.consent)
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.channelGrant, Self.linkGrant)
        XCTAssertEqual(state.confirmedMetrics, ["steps", "sleep"])
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
        XCTAssertEqual(fixture.uploader.uploads.count, 1, "step 6 ran once")
    }

    /// A retry floor or no route right now is waited out (the schedule, or
    /// the floor when it is later) and the same consent goes again.
    @MainActor
    func testANotYetSentConsentWaitsItsScheduleAndThenSucceeds() async throws {
        let fixture = try coordinatorFixture(consentRetry: Self.fastRetry(waits: [.milliseconds(40)]))
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        answerManifests(fixture, grant: Self.linkGrant)
        let probe = LinkProbe()
        let started = ContinuousClock.now
        let hooks = linkHooks(probe, answers: [.notSentYet, .notSentYet, .granted(grantID: Self.linkGrant)])
        let (outcome, _) = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), hooks)
        XCTAssertGreaterThanOrEqual(ContinuousClock.now - started, .milliseconds(80), "two waits of the schedule")
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(probe.consents, ["approval-1", "approval-1", "approval-1"])
        XCTAssertEqual(probe.asked.count, 1)
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
        // The instance's floor is waited for when it is later than the schedule.
        let floored = try coordinatorFixture(consentRetry: Self.fastRetry())
        floored.coordinator.accountIDProvider = { "account-1" }
        floored.uploader.autoAcknowledge = true
        answerManifests(floored, grant: Self.linkGrant)
        let until = Date().addingTimeInterval(0.25)
        let flooredProbe = LinkProbe()
        let begun = ContinuousClock.now
        let (second, _) = try await runConnect(
            floored, linkRequest(origin: floored.origin.serialized),
            linkHooks(flooredProbe, retryFloor: { until }, answers: [.notSentYet, .granted(grantID: Self.linkGrant)])
        )
        XCTAssertGreaterThanOrEqual(ContinuousClock.now - begun, .milliseconds(240), "not sent under the floor")
        XCTAssertEqual(receipt(second)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(flooredProbe.consents.count, 2)
    }

    /// The first definite answer ends it, handled as before; nothing is sent after it.
    @MainActor
    func testADefiniteConsentAnswerIsNeverSentAgain() async throws {
        for (answer, again, notice) in [
            (DeviceConsentOutcome.refused, false, "health.connection_failed"),
            (.notSent, false, "health.connection_failed_will_ask_again"),
            (.sourceChanged, true, nil),
        ] as [(DeviceConsentOutcome, Bool, String?)] {
            let fixture = try coordinatorFixture(consentRetry: Self.fastRetry())
            fixture.coordinator.accountIDProvider = { "account-1" }
            let probe = LinkProbe()
            let (outcome, _) = try await runConnect(
                fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe, answers: [answer, .granted(grantID: Self.linkGrant)])
            )
            try await Task.sleep(for: .milliseconds(60))
            XCTAssertEqual(probe.consents, ["approval-1"], "\(answer): one attempt")
            XCTAssertEqual(isClaimAgain(outcome), again, "\(answer)")
            XCTAssertEqual(isLeave(outcome), !again, "\(answer)")
            XCTAssertEqual(fixture.coordinator.notice, notice, "\(answer)")
            XCTAssertNil(fixture.credentials.identity, "\(answer): undone")
            XCTAssertNil(HealthConsentJournal.read(in: fixture.directory), "\(answer)")
        }
        // A granted answer is the end of it as well: one commit, no second send.
        let fixture = try coordinatorFixture(consentRetry: Self.fastRetry())
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        answerManifests(fixture, grant: Self.linkGrant)
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe, answers: [.granted(grantID: Self.linkGrant)])
        )
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(probe.consents.count, 1)
    }

    /// A proof about to lapse is not sent again: an exhausted lost reply is
    /// left journaled for a re-claim, an exhausted not-yet-sent one is undone
    /// with the notice, as without the retry.
    @MainActor
    func testALapsingProofStopsTheRetryAndFallsBackToTodaysHandling() async throws {
        for (answer, journaled) in [(DeviceConsentOutcome.unavailable, true), (.notSentYet, false)] {
            var clock = Date()
            let fixture = try coordinatorFixture(now: { clock }, consentRetry: Self.fastRetry())
            fixture.coordinator.accountIDProvider = { "account-1" }
            let proofEnd = clock.addingTimeInterval(120)
            let probe = LinkProbe()
            let hooks = linkHooks(
                probe, approval: .approval(HealthPageApproval(approval: "approval-1", expiresAt: proofEnd)),
                whileConsenting: { if probe.consents.count == 2 { clock = proofEnd.addingTimeInterval(-2) } },
                answers: [answer]
            )
            let (outcome, _) = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), hooks)
            try await Task.sleep(for: .milliseconds(60))
            XCTAssertTrue(isLeave(outcome), "\(answer)")
            XCTAssertEqual(probe.consents.count, 2, "\(answer): none after the margin")
            XCTAssertEqual(HealthConsentJournal.read(in: fixture.directory) != nil, journaled, "\(answer)")
            XCTAssertEqual(fixture.credentials.identity == nil, !journaled, "\(answer)")
            XCTAssertEqual(
                fixture.coordinator.notice, journaled ? nil : "health.connection_failed_will_ask_again", "\(answer)"
            )
        }
    }

    /// The same, when the proof lapses during a wait.
    @MainActor
    func testAProofThatLapsesDuringAWaitIsNotSent() async throws {
        var clock = Date()
        let fixture = try coordinatorFixture(now: { clock }, consentRetry: Self.fastRetry(waits: [.milliseconds(150)]))
        fixture.coordinator.accountIDProvider = { "account-1" }
        let proofEnd = clock.addingTimeInterval(120)
        let probe = LinkProbe()
        let hooks = linkHooks(
            probe, approval: .approval(HealthPageApproval(approval: "approval-1", expiresAt: proofEnd)),
            answers: [.unavailable]
        )
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(self.linkRequest(origin: fixture.origin.serialized), hooks: hooks)
        }
        _ = try await answerSheet(fixture, allow: true)
        try await eventually { probe.consents.count == 1 }
        clock = proofEnd.addingTimeInterval(-1)
        let outcome = await task.value
        XCTAssertTrue(isLeave(outcome))
        XCTAssertEqual(probe.consents.count, 1, "the wait ended after the margin")
        XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory))
    }

    /// A retry floor that outlasts the proof (or the request) is not waited for.
    @MainActor
    func testAFloorBeyondTheProofEndsTheRetryAtOnce() async throws {
        let fixture = try coordinatorFixture(consentRetry: Self.fastRetry(waits: [.seconds(30)]))
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let started = ContinuousClock.now
        let (outcome, _) = try await runConnect(
            // Past the proof's 120 s, inside the request's 600 s: it could still be asked again.
            fixture, linkRequest(origin: fixture.origin.serialized),
            linkHooks(probe, retryFloor: { Date().addingTimeInterval(200) }, answers: [.notSentYet])
        )
        XCTAssertLessThan(ContinuousClock.now - started, .seconds(5), "no wait for a floor past the proof")
        XCTAssertTrue(isLeave(outcome))
        XCTAssertEqual(probe.consents.count, 1)
        XCTAssertEqual(fixture.coordinator.notice, "health.connection_failed_will_ask_again")
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
    }

    /// The request's own deadline ends it, however long the proof is good for.
    @MainActor
    func testTheRequestDeadlineStopsTheRetry() async throws {
        var clock = Date()
        let fixture = try coordinatorFixture(now: { clock }, consentRetry: Self.fastRetry())
        fixture.coordinator.accountIDProvider = { "account-1" }
        let request = linkRequest(origin: fixture.origin.serialized, lasts: 600)
        let probe = LinkProbe()
        let hooks = linkHooks(
            probe, approval: .approval(HealthPageApproval(approval: "approval-1", expiresAt: clock.addingTimeInterval(86_400))),
            whileConsenting: { clock = request.expiresAt.addingTimeInterval(1) },
            answers: [.unavailable]
        )
        let (outcome, _) = try await runConnect(fixture, request, hooks)
        try await Task.sleep(for: .milliseconds(60))
        XCTAssertTrue(isLeave(outcome))
        XCTAssertEqual(probe.consents.count, 1)
        XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory), "left for a re-claim, as before")
    }

    /// Whatever the approval no longer owns ends it with nothing sent or undone:
    /// the claim's link or account gone, another link on the device, another account.
    @MainActor
    func testALinkOrAccountChangedBetweenAttemptsEndsTheRetryAndChangesNothing() async throws {
        // The claim's own link or account is no longer current.
        var open = true
        let closed = try coordinatorFixture(consentRetry: Self.fastRetry())
        closed.coordinator.accountIDProvider = { "account-1" }
        let closedProbe = LinkProbe()
        let (closedOutcome, _) = try await runConnect(
            closed, linkRequest(origin: closed.origin.serialized),
            linkHooks(closedProbe, isOpen: { open }, whileConsenting: { open = false }, answers: [.unavailable])
        )
        try await Task.sleep(for: .milliseconds(60))
        XCTAssertTrue(isLeave(closedOutcome))
        XCTAssertEqual(closedProbe.consents.count, 1)
        XCTAssertNotNil(HealthConsentJournal.read(in: closed.directory), "nothing undone")
        // Another link's manifest took the device over meanwhile.
        let replaced = try coordinatorFixture(consentRetry: Self.fastRetry())
        replaced.coordinator.accountIDProvider = { "account-1" }
        let origin = replaced.origin.serialized
        let replacedProbe = LinkProbe()
        let (replacedOutcome, _) = try await runConnect(
            replaced, linkRequest(origin: origin),
            linkHooks(replacedProbe, whileConsenting: {
                await replaced.coordinator.channelManifest(
                    accountID: "account-1", instanceID: "instance-1", origin: origin, link: "dev_1#4",
                    grantID: Self.linkGrant, history: nil
                )
            }, answers: [.notSentYet, .granted(grantID: Self.secondGrant)])
        )
        try await Task.sleep(for: .milliseconds(60))
        XCTAssertTrue(isLeave(replacedOutcome))
        XCTAssertEqual(replacedProbe.consents.count, 1, "no further send for a replaced link")
        let state = try HealthDeviceStore(directory: replaced.directory).state
        XCTAssertEqual(state.channelLink, "dev_1#4")
        XCTAssertEqual(state.channelGrant, Self.linkGrant, "no commit, no undo of the replaced state")
        XCTAssertNotNil(replaced.credentials.identity)
        // The account changed.
        var account = "account-1"
        let switched = try coordinatorFixture(consentRetry: Self.fastRetry())
        switched.coordinator.accountIDProvider = { account }
        let switchedProbe = LinkProbe()
        let (switchedOutcome, _) = try await runConnect(
            switched, linkRequest(origin: switched.origin.serialized),
            linkHooks(switchedProbe, whileConsenting: { account = "account-2" }, answers: [.unavailable])
        )
        try await Task.sleep(for: .milliseconds(60))
        XCTAssertTrue(isLeave(switchedOutcome))
        XCTAssertEqual(switchedProbe.consents.count, 1)
    }

    /// Consent is a foreground act: out of the foreground, and when the task
    /// is cancelled, nothing is sent again and today's handling follows.
    @MainActor
    func testBackgroundingOrCancellationStopsTheRetry() async throws {
        let backgrounded = try coordinatorFixture(consentRetry: Self.fastRetry())
        backgrounded.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            backgrounded, linkRequest(origin: backgrounded.origin.serialized),
            linkHooks(probe, answers: [.notSentYet], isInFront: { probe.consents.isEmpty })
        )
        try await Task.sleep(for: .milliseconds(60))
        XCTAssertTrue(isLeave(outcome))
        XCTAssertEqual(probe.consents.count, 1, "not sent from the background")
        XCTAssertEqual(backgrounded.coordinator.notice, "health.connection_failed_will_ask_again")
        // Cancelled during a wait.
        let cancelled = try coordinatorFixture(consentRetry: Self.fastRetry(waits: [.milliseconds(200)]))
        cancelled.coordinator.accountIDProvider = { "account-1" }
        let cancelledProbe = LinkProbe()
        let hooks = linkHooks(cancelledProbe, answers: [.unavailable])
        let task = Task { @MainActor in
            await cancelled.coordinator.connectOnLink(self.linkRequest(origin: cancelled.origin.serialized), hooks: hooks)
        }
        _ = try await answerSheet(cancelled, allow: true)
        try await eventually { cancelledProbe.consents.count == 1 }
        task.cancel()
        let result = await task.value
        XCTAssertTrue(isLeave(result))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(cancelledProbe.consents.count, 1, "nothing is sent after a cancellation")
    }

    /// A lost reply may have been applied: nothing a later attempt answers
    /// (not sent for now, a floor, a typed refusal of that attempt) erases its journal or the device it made.
    @MainActor
    func testALaterNotSentDoesNotEraseTheEvidenceOfAnEarlierLostReply() async throws {
        for later in [DeviceConsentOutcome.notSentYet, .notSent, .refused, .sourceChanged] {
            let fixture = try coordinatorFixture(consentRetry: Self.fastRetry())
            fixture.coordinator.accountIDProvider = { "account-1" }
            let probe = LinkProbe()
            let request = linkRequest(origin: fixture.origin.serialized)
            let (outcome, _) = try await runConnect(
                fixture, request, linkHooks(probe, answers: [.unavailable, later])
            )
            try await Task.sleep(for: .milliseconds(60))
            XCTAssertTrue(isLeave(outcome), "\(later)")
            XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory), "\(later): journal kept")
            XCTAssertNotNil(fixture.credentials.identity, "\(later): the device it made stays")
            XCTAssertNil(fixture.coordinator.notice, "\(later)")
            XCTAssertGreaterThanOrEqual(probe.consents.count, 2, "\(later)")
            if later != .notSentYet { XCTAssertEqual(probe.consents.count, 2, "\(later): none after a definite answer") }
            XCTAssertFalse(isClaimAgain(outcome), "\(later)")
        }
    }

    /// The first send is held to the same admission as any other: out of the
    /// foreground, or too close to the proof's end, nothing is sent at all.
    @MainActor
    func testTheFirstConsentIsAdmittedLikeTheOthers() async throws {
        let background = try coordinatorFixture(consentRetry: Self.fastRetry())
        background.coordinator.accountIDProvider = { "account-1" }
        let backgroundProbe = LinkProbe()
        let (first, _) = try await runConnect(
            background, linkRequest(origin: background.origin.serialized),
            linkHooks(backgroundProbe, isInFront: { false })
        )
        XCTAssertTrue(isLeave(first))
        XCTAssertTrue(backgroundProbe.consents.isEmpty, "not sent from the background")
        XCTAssertNil(background.credentials.identity, "nothing was sent: the device is undone")
        XCTAssertNil(HealthConsentJournal.read(in: background.directory))
        XCTAssertEqual(background.coordinator.notice, "health.connection_failed_will_ask_again")
        // A proof two seconds from its end is inside the margin.
        let late = try coordinatorFixture(consentRetry: Self.fastRetry())
        late.coordinator.accountIDProvider = { "account-1" }
        let lateProbe = LinkProbe()
        let (second, _) = try await runConnect(
            late, linkRequest(origin: late.origin.serialized),
            linkHooks(lateProbe, approval: .approval(HealthPageApproval(
                approval: "approval-1", expiresAt: Date().addingTimeInterval(2)
            )))
        )
        XCTAssertTrue(isLeave(second))
        XCTAssertTrue(lateProbe.consents.isEmpty, "inside the margin: not sent")
        XCTAssertEqual(late.coordinator.notice, "health.connection_failed_will_ask_again")
        // Ownership lost before the first send: nothing sent, nothing undone.
        var open = true
        let lost = try coordinatorFixture(consentRetry: Self.fastRetry())
        lost.coordinator.accountIDProvider = { "account-1" }
        let lostProbe = LinkProbe()
        let (third, _) = try await runConnect(
            lost, linkRequest(origin: lost.origin.serialized),
            linkHooks(lostProbe, isOpen: { open }, whileAsked: { open = false })
        )
        XCTAssertTrue(isLeave(third))
        XCTAssertTrue(lostProbe.consents.isEmpty)
    }

    /// The phone's own budget bounds the decision, however far the page's or
    /// the request's times reach, and a wait is never taken past it.
    @MainActor
    func testTheNativeBudgetBoundsTheRetryWhateverThePageAndRequestClaim() async throws {
        let far = HealthPageAnswer.approval(HealthPageApproval(approval: "approval-1", expiresAt: Date().addingTimeInterval(86_400)))
        let floored = try coordinatorFixture(consentRetry: Self.fastRetry())
        floored.coordinator.accountIDProvider = { "account-1" }
        let flooredProbe = LinkProbe()
        let started = ContinuousClock.now
        let (first, _) = try await runConnect(
            floored, linkRequest(origin: floored.origin.serialized, lasts: 86_400),
            linkHooks(flooredProbe, approval: far, retryFloor: { Date().addingTimeInterval(600) }, answers: [.notSentYet])
        )
        XCTAssertLessThan(ContinuousClock.now - started, .seconds(5), "no ten-minute wait on a day-long claim")
        XCTAssertTrue(isLeave(first))
        XCTAssertEqual(flooredProbe.consents.count, 1)
        // A scheduled wait longer than what is left ends it rather than sleeping past.
        let long = try coordinatorFixture(
            consentRetry: Self.fastRetry(waits: [.seconds(30)], proofMargin: 0, budget: .milliseconds(300))
        )
        long.coordinator.accountIDProvider = { "account-1" }
        let longProbe = LinkProbe()
        let begun = ContinuousClock.now
        let (second, _) = try await runConnect(
            long, linkRequest(origin: long.origin.serialized, lasts: 86_400),
            linkHooks(longProbe, approval: far, answers: [.unavailable])
        )
        XCTAssertLessThan(ContinuousClock.now - begun, .seconds(5))
        XCTAssertTrue(isLeave(second))
        XCTAssertEqual(longProbe.consents.count, 1)
        // Short waits inside it: attempts stop when it is spent.
        let short = try coordinatorFixture(
            consentRetry: Self.fastRetry(waits: [.milliseconds(100)], proofMargin: 0, budget: .milliseconds(350))
        )
        short.coordinator.accountIDProvider = { "account-1" }
        let shortProbe = LinkProbe()
        let (third, _) = try await runConnect(
            short, linkRequest(origin: short.origin.serialized, lasts: 86_400),
            linkHooks(shortProbe, approval: far, answers: [.unavailable])
        )
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertTrue(isLeave(third))
        XCTAssertGreaterThanOrEqual(shortProbe.consents.count, 1)
        XCTAssertLessThanOrEqual(shortProbe.consents.count, 4, "none after the budget")
    }

    /// Out and back in front during a wait is still out: the retry does not resume.
    @MainActor
    func testARoundTripThroughTheBackgroundDuringAWaitEndsTheRetry() async throws {
        let fixture = try coordinatorFixture(consentRetry: Self.fastRetry(waits: [.milliseconds(200)]))
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let hooks = linkHooks(probe, answers: [.unavailable])
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(self.linkRequest(origin: fixture.origin.serialized), hooks: hooks)
        }
        _ = try await answerSheet(fixture, allow: true)
        try await eventually { probe.consents.count == 1 }
        fixture.coordinator.setBackground()
        await fixture.coordinator.resume(foreground: true)
        let outcome = await task.value
        XCTAssertTrue(isLeave(outcome))
        try await Task.sleep(for: .milliseconds(300))
        XCTAssertEqual(probe.consents.count, 1, "back in front, but not sent again")
        XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory), "left for a re-claim")
    }

    /// The attempts are bounded, and every one carries the same approval.
    @MainActor
    func testTheRetryIsBoundedAndNeverChangesTheApproval() async throws {
        for (answer, journaled) in [(DeviceConsentOutcome.unavailable, true), (.notSentYet, false)] {
            let fixture = try coordinatorFixture(consentRetry: Self.fastRetry(maxAttempts: 4))
            fixture.coordinator.accountIDProvider = { "account-1" }
            let probe = LinkProbe()
            let (outcome, _) = try await runConnect(
                fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe, answers: [answer])
            )
            try await Task.sleep(for: .milliseconds(60))
            XCTAssertTrue(isLeave(outcome), "\(answer)")
            XCTAssertEqual(probe.consents, Array(repeating: "approval-1", count: 4), "\(answer)")
            XCTAssertEqual(Set(probe.expiries).count, 1, "\(answer)")
            XCTAssertEqual(probe.asked.count, 1, "\(answer): the page is never asked again")
            XCTAssertEqual(HealthConsentJournal.read(in: fixture.directory) != nil, journaled, "\(answer)")
            XCTAssertEqual(
                fixture.coordinator.notice, journaled ? nil : "health.connection_failed_will_ask_again", "\(answer)"
            )
        }
    }

    /// A consent whose answer did not arrive stays journaled; no manifest ever
    /// takes up a scope from it. The request is recovered by claiming it again.
    @MainActor
    func testALostConsentAnswerIsRecoveredByClaimingTheRequestAgain() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        let probe = LinkProbe()
        let request = linkRequest(metrics: ["steps", "heart_rate"], origin: fixture.origin.serialized)
        let (outcome, _) = try await runConnect(fixture, request, linkHooks(probe, consent: .unavailable))
        XCTAssertTrue(isLeave(outcome))
        XCTAssertEqual(HealthConsentJournal.read(in: fixture.directory), HealthConsentJournal(
            requestID: request.id, metrics: ["steps", "heart_rate"], link: "dev_1#3", priorGrant: nil
        ))
        var state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertNil(state.channelGrant)
        XCTAssertEqual(state.confirmedMetrics, [], "nothing is confirmed by a journal")
        XCTAssertTrue(fixture.credentials.identity?.isLinkOnly == true)
        // The instance consumed it: its next manifest names the grant. Nothing
        // is taken up, and nothing is read: no scope was approved under it.
        let reads = fixture.reader.days.count
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.channelGrant, Self.linkGrant)
        XCTAssertEqual(state.confirmedMetrics, [], "never from the journal or the instance")
        XCTAssertFalse(fixture.coordinator.linkAuthorizes(grant: Self.linkGrant), "no scope, no reads")
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertEqual(fixture.reader.days.count, reads)
        // Claimed again and approved again (an identical retry names the same grant).
        answerManifests(fixture, grant: Self.linkGrant)
        let (again, _) = try await runConnect(fixture, request, linkHooks(LinkProbe()))
        XCTAssertEqual(receipt(again)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics, ["steps", "heart_rate"])
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
    }

    /// A refusal that was never sent (a floor, a link-level refusal) leaves no
    /// intent behind that a later, unrelated grant could promote.
    @MainActor
    func testAConsentThatWasNotSentLeavesNoIntent() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe(), consent: .notSent)
        )
        XCTAssertTrue(isLeave(outcome))
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID)
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics)
    }

    /// The consent's reply is applied only if the approval still owns the
    /// device: a manifest that moved the link or grant while it was out wins,
    /// and a late success or refusal changes and undoes nothing.
    @MainActor
    func testALateConsentReplyChangesNothingOnAReplacedLink() async throws {
        for answer in [DeviceConsentOutcome.granted(grantID: Self.secondGrant), .refused, .sourceChanged] {
            let fixture = try coordinatorFixture()
            fixture.coordinator.accountIDProvider = { "account-1" }
            let origin = fixture.origin.serialized
            let (outcome, _) = try await runConnect(
                fixture, linkRequest(origin: origin),
                linkHooks(LinkProbe(), consent: answer, whileConsenting: {
                    await fixture.coordinator.channelManifest(
                        accountID: "account-1", instanceID: "instance-1", origin: origin, link: "dev_1#4",
                        grantID: Self.linkGrant, history: nil
                    )
                })
            )
            XCTAssertTrue(isLeave(outcome), "\(answer): no re-claim, no undo")
            let state = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertEqual(state.channelLink, "dev_1#4", "\(answer)")
            XCTAssertEqual(state.channelGrant, Self.linkGrant, "\(answer)")
            XCTAssertNotNil(fixture.credentials.identity, "\(answer): the device is not removed")
            XCTAssertNil(state.confirmedMetrics?.first, "\(answer): the old approval widens nothing")
        }
    }

    /// An existing device is never replaced on an inconclusive credential read.
    @MainActor
    func testAnUnreadableCredentialNeverReplacesAnExistingDevice() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(origin: fixture.origin.serialized),
            linkHooks(probe, whileAsked: { fixture.credentials.loadError = HealthSyncError.code("credential_unavailable") })
        )
        XCTAssertTrue(isLeave(outcome))
        XCTAssertTrue(probe.consents.isEmpty)
        fixture.credentials.loadError = nil
        XCTAssertEqual(fixture.credentials.identity?.deviceID, "device-1")
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.committedDeviceID, "device-1")
        XCTAssertEqual(state.channelGrant, Self.linkGrant)
    }

    /// The page may say the decision was overtaken before any approval was
    /// issued: that is never authority, only a fresh claim.
    @MainActor
    func testAPageThatSaysTheDecisionWasOvertakenClaimsAgainAndApprovesNothing() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe, approval: .sourceChanged)
        )
        XCTAssertTrue(isClaimAgain(outcome))
        XCTAssertTrue(probe.consents.isEmpty)
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID)
    }

    /// A grant named by anything but this phone's own approval is a new
    /// incarnation: its scope is the next approval's alone, and nothing queued
    /// under the old one is read under it.
    @MainActor
    func testANewGrantIncarnationIsNotWidenedByTheOldScopeOrItsBackfill() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let store = try HealthDeviceStore(directory: fixture.directory)
        try store.update { $0.backfillMetrics = ["heart_rate"] }
        // A grant this phone did not approve (a lost reply, a re-issue).
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.secondGrant, history: nil
        )
        answerManifests(fixture, grant: Self.secondGrant)
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(metrics: ["steps"], origin: fixture.origin.serialized),
            linkHooks(LinkProbe(), consent: .granted(grantID: Self.secondGrant))
        )
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.confirmedMetrics, ["steps"])
        XCTAssertFalse((state.backfillMetrics ?? []).contains("heart_rate"), "the old queue is not read under the new scope")
        XCTAssertEqual(fixture.reader.queriedMetrics.last, ["steps"], "the reader was asked for the approved scope only")
    }

    /// An expansion whose reply was lost, then approved again, keeps what the
    /// instance still confirms: the earlier metrics do not silently stop.
    @MainActor
    func testAnExpansionApprovedAgainAfterALostReplyKeepsWhatIsStillConfirmed() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let expansion = HealthLinkRequest(
            id: "dreq_0123456789abcdef0123456789abcdef", operation: .healthConnect, leaseToken: "lease-1",
            metrics: ["heart_rate"], displayID: Self.linkDisplay, replacesName: nil,
            expiresAt: Date().addingTimeInterval(600), accountID: "account-1", instanceID: "instance-1",
            origin: fixture.origin.serialized, deviceID: "dev_1", link: "dev_1#3",
            confirmedMetrics: ["steps", "activity", "workouts", "sleep"]
        )
        _ = try await runConnect(fixture, expansion, linkHooks(LinkProbe(), consent: .unavailable))
        // The instance consumed it: a new incarnation is named.
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.secondGrant, history: nil
        )
        answerManifests(fixture, grant: Self.secondGrant)
        let (outcome, _) = try await runConnect(
            fixture, expansion, linkHooks(LinkProbe(), consent: .granted(grantID: Self.secondGrant))
        )
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(
            try HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics,
            ["steps", "activity", "workouts", "sleep", "heart_rate"]
        )
    }

    /// Local agreement does not establish that the instance still recognizes
    /// the scope: a claim that confirms nothing leaves only what is approved.
    @MainActor
    func testTheRetainedScopeIsBoundedByWhatTheClaimConfirms() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        // The instance retired the grant and re-issued one for this approval; no manifest came between.
        answerManifests(fixture, grant: Self.secondGrant)
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(metrics: ["steps"], origin: fixture.origin.serialized, confirmed: []),
            linkHooks(LinkProbe(), consent: .granted(grantID: Self.secondGrant))
        )
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.confirmedMetrics, ["steps"])
    }

    /// An existing device is never replaced when its second read fails after a
    /// first that succeeded: one inconclusive read decides nothing.
    @MainActor
    func testASecondFailedReadNeverTurnsIntoAReplacement() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            fixture, linkRequest(origin: fixture.origin.serialized),
            linkHooks(probe, whileAsked: { fixture.credentials.loadsBeforeFailing = fixture.credentials.loads })
        )
        XCTAssertTrue(isLeave(outcome))
        XCTAssertTrue(probe.consents.isEmpty)
        fixture.credentials.loadsBeforeFailing = nil
        XCTAssertEqual(fixture.credentials.identity?.credential, "memory-only")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "device-1")
    }

    /// A legacy device of this very instance that no link adopted is
    /// adoption's to settle: no sheet, and nothing replaces it.
    @MainActor
    func testALegacyDeviceOfThisInstanceIsNotReplacedByAConsent() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let outcome = await fixture.coordinator.connectOnLink(
            linkRequest(origin: fixture.origin.serialized), hooks: linkHooks(probe)
        )
        XCTAssertTrue(isLeave(outcome))
        XCTAssertNil(fixture.coordinator.consent)
        XCTAssertTrue(probe.asked.isEmpty)
        XCTAssertEqual(fixture.credentials.identity?.credential, "memory-only")
    }

    /// A replacement whose new identity cannot be saved keeps the consent's
    /// recovery record (it lives beside the sync directory, which the cleanup
    /// and the rollback remove).
    @MainActor
    func testAReplacementThatCannotSaveItsIdentityKeepsItsRecoveryRecord() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        elsewhere(fixture)
        let request = linkRequest(origin: fixture.origin.serialized)
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(fixture, request, linkHooks(probe, whileConsenting: {
            fixture.credentials.saveError = HealthSyncError.code("credential_unavailable")
        }))
        XCTAssertTrue(isLeave(outcome))
        XCTAssertEqual(HealthConsentJournal.read(in: fixture.directory)?.requestID, request.id)
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID)
    }

    /// A first device whose identity cannot be saved leaves nothing behind.
    @MainActor
    func testAPartialFirstDeviceIsRolledBack() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.credentials.saveError = HealthSyncError.code("credential_unavailable")
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(probe))
        XCTAssertTrue(isLeave(outcome))
        XCTAssertTrue(probe.consents.isEmpty, "nothing is sent for a device that could not be made")
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertNil(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID)
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
    }

    /// The saved device paired with another instance of this account.
    @MainActor
    private func elsewhere(_ fixture: HealthCoordinatorFixture) {
        let saved = fixture.credentials.identity!
        fixture.credentials.identity = HealthDeviceIdentity(
            installationID: saved.installationID, accountID: saved.accountID, instanceID: "instance-2",
            instanceName: "Other", origin: "https://other.example", deviceID: saved.deviceID,
            credential: saved.credential, websiteDataStoreID: saved.websiteDataStoreID
        )
    }

    /// A Health device that is already here is not replaced by a consent that
    /// may be refused: it stays until the new grant is in hand, and then goes.
    @MainActor
    func testADifferentDeviceIsReplacedOnlyOnceTheGrantIsInHand() async throws {
        for answer in [DeviceConsentOutcome.refused, .notSent, .unavailable, .sourceChanged] {
            let fixture = try coordinatorFixture(savedIdentity: true)
            fixture.coordinator.accountIDProvider = { "account-1" }
            elsewhere(fixture)
            _ = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe(), consent: answer))
            XCTAssertEqual(fixture.credentials.identity?.credential, "memory-only", "\(answer): the old device stays")
            let state = try HealthDeviceStore(directory: fixture.directory).state
            XCTAssertEqual(state.committedDeviceID, "device-1", "\(answer)")
            XCTAssertNil(state.channelLink, "\(answer)")
        }
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        elsewhere(fixture)
        fixture.uploader.autoAcknowledge = true
        answerManifests(fixture, grant: Self.linkGrant)
        let (outcome, _) = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe()))
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        XCTAssertTrue(fixture.credentials.identity?.isLinkOnly == true, "replaced by the new device")
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.committedDeviceID, "dev_1")
        XCTAssertEqual(state.channelGrant, Self.linkGrant)
        XCTAssertEqual(state.confirmedMetrics, ["steps", "sleep"])
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" }, "no legacy revoke")
    }

    /// `waiting_for_user` is reported when the sheet appears, not when it is
    /// set; a stale id reports nothing; a decision answered before it appeared
    /// reports nothing.
    @MainActor
    func testTheSheetIsReportedOnlyWhenItAppears() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(self.linkRequest(origin: fixture.origin.serialized), hooks: self.linkHooks(probe))
        }
        try await eventually { fixture.coordinator.consent != nil }
        XCTAssertEqual(probe.presented, 0, "set, not yet shown")
        fixture.coordinator.consentAppeared(id: UUID())
        XCTAssertEqual(probe.presented, 0, "another sheet's id")
        fixture.coordinator.answerConsent(false)
        _ = await task.value
        XCTAssertEqual(probe.presented, 0, "answered before it appeared")
        fixture.coordinator.consentAppeared(id: UUID())
        XCTAssertEqual(probe.presented, 0)
    }

    /// The sheet withdraws itself when the request ends; nothing
    /// is asked, sent or settled.
    @MainActor
    func testTheSheetWithdrawsWhenTheRequestEnds() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let outcome = await fixture.coordinator.connectOnLink(
            linkRequest(origin: fixture.origin.serialized, lasts: 0.3), hooks: linkHooks(probe)
        )
        XCTAssertTrue(isLeave(outcome))
        XCTAssertNil(fixture.coordinator.consent)
        XCTAssertTrue(probe.asked.isEmpty)
        XCTAssertEqual(fixture.reader.authorizations, 0)
        XCTAssertFalse(fixture.coordinator.consentInProgress)
    }

    /// A sheet that is set but never appears (something else is presented) is
    /// withdrawn after a short while; nothing is asked or settled, and the
    /// decisions it held are free again.
    @MainActor
    func testASheetThatNeverAppearsIsWithdrawn() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.coordinator.sheetAppearanceTimeout = .milliseconds(200)
        let probe = LinkProbe()
        let outcome = await fixture.coordinator.connectOnLink(
            linkRequest(origin: fixture.origin.serialized), hooks: linkHooks(probe)
        )
        XCTAssertTrue(isLeave(outcome))
        XCTAssertNil(fixture.coordinator.consent)
        XCTAssertTrue(probe.asked.isEmpty)
        XCTAssertEqual(probe.presented, 0)
        XCTAssertFalse(fixture.coordinator.consentInProgress)
    }

    /// A sheet that does appear is not withdrawn by that watchdog.
    @MainActor
    func testASheetThatAppearsIsNotWithdrawnByTheAppearanceWatchdog() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.coordinator.sheetAppearanceTimeout = .milliseconds(200)
        let probe = LinkProbe()
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(self.linkRequest(origin: fixture.origin.serialized), hooks: self.linkHooks(probe))
        }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.consentAppeared(id: try XCTUnwrap(fixture.coordinator.consent).id)
        try await Task.sleep(for: .milliseconds(500))
        XCTAssertNotNil(fixture.coordinator.consent, "shown: it waits for the person")
        fixture.coordinator.answerConsent(false)
        _ = await task.value
        XCTAssertEqual(probe.presented, 1)
    }

    /// Allowed but not yet dismissed: the deadline still releases the connect.
    @MainActor
    func testTheDeadlineStillReleasesAnAllowedSheetThatIsNotDismissed() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let probe = LinkProbe()
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(
                self.linkRequest(origin: fixture.origin.serialized, lasts: 0.4), hooks: self.linkHooks(probe)
            )
        }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.answerConsent(true, afterDismissal: true)
        let outcome = await task.value
        XCTAssertTrue(isLeave(outcome))
        XCTAssertTrue(probe.asked.isEmpty)
        XCTAssertFalse(fixture.coordinator.consentInProgress)
    }

    /// A system authorization sheet left unanswered releases the connect when
    /// the request ends, and what it answers later is ignored.
    @MainActor
    func testAnUnansweredHealthKitSheetIsReleasedByTheDeadline() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.reader.holdAuthorization = true
        let probe = LinkProbe()
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(
                self.linkRequest(origin: fixture.origin.serialized, lasts: 0.5), hooks: self.linkHooks(probe)
            )
        }
        _ = try await answerSheet(fixture, allow: true)
        try await eventually { fixture.reader.authorizationHeld }
        let outcome = await task.value
        XCTAssertTrue(isLeave(outcome))
        XCTAssertFalse(fixture.coordinator.consentInProgress, "connecting is released")
        XCTAssertTrue(probe.asked.isEmpty)
        fixture.reader.releaseAuthorization()
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertTrue(probe.asked.isEmpty, "a late answer from the system starts nothing")
        XCTAssertNil(fixture.credentials.identity)
    }

    /// A manifest that fails right after the consent does not leave the new
    /// grant without observers: they are registered, and the manifest retried.
    @MainActor
    func testObserversAreRegisteredEvenIfTheFirstManifestFails() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.coordinator.onChannelManifestDue = { false }
        let (outcome, _) = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe()))
        XCTAssertTrue(isLeave(outcome), "no receipt before the window is acknowledged")
        XCTAssertNotNil(fixture.reader.observer, "observation is on")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.channelGrant, Self.linkGrant)
    }

    /// An account authorization lapse during a consent pauses; the device that
    /// is here, its credentials and its state, survive.
    @MainActor
    func testAnAuthorizationLapseDuringAConsentKeepsTheExistingDevice() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let probe = LinkProbe()
        let task = Task { @MainActor in
            await fixture.coordinator.connectOnLink(self.linkRequest(origin: fixture.origin.serialized), hooks: self.linkHooks(probe))
        }
        try await eventually { fixture.coordinator.consent != nil }
        fixture.coordinator.accountEvent(.authorizationUnavailable)
        let outcome = await task.value
        XCTAssertTrue(isLeave(outcome))
        XCTAssertNil(fixture.coordinator.consent)
        XCTAssertTrue(probe.asked.isEmpty)
        XCTAssertEqual(fixture.credentials.identity?.credential, "memory-only")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "device-1")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.channelGrant, Self.linkGrant)
    }

    /// An implicit sign-out the protected-data guard declines to act on leaves
    /// the consent record alone.
    @MainActor
    func testAnIgnoredSignOutLeavesTheConsentRecord() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe(), consent: .unavailable))
        XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory))
        // The start could not read its credentials (first unlock not done).
        fixture.credentials.loadError = HealthCredentialReadError.status(errSecInteractionNotAllowed)
        fixture.coordinator.captureStartupReadiness()
        fixture.credentials.loadError = nil
        fixture.coordinator.protectedDataAvailable = { false }
        fixture.coordinator.accountEvent(.signedOut(explicit: false))
        XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory), "an implicit sign-out of an unreadable start is not acted on")
        fixture.coordinator.accountEvent(.signedOut(explicit: true))
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
    }

    /// Signing out removes a consent record left behind by an unanswered one.
    @MainActor
    func testSignOutRemovesAnUnansweredConsentsRecord() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe(), consent: .unavailable))
        XCTAssertNotNil(HealthConsentJournal.read(in: fixture.directory))
        await fixture.coordinator.logout()
        XCTAssertNil(HealthConsentJournal.read(in: fixture.directory))
    }

    /// The grant is assigned, then the manifest asked for, then the recent
    /// window sent; and the receipt waits for the window's ACK.
    @MainActor
    func testTheReceiptWaitsForTheRecentWindowsAckAfterTheManifest() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        var uploadsAtManifest: [Int] = []
        var grantAtManifest: [String?] = []
        answerManifests(fixture, grant: Self.linkGrant, observed: {
            uploadsAtManifest.append(fixture.uploader.uploads.count)
            grantAtManifest.append(fixture.coordinator.currentGrantID)
        })
        var finished = false
        let task = Task { @MainActor () -> HealthLinkOutcome in
            let outcome = await fixture.coordinator.connectOnLink(
                self.linkRequest(origin: fixture.origin.serialized), hooks: self.linkHooks(LinkProbe())
            )
            finished = true
            return outcome
        }
        _ = try await answerSheet(fixture, allow: true)
        try await eventually { !fixture.uploader.uploads.isEmpty }
        XCTAssertEqual(uploadsAtManifest.first, 0, "the manifest comes before the window is sent")
        XCTAssertEqual(grantAtManifest.first ?? nil, Self.linkGrant, "the grant is assigned before its manifest")
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertFalse(finished, "no receipt before the window's ACK")
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        await fixture.uploader.acknowledge(upload)
        let outcome = await task.value
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
    }

    /// Returning failures after Allow tell the person Avibe will ask again;
    /// final failures keep the shared string; a fresh sheet and a lost answer
    /// show no alert.
    @MainActor
    func testADefiniteFailureAfterAllowIsToldAndAnOvertakenDecisionIsNot() async throws {
        for (answer, expected) in [
            (DeviceConsentOutcome.notSent, "health.connection_failed_will_ask_again"),
            (.refused, "health.connection_failed"),
            (.sourceChanged, nil),
            (.unavailable, nil),
        ] as [(DeviceConsentOutcome, String?)] {
            let fixture = try coordinatorFixture()
            fixture.coordinator.accountIDProvider = { "account-1" }
            _ = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe(), consent: answer))
            XCTAssertEqual(fixture.coordinator.notice, expected, "\(answer)")
        }
        // Page approval missing on an open request: left to hold-back, will ask again.
        let missing = try coordinatorFixture()
        missing.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(missing, linkRequest(origin: missing.origin.serialized), linkHooks(LinkProbe(), approval: nil))
        XCTAssertEqual(missing.coordinator.notice, "health.connection_failed_will_ask_again", "no approval from the page")
        // Page proof already expired while the request is still open: will ask again.
        let expiredProof = try coordinatorFixture()
        expiredProof.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(
            expiredProof, linkRequest(origin: expiredProof.origin.serialized),
            linkHooks(LinkProbe(), approval: .approval(HealthPageApproval(
                approval: "approval-1", expiresAt: Date().addingTimeInterval(-1)
            )))
        )
        XCTAssertEqual(expiredProof.coordinator.notice, "health.connection_failed_will_ask_again", "expired proof on open request")
        // Local device save failure before consent on an open request: will ask again.
        let saveFailed = try coordinatorFixture()
        saveFailed.coordinator.accountIDProvider = { "account-1" }
        saveFailed.credentials.saveError = HealthSyncError.code("credential_unavailable")
        _ = try await runConnect(saveFailed, linkRequest(origin: saveFailed.origin.serialized), linkHooks(LinkProbe()))
        XCTAssertEqual(saveFailed.coordinator.notice, "health.connection_failed_will_ask_again", "local save failure before consent")
        // Consent journal write failure before consent on an open request: will ask again.
        let journalFailed = try coordinatorFixture()
        journalFailed.coordinator.accountIDProvider = { "account-1" }
        let journalBlocker = HealthConsentJournal.url(journalFailed.directory)
        try FileManager.default.createDirectory(at: journalBlocker, withIntermediateDirectories: true)
        try Data("block".utf8).write(to: journalBlocker.appendingPathComponent("sentinel"))
        let journalProbe = LinkProbe()
        let (journalOutcome, _) = try await runConnect(
            journalFailed, linkRequest(origin: journalFailed.origin.serialized), linkHooks(journalProbe)
        )
        XCTAssertTrue(isLeave(journalOutcome))
        XCTAssertTrue(journalProbe.consents.isEmpty, "failed before consent was sent")
        XCTAssertEqual(journalFailed.coordinator.notice, "health.connection_failed_will_ask_again", "journal write failure before consent")
        // Replacement device save failure after grant on an open request: will ask again.
        let replaceFailed = try coordinatorFixture(savedIdentity: true)
        replaceFailed.coordinator.accountIDProvider = { "account-1" }
        elsewhere(replaceFailed)
        let replaceProbe = LinkProbe()
        let (replaceOutcome, _) = try await runConnect(
            replaceFailed, linkRequest(origin: replaceFailed.origin.serialized),
            linkHooks(replaceProbe, whileConsenting: {
                replaceFailed.credentials.saveError = HealthSyncError.code("credential_unavailable")
            })
        )
        XCTAssertTrue(isLeave(replaceOutcome))
        XCTAssertEqual(replaceProbe.consents.count, 1)
        XCTAssertEqual(replaceFailed.coordinator.notice, "health.connection_failed_will_ask_again", "replace-path device save failure")
        // Within the hold-back + approval margin (~10 s before deadline): final, will not return.
        var nearDeadlineClock = Date()
        let nearDeadline = try coordinatorFixture(now: { nearDeadlineClock })
        nearDeadline.coordinator.accountIDProvider = { "account-1" }
        let nearDeadlineRequest = linkRequest(origin: nearDeadline.origin.serialized, lasts: 600)
        _ = try await runConnect(
            nearDeadline, nearDeadlineRequest,
            linkHooks(
                LinkProbe(), approval: nil,
                whileAsked: { nearDeadlineClock = nearDeadlineRequest.expiresAt.addingTimeInterval(-10) }
            )
        )
        XCTAssertEqual(nearDeadline.coordinator.notice, "health.connection_failed", "10 s before deadline cannot return after hold-back")
        var nearProofClock = Date()
        let nearProof = try coordinatorFixture(now: { nearProofClock })
        nearProof.coordinator.accountIDProvider = { "account-1" }
        let nearProofRequest = linkRequest(origin: nearProof.origin.serialized, lasts: 600)
        _ = try await runConnect(
            nearProof, nearProofRequest,
            linkHooks(
                LinkProbe(),
                approval: .approval(HealthPageApproval(
                    approval: "approval-1", expiresAt: nearProofRequest.expiresAt.addingTimeInterval(-20)
                )),
                whileAsked: { nearProofClock = nearProofRequest.expiresAt.addingTimeInterval(-10) }
            )
        )
        XCTAssertEqual(nearProof.coordinator.notice, "health.connection_failed", "expired proof 10 s before deadline cannot return")
        // Retry floor (e.g. 429/503 Retry-After: 600 s) past the remaining lifetime: cannot return.
        let floorNow = Date()
        let floorPastDeadline = try coordinatorFixture(now: { floorNow })
        floorPastDeadline.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(
            floorPastDeadline, linkRequest(origin: floorPastDeadline.origin.serialized, lasts: 120),
            linkHooks(LinkProbe(), consent: .notSent, retryFloor: { floorNow.addingTimeInterval(600) })
        )
        XCTAssertEqual(floorPastDeadline.coordinator.notice, "health.connection_failed", "retry floor outlasts request deadline")
        // Retry floor within the remaining lifetime: still returns once the floor lifts.
        let floorWithinDeadline = try coordinatorFixture(now: { floorNow })
        floorWithinDeadline.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(
            floorWithinDeadline, linkRequest(origin: floorWithinDeadline.origin.serialized, lasts: 86_400),
            linkHooks(LinkProbe(), consent: .notSent, retryFloor: { floorNow.addingTimeInterval(600) })
        )
        XCTAssertEqual(floorWithinDeadline.coordinator.notice, "health.connection_failed_will_ask_again", "request outlives retry floor")
        // Request deadline passed after Allow: final, will not return.
        var clock = Date()
        let expiredRequest = try coordinatorFixture(now: { clock })
        expiredRequest.coordinator.accountIDProvider = { "account-1" }
        let expiring = linkRequest(origin: expiredRequest.origin.serialized, lasts: 600)
        _ = try await runConnect(
            expiredRequest, expiring,
            linkHooks(
                LinkProbe(),
                approval: .approval(HealthPageApproval(approval: "approval-1", expiresAt: expiring.expiresAt.addingTimeInterval(120))),
                whileAsked: { clock = expiring.expiresAt.addingTimeInterval(1) }
            )
        )
        XCTAssertEqual(expiredRequest.coordinator.notice, "health.connection_failed", "request deadline already passed")
        // Page approval missing on a closed link: final, will not return.
        let closedLink = try coordinatorFixture()
        closedLink.coordinator.accountIDProvider = { "account-1" }
        _ = try await runConnect(
            closedLink, linkRequest(origin: closedLink.origin.serialized),
            linkHooks(LinkProbe(), approval: nil, isOpen: { false })
        )
        XCTAssertEqual(closedLink.coordinator.notice, "health.connection_failed", "closed link will not offer the sheet again")
        // System HealthKit authorization failure: settles the request as failed (final).
        let authFailed = try coordinatorFixture()
        authFailed.coordinator.accountIDProvider = { "account-1" }
        authFailed.reader.authorizationError = HealthSyncError.code("health_unavailable")
        let (authOutcome, _) = try await runConnect(authFailed, linkRequest(origin: authFailed.origin.serialized), linkHooks(LinkProbe()))
        XCTAssertEqual(receipt(authOutcome)?["outcome"] as? String, "failed")
        XCTAssertEqual(authFailed.coordinator.notice, "health.connection_failed", "settled authorization failure does not return")
    }

    /// The link flow's returning-failure copy and the shared failure copy both
    /// ship in English and Simplified Chinese, and the shared key stays unchanged.
    func testLinkFailureNoticeAndSharedFailureNoticeInBothLanguages() throws {
        let expected: [String: [String: String]] = [
            "en": [
                "health.connection_failed_will_ask_again": "Couldn't finish connecting. Avibe will ask again shortly.",
                "health.connection_failed": "Unable to finish connecting Apple Health. Try again from the conversation.",
            ],
            "zh-Hans": [
                "health.connection_failed_will_ask_again": "没能完成连接，稍后会再问你。",
                "health.connection_failed": "未能完成 Apple 健康连接，请从会话中重试。",
            ],
        ]
        for (language, entries) in expected {
            let path = try XCTUnwrap(Bundle.main.path(forResource: language, ofType: "lproj"), language)
            let bundle = try XCTUnwrap(Bundle(path: path))
            for (key, value) in entries {
                XCTAssertEqual(bundle.localizedString(forKey: key, value: nil, table: nil), value, "\(language) \(key)")
            }
        }
    }

    /// A phone already on this link keeps its device (its legacy bearer too),
    /// is widened only by what was approved, and never replaced.
    @MainActor
    func testAnExpansionOnAnAdoptedLinkKeepsTheDeviceAndWidensOnlyByTheApproval() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        answerManifests(fixture, grant: Self.secondGrant)
        let probe = LinkProbe()
        let (outcome, _) = try await runConnect(
            fixture,
            linkRequest(
                metrics: ["steps", "heart_rate"], origin: fixture.origin.serialized,
                confirmed: ["steps", "activity", "workouts", "sleep"]
            ),
            linkHooks(probe, consent: .granted(grantID: Self.secondGrant))
        )
        XCTAssertEqual(receipt(outcome)?["outcome"] as? String, "succeeded")
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(state.confirmedMetrics, ["steps", "activity", "workouts", "sleep", "heart_rate"])
        XCTAssertEqual(state.channelGrant, Self.secondGrant)
        XCTAssertEqual(state.committedDeviceID, "device-1", "the device is kept")
        XCTAssertEqual(fixture.credentials.identity?.credential, "memory-only")
        XCTAssertEqual(fixture.credentials.saves, 0)
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" })
    }

    /// Only one decision at a time: a second connect while a sheet is up is
    /// left to its lease.
    @MainActor
    func testASecondConnectWhileASheetIsUpIsLeftToItsLease() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let first = Task { @MainActor in
            await fixture.coordinator.connectOnLink(self.linkRequest(origin: fixture.origin.serialized), hooks: self.linkHooks(LinkProbe()))
        }
        try await eventually { fixture.coordinator.consent != nil }
        XCTAssertTrue(fixture.coordinator.consentInProgress)
        let second = await fixture.coordinator.connectOnLink(
            linkRequest(id: "dreq_00000000000000000000000000000002", origin: fixture.origin.serialized), hooks: linkHooks(LinkProbe())
        )
        XCTAssertTrue(isLeave(second))
        fixture.coordinator.answerConsent(false)
        _ = await first.value
        XCTAssertFalse(fixture.coordinator.consentInProgress)
    }

    /// A request for another instance, account or link than the one open is
    /// left alone: no sheet.
    @MainActor
    func testAConnectForAnotherInstanceAccountOrOriginShowsNoSheet() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        let origin = fixture.origin.serialized
        let base = linkRequest(origin: origin)
        for other in [
            HealthLinkRequest(id: base.id, operation: .healthConnect, leaseToken: "l", metrics: base.metrics,
                              displayID: Self.linkDisplay, replacesName: nil, expiresAt: Date().addingTimeInterval(600), accountID: "account-2",
                              instanceID: "instance-1", origin: origin, deviceID: "dev_1", link: "dev_1#3"),
            HealthLinkRequest(id: base.id, operation: .healthConnect, leaseToken: "l", metrics: base.metrics,
                              displayID: Self.linkDisplay, replacesName: nil, expiresAt: Date().addingTimeInterval(600), accountID: "account-1",
                              instanceID: "instance-2", origin: origin, deviceID: "dev_1", link: "dev_1#3"),
            HealthLinkRequest(id: base.id, operation: .healthConnect, leaseToken: "l", metrics: base.metrics,
                              displayID: Self.linkDisplay, replacesName: nil, expiresAt: Date().addingTimeInterval(600), accountID: "account-1",
                              instanceID: "instance-1", origin: "https://elsewhere.example", deviceID: "dev_1", link: "dev_1#3"),
        ] {
            let outcome = await fixture.coordinator.connectOnLink(other, hooks: linkHooks(LinkProbe()))
            XCTAssertTrue(isLeave(outcome))
            XCTAssertNil(fixture.coordinator.consent)
        }
    }

    /// A link-only device has no legacy bearer: at sign-out, at an account
    /// change and at a fresh launch (even with its store gone) nothing goes to
    /// any legacy endpoint, and the marker is never a credential anywhere.
    @MainActor
    func testALinkOnlyDeviceNeverReachesALegacyEndpoint() async throws {
        let fixture = try coordinatorFixture()
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        answerManifests(fixture, grant: Self.linkGrant)
        _ = try await runConnect(fixture, linkRequest(origin: fixture.origin.serialized), linkHooks(LinkProbe()))
        let identity = try XCTUnwrap(fixture.credentials.identity)
        XCTAssertTrue(identity.credential.hasPrefix("link-only:"))
        XCTAssertNil(fixture.coordinator.adoptionBearer(accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized))
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized), .none)
        fixture.coordinator.accountEvent(.authenticated(accountID: "account-1", instanceIDs: ["instance-1"]))
        _ = await fixture.coordinator.bindingTicket(accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized)

        // A fresh launch whose store was lost, then signed out.
        let client = HealthFakeClient()
        let launched = HealthSyncCoordinator(
            credentials: fixture.credentials, reader: HealthFakeReader(), client: client,
            uploader: HealthFakeUploader(), directory: try temporaryDirectory()
        )
        await launched.logout()
        XCTAssertNil(fixture.credentials.identity)

        // Another account's session ends it too, locally.
        let again = try coordinatorFixture()
        again.coordinator.accountIDProvider = { "account-1" }
        again.uploader.autoAcknowledge = true
        answerManifests(again, grant: Self.linkGrant)
        _ = try await runConnect(again, linkRequest(origin: again.origin.serialized), linkHooks(LinkProbe()))
        again.coordinator.accountEvent(.authenticated(accountID: "account-2", instanceIDs: ["instance-1"]))
        try await eventually { again.credentials.identity == nil }
        await again.coordinator.logout()
        for client in [fixture.client, client, again.client] {
            XCTAssertTrue(client.calls.isEmpty, "no legacy request of any kind: \(client.calls.map(\.path))")
        }
    }

    /// The client never makes a legacy request from the marker, whatever the
    /// link provider says.
    @MainActor
    func testTheClientRefusesALinkOnlyMarkerOnTheLegacyPaths() async throws {
        let client = HealthDeviceClient(transport: DeviceChannelClient())
        client.link = { _, _ in .legacy }
        do {
            _ = try await client.request(
                origin: "https://instance.invalid", credential: "link-only:dev_1", method: "PUT",
                path: "/api/mobile/device/v1/health/days", body: [:]
            )
            XCTFail("refused")
        } catch let error as HealthSyncError {
            XCTAssertEqual(error.code, "link_unavailable")
        }
        XCTAssertTrue(HealthDeviceIdentity.isLinkOnly(credential: "link-only:x"))
        XCTAssertFalse(HealthDeviceIdentity.isLinkOnly(credential: String(repeating: "A", count: 43)))
    }

    /// `health.refresh`: only on the current grant, only for what it covers,
    /// receipted after the recent window's ACK.
    @MainActor
    func testARefreshIsReceiptedAfterItsRecentWindowAndOnlyWithinTheGrant() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        fixture.uploader.autoAcknowledge = true
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: Self.linkGrant, history: nil
        )
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }
        // The window an adoption owes is queued first.
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let id = "mreq_0123456789abcdef0123456789abcdef"
        // Beyond the grant: nothing is read.
        let reads = fixture.reader.days.count
        let beyond = await fixture.coordinator.refreshOnLink(
            linkRequest(.healthRefresh, id: id, metrics: ["steps", "heart_rate"], origin: fixture.origin.serialized)
        )
        XCTAssertTrue(isLeave(beyond))
        XCTAssertEqual(fixture.reader.days.count, reads)
        // Another link's request: left alone.
        var otherLink = linkRequest(.healthRefresh, id: id, metrics: ["steps"], origin: fixture.origin.serialized)
        otherLink = HealthLinkRequest(
            id: otherLink.id, operation: .healthRefresh, leaseToken: "lease-1", metrics: ["steps"], displayID: nil,
            replacesName: nil, expiresAt: Date().addingTimeInterval(600), accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized,
            deviceID: "dev_9", link: "dev_9#1"
        )
        let other = await fixture.coordinator.refreshOnLink(otherLink)
        XCTAssertTrue(isLeave(other))
        let ready = await fixture.coordinator.refreshOnLink(
            linkRequest(.healthRefresh, id: id, metrics: ["steps"], origin: fixture.origin.serialized)
        )
        let body = try XCTUnwrap(receipt(ready))
        XCTAssertEqual(body["outcome"] as? String, "succeeded")
        XCTAssertEqual((body["result"] as? [String: Any])?["metrics"] as? [String: String], ["steps": "empty"])
        // The same request again answers from its record, without a new read.
        let reads2 = fixture.reader.days.count
        let again = await fixture.coordinator.refreshOnLink(
            linkRequest(.healthRefresh, id: id, metrics: ["steps"], origin: fixture.origin.serialized)
        )
        XCTAssertEqual(receipt(again)?["outcome"] as? String, "succeeded")
        XCTAssertEqual(fixture.reader.days.count, reads2)
        // No grant: nothing.
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: nil, history: nil
        )
        let none = await fixture.coordinator.refreshOnLink(
            linkRequest(.healthRefresh, id: "mreq_0123456789abcdef0123456789abcde1", metrics: ["steps"], origin: fixture.origin.serialized)
        )
        XCTAssertTrue(isLeave(none))
    }

    /// The claim's args are exactly the contract's; the replaced phone's name
    /// is text and nothing else is trusted from it.
    @MainActor
    func testHealthClaimArgsAreExactlyTheContractsAndTheNameNeverFailsThem() throws {
        let link = DeviceLinkUse(
            accountID: "account-1", instanceID: "instance-1", origin: "https://instance-one.example", bearer: "b",
            deviceID: "dev_1", linkEpoch: testEpoch(3), generation: 0
        )
        func claim(_ operation: String, _ args: [String: Any], display: Bool = true) -> DeviceRequestClaim? {
            var body: [String: Any] = [
                "id": "dreq_0123456789abcdef0123456789abcdef", "operation": operation, "item_id": NSNull(),
                "instance_id": "instance-1", "device_id": "dev_1", "link_epoch": testEpoch(3), "session_id": NSNull(),
                "generation": 1, "lease_token": "lease-1", "deadline_at": "2026-11-30T10:00:00Z",
                "lease_expires_at": "2026-11-30T08:00:00Z", "args": args,
            ]
            if display, operation == "health.connect" { body["display_id"] = Self.linkDisplay }
            return DeviceRequestClaim.parse(body, link: link)
        }
        let connect: [String: Any] = ["metrics": ["steps", "heart_rate"], "confirmed_metrics": ["steps"]]
        let request = try XCTUnwrap(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.connect", connect))))
        XCTAssertEqual(request.metrics, ["steps", "heart_rate"])
        XCTAssertEqual(request.confirmedMetrics, ["steps"])
        XCTAssertEqual(request.displayID, Self.linkDisplay)
        XCTAssertNil(request.replacesName)
        XCTAssertEqual(request.link, "dev_1#\(testEpoch(3))")
        // The optional name, and a name of any value: text only.
        var named = connect
        named["replaces_device_name"] = "Ann's iPhone"
        XCTAssertEqual(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.connect", named)))?.replacesName, "Ann's iPhone")
        named["replaces_device_name"] = 7
        XCTAssertNotNil(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.connect", named))), "a name that is not text is no name")
        XCTAssertNil(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.connect", named))).flatMap(\.replacesName))
        // Nothing else, nothing missing, nothing unknown or repeated.
        for args: [String: Any] in [
            ["metrics": ["steps"]],
            ["confirmed_metrics": []],
            ["metrics": ["steps"], "confirmed_metrics": [], "extra": 1],
            ["metrics": [], "confirmed_metrics": []],
            ["metrics": ["steps", "steps"], "confirmed_metrics": []],
            ["metrics": ["bogus"], "confirmed_metrics": []],
            ["metrics": ["steps"], "confirmed_metrics": ["bogus"]],
            ["metrics": "steps", "confirmed_metrics": []],
            ["metrics": [1], "confirmed_metrics": []],
        ] {
            XCTAssertNil(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.connect", args))), "\(args)")
        }
        XCTAssertNotNil(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.connect", ["metrics": ["steps"], "confirmed_metrics": []]))))
        let refresh = try XCTUnwrap(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.refresh", ["metrics": ["sleep"]]))))
        XCTAssertEqual(refresh.operation, .healthRefresh)
        XCTAssertNil(refresh.displayID)
        for args: [String: Any] in [
            [:], ["metrics": []], ["metrics": ["sleep"], "confirmed_metrics": []], ["metrics": ["sleep"], "replaces_device_name": "x"],
        ] {
            XCTAssertNil(HealthRequestClaim.request(from: try XCTUnwrap(claim("health.refresh", args))), "\(args)")
        }
    }

    /// The decision stays until the request's deadline: the claim's short lease
    /// bounds neither the sheet, the page's time nor the consent.
    @MainActor
    func testTheDecisionIsBoundedByTheRequestsDeadlineNotTheLease() throws {
        let link = DeviceLinkUse(
            accountID: "account-1", instanceID: "instance-1", origin: "https://instance-one.example", bearer: "b",
            deviceID: "dev_1", linkEpoch: testEpoch(3), generation: 0
        )
        let created = Date(timeIntervalSince1970: 1_800_000_000)
        let formatter = ISO8601DateFormatter()
        let body: [String: Any] = [
            "id": "dreq_0123456789abcdef0123456789abcdef", "operation": "health.connect", "item_id": NSNull(),
            "instance_id": "instance-1", "device_id": "dev_1", "link_epoch": testEpoch(3), "session_id": NSNull(),
            "generation": 1, "lease_token": "lease-1",
            // The lease ends 60 s after the claim, the request a day later.
            "lease_expires_at": formatter.string(from: created.addingTimeInterval(60)),
            "deadline_at": formatter.string(from: created.addingTimeInterval(86_400)),
            "args": ["metrics": ["steps"], "confirmed_metrics": []], "display_id": Self.linkDisplay,
        ]
        let claim = try XCTUnwrap(DeviceRequestClaim.parse(body, link: link))
        let request = try XCTUnwrap(HealthRequestClaim.request(from: claim))
        XCTAssertEqual(request.expiresAt, claim.deadlineAt, "the sheet stays until the deadline")
        XCTAssertTrue(request.expiresAt > claim.leaseExpiresAt)
        // Past the lease (70 s), the page still gets its time.
        let at70 = created.addingTimeInterval(70)
        XCTAssertEqual(HealthRequestClaim.approvalBudget(now: at70, claim: claim, limit: 20), 20)
        // The consent is bounded by the proof, then by the deadline.
        XCTAssertEqual(HealthRequestClaim.consentNotAfter(proofExpiresAt: at70.addingTimeInterval(120), claim: claim), at70.addingTimeInterval(120))
        XCTAssertEqual(
            HealthRequestClaim.consentNotAfter(proofExpiresAt: claim.deadlineAt.addingTimeInterval(500), claim: claim), claim.deadlineAt
        )
        // The deadline still ends the page's time: 5 s before it, nothing is asked.
        XCTAssertEqual(HealthRequestClaim.approvalBudget(now: claim.deadlineAt.addingTimeInterval(-10), claim: claim, limit: 20), 5)
        XCTAssertNil(HealthRequestClaim.approvalBudget(now: claim.deadlineAt.addingTimeInterval(-5.5), claim: claim, limit: 20))
        XCTAssertNil(HealthRequestClaim.approvalBudget(now: claim.deadlineAt.addingTimeInterval(1), claim: claim, limit: 20))
    }

    /// The page's answer is untrusted: exactly `{approval, expires_at}`, a
    /// printable token of bounded size, a time not already past.
    func testThePagesApprovalIsAcceptedOnlyInItsExactShape() {
        let now = Date(timeIntervalSince1970: 1_800_000_000)
        let later = ISO8601DateFormatter().string(from: now.addingTimeInterval(120))
        let good: [String: Any] = ["approval": "AbC-123_xyz.", "expires_at": later]
        XCTAssertEqual(HealthPageApproval.parse(good, now: now)?.approval, "AbC-123_xyz.")
        XCTAssertEqual(HealthPageApproval.parse(good, now: now)?.expiresAt, now.addingTimeInterval(120))
        var fractional = good
        fractional["expires_at"] = "2027-01-15T08:00:00.250Z"
        XCTAssertNotNil(HealthPageApproval.parse(fractional, now: now))
        let bad: [Any?] = [
            nil, "text", [String](), ["approval": "a"], ["expires_at": later],
            ["approval": "a", "expires_at": later, "extra": 1],
            ["approval": 1, "expires_at": later], ["approval": "a", "expires_at": 5],
            ["approval": "", "expires_at": later], ["approval": "has space", "expires_at": later],
            ["approval": "tab\t", "expires_at": later], ["approval": "é", "expires_at": later],
            ["approval": String(repeating: "a", count: HealthPageApproval.maxApprovalBytes + 1), "expires_at": later],
            ["approval": "a", "expires_at": "tomorrow"],
            ["approval": "a", "expires_at": ISO8601DateFormatter().string(from: now.addingTimeInterval(-1))],
            ["approval": "a", "expires_at": ISO8601DateFormatter().string(from: now)],
        ]
        for answer in bad { XCTAssertNil(HealthPageApproval.parse(answer, now: now), "\(String(describing: answer))") }
        XCTAssertNotNil(HealthPageApproval.parse(
            ["approval": String(repeating: "a", count: HealthPageApproval.maxApprovalBytes), "expires_at": later], now: now
        ))
        // A complete, calendar-valid RFC 3339 time and nothing else.
        for time in [
            "2099-12-31T23:59:59.123456Z", "2099-12-31T23:59:59+01:00", "2099-12-31T23:59:59.5-08:00", "2099-02-28T00:00:00Z",
        ] { XCTAssertNotNil(HealthPageApproval.rfc3339(time), time) }
        XCTAssertEqual(HealthPageApproval.rfc3339("2099-12-31T23:59:59.5Z")?.timeIntervalSince(HealthPageApproval.rfc3339("2099-12-31T23:59:59Z")!), 0.5)
        for time in [
            "2099-12-31T23:59:59Zjunk", "x2099-12-31T23:59:59Z", "2099-02-30T00:00:00Z", "2099-12-31T23:59:59+01",
            "2099-13-01T00:00:00Z", "2099-12-31T24:00:00Z", "2099-12-31T23:60:00Z", "2099-12-31T23:59:60Z",
            "2099-12-31 23:59:59Z", "2099-12-31T23:59:59", "2099-12-31T23:59:59+24:00", "2099-12-31T23:59:59+01:60",
            "2099-12-31T23:59:59.Z", "2099-12-31", "", "2100-02-29T00:00:00Z",
        ] { XCTAssertNil(HealthPageApproval.rfc3339(time), time) }
        // The typed overtaken answer, and nothing mixed with an approval.
        if case .sourceChanged = HealthPageAnswer.parse(["error": "source_changed"], now: now) {} else { XCTFail("source_changed") }
        XCTAssertNil(HealthPageAnswer.parse(["error": "other"], now: now))
        XCTAssertNil(HealthPageAnswer.parse(["error": "source_changed", "approval": "a", "expires_at": later], now: now))
        if case .approval = HealthPageAnswer.parse(good, now: now) {} else { XCTFail("approval") }
        // What crosses the bridge: one bounded string.
        let wire = "{\"approval\":\"AbC-1\",\"expires_at\":\"\(later)\"}"
        if case .approval(let approval)? = HealthPageAnswer.parse(wire: wire, now: now) { XCTAssertEqual(approval.approval, "AbC-1") } else { XCTFail("wire") }
        if case .sourceChanged? = HealthPageAnswer.parse(wire: "source_changed", now: now) {} else { XCTFail("wire source_changed") }
        for bad: Any? in [nil, 5, ["approval": "a"], "", "nonsense", String(repeating: "a", count: 2000), "[1]", "{\"approval\":1}"] {
            XCTAssertNil(HealthPageAnswer.parse(wire: bad, now: now), "\(String(describing: bad))")
        }
    }

    /// The replaced phone's name is the instance's text: made safe, or no
    /// sentence at all.
    func testTheReplacedPhonesNameIsMadeSafeOrDropped() {
        let safe = HealthConsentRequest.safeReplacesName
        XCTAssertEqual(safe("Ann's iPhone"), "Ann's iPhone")
        XCTAssertEqual(safe("  Ann\u{2028}iPhone\t 15 \n"), "Ann iPhone 15", "separators and runs of space become one space, trimmed")
        XCTAssertEqual(safe("\u{202E}iPhone\u{202C}"), "iPhone", "bidi controls are dropped")
        XCTAssertEqual(safe("Ann\u{200B}\u{200D}iPhone\u{FEFF}"), "AnniPhone", "zero-width and format characters are dropped")
        XCTAssertEqual(safe("A\u{0000}B\u{0007}C"), "ABC", "control characters are dropped")
        XCTAssertEqual(safe("Ann\u{00A0}iPhone"), "Ann iPhone")
        for empty in ["", "   ", "\u{202E}\u{200B}", "\n\t\u{2029}", "\u{0000}"] { XCTAssertNil(safe(empty), "\(empty.unicodeScalars.map(\.value))") }
        XCTAssertNil(safe(nil))
        let long = String(repeating: "a", count: 80)
        XCTAssertEqual(safe(long), long, "80 is kept")
        XCTAssertEqual(safe(long + "b"), long + "\u{2026}", "more is cut to 80 with an ellipsis")
        XCTAssertEqual(safe(String(repeating: "a", count: 79) + " bcd"), String(repeating: "a", count: 79) + "\u{2026}", "no space before the ellipsis")
        // Counted in graphemes, never splitting one.
        let man = "\u{1F468}\u{1F3FD}"
        XCTAssertEqual(safe(String(repeating: "e\u{301}", count: 80)), String(repeating: "e\u{301}", count: 80))
        XCTAssertEqual(safe(String(repeating: "x", count: 79) + man + "yz"), String(repeating: "x", count: 79) + man + "\u{2026}")
    }

    /// Released Health is untouched: a legacy connect's sheet names no decision
    /// and replaces nothing.
    @MainActor
    func testALegacyConnectSheetCarriesNoDecisionIdOrReplacedPhone() async throws {
        let fixture = try coordinatorFixture()
        let task = fixture.connect()
        try await eventually { fixture.coordinator.consent != nil }
        let sheet = try XCTUnwrap(fixture.coordinator.consent)
        XCTAssertNil(sheet.displayID)
        XCTAssertNil(sheet.replacesName)
        XCTAssertTrue(fixture.coordinator.consentInProgress)
        fixture.coordinator.answerConsent(false)
        _ = await task.value
    }

    private func temporaryDirectory() throws -> URL {
        var template = Array((NSTemporaryDirectory() + "HealthSyncTests.XXXXXX").utf8CString)
        let path = try XCTUnwrap(mkdtemp(&template))
        let directory = URL(fileURLWithPath: String(cString: path), isDirectory: true)
        addTeardownBlock {
            HealthConsentJournal.clear(in: directory)
            if FileManager.default.fileExists(atPath: directory.path) {
                try FileManager.default.removeItem(at: directory)
            }
        }
        return directory
    }

    private func object(_ data: Data) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    // MARK: Health onto the device link (#4510 D7)

    /// A link adopts only this account's committed device at that instance:
    /// its legacy bearer goes with the redeem. Another instance takes
    /// nothing; an unreadable pairing blocks the link; a device a link has
    /// already adopted gives the next link nothing.
    @MainActor
    func testALinkAdoptsOnlyThisAccountsPairedDevice() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized),
                       .bearer("memory-only"))
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-1", instanceID: "instance-2", origin: fixture.origin.serialized), .none)
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-2", instanceID: "instance-1", origin: fixture.origin.serialized), .none)
        // The instance moved: its bearer goes nowhere else, and no link is
        // made there meanwhile.
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-1", instanceID: "instance-1",
                                                        origin: "https://elsewhere.example"), .blocked)
        fixture.credentials.loadError = HealthSyncError.code("credential_unavailable")
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized), .blocked)
        fixture.credentials.loadError = nil
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3", grantID: String(repeating: "b", count: 32), history: nil
        )
        XCTAssertEqual(fixture.coordinator.linkAdoption(accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized), .none)
    }

    /// The first manifest on the link adopts the device durably and lifts a
    /// suspension the legacy paths caused (their 426 after the instance moved
    /// on); its work resumes on the link.
    @MainActor
    func testTheFirstLinkManifestAdoptsTheDeviceAndLiftsALegacySuspension() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        let store = try HealthDeviceStore(directory: fixture.directory)
        try store.update { $0.suspended = true }
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.coordinator.linkedDevice, "suspended: nothing runs")
        let grant = String(repeating: "a", count: 32)
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3", grantID: grant, history: nil
        )
        let adopted = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertEqual(adopted.channelLink, "dev_1#3")
        XCTAssertEqual(adopted.channelGrant, grant)
        XCTAssertFalse(adopted.suspended)
        XCTAssertTrue(fixture.coordinator.isOnLink)
        XCTAssertEqual(fixture.coordinator.currentGrantID, grant)
        try await eventually { fixture.coordinator.linkedDevice?.deviceID == "device-1" }

        // Relaunched: the grant the link last named is assigned before any
        // manifest reply, so queued entries are judged against it.
        let relaunched = HealthSyncCoordinator(
            credentials: fixture.credentials, reader: HealthFakeReader(), client: HealthFakeClient(),
            uploader: HealthFakeUploader(), directory: fixture.directory
        )
        relaunched.accountIDProvider = { "account-1" }
        relaunched.websiteDataStoreIDProvider = { UUID(uuidString: "10000000-0000-0000-0000-000000000002") }
        await relaunched.resume(foreground: false)
        XCTAssertEqual(relaunched.currentGrantID, grant)
        await relaunched.logout()
    }

    /// An adoption whose outbox reconciliation did not happen (the process
    /// ended right after its write) is finished at the next launch, before
    /// anything is sent.
    @MainActor
    func testAnAdoptionInterruptedBeforeItsReconciliationFinishesItAtLaunch() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        let store = try HealthDeviceStore(directory: fixture.directory)
        try Data("{}".utf8).write(to: store.file("legacy-1"))
        try store.update {
            $0.uploads = ["legacy-1"]
            $0.channelLink = "dev_1#3"
            $0.channelGrant = String(repeating: "c", count: 32)
            $0.channelReconcilePending = true
        }
        await fixture.coordinator.resume(foreground: false)
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertNil(state.channelReconcilePending)
        XCTAssertFalse(state.uploads.contains("legacy-1"), "the legacy outbox is discarded")
        XCTAssertTrue(fixture.uploader.uploads.allSatisfy { $0.id != "legacy-1" }, "and never sent")
    }

    /// The recent window owed after adoption is queued at the next launch
    /// when the process ended before it was, and only then is it cleared.
    @MainActor
    func testTheFreshWindowOwedAfterAdoptionIsQueuedAtTheNextLaunch() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        let store = try HealthDeviceStore(directory: fixture.directory)
        try store.update {
            $0.channelLink = "dev_1#3"
            $0.channelGrant = String(repeating: "c", count: 32)
            $0.channelFreshWindowOwed = true
        }
        await fixture.coordinator.resume(foreground: false)
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.channelFreshWindowOwed) == nil }
        let queued = try HealthDeviceStore(directory: fixture.directory).state.uploads
        XCTAssertFalse(queued.isEmpty, "the window is queued before the obligation clears")
    }

    /// On the link without a grant (retired, or a new link not consented
    /// yet) nothing is read or sent, and the pairing stays.
    @MainActor
    func testOnTheLinkWithoutAGrantNothingIsReadOrSent() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: String(repeating: "b", count: 32), history: nil
        )
        try await eventually { fixture.reader.observer != nil }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#4",
            grantID: nil, history: nil
        )
        XCTAssertNil(fixture.reader.observer, "observers stop")
        let sent = fixture.uploader.uploads.count
        await fixture.coordinator.resume(foreground: true)
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertNil(fixture.reader.observer)
        XCTAssertEqual(fixture.uploader.uploads.count, sent)
        XCTAssertNotNil(fixture.credentials.identity, "the pairing stays")

        // A grant named again in the same launch brings the readers back.
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#4",
            grantID: String(repeating: "d", count: 32), history: nil
        )
        try await eventually { fixture.reader.observer != nil }
    }

    /// The link's version stop (426) is the request loop's, per credential:
    /// Health's own row is not suspended for it; and a device a link adopted
    /// is never revoked on the legacy paths at sign-out.
    @MainActor
    func testOnTheLinkA426DoesNotSuspendHealthAndSignOutSendsNoLegacyRevoke() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: String(repeating: "b", count: 32), history: nil
        )
        try await eventually { !fixture.uploader.uploads.isEmpty }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        await fixture.uploader.fail(upload, HealthSyncError.http(426, "contract_unsupported", nil))
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertFalse(try HealthDeviceStore(directory: fixture.directory).state.suspended)
        // Signed out at the next launch, before anything was restored.
        let client = HealthFakeClient()
        let relaunched = HealthSyncCoordinator(
            credentials: fixture.credentials, reader: HealthFakeReader(), client: client,
            uploader: HealthFakeUploader(), directory: fixture.directory
        )
        await relaunched.logout()
        XCTAssertFalse(client.calls.contains { $0.method == "DELETE" }, "no legacy revoke at a fresh launch")
        await fixture.coordinator.logout()
        XCTAssertFalse(fixture.client.calls.contains { $0.method == "DELETE" }, "no legacy revoke")
    }

    /// Health's one authority on the link: only the exact current grant,
    /// with nothing owed; off the link it never stands in the way.
    @MainActor
    func testTheLinkAuthorityIsTheExactCurrentGrant() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        XCTAssertTrue(fixture.coordinator.linkAuthorizes(grant: nil), "off the link")
        let grant = String(repeating: "e", count: 32)
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: grant, history: nil
        )
        XCTAssertTrue(fixture.coordinator.linkAuthorizes(grant: grant))
        XCTAssertFalse(fixture.coordinator.linkAuthorizes(grant: nil))
        XCTAssertFalse(fixture.coordinator.linkAuthorizes(grant: String(repeating: "f", count: 32)))
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3",
            grantID: nil, history: nil
        )
        XCTAssertFalse(fixture.coordinator.linkAuthorizes(grant: grant), "withdrawn")
    }

    /// A link that names no grant did not adopt the device (it was made
    /// without the legacy bearer): Health stays as it was.
    @MainActor
    func testALinkThatNamesNoGrantAdoptsNothing() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        let store = try HealthDeviceStore(directory: fixture.directory)
        try store.update { $0.suspended = true }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3", grantID: nil, history: nil
        )
        let state = try HealthDeviceStore(directory: fixture.directory).state
        XCTAssertNil(state.channelLink)
        XCTAssertTrue(state.suspended, "nothing lifted without adoption")
        XCTAssertFalse(fixture.coordinator.isOnLink)
    }

    /// On a link that cannot be used yet, nothing goes anywhere: never the
    /// legacy paths with the adopted bearer.
    @MainActor
    func testOnALinkNotUsableYetNothingIsSent() async throws {
        let client = HealthDeviceClient(transport: DeviceChannelClient())
        client.link = { _, _ in .unavailable }
        for path in ["/api/mobile/device/v1/health/days", "/api/mobile/device/v1/manifest"] {
            do {
                _ = try await client.request(origin: "https://instance-one.example", credential: "legacy",
                                             method: "PUT", path: path, body: ["device_seq": 1])
                XCTFail("\(path) went out")
            } catch let error as HealthSyncError {
                XCTAssertEqual(error, .code("link_unavailable"), path)
            }
        }
    }

    /// On the link Health's own manifest, claim poll and results never go to
    /// the legacy paths.
    @MainActor
    func testOnTheLinkNothingGoesToTheLegacyPaths() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3", grantID: String(repeating: "b", count: 32), history: nil
        )
        await fixture.coordinator.resume(foreground: true)
        try await Task.sleep(for: .milliseconds(200))
        let legacy = fixture.client.calls.filter { !$0.path.hasSuffix("/health/days") }
        XCTAssertTrue(legacy.isEmpty, "\(legacy.map(\.path))")
    }

    /// The link's own refusal of an upload (401 or 403) is the link layer's
    /// to decide: Health keeps its device and its data.
    @MainActor
    func testALinkRefusalKeepsTheHealthDevice() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.coordinator.accountIDProvider = { "account-1" }
        await fixture.coordinator.channelManifest(
            accountID: "account-1", instanceID: "instance-1", origin: fixture.origin.serialized, link: "dev_1#3", grantID: String(repeating: "b", count: 32), history: nil
        )
        await fixture.coordinator.resume(foreground: true)
        try await eventually { !fixture.uploader.uploads.isEmpty }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        let queued = try HealthDeviceStore(directory: fixture.directory).state.uploads
        // As the link transport answers the link's own refusal (typed 401/403).
        await fixture.uploader.fail(upload, HealthSyncError.code("link_refused"))
        try await Task.sleep(for: .milliseconds(100))
        XCTAssertNotNil(fixture.credentials.identity)
        XCTAssertNotNil(fixture.coordinator.linkedDevice)
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads, queued, "the data stays")
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.committedDeviceID, "device-1")
    }

    /// Over the link only Health's days go out, and the answer reaches the
    /// upload's completion as the legacy client's would.
    @MainActor
    func testOverTheLinkOnlyHealthDaysGoOutAndAnswersMapAsBefore() async throws {
        var sent: [[String: Any]] = []
        var answer: DeviceChannelResponse? = DeviceChannelResponse(
            status: 200, body: ["accepted_seq": 4, "received_at": "2026-11-30T00:00:00Z"], retryAfter: nil
        )
        var authorized = true
        let transport = HealthLinkTransport(
            foreground: true, authorizes: { _ in authorized },
            send: { body in
                sent.append(body)
                return answer
            }
        )
        let ack = try await HealthDeviceClient.overLink(
            transport, method: "PUT", path: "/api/mobile/device/v1/health/days", body: ["device_seq": 4]
        )
        XCTAssertEqual(ack["accepted_seq"] as? Int, 4)
        XCTAssertEqual(sent.count, 1)
        answer = DeviceChannelResponse(status: 401, body: ["ok": false, "code": "unknown_credential"], retryAfter: nil)
        do {
            _ = try await HealthDeviceClient.overLink(
                transport, method: "PUT", path: "/api/mobile/device/v1/health/days", body: ["device_seq": 5]
            )
            XCTFail("a refusal is an error")
        } catch let error as HealthSyncError {
            XCTAssertEqual(error, .code("link_refused"), "the link's refusal never drops Health's data")
        }
        answer = DeviceChannelResponse(status: 409, body: ["ok": false, "code": "grant_retired"], retryAfter: nil)
        do {
            _ = try await HealthDeviceClient.overLink(
                transport, method: "PUT", path: "/api/mobile/device/v1/health/days", body: ["device_seq": 5]
            )
            XCTFail("a refusal is an error")
        } catch let error as HealthSyncError {
            XCTAssertEqual(error, .http(409, "grant_retired", nil))
        }
        answer = nil
        do {
            _ = try await HealthDeviceClient.overLink(
                transport, method: "PUT", path: "/api/mobile/device/v1/health/days", body: ["device_seq": 5]
            )
            XCTFail("no answer is an error")
        } catch let error as HealthSyncError {
            XCTAssertEqual(error, .code("secure_connection_required"))
        }
        for (method, path) in [("PUT", "/api/mobile/device/v1/manifest"), ("POST", "/api/mobile/device/v1/requests/claim"),
                               ("DELETE", "/api/mobile/device/v1/")] {
            do {
                _ = try await HealthDeviceClient.overLink(transport, method: method, path: path, body: [:])
                XCTFail("\(path) is closed on the link")
            } catch {}
        }
        XCTAssertEqual(sent.count, 4, "nothing but Health's days was sent")
        // A body whose grant is no longer the current one on this link is
        // not sent, checked as it goes.
        authorized = false
        answer = DeviceChannelResponse(status: 200, body: ["accepted_seq": 6], retryAfter: nil)
        do {
            _ = try await HealthDeviceClient.overLink(
                transport, method: "PUT", path: "/api/mobile/device/v1/health/days", body: ["device_seq": 6]
            )
            XCTFail("an unauthorized body went out")
        } catch let error as HealthSyncError {
            XCTAssertEqual(error, .code("link_unavailable"))
        }
        XCTAssertEqual(sent.count, 4)
    }

    // MARK: Secure-connection retry notice policy

    @MainActor
    func testForegroundSecureConnectionRetriesNeverRaiseNoticeAndStillRetry() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.claims = []
        fixture.reader.holdQueries = true
        defer {
            fixture.reader.holdQueries = false
            fixture.reader.releaseQuery()
        }
        fixture.client.manifestErrors = [
            HealthSyncError.http(503, "secure_connection_required", 1),
            HealthSyncError.code("secure_connection_required"),
        ]
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let previous = scene.windows.first { $0.isKeyWindow }
        let window = UIWindow(windowScene: scene)
        let host = UIHostingController(rootView: Color(uiColor: .systemGroupedBackground)
            .modifier(HealthConsentHost(health: fixture.coordinator)))
        window.rootViewController = host
        window.makeKeyAndVisible()
        defer { window.isHidden = true; window.rootViewController = nil; previous?.makeKey() }

        let resuming = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 1 }
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)

        // Foreground retry timer fires automatically (~5 s, past the 1 s retry floor) without raising any alert.
        try await eventually(timeout: .seconds(10)) {
            fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count == 2
        }
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)

        // Upload retries failing with secure_connection_required also stay silent and keep the entry queued.
        fixture.reader.holdQueries = false
        fixture.reader.releaseQuery()
        try await eventually { fixture.uploader.uploads.count == 1 }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        await fixture.uploader.fail(upload, HealthSyncError.code("secure_connection_required"))
        await resuming.value
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads, [upload.id])

        fixture.reader.holdQueries = true
        let second = Task { await fixture.coordinator.resume(foreground: true) }
        try await eventually { fixture.uploader.uploads.filter { $0.id == upload.id }.count >= 2 }
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)
        await fixture.uploader.fail(
            try XCTUnwrap(fixture.uploader.uploads.last { $0.id == upload.id }),
            HealthSyncError.code("secure_connection_required")
        )
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)

        // A later success completes queued work and leaves notice nil.
        fixture.uploader.autoAcknowledge = true
        fixture.reader.holdQueries = false
        fixture.reader.releaseQuery()
        await fixture.coordinator.resume(foreground: true)
        await second.value
        try await eventually { (try? HealthDeviceStore(directory: fixture.directory).state.uploads.isEmpty) == true }
        XCTAssertGreaterThanOrEqual(fixture.client.calls.filter { $0.path.hasSuffix("/manifest") }.count, 3)
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)
    }

    @MainActor
    func testBackgroundWakeSecureConnectionFailureNeverRaisesNotice() async throws {
        let fixture = try coordinatorFixture(savedIdentity: true)
        fixture.client.manifestErrors = [HealthSyncError.code("secure_connection_required")]
        await fixture.coordinator.resume(foreground: false)
        XCTAssertNil(fixture.coordinator.notice)

        await fixture.reader.observer?()
        try await eventually { fixture.uploader.uploads.count == 1 }
        let upload = try XCTUnwrap(fixture.uploader.uploads.first)
        await fixture.uploader.fail(upload, HealthSyncError.code("secure_connection_required"))
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertEqual(try HealthDeviceStore(directory: fixture.directory).state.uploads, [upload.id])
    }

    @MainActor
    func testUserInitiatedConnectSecureConnectionFailureRaisesNoticeOnce() async throws {
        let fixture = try coordinatorFixture(savedIdentity: false)
        fixture.client.pairErrors = [HealthSyncError.code("secure_connection_required")]
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.first as? UIWindowScene)
        let previous = scene.windows.first { $0.isKeyWindow }
        let window = UIWindow(windowScene: scene)
        let host = UIHostingController(rootView: Color(uiColor: .systemGroupedBackground)
            .modifier(HealthConsentHost(health: fixture.coordinator)))
        window.rootViewController = host
        window.makeKeyAndVisible()
        defer { window.isHidden = true; window.rootViewController = nil; previous?.makeKey() }

        let operation = fixture.connect()
        try await eventually {
            guard let sheet = host.presentedViewController else { return false }
            return sheet.view.window != nil && !sheet.isBeingPresented
        }
        fixture.coordinator.answerConsent(true, afterDismissal: true)
        let result = await operation.value
        XCTAssertEqual(result, "failed")
        XCTAssertNil(fixture.credentials.identity)
        XCTAssertEqual(fixture.coordinator.notice, "health.waiting_secure_connection")

        try await eventually { host.presentedViewController is UIAlertController }
        let alert = try XCTUnwrap(host.presentedViewController as? UIAlertController)
        try await eventually {
            alert.view.window != nil && !alert.isBeingPresented && alert.transitionCoordinator == nil
        }
        XCTAssertEqual(alert.message, String(localized: "health.waiting_secure_connection"))
        XCTAssertEqual(alert.actions.count, 1)

        fixture.coordinator.dismissNotice()
        try await eventually { host.presentedViewController == nil }
        XCTAssertNil(fixture.coordinator.notice)
        try await Task.sleep(for: .milliseconds(250))
        XCTAssertNil(fixture.coordinator.notice)
        XCTAssertNil(host.presentedViewController)
    }

    private func pendingResult() -> HealthPendingResult {
        HealthPendingResult(id: "request-1", claimToken: "claim-1", outcome: "failed",
                            states: ["steps": "internal"], error: "internal", uploadID: nil)
    }

    private func claim(token: String, metrics: [String] = ["steps"]) -> [String: Any] {
        ["id": "request-1", "operation": "health.connect", "claim_token": token,
         "created_at": "2026-11-18T00:00:00Z", "expires_at": "2026-11-19T00:00:00Z",
         "requires_user": true, "metrics": metrics]
    }

    @MainActor
    private func coordinatorFixture(
        directory: URL? = nil, savedIdentity: Bool = false, connectionTimeout: Duration = .seconds(90),
        history: Bool = false, now: @escaping () -> Date = Date.init,
        consentRetry: HealthConsentRetry = HealthConsentRetry(maxAttempts: 1)
    ) throws -> HealthCoordinatorFixture {
        let fixture = HealthCoordinatorFixture(directory: try directory ?? temporaryDirectory(), savedIdentity: savedIdentity,
                                              connectionTimeout: connectionTimeout, history: history, now: now,
                                              consentRetry: consentRetry)
        addTeardownBlock { @MainActor in
            fixture.reader.releaseAuthorization()
            fixture.reader.releaseDisable()
            fixture.uploader.releaseCancellation()
            fixture.uploader.releaseUpload()
            await fixture.coordinator.logout()
            fixture.client.releasePending()
        }
        return fixture
    }

    @MainActor
    private func eventually(
        timeout: Duration = .seconds(5),
        _ condition: () -> Bool, file: StaticString = #filePath, line: UInt = #line
    ) async throws {
        let deadline = ContinuousClock.now.advanced(by: timeout)
        while !condition() {
            guard ContinuousClock.now < deadline else {
                XCTFail("The health synchronization condition did not complete.", file: file, line: line)
                throw HealthSyncTestFailure.timeout
            }
            try await Task.sleep(for: .milliseconds(10))
        }
    }
}

private enum HealthSyncTestFailure: Error { case timeout }

private final class HealthHTTPPeer: URLProtocol {
    struct Received {
        let method: String
        let host: String
        let path: String
        let headers: [String: String]
        let body: Data
    }
    private static let lock = NSLock()
    nonisolated(unsafe) private static var received: [Received] = []
    static func reset() { lock.withLock { received.removeAll() } }
    static func snapshot() -> [Received] { lock.withLock { received } }
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        guard let url = request.url else { return }
        var body = request.httpBody ?? Data()
        if let stream = request.httpBodyStream {
            stream.open()
            defer { stream.close() }
            var buffer = [UInt8](repeating: 0, count: 1024)
            while stream.hasBytesAvailable {
                let count = stream.read(&buffer, maxLength: buffer.count)
                if count <= 0 { break }
                body.append(contentsOf: buffer.prefix(count))
            }
        }
        Self.lock.withLock {
            Self.received.append(Received(method: request.httpMethod ?? "", host: url.host ?? "",
                path: url.path, headers: Dictionary(uniqueKeysWithValues: (request.allHTTPHeaderFields ?? [:]).map { ($0.key.lowercased(), $0.value) }), body: body))
        }
        if url.path.hasSuffix("/redirect") {
            let redirected = URL(string: "https://other-fixture.invalid/api/mobile/device/v1/manifest")!
            let response = HTTPURLResponse(url: url, statusCode: 307, httpVersion: "HTTP/1.1",
                headerFields: ["Location": redirected.absoluteString])!
            var next = request
            next.url = redirected
            client?.urlProtocol(self, wasRedirectedTo: next, redirectResponse: response)
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocolDidFinishLoading(self)
            return
        }
        let pair = url.path.hasSuffix("/pair")
        let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1",
            headerFields: pair ? ["Set-Cookie": "browser_session=fixture; Path=/; HttpOnly"] : nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: Data((pair
            ? #"{"device_id":"device-1","credential":"memory-only","instance":{"id":"instance-1"}}"# : "{}").utf8))
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

final class HealthMemoryCredentials: HealthCredentialStoring {
    var identity: HealthDeviceIdentity?
    private(set) var saves = 0
    var clearError: Error?
    var loadError: Error?
    var saveError: Error?
    /// Loads that succeed before every later one throws (nil: all succeed).
    var loadsBeforeFailing: Int?
    private(set) var loads = 0
    func load() throws -> HealthDeviceIdentity? {
        loads += 1
        if let loadError { throw loadError }
        if let limit = loadsBeforeFailing, loads > limit { throw HealthSyncError.code("credential_unavailable") }
        return identity
    }
    func save(_ identity: HealthDeviceIdentity) throws {
        if let saveError { throw saveError }
        self.identity = identity
        saves += 1
    }
    func clear() throws {
        if let clearError { throw clearError }
        identity = nil
    }
    func installationID() throws -> String { "10000000-0000-0000-0000-000000000001" }
}

private final class HealthMemoryKeychainAccess: PushKeychainItemAccessing {
    private var items: [String: [String: Any]] = [:]
    var readStatus: OSStatus?
    private(set) var queries: [[String: Any]] = []
    private(set) var insertions: [[String: Any]] = []
    private(set) var updates: [[String: Any]] = []
    private(set) var deletions: [[String: Any]] = []

    private func key(_ query: [String: Any]) -> String {
        (query[kSecAttrService as String] as? String ?? "")
            + "/" + (query[kSecAttrAccount as String] as? String ?? "")
    }
    func copyMatching(_ query: [String: Any]) -> (OSStatus, Any?) {
        queries.append(query)
        if let readStatus { return (readStatus, nil) }
        guard let item = items[key(query)] else { return (errSecItemNotFound, nil) }
        return (errSecSuccess, item[kSecValueData as String])
    }
    func update(_ query: [String: Any], attributes: [String: Any]) -> OSStatus {
        queries.append(query)
        updates.append(attributes)
        let id = key(query)
        guard items[id] != nil else { return errSecItemNotFound }
        items[id]?.merge(attributes) { _, new in new }
        return errSecSuccess
    }
    func add(_ attributes: [String: Any]) -> OSStatus {
        queries.append(attributes)
        insertions.append(attributes)
        let id = key(attributes)
        guard items[id] == nil else { return errSecDuplicateItem }
        items[id] = attributes
        return errSecSuccess
    }
    func delete(_ query: [String: Any]) -> OSStatus {
        queries.append(query)
        deletions.append(query)
        return items.removeValue(forKey: key(query)) == nil ? errSecItemNotFound : errSecSuccess
    }
}

@MainActor
final class HealthFakeReader: HealthDataReading {
    private(set) var metrics = HealthQueryWindow.legacyMetrics
    private(set) var queriedMetrics: [[String]] = []
    func configure(metrics: [String]) { self.metrics = metrics }
    private(set) var authorizations = 0
    private(set) var days: [Int] = []
    private(set) var observer: (() async -> Void)?
    var holdQueries = false
    private var queryContinuation: CheckedContinuation<Void, Never>?
    func releaseQuery() {
        let continuation = queryContinuation
        queryContinuation = nil
        continuation?.resume()
    }
    var holdAuthorization = false
    var authorizationError: Error?
    var authorizationWork: (() -> Void)?
    private var authorizationContinuation: CheckedContinuation<Void, Never>?
    var authorizationHeld: Bool { authorizationContinuation != nil }
    func releaseAuthorization() {
        holdAuthorization = false
        let continuation = authorizationContinuation
        authorizationContinuation = nil
        continuation?.resume()
    }
    func authorize() async throws {
        authorizations += 1
        authorizationWork?()
        if holdAuthorization { await withCheckedContinuation { authorizationContinuation = $0 } }
        if let authorizationError { throw authorizationError }
    }
    var queryErrors: [Error] = []
    var window: HealthQueryWindow?
    func query(days: Int, now: Date) async throws -> HealthQueryWindow {
        self.days.append(days)
        queriedMetrics.append(metrics)
        if !queryErrors.isEmpty { throw queryErrors.removeFirst() }
        if holdQueries { await withCheckedContinuation { queryContinuation = $0 } }
        if let window { return window }
        return HealthQueryWindow(
            computedAt: now, from: "2026-11-18", to: "2026-11-18",
            items: [], failures: [],
            metricStates: Dictionary(uniqueKeysWithValues: metrics.map { ($0, "empty") })
        )
    }
    /// History slices asked for: (days, last day) in the reader's calendar.
    private(set) var slices: [(days: Int, through: Date)] = []
    var oldest: Date?
    private(set) var oldestQueries = 0
    func query(days: Int, through lastDay: Date, now: Date) async throws -> HealthQueryWindow {
        slices.append((days, lastDay))
        queriedMetrics.append(metrics)
        if holdQueries { await withCheckedContinuation { queryContinuation = $0 } }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = .current
        let aggregation = try HealthDayAggregation(days: days, now: now, calendar: calendar, through: lastDay)
        var results: [String: Result<[[String: Any]], Error>] = [:]
        for metric in metrics {
            results[metric] = .success(aggregation.days.map {
                aggregation.item(metric: metric, day: $0, value: nil, latest: nil, queriedAt: now)
            })
        }
        return aggregation.window(results: results, computedAt: now, metrics: metrics)
    }
    func oldestSampleDay(now: Date) async throws -> HealthOldestSample {
        oldestQueries += 1
        return HealthOldestSample(day: oldest, failures: [:])
    }
    private(set) var starts = 0
    var holdStartObserving = false
    private var startContinuation: CheckedContinuation<Void, Never>?
    var startObservingHeld: Bool { startContinuation != nil }
    func releaseStartObserving() {
        holdStartObserving = false
        let continuation = startContinuation
        startContinuation = nil
        continuation?.resume()
    }
    func startObserving(onChange: @escaping () async -> Void) async -> Bool {
        starts += 1
        observer = onChange
        if holdStartObserving { await withCheckedContinuation { startContinuation = $0 } }
        return true
    }
    private(set) var disables = 0
    var disableSucceeds = true
    var holdDisableAfter: Int?
    private var disableContinuation: CheckedContinuation<Void, Never>?
    var disableHeld: Bool { disableContinuation != nil }
    func releaseDisable() {
        holdDisableAfter = nil
        let continuation = disableContinuation
        disableContinuation = nil
        continuation?.resume()
    }
    func disableBackgroundDelivery() async -> Bool {
        disables += 1
        stopObserving()
        if let limit = holdDisableAfter, disables >= limit {
            await withCheckedContinuation { disableContinuation = $0 }
        }
        return disableSucceeds
    }
    func stopObserving() { observer = nil }
}

final class HealthFakeUploader: HealthUploading {
    struct Upload {
        let id: String
        let file: URL
        let sequence: NSNumber
        /// The grant the body carried when it was sent (the file is gone once it is acknowledged).
        var grant: String? = nil
    }
    var onComplete: (@MainActor (String, Result<[String: Any], Error>) async -> Void)?
    var autoAcknowledge = false
    /// Holds a send, once recorded, until released: its answer can come in
    /// before the call that sent it has returned.
    var holdUploads = false
    private var uploadContinuation: CheckedContinuation<Void, Never>?
    var uploadHeld: Bool { uploadContinuation != nil }
    @MainActor
    func releaseUpload() {
        holdUploads = false
        let continuation = uploadContinuation
        uploadContinuation = nil
        continuation?.resume()
    }
    private(set) var uploads: [Upload] = []
    private(set) var cancellations = 0
    func reconnect() {}
    func upload(id: String, file: URL, identity: HealthDeviceIdentity) async throws {
        let payload = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any]
        guard let sequence = payload?["device_seq"] as? NSNumber else {
            throw HealthSyncError.code("invalid_payload")
        }
        let upload = Upload(id: id, file: file, sequence: sequence, grant: payload?["grant_id"] as? String)
        uploads.append(upload)
        if holdUploads { await withCheckedContinuation { uploadContinuation = $0 } }
        if autoAcknowledge {
            await acknowledge(upload)
        }
    }
    func invalidate() {}
    var holdCancellation = false
    private var cancellationContinuation: CheckedContinuation<Void, Never>?
    @MainActor
    func releaseCancellation() {
        holdCancellation = false
        let continuation = cancellationContinuation
        cancellationContinuation = nil
        continuation?.resume()
    }
    func cancelAll() async {
        cancellations += 1
        if holdCancellation { await withCheckedContinuation { cancellationContinuation = $0 } }
    }
    @MainActor
    func acknowledge(_ upload: Upload) async {
        // Like the instance, the ACK echoes the upload's grant incarnation.
        var ack: [String: Any] = ["accepted_seq": upload.sequence]
        if let grant = payload(upload)["grant_id"] { ack["grant_id"] = grant }
        await onComplete?(upload.id, .success(ack))
    }
    @MainActor
    func acknowledgeHistory(_ upload: Upload, from: String, complete: Bool) async {
        var ack: [String: Any] = ["accepted_seq": upload.sequence, "received_at": "2026-11-29T00:00:00Z",
                                  "history": ["from": from, "complete": complete]]
        if let grant = payload(upload)["grant_id"] { ack["grant_id"] = grant }
        await onComplete?(upload.id, .success(ack))
    }
    @MainActor
    func fail(_ upload: Upload, _ error: Error) async {
        await onComplete?(upload.id, .failure(error))
    }
    func payload(_ upload: Upload) -> [String: Any] {
        (try? JSONSerialization.jsonObject(with: Data(contentsOf: upload.file)) as? [String: Any]) ?? [:]
    }
}

@MainActor
final class HealthFakeClient: HealthDeviceRequesting {
    struct Call {
        let method: String
        let path: String
        let body: [String: Any]?
        let credential: String?
        var origin = ""
    }
    private(set) var calls: [Call] = []
    /// The instance's `health_history` manifest offer; nil is a released instance.
    var historyOffer: [String: Any]?
    var uploadCalls: [Call] { calls.filter { $0.path.hasSuffix("/health/days") } }
    var holdUploads = false
    private var uploadContinuation: CheckedContinuation<Void, Never>?
    func releaseUpload() {
        holdUploads = false
        let continuation = uploadContinuation
        uploadContinuation = nil
        continuation?.resume()
    }
    var pairedDeviceID = "device-1"
    var holdResults = false
    var resultErrors: [Error] = []
    private var serverConfirmedMetrics: [String]?
    private var expansionCode = "heart-code"
    private var expansionConsumed = false
    private var heldManifestResponse: [String: Any] = [:]

    func enableHeartInstance(confirmed: [String] = HealthQueryWindow.legacyMetrics,
                             pairingCode: String = "heart-code") {
        serverConfirmedMetrics = confirmed
        expansionCode = pairingCode
        expansionConsumed = Set(HealthQueryWindow.heartMetrics).isSubset(of: Set(confirmed))
    }

    /// Implements the instance consent boundary instead of manufacturing a
    /// successful expansion regardless of what the coordinator actually sent.
    private func acceptManifest(_ body: [String: Any]?) throws -> [String: Any] {
        guard let confirmed = serverConfirmedMetrics else { return [:] } // Released four-type fixture.
        guard let names = body?["metrics"] as? [String] else {
            throw HealthSyncError.http(422, "invalid_payload", nil)
        }
        if body?["request_id"] != nil || body?["pairing_code"] != nil {
            guard let requestID = body?["request_id"] as? String, !requestID.isEmpty,
                  let code = body?["pairing_code"] as? String, !code.isEmpty else {
                throw HealthSyncError.http(422, "invalid_payload", nil)
            }
            guard requestID == "heart-request" else {
                throw HealthSyncError.http(404, "request_not_found", nil)
            }
            if !expansionConsumed {
                guard code == expansionCode else {
                    throw HealthSyncError.http(410, "request_terminal", nil)
                }
                guard Set(names) == Set(confirmed).union(HealthQueryWindow.heartMetrics) else {
                    throw HealthSyncError.http(422, "unsupported_metric", nil)
                }
                serverConfirmedMetrics = HealthQueryWindow.metrics.filter { names.contains($0) }
                expansionConsumed = true
            }
        }
        guard Set(names).isSubset(of: Set(serverConfirmedMetrics!)) else {
            throw HealthSyncError.http(422, "unsupported_metric", nil)
        }
        return ["supported_metrics": HealthQueryWindow.metrics,
                "confirmed_metrics": serverConfirmedMetrics!]
    }
    var pairErrors: [Error] = []
    var manifestErrors: [Error] = []
    var claimErrors: [Error] = []
    var resultContinuation: CheckedContinuation<[String: Any], Error>?
    var claims: [[[String: Any]]] = [[[
        "id": "request-1", "operation": "health.connect", "claim_token": "claim-1",
        "metrics": ["steps"], "requires_user": true,
    ]]]
    var holdPair = false
    var holdManifest = false
    var manifestContinuation: CheckedContinuation<[String: Any], Error>?
    var manifestError: Error?
    private(set) var pairContinuation: CheckedContinuation<[String: Any], Error>?
    var pendingClaims: [CheckedContinuation<[String: Any], Error>] = []
    var results: [[String: Any]] {
        calls.filter { $0.path.hasSuffix("/result") }.compactMap(\.body)
    }
    func request(origin: String, credential: String?, method: String,
                 path: String, body: [String: Any]?) async throws -> [String: Any] {
        calls.append(Call(method: method, path: path, body: body, credential: credential, origin: origin))
        if path.hasSuffix("/result"), !resultErrors.isEmpty { throw resultErrors.removeFirst() }
        if path.hasSuffix("/result"), holdResults {
            return try await withCheckedThrowingContinuation { resultContinuation = $0 }
        }
        if path.hasSuffix("/manifest") {
            if !manifestErrors.isEmpty { throw manifestErrors.removeFirst() }
            if let manifestError { throw manifestError }
            var response = try acceptManifest(body)
            if let historyOffer { response["health_history"] = historyOffer }
            if holdManifest {
                heldManifestResponse = response
                // Like URLSession, a held request ends when its task is cancelled.
                return try await withTaskCancellationHandler {
                    try await withCheckedThrowingContinuation { manifestContinuation = $0 }
                } onCancel: {
                    Task { @MainActor [weak self] in self?.cancelHeldManifest() }
                }
            }
            return response
        }
        if path.hasSuffix("/pair") {
            if !pairErrors.isEmpty { throw pairErrors.removeFirst() }
            if holdPair {
                return try await withCheckedThrowingContinuation { pairContinuation = $0 }
            }
            return pairResponse
        }
        if path.hasSuffix("/binding-ticket") {
            if holdTicket {
                return try await withTaskCancellationHandler {
                    try await withCheckedThrowingContinuation { ticketContinuation = $0 }
                } onCancel: {
                    Task { @MainActor [weak self] in self?.cancelHeldTicket() }
                }
            }
            if !ticketAnswers.isEmpty { return try ticketAnswers.removeFirst().get() }
            return Self.issuedTicket()
        }
        if path.hasSuffix("/health/days") {
            if holdUploads { await withCheckedContinuation { uploadContinuation = $0 } }
            var ack: [String: Any] = ["accepted_seq": body?["device_seq"] ?? 0, "received_at": "2026-11-29T00:00:00Z"]
            if let grant = body?["grant_id"] { ack["grant_id"] = grant }
            return ack
        }
        if path.hasSuffix("/requests/claim") {
            if !claimErrors.isEmpty { throw claimErrors.removeFirst() }
            if !claims.isEmpty { return ["requests": claims.removeFirst()] }
            return try await withCheckedThrowingContinuation { pendingClaims.append($0) }
        }
        return [:]
    }
    /// Synthetic: 43 base64url characters. It lasts an hour here, so tests
    /// that move the coordinator's clock past 30-second waits still find it
    /// unexpired.
    static let ticket = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA-"
    static func issuedTicket(expires: Date = Date().addingTimeInterval(3600)) -> [String: Any] {
        ["health_binding_ticket": ticket, "expires_at": ISO8601DateFormatter().string(from: expires)]
    }
    var ticketAnswers: [Result<[String: Any], Error>] = []
    var holdTicket = false
    private(set) var ticketContinuation: CheckedContinuation<[String: Any], Error>?
    var ticketCalls: [Call] { calls.filter { $0.path.hasSuffix("/binding-ticket") } }
    func releaseTicket() {
        let continuation = ticketContinuation
        ticketContinuation = nil
        continuation?.resume(returning: Self.issuedTicket())
    }
    func cancelHeldTicket() {
        let continuation = ticketContinuation
        ticketContinuation = nil
        continuation?.resume(throwing: CancellationError())
    }
    func releasePair(deviceID: String? = nil, credential: String? = nil) {
        let continuation = pairContinuation
        pairContinuation = nil
        var response = pairResponse
        if let deviceID { response["device_id"] = deviceID }
        if let credential { response["credential"] = credential }
        continuation?.resume(returning: response)
    }
    func releaseManifest(response: [String: Any]? = nil) {
        let continuation = manifestContinuation
        manifestContinuation = nil
        continuation?.resume(returning: response ?? heldManifestResponse)
    }
    func cancelHeldManifest() {
        let continuation = manifestContinuation
        manifestContinuation = nil
        continuation?.resume(throwing: CancellationError())
    }
    func releasePending() {
        releaseTicket()
        releaseResult()
        releasePair()
        releaseManifest()
        let continuations = pendingClaims
        pendingClaims = []
        for continuation in continuations { continuation.resume(returning: ["requests": []]) }
    }
    func releaseResult() {
        holdResults = false
        let continuation = resultContinuation
        resultContinuation = nil
        continuation?.resume(returning: [:])
    }
    private var pairResponse: [String: Any] {
        ["device_id": pairedDeviceID, "credential": "memory-only", "instance": ["id": "instance-1"]]
    }
}

@MainActor
final class HealthCoordinatorFixture {
    let directory: URL
    let credentials = HealthMemoryCredentials()
    let reader = HealthFakeReader()
    let client = HealthFakeClient()
    let uploader = HealthFakeUploader()
    let coordinator: HealthSyncCoordinator
    let origin: WebOrigin
    init(directory: URL, savedIdentity: Bool, origin originText: String = "https://health-fixture.invalid",
         connectionTimeout: Duration = .seconds(90), history: Bool = false,
         now: @escaping () -> Date = Date.init,
         consentRetry: HealthConsentRetry = HealthConsentRetry(maxAttempts: 1)) {
        self.directory = directory
        self.origin = WebOrigin.parseConfigured(originText)!
        if savedIdentity {
            credentials.identity = HealthDeviceIdentity(
                installationID: "installation-1", accountID: "account-1", instanceID: "instance-1",
                instanceName: "Fixture", origin: origin.serialized, deviceID: "device-1", credential: "memory-only", websiteDataStoreID: UUID(uuidString: "10000000-0000-0000-0000-000000000002")
            )
        }
        coordinator = HealthSyncCoordinator(
            credentials: credentials, reader: reader, client: client, uploader: uploader, directory: directory,
            connectionTimeout: connectionTimeout, consentRetry: consentRetry, historyEnabled: history,
            now: now
        )
        let target = HealthConnectionTarget(
            accountID: "account-1", instanceID: "instance-1", name: "Fixture", origin: origin.serialized
        )
        coordinator.targetProvider = { target }
        coordinator.websiteDataStoreIDProvider = { UUID(uuidString: "10000000-0000-0000-0000-000000000002") }
        if savedIdentity {
            let store = try! HealthDeviceStore(directory: directory)
            try! store.update { $0.committedDeviceID = "device-1" }
        }
    }
    func connect() -> Task<String, Never> {
        Task { await coordinator.connect(requestID: "request-1", pairingCode: "one-use", origin: origin) }
    }
}
