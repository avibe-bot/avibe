import WebKit
import XCTest
@testable import Avibe

/// `network: 1` tells the instance page whether the phone's current path is
/// expensive (mobile data / hotspot) or constrained (Low Data Mode), without
/// exposing the network kind, name, or address (`docs/plans/ios-app.md` §4).
final class NetworkStatusTests: XCTestCase {
    private let instance = WebOrigin.parseConfigured("https://alice-app.avibe.bot")!
    private let foreign = WebOrigin.parseConfigured("https://other.example")!

    func testCapabilityAndPayloadExposeOnlySequenceExpensiveAndConstrained() throws {
        XCTAssertEqual(NativeShellMetadata.capabilities["network"], 1)
        XCTAssertEqual(
            try NativeBridgeRequest.parse(["method": "network.status"]).get().method,
            .networkStatus
        )
        let status = NetworkStatus(sequence: 3, expensive: true, constrained: false)
        XCTAssertEqual(Set(status.jsonObject.keys), ["sequence", "expensive", "constrained"])
        XCTAssertEqual(status.jsonObject["sequence"] as? Int, 3)
        XCTAssertEqual(status.jsonObject["expensive"] as? Bool, true)
        XCTAssertEqual(status.jsonObject["constrained"] as? Bool, false)
    }

    @MainActor
    func testStatusWaitsForFirstPathWithinBudgetAndAnswersImmediatelyAfter() async {
        let monitor = FakeNetworkPathMonitor()
        let timeout = ManualTimeoutGate()
        let coordinator = NetworkStatusCoordinator(
            monitor: monitor,
            initialPathTimeout: .seconds(2),
            waitForTimeout: timeout.wait
        )
        var emitted: [NetworkStatus] = []
        coordinator.onChange = { emitted.append($0) }

        coordinator.start()
        XCTAssertEqual(monitor.startCount, 1)
        XCTAssertEqual(monitor.stopCount, 0)

        let pending = Task { await coordinator.status() }
        await timeout.waitUntilRegistered(count: 1)
        XCTAssertEqual(timeout.requestedDurations, [.seconds(2)])

        monitor.send(isExpensive: false, isConstrained: false)
        let first = await pending.value
        XCTAssertEqual(first, NetworkStatus(sequence: 1, expensive: false, constrained: false))
        // Baseline arrival does not emit a redundant `network.changed` event.
        XCTAssertEqual(emitted, [])

        // Subsequent reads return immediately without waiting for timeout.
        let second = await coordinator.status()
        XCTAssertEqual(second, first)
        XCTAssertEqual(timeout.requestedDurations.count, 1)
    }

    @MainActor
    func testInitialTimeoutAnswersExpensiveTrueAndRealPathLaterEmitsChange() async {
        let monitor = FakeNetworkPathMonitor()
        let timeout = ManualTimeoutGate()
        let coordinator = NetworkStatusCoordinator(
            monitor: monitor,
            initialPathTimeout: .seconds(2),
            waitForTimeout: timeout.wait
        )
        var emitted: [NetworkStatus] = []
        coordinator.onChange = { emitted.append($0) }

        coordinator.start()
        let pending = Task { await coordinator.status() }
        await timeout.waitUntilRegistered(count: 1)
        timeout.expireAll()

        let fallback = await pending.value
        XCTAssertEqual(fallback, NetworkStatus(sequence: 1, expensive: true, constrained: false))
        XCTAssertEqual(emitted, [])

        // A second timeout while still waiting keeps the same sequence.
        let secondPending = Task { await coordinator.status() }
        await timeout.waitUntilRegistered(count: 2)
        timeout.expireAll()
        let secondFallback = await secondPending.value
        XCTAssertEqual(secondFallback, fallback)

        // When Wi-Fi eventually reports, `expensive` flips to false -> rising sequence + event.
        monitor.send(isExpensive: false, isConstrained: false)
        XCTAssertEqual(
            emitted,
            [NetworkStatus(sequence: 2, expensive: false, constrained: false)]
        )
        let after = await coordinator.status()
        XCTAssertEqual(after, NetworkStatus(sequence: 2, expensive: false, constrained: false))
    }

    @MainActor
    func testOnlyChangesToExpensiveOrConstrainedAdvanceSequenceAndEmitEvent() async {
        let monitor = FakeNetworkPathMonitor()
        let coordinator = NetworkStatusCoordinator(monitor: monitor)
        var emitted: [NetworkStatus] = []
        coordinator.onChange = { emitted.append($0) }

        coordinator.start()
        monitor.send(isExpensive: false, isConstrained: false)
        // Unchanged path updates (e.g. DNS/interface churn) do nothing.
        monitor.send(isExpensive: false, isConstrained: false)
        XCTAssertEqual(emitted, [])

        monitor.send(isExpensive: true, isConstrained: false)
        monitor.send(isExpensive: true, isConstrained: false)
        monitor.send(isExpensive: true, isConstrained: true)
        monitor.send(isExpensive: false, isConstrained: true)

        XCTAssertEqual(
            emitted,
            [
                NetworkStatus(sequence: 2, expensive: true, constrained: false),
                NetworkStatus(sequence: 3, expensive: true, constrained: true),
                NetworkStatus(sequence: 4, expensive: false, constrained: true),
            ]
        )
        let current = await coordinator.status()
        XCTAssertEqual(current, NetworkStatus(sequence: 4, expensive: false, constrained: true))
    }

    @MainActor
    func testBackgroundStopsMonitorAndForegroundRestartsAndEmitsOnlyOnChange() async {
        let monitor = FakeNetworkPathMonitor()
        let timeout = ManualTimeoutGate()
        let coordinator = NetworkStatusCoordinator(
            monitor: monitor,
            initialPathTimeout: .seconds(2),
            waitForTimeout: timeout.wait
        )
        var emitted: [NetworkStatus] = []
        coordinator.onChange = { emitted.append($0) }

        coordinator.start()
        monitor.send(isExpensive: false, isConstrained: false)
        XCTAssertEqual(monitor.startCount, 1)
        XCTAssertEqual(monitor.stopCount, 0)

        // Enter background: monitor stops and stray callbacks are ignored.
        coordinator.stop()
        XCTAssertFalse(coordinator.isRunning)
        XCTAssertEqual(monitor.stopCount, 1)
        monitor.send(isExpensive: true, isConstrained: true)
        XCTAssertEqual(emitted, [])

        // Return to foreground with unchanged Wi-Fi: restarts anew, no change event.
        coordinator.start()
        XCTAssertTrue(coordinator.isRunning)
        XCTAssertEqual(monitor.startCount, 2)
        monitor.send(isExpensive: false, isConstrained: false)
        XCTAssertEqual(emitted, [])
        let same = await coordinator.status()
        XCTAssertEqual(same, NetworkStatus(sequence: 1, expensive: false, constrained: false))

        // Background -> return on cellular: restarts anew and emits rising sequence.
        coordinator.stop()
        coordinator.start()
        XCTAssertEqual(monitor.stopCount, 2)
        XCTAssertEqual(monitor.startCount, 3)
        monitor.send(isExpensive: true, isConstrained: false)
        XCTAssertEqual(
            emitted,
            [NetworkStatus(sequence: 2, expensive: true, constrained: false)]
        )

        // Background -> return on Wi-Fi, but page asks before fresh path arrives and times out:
        // fallback matches lastReported (true, false), then Wi-Fi arrives and emits sequence 3.
        coordinator.stop()
        coordinator.start()
        let pending = Task { await coordinator.status() }
        await timeout.waitUntilRegistered(count: 1)
        timeout.expireAll()
        let duringReturn = await pending.value
        XCTAssertEqual(duringReturn, NetworkStatus(sequence: 2, expensive: true, constrained: false))

        monitor.send(isExpensive: false, isConstrained: false)
        XCTAssertEqual(
            emitted,
            [
                NetworkStatus(sequence: 2, expensive: true, constrained: false),
                NetworkStatus(sequence: 3, expensive: false, constrained: false),
            ]
        )

        // Background from Wi-Fi (seq 3) -> return -> status() times out before fresh path:
        // fallback differs from Wi-Fi, so sequence rises to 4 AND broadcasts to subscribed
        // documents immediately so existing pages also pause prefetch.
        coordinator.stop()
        coordinator.start()
        let pendingAfterWifi = Task { await coordinator.status() }
        await timeout.waitUntilRegistered(count: 2)
        timeout.expireAll()
        let conservative = await pendingAfterWifi.value
        XCTAssertEqual(conservative, NetworkStatus(sequence: 4, expensive: true, constrained: false))
        XCTAssertEqual(
            emitted.last,
            NetworkStatus(sequence: 4, expensive: true, constrained: false)
        )

        // Fresh Wi-Fi arrives -> differs from pending fallback, so rises to 5 and emits Wi-Fi.
        monitor.send(isExpensive: false, isConstrained: false)
        XCTAssertEqual(
            emitted.last,
            NetworkStatus(sequence: 5, expensive: false, constrained: false)
        )

        // Regression: Wi-Fi (seq 5) -> stop -> start -> status() called while stopped or
        // interrupted by rapid re-background (fallback without broadcast) -> start -> cellular
        // arrives -> MUST still emit `network.changed` because `lastPublishedFlags` stayed Wi-Fi!
        coordinator.stop()
        let whileStopped = await coordinator.status()
        XCTAssertEqual(whileStopped, NetworkStatus(sequence: 6, expensive: true, constrained: false))
        XCTAssertEqual(
            emitted.last,
            NetworkStatus(sequence: 5, expensive: false, constrained: false)
        )
        coordinator.start()
        monitor.send(isExpensive: true, isConstrained: false)
        XCTAssertEqual(
            emitted.last,
            NetworkStatus(sequence: 7, expensive: true, constrained: false)
        )
    }

    @MainActor
    func testPreCancelledTaskReturnsImmediatelyWithoutSpawningTimeout() async {
        let monitor = FakeNetworkPathMonitor()
        let timeout = ManualTimeoutGate()
        let coordinator = NetworkStatusCoordinator(
            monitor: monitor,
            initialPathTimeout: .seconds(2),
            waitForTimeout: timeout.wait
        )
        coordinator.start()

        let task = Task {
            withUnsafeCurrentTask { $0?.cancel() }
            return await coordinator.status()
        }
        let cancelledResult = await task.value
        XCTAssertEqual(cancelledResult, NetworkStatus(sequence: 0, expensive: true, constrained: false))
        XCTAssertEqual(timeout.requestedDurations, [])

        // Real baseline still establishes sequence 1 cleanly.
        monitor.send(isExpensive: false, isConstrained: false)
        let after = await coordinator.status()
        XCTAssertEqual(after, NetworkStatus(sequence: 1, expensive: false, constrained: false))
    }

    @MainActor
    func testBridgeAnswersNetworkStatusDeliversChangedEventAndEnforcesOriginAndMainFrame() async throws {
        let monitor = FakeNetworkPathMonitor()
        let coordinator = NetworkStatusCoordinator(monitor: monitor)
        coordinator.start()
        monitor.send(isExpensive: true, isConstrained: false)

        let webView = WKWebView(
            frame: .zero,
            configuration: NativeBridgeConfiguration.make(
                instanceOrigin: instance,
                metadata: NativeShellMetadata(
                    shellVersion: "1.2.3 (45)",
                    userAgentVersion: "1.2.3"
                ),
                setOuterScrollLocked: { _, _ in false },
                networkStatus: { [weak coordinator] _ in
                    await coordinator?.status()
                }
            )
        )
        let probe = NetworkWebViewLoadProbe()
        webView.navigationDelegate = probe
        try await probe.loadHTML(
            """
            <!doctype html>
            <iframe id="child" srcdoc="<p>subframe</p>"></iframe>
            <script>
              window.__networkEvents = [];
              window.avibeNative.on("network.changed", (detail) => {
                window.__networkEvents.push(detail);
              });
            </script>
            """,
            baseURL: instance.url,
            in: webView
        )

        let firstResult = try await webView.callAsyncJavaScript(
            """
            const status = await window.avibeNative.call("network.status");
            let badParamCode = null;
            try {
              await window.avibeNative.call("network.status", { extra: 1 });
              badParamCode = "ok";
            } catch (error) {
              badParamCode = error.code;
            }
            const subframe = await document.querySelector("#child").contentWindow.webkit
              .messageHandlers.avibeNative.postMessage({ method: "network.status" });
            return JSON.stringify({
              cap: window.avibeNative.capabilities.network,
              status,
              statusKeys: Object.keys(status).sort(),
              badParamCode,
              subframe
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let first = try jsonObject(from: firstResult)
        XCTAssertEqual(first["cap"] as? Int, 1)
        XCTAssertEqual(first["statusKeys"] as? [String], ["constrained", "expensive", "sequence"])
        let status = first["status"] as? [String: Any]
        XCTAssertEqual(status?["sequence"] as? Int, 1)
        XCTAssertEqual(status?["expensive"] as? Bool, true)
        XCTAssertEqual(status?["constrained"] as? Bool, false)
        XCTAssertEqual(first["badParamCode"] as? String, "invalid_argument")
        let subframe = first["subframe"] as? [String: Any]
        XCTAssertEqual(subframe?["ok"] as? Bool, false)
        XCTAssertEqual((subframe?["error"] as? [String: Any])?["code"] as? String, "forbidden")

        // Deliver `avibe:native:network.changed` via the same event script WebViewController uses.
        var latestEvent: NetworkStatus?
        coordinator.onChange = { latestEvent = $0 }
        monitor.send(isExpensive: false, isConstrained: true)
        let changed = try XCTUnwrap(latestEvent)
        XCTAssertEqual(changed, NetworkStatus(sequence: 2, expensive: false, constrained: true))
        let script = try XCTUnwrap(changed.eventScript(for: instance))
        _ = try await webView.evaluateJavaScript(script)

        let eventsResult = try await webView.callAsyncJavaScript(
            "return JSON.stringify(window.__networkEvents);",
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let eventsText = try XCTUnwrap(eventsResult as? String)
        let events = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(eventsText.utf8)) as? [[String: Any]]
        )
        XCTAssertEqual(events.count, 1)
        XCTAssertEqual(Set(events[0].keys), ["sequence", "expensive", "constrained"])
        XCTAssertEqual(events[0]["sequence"] as? Int, 2)
        XCTAssertEqual(events[0]["expensive"] as? Bool, false)
        XCTAssertEqual(events[0]["constrained"] as? Bool, true)

        // A document on another origin never gets the bridge or the event.
        try await probe.loadHTML(
            """
            <!doctype html>
            <script>
              window.__foreignEvents = [];
              window.addEventListener("avibe:native:network.changed", (e) => {
                window.__foreignEvents.push(e.detail);
              });
            </script>
            """,
            baseURL: foreign.url,
            in: webView
        )
        _ = try await webView.evaluateJavaScript(script)
        let foreignResult = try await webView.callAsyncJavaScript(
            """
            const directCall = await window.webkit.messageHandlers.avibeNative
              .postMessage({ method: "network.status" });
            return JSON.stringify({
              hasBridge: typeof window.avibeNative !== "undefined",
              directCall,
              events: window.__foreignEvents
            });
            """,
            arguments: [:],
            in: nil,
            contentWorld: .page
        )
        let foreignObj = try jsonObject(from: foreignResult)
        XCTAssertEqual(foreignObj["hasBridge"] as? Bool, false)
        XCTAssertEqual((foreignObj["events"] as? [Any])?.count, 0)
        let directCall = foreignObj["directCall"] as? [String: Any]
        XCTAssertEqual(directCall?["ok"] as? Bool, false)
        XCTAssertEqual((directCall?["error"] as? [String: Any])?["code"] as? String, "forbidden")
    }

    private func jsonObject(from value: Any?) throws -> [String: Any] {
        let text = try XCTUnwrap(value as? String)
        return try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any]
        )
    }
}

@MainActor
private final class FakeNetworkPathMonitor: NetworkPathMonitoring {
    private(set) var startCount = 0
    private(set) var stopCount = 0
    private var handler: (@MainActor (NetworkPathFlags) -> Void)?

    func start(onUpdate: @escaping @MainActor (NetworkPathFlags) -> Void) {
        startCount += 1
        handler = onUpdate
    }

    func stop() {
        stopCount += 1
        handler = nil
    }

    func send(isExpensive: Bool, isConstrained: Bool) {
        handler?(NetworkPathFlags(isExpensive: isExpensive, isConstrained: isConstrained))
    }
}

@MainActor
private final class ManualTimeoutGate {
    private(set) var requestedDurations: [Duration] = []
    private var continuations: [UUID: CheckedContinuation<Bool, Never>] = [:]
    private var registrationWaiters: [(target: Int, continuation: CheckedContinuation<Void, Never>)] = []

    func wait(_ duration: Duration) async -> Bool {
        requestedDurations.append(duration)
        let count = requestedDurations.count
        let ready = registrationWaiters.filter { count >= $0.target }
        registrationWaiters.removeAll { count >= $0.target }
        for waiter in ready {
            waiter.continuation.resume()
        }
        let id = UUID()
        return await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if Task.isCancelled {
                    continuation.resume(returning: false)
                    return
                }
                continuations[id] = continuation
            }
        } onCancel: {
            Task { @MainActor in
                self.continuations.removeValue(forKey: id)?.resume(returning: false)
            }
        }
    }

    func waitUntilRegistered(count: Int) async {
        if requestedDurations.count >= count {
            return
        }
        await withCheckedContinuation { continuation in
            registrationWaiters.append((count, continuation))
        }
    }

    func expireAll() {
        let pending = continuations
        continuations.removeAll()
        for continuation in pending.values {
            continuation.resume(returning: true)
        }
    }
}

@MainActor
private final class NetworkWebViewLoadProbe: NSObject, WKNavigationDelegate {
    private var finishContinuation: CheckedContinuation<Void, Error>?

    func loadHTML(_ html: String, baseURL: URL, in webView: WKWebView) async throws {
        try await withCheckedThrowingContinuation { continuation in
            finishContinuation = continuation
            webView.loadHTMLString(html, baseURL: baseURL)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        finishContinuation?.resume()
        finishContinuation = nil
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        finishContinuation?.resume(throwing: error)
        finishContinuation = nil
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        finishContinuation?.resume(throwing: error)
        finishContinuation = nil
    }
}
