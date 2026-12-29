import UIKit
import UIKit.UIGestureRecognizerSubclass
import WebKit
import XCTest
@testable import Avibe

@MainActor
final class SelectionEndGuardTests: XCTestCase {
    func testUserScriptTargetsIsolatedMainFrameWorldWithExactOrigin() throws {
        let origin = try XCTUnwrap(WebOrigin(scheme: "https", host: "app.example.test", port: nil))
        let script = try XCTUnwrap(SelectionEndGuard.userScript(instanceOrigin: origin))

        XCTAssertEqual(script.injectionTime, .atDocumentStart)
        XCTAssertTrue(script.isForMainFrameOnly)
        XCTAssertTrue(script.source.contains("const __AVIBE_INSTANCE_ORIGIN = \"https://app.example.test\";"))
        XCTAssertTrue(script.source.contains("isProtectedPunctuationBoundary"))
        XCTAssertNotEqual(SelectionEndGuard.contentWorld.name, WKContentWorld.page.name)
        XCTAssertEqual(SelectionEndGuard.contentWorld.name, "avibe.selectionEnd")

        let config = NativeBridgeConfiguration.make(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            setOuterScrollLocked: { _, _ in true },
            onSelectionFollow: { _, _, _ in }
        )
        let matchingScripts = config.userContentController.userScripts.filter {
            $0.source.contains("__AVIBE_INSTANCE_ORIGIN")
        }
        XCTAssertEqual(matchingScripts.count, 1)
        XCTAssertTrue(matchingScripts[0].isForMainFrameOnly)
    }

    func testFollowOriginAndSequenceValidation() throws {
        let origin = try XCTUnwrap(WebOrigin(scheme: "https", host: "app.example.test", port: nil))
        XCTAssertTrue(SelectionEndGuard.allowsFollowOrigin(isMainFrame: true, scheme: "https", host: "app.example.test", port: 0, instanceOrigin: origin))
        XCTAssertTrue(SelectionEndGuard.allowsFollowOrigin(isMainFrame: true, scheme: "https", host: "app.example.test", port: 443, instanceOrigin: origin))
        XCTAssertFalse(SelectionEndGuard.allowsFollowOrigin(isMainFrame: false, scheme: "https", host: "app.example.test", port: 0, instanceOrigin: origin))
        XCTAssertFalse(SelectionEndGuard.allowsFollowOrigin(isMainFrame: true, scheme: "http", host: "app.example.test", port: 0, instanceOrigin: origin))
        XCTAssertFalse(SelectionEndGuard.allowsFollowOrigin(isMainFrame: true, scheme: "https", host: "evil.example.test", port: 0, instanceOrigin: origin))

        XCTAssertEqual(SelectionEndGuard.parseFollowRequest(["seq": 1]), .init(seq: 1, mode: .coarse))
        XCTAssertEqual(SelectionEndGuard.parseFollowRequest(["seq": 42]), .init(seq: 42, mode: .coarse))
        XCTAssertEqual(SelectionEndGuard.parseFollowRequest(["seq": 2, "mode": "coarse"]), .init(seq: 2, mode: .coarse))
        XCTAssertEqual(SelectionEndGuard.parseFollowRequest(["seq": 3, "mode": "handle"]), .init(seq: 3, mode: .handle))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": 3, "mode": "other"]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": 3, "mode": 1]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": 0]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": -3]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": true]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": 1.5]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest(["seq": "1"]))
        XCTAssertNil(SelectionEndGuard.parseFollowRequest([:]))
    }

    func testTouchForwarderIsSilentWithoutFollow() {
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            isHoldFollowingPress: { false },
            evaluate: { _, js, done in calls.append(js); done() }
        )
        let webView = WKWebView(frame: .zero)

        // Taps, scrolls, typing, and Press-to-Talk never send "follow" -> zero JS calls.
        forwarder.handle(.began, at: CGPoint(x: 100, y: 300), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 100, y: 260), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 100, y: 120), in: webView)
        forwarder.handle(.ended, at: CGPoint(x: 100, y: 120), in: webView)
        forwarder.handle(.began, at: CGPoint(x: 50, y: 500), in: webView)
        forwarder.handle(.cancelled, at: .zero, in: webView)

        XCTAssertTrue(calls.isEmpty)
    }

    func testTouchForwarderCoalescesMovesAndSendsEndImmediatelyWhileMoveIsInFlight() {
        var now: TimeInterval = 100.0
        var calls: [String] = []
        var pendingCompletions: [@MainActor () -> Void] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            now: { now },
            isHoldFollowingPress: { false },
            evaluate: { _, js, done in
                calls.append(js)
                pendingCompletions.append(done)
            }
        )
        let webView = WKWebView(frame: .zero)

        forwarder.handle(.began, at: CGPoint(x: 30, y: 200), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 32, y: 200), in: webView)
        XCTAssertTrue(calls.isEmpty)

        // Long press has lasted >= 150 ms: "follow" starts with seq 7.
        now += 0.400
        forwarder.follow(seq: 7, in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("(7, \"start\", 32.0, 200.0, 30.0, 200.0)"))

        // While "start" is in flight, three moves arrive: only newest is kept behind it.
        forwarder.handle(.moved, at: CGPoint(x: 50, y: 200), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 70, y: 200), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 90, y: 200), in: webView)
        XCTAssertEqual(calls.count, 1)

        pendingCompletions.removeFirst()()
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[1].contains("(7, \"move\", 90.0, 200.0)"))

        // Finger lifts WHILE move is still in flight -> "ended" MUST go AT ONCE (never queued behind move).
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        XCTAssertEqual(calls.count, 3)
        XCTAssertTrue(calls[2].contains("(7, \"ended\", 98.0, 200.0)"))

        // Completing earlier in-flight move & ended callbacks sends nothing more.
        while !pendingCompletions.isEmpty {
            pendingCompletions.removeFirst()()
        }
        XCTAssertEqual(calls.count, 3)

        // Next touch is silent again until another "follow".
        forwarder.handle(.began, at: CGPoint(x: 40, y: 300), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 60, y: 300), in: webView)
        XCTAssertEqual(calls.count, 3)
    }

    func testTouchForwarderRefusesYoungTouchAndPressToTalkAndIgnoresDuplicateFollow() {
        var now: TimeInterval = 100.0
        var holdFollowing = false
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            minTouchAgeSeconds: 0.150,
            now: { now },
            isHoldFollowingPress: { holdFollowing },
            evaluate: { _, js, done in calls.append(js); done() }
        )
        let webView = WKWebView(frame: .zero)

        // Present touch is younger than 150 ms -> refused ("cancelled" with seq), does not attach follow.
        forwarder.handle(.began, at: CGPoint(x: 30, y: 200), in: webView)
        now += 0.080
        forwarder.follow(seq: 3, in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("(3, \"cancelled\", 0, 0)"))
        forwarder.handle(.moved, at: CGPoint(x: 40, y: 200), in: webView)
        XCTAssertEqual(calls.count, 1)

        // Present touch is >= 150 ms, but NativeHoldCapture is following a press -> refused ("cancelled").
        now += 0.200
        holdFollowing = true
        forwarder.follow(seq: 4, in: webView)
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[1].contains("(4, \"cancelled\", 0, 0)"))
        forwarder.handle(.moved, at: CGPoint(x: 50, y: 200), in: webView)
        XCTAssertEqual(calls.count, 2)

        // Once hold is not active, first valid follow attaches; duplicate/older seq does nothing,
        // while a newer seq replaces it cleanly.
        holdFollowing = false
        forwarder.follow(seq: 5, in: webView)
        XCTAssertEqual(calls.count, 3)
        XCTAssertTrue(calls[2].contains("(5, \"start\", 50.0, 200.0, 30.0, 200.0)"))
        forwarder.follow(seq: 5, in: webView)
        forwarder.follow(seq: 4, in: webView)
        XCTAssertEqual(calls.count, 3)
        forwarder.follow(seq: 6, in: webView)
        XCTAssertEqual(calls.count, 4)
        XCTAssertTrue(calls[3].contains("(6, \"start\", 50.0, 200.0, 30.0, 200.0)"))
    }

    func testTouchForwarderFollowAfterLiftWithin150msAfterExpiryAndReset() {
        var now: TimeInterval = 100.0
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            postLiftGraceSeconds: 0.150,
            now: { now },
            isHoldFollowingPress: { false },
            evaluate: { _, js, done in calls.append(js); done() }
        )
        let webView = WKWebView(frame: .zero)

        // Lifted 80 ms before "follow" arrives -> sends lift + down immediately, once.
        forwarder.handle(.began, at: CGPoint(x: 40, y: 200), in: webView)
        now += 0.5
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        now += 0.080
        forwarder.follow(seq: 9, in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("(9, \"ended\", 98.0, 200.0, 40.0, 200.0)"))
        // Second "follow" after grace consumed -> "cancelled".
        forwarder.follow(seq: 9, in: webView)
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[1].contains("(9, \"cancelled\", 0, 0)"))

        // > 150 ms after lift -> sends "cancelled".
        calls.removeAll()
        forwarder.handle(.began, at: CGPoint(x: 40, y: 200), in: webView)
        now += 0.5
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        now += 0.200
        forwarder.follow(seq: 10, in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("(10, \"cancelled\", 0, 0)"))

        // reset(for:) clears active follow and post-lift grace (navigation / process termination / teardown).
        calls.removeAll()
        forwarder.handle(.began, at: CGPoint(x: 40, y: 200), in: webView)
        now += 0.5
        forwarder.follow(seq: 11, in: webView)
        XCTAssertEqual(calls.count, 1)
        forwarder.reset(for: webView)
        forwarder.handle(.moved, at: CGPoint(x: 80, y: 200), in: webView)
        forwarder.handle(.ended, at: CGPoint(x: 80, y: 200), in: webView)
        XCTAssertEqual(calls.count, 1)

        // Reset also clears pending post-lift grace so a new page cannot receive the old page's lift.
        forwarder.handle(.began, at: CGPoint(x: 40, y: 200), in: webView)
        now += 0.5
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        forwarder.reset(for: webView)
        forwarder.follow(seq: 12, in: webView)
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[1].contains("(12, \"cancelled\", 0, 0)"))
    }

    func testObserverPreservesMasterPressToTalkOnSimultaneousTwoFingersAndOrder() {
        let webView = WKWebView(frame: CGRect(x: 0, y: 0, width: 390, height: 844))
        let makeCapture: () -> NativeHoldCapture = {
            let capture = NativeHoldCapture(
                audio: StubSelectionHoldAudio(),
                afterQueued: { $0() },
                isInBackground: { false },
                after: { _, _ in {} },
                onceTouchesAreHeard: { _ in {} }
            )
            capture.watch(webView)
            capture.setSurfaces(
                [
                    NativeHoldCapture.Surface(
                        id: "composer",
                        rect: CGRect(x: 0, y: 0, width: 390, height: 844),
                        startsAtRecognition: true,
                        preparesAtStart: true
                    ),
                ],
                for: webView
            )
            return capture
        }

        // 1) Simultaneous 2-finger touch-down: NativeHoldCapture STILL starts (exact master behavior),
        //    while ONLY our selection callback stands down with .cancelled!
        do {
            let capture = makeCapture()
            var phases: [NativeHoldTouchObserver.TouchPhase] = []
            var captureActiveWhenCallbackRan = false
            let observer = NativeHoldTouchObserver(capture: capture) { _, phase, _ in
                captureActiveWhenCallbackRan = capture.followsPress
                phases.append(phase)
            }
            webView.addGestureRecognizer(observer)
            defer { webView.removeGestureRecognizer(observer) }

            let t1 = StubUITouch(point: CGPoint(x: 50, y: 100), phase: .began)
            let t2 = StubUITouch(point: CGPoint(x: 200, y: 300), phase: .began)
            observer.touchesBegan([t1, t2], with: UIEvent())
            XCTAssertTrue(capture.followsPress, "Simultaneous 2-finger down must still enter NativeHoldCapture like master")
            XCTAssertTrue(captureActiveWhenCallbackRan, "NativeHoldCapture must run BEFORE onTouch")
            XCTAssertEqual(phases, [.cancelled], "Only selection observer stands down on multi-touch")

            t1.stubPhase = .ended
            t2.stubPhase = .ended
            observer.touchesEnded([t1, t2], with: UIEvent())
            XCTAssertFalse(capture.followsPress)
        }

        // 2) Single-touch capture-first order on both began and ended + second-finger cancel.
        do {
            let capture = makeCapture()
            var order: [String] = []
            var phases: [NativeHoldTouchObserver.TouchPhase] = []
            let observer = NativeHoldTouchObserver(capture: capture) { _, phase, _ in
                if phase == .began {
                    order.append(capture.followsPress ? "capture-first" : "observer-first")
                } else if phase == .ended {
                    order.append(!capture.followsPress ? "capture-ended-first" : "observer-ended-first")
                }
                phases.append(phase)
            }
            webView.addGestureRecognizer(observer)
            defer { webView.removeGestureRecognizer(observer) }

            let t1 = StubUITouch(point: CGPoint(x: 50, y: 100), phase: .began)
            observer.touchesBegan([t1], with: UIEvent())
            XCTAssertEqual(order, ["capture-first"])
            XCTAssertEqual(phases, [.began])

            // Second finger arrives while tracked != nil -> capture stays on t1, selection receives .cancelled.
            let t2 = StubUITouch(point: CGPoint(x: 200, y: 300), phase: .began)
            observer.touchesBegan([t2], with: UIEvent())
            XCTAssertTrue(capture.followsPress)
            XCTAssertEqual(phases, [.began, .cancelled])

            t1.stubPhase = .ended
            observer.touchesEnded([t1], with: UIEvent())
            XCTAssertEqual(order, ["capture-first", "capture-ended-first"])
            XCTAssertEqual(phases, [.began, .cancelled, .ended])

            // Passive flags stay unchanged.
            let other = UIPanGestureRecognizer()
            XCTAssertFalse(observer.cancelsTouchesInView)
            XCTAssertFalse(observer.delaysTouchesBegan)
            XCTAssertFalse(observer.delaysTouchesEnded)
            XCTAssertFalse(observer.canPrevent(other))
            XCTAssertFalse(observer.canBePrevented(by: other))
            XCTAssertTrue(observer.gestureRecognizer(observer, shouldRecognizeSimultaneouslyWith: other))
        }

        // 3) UIKit reset() while touch is still down (.moved): capture keeps hold, selection gets .cancelled.
        do {
            let capture = makeCapture()
            var phases: [NativeHoldTouchObserver.TouchPhase] = []
            let observer = NativeHoldTouchObserver(capture: capture) { _, phase, _ in
                phases.append(phase)
            }
            webView.addGestureRecognizer(observer)
            defer { webView.removeGestureRecognizer(observer) }

            let t = StubUITouch(point: CGPoint(x: 50, y: 100), phase: .began)
            observer.touchesBegan([t], with: UIEvent())
            t.stubPhase = .moved
            observer.reset()
            XCTAssertTrue(capture.followsPress)
            XCTAssertEqual(phases, [.began, .cancelled])
        }
    }

    func testUnregisteringPopupChildKeepsMainFollowHandlerAlive() throws {
        let origin = try XCTUnwrap(WebOrigin(scheme: "https", host: "app.example.test", port: nil))
        var now: TimeInterval = 100.0
        var calls: [String] = []
        let received = expectation(description: "main page follow reaches forwarder after popup child unregister")
        let forwarder = SelectionEndGuard.TouchForwarder(
            now: { now },
            isHoldFollowingPress: { false },
            evaluate: { _, js, done in
                calls.append(js)
                done()
                if js.contains("(7, \"start\"") {
                    received.fulfill()
                }
            }
        )
        let factory = WebViewFactory(
            instanceOrigin: origin,
            websiteDataStore: .nonPersistent(),
            selectionTouchForwarder: forwarder
        )
        let delegate = StubPopupWebViewDelegate()
        let mainWebView = factory.makeWebView(delegate: delegate)
        defer { factory.unregister(mainWebView) }
        let childWebView = factory.makeWebView(configuration: mainWebView.configuration, delegate: delegate)

        // Closing a popup child calls unregister(childWebView) while sharing userContentController.
        factory.unregister(childWebView)

        let loaded = expectation(description: "main page finished loading")
        delegate.onFinish = { loaded.fulfill() }
        mainWebView.loadHTMLString("<!doctype html><body><p>ok</p></body>", baseURL: origin.url)
        wait(for: [loaded], timeout: 10.0)

        forwarder.handle(.began, at: CGPoint(x: 30, y: 200), in: mainWebView)
        now += 0.300
        mainWebView.evaluateJavaScript(
            "window.webkit.messageHandlers.avibeSelectionFollow.postMessage({ seq: 7 });",
            in: nil,
            in: SelectionEndGuard.contentWorld,
            completionHandler: nil
        )
        wait(for: [received], timeout: 10.0)
        XCTAssertTrue(calls.contains { $0.contains("(7, \"start\", 30.0, 200.0, 30.0, 200.0)") })
    }

    func testTouchForwarderHandleModeSendsNoMovesAndOnlyRealEnded() {
        var now: TimeInterval = 100.0
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            minTouchAgeSeconds: 0.150,
            postLiftGraceSeconds: 0.150,
            now: { now },
            isHoldFollowingPress: { false },
            evaluate: { _, js, done in calls.append(js); done() }
        )
        let webView = WKWebView(frame: .zero)

        // Handle drag starts immediately (< 150 ms) -> accepted, sends NO start and NO moves, ONLY ended.
        forwarder.handle(.began, at: CGPoint(x: 90, y: 220), in: webView)
        now += 0.030
        forwarder.follow(seq: 11, mode: .handle, in: webView)
        XCTAssertTrue(calls.isEmpty, "handle mode must send no start call")

        forwarder.handle(.moved, at: CGPoint(x: 110, y: 220), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 130, y: 220), in: webView)
        XCTAssertTrue(calls.isEmpty, "handle mode must send zero move calls")

        forwarder.handle(.ended, at: CGPoint(x: 135, y: 220), in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("(11, \"ended\", 135.0, 220.0)"))

        // Cancelled handle drag sends cancelled (never ended).
        forwarder.handle(.began, at: CGPoint(x: 90, y: 220), in: webView)
        now += 0.020
        forwarder.follow(seq: 12, mode: .handle, in: webView)
        forwarder.handle(.cancelled, at: .zero, in: webView)
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[1].contains("(12, \"cancelled\", 0, 0)"))

        // Reset during active handle drag sends nothing.
        forwarder.handle(.began, at: CGPoint(x: 90, y: 220), in: webView)
        now += 0.020
        forwarder.follow(seq: 13, mode: .handle, in: webView)
        forwarder.reset(for: webView)
        forwarder.handle(.ended, at: CGPoint(x: 140, y: 220), in: webView)
        XCTAssertEqual(calls.count, 2)

        // Late stale handle follow on a new touch is replaced when the touch's newer coarse follow arrives.
        forwarder.handle(.began, at: CGPoint(x: 40, y: 220), in: webView)
        now += 0.020
        forwarder.follow(seq: 14, mode: .handle, in: webView)
        XCTAssertEqual(calls.count, 2)
        now += 0.250
        forwarder.follow(seq: 15, mode: .coarse, in: webView)
        XCTAssertEqual(calls.count, 3)
        XCTAssertTrue(calls[2].contains("(15, \"start\", 40.0, 220.0, 40.0, 220.0)"))
        forwarder.handle(.moved, at: CGPoint(x: 80, y: 220), in: webView)
        XCTAssertEqual(calls.count, 4)
        XCTAssertTrue(calls[3].contains("(15, \"move\", 80.0, 220.0)"))
    }
}

@MainActor
private final class StubPopupWebViewDelegate: NSObject, WKNavigationDelegate, WKUIDelegate {
    var onFinish: (() -> Void)?

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        onFinish?()
        onFinish = nil
    }
}

private final class StubUITouch: UITouch {
    var stubPoint: CGPoint
    var stubPhase: UITouch.Phase
    var stubTimestamp: TimeInterval = ProcessInfo.processInfo.systemUptime

    init(point: CGPoint, phase: UITouch.Phase) {
        self.stubPoint = point
        self.stubPhase = phase
        super.init()
    }

    override var phase: UITouch.Phase { stubPhase }
    override var timestamp: TimeInterval { stubTimestamp }
    override func location(in view: UIView?) -> CGPoint { stubPoint }
}

@MainActor
private final class StubSelectionHoldAudio: NativeHoldCaptureAudio {
    var permissionGranted: Bool { true }
    var otherAudioPlaying: Bool { false }
    var route: String { "Speaker" }
    var routeIsBluetooth: Bool { false }
    func ensureHapticsAllowed() -> NativeHoldHapticAllowance { .allowed }
    func arm(
        allowBluetooth: Bool,
        completion: @escaping @MainActor (Result<NativeHoldCapture.ArmTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        completion(.success(.init(categoryMs: 0, activateMs: 0, prepareMs: 0)))
    }
    func begin(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void,
        completion: @escaping @MainActor (Result<NativeHoldCapture.BeginTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        completion(.success(.init(armed: .init(categoryMs: 0, activateMs: 0, prepareMs: 0), startMs: 0, inputPort: .builtIn)))
    }
    func restartAfterInterruption(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void,
        completion: @escaping @MainActor (Result<NativeHoldCapture.BeginTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        completion(.success(.init(armed: .init(categoryMs: 0, activateMs: 0, prepareMs: 0), startMs: 0, inputPort: .builtIn)))
    }
    func disarm() {}
    func taken() {}
    func settle() {}
    func prepare() {}
    func start(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void
    ) throws -> NativeHoldCapture.Timings {
        .init(activateMs: 0, engineMs: 0, categoryMs: 0, haptics: .allowed, inputPort: .builtIn)
    }
    func stop(stopped: @escaping @MainActor () -> Void) { stopped() }
}
