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
            onSelectionFollow: { _ in }
        )
        let matchingScripts = config.userContentController.userScripts.filter {
            $0.source.contains("__AVIBE_INSTANCE_ORIGIN")
        }
        XCTAssertEqual(matchingScripts.count, 1)
        XCTAssertTrue(matchingScripts[0].isForMainFrameOnly)
    }

    func testTouchForwarderIsSilentWithoutFollow() {
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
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

    func testTouchForwarderCoalescesMovesBehindInFlightCallAndDeliversEnd() {
        var calls: [String] = []
        var pendingCompletions: [@MainActor () -> Void] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            evaluate: { _, js, done in
                calls.append(js)
                pendingCompletions.append(done)
            }
        )
        let webView = WKWebView(frame: .zero)

        forwarder.handle(.began, at: CGPoint(x: 30, y: 200), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 32, y: 200), in: webView)
        XCTAssertTrue(calls.isEmpty)

        // Script requests "follow": immediately sends down + current point.
        forwarder.follow(in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("\"start\", 32.0, 200.0, 30.0, 200.0"))

        // While in flight, three moves arrive: only newest is kept behind it.
        forwarder.handle(.moved, at: CGPoint(x: 50, y: 200), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 70, y: 200), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 90, y: 200), in: webView)
        XCTAssertEqual(calls.count, 1)

        pendingCompletions.removeFirst()()
        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[1].contains("\"move\", 90.0, 200.0"))

        // Finger lifts while move is in flight -> ended queued and sent next, then silent.
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        XCTAssertEqual(calls.count, 2)
        pendingCompletions.removeFirst()()
        XCTAssertEqual(calls.count, 3)
        XCTAssertTrue(calls[2].contains("\"ended\", 98.0, 200.0"))
        pendingCompletions.removeFirst()()

        // Next touch is silent again until another "follow".
        forwarder.handle(.began, at: CGPoint(x: 40, y: 300), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 60, y: 300), in: webView)
        XCTAssertEqual(calls.count, 3)
    }

    func testTouchForwarderFollowAfterLiftWithin150msAndAfterExpiry() {
        var now: TimeInterval = 100.0
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            postLiftGraceSeconds: 0.150,
            now: { now },
            evaluate: { _, js, done in calls.append(js); done() }
        )
        let webView = WKWebView(frame: .zero)

        // Lifted 80 ms before "follow" arrives -> sends lift + down immediately.
        forwarder.handle(.began, at: CGPoint(x: 40, y: 200), in: webView)
        now += 0.5
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        now += 0.080
        forwarder.follow(in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("\"ended\", 98.0, 200.0, 40.0, 200.0"))

        // Second "follow" or > 150 ms after lift -> sends "cancelled".
        calls.removeAll()
        forwarder.handle(.began, at: CGPoint(x: 40, y: 200), in: webView)
        now += 0.5
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 200), in: webView)
        now += 0.200
        forwarder.follow(in: webView)
        XCTAssertEqual(calls.count, 1)
        XCTAssertTrue(calls[0].contains("\"cancelled\""))
    }

    func testObserverCallsNativeHoldCaptureFirstAndCancelsOnResetWithoutEnd() {
        let webView = WKWebView(frame: CGRect(x: 0, y: 0, width: 390, height: 844))
        var order: [String] = []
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

        var phases: [NativeHoldTouchObserver.TouchPhase] = []
        let observer = NativeHoldTouchObserver(capture: capture) { _, phase, _ in
            // By the time onTouch runs, NativeHoldCapture has already processed touchDown/touchEnded!
            if phase == .began {
                order.append(capture.followsPress ? "capture-first" : "observer-first")
            } else if phase == .ended {
                order.append(!capture.followsPress ? "capture-ended-first" : "observer-ended-first")
            }
            phases.append(phase)
        }
        webView.addGestureRecognizer(observer)

        let touch = StubUITouch(point: CGPoint(x: 50, y: 100), phase: .began)
        observer.touchesBegan([touch], with: UIEvent())
        XCTAssertEqual(order, ["capture-first"])
        XCTAssertEqual(phases, [.began])

        // UIKit resets recognizer while touch is still down (phase == .moved -> not lifted):
        // observer must send .cancelled so SelectionEndGuard never stays stuck.
        touch.stubPhase = .moved
        observer.reset()
        XCTAssertEqual(phases, [.began, .cancelled])

        // Normal ended touch: capture finishes BEFORE onTouch(.ended).
        let touch2 = StubUITouch(point: CGPoint(x: 50, y: 100), phase: .began)
        observer.touchesBegan([touch2], with: UIEvent())
        touch2.stubPhase = .ended
        observer.touchesEnded([touch2], with: UIEvent())
        XCTAssertEqual(order, ["capture-first", "capture-first", "capture-ended-first"])

        // Passive flags stay unchanged.
        let other = UIPanGestureRecognizer()
        XCTAssertFalse(observer.cancelsTouchesInView)
        XCTAssertFalse(observer.delaysTouchesBegan)
        XCTAssertFalse(observer.delaysTouchesEnded)
        XCTAssertFalse(observer.canPrevent(other))
        XCTAssertFalse(observer.canBePrevented(by: other))
        XCTAssertTrue(observer.gestureRecognizer(observer, shouldRecognizeSimultaneouslyWith: other))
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
        completion(.success(.init(arm: .init(categoryMs: 0, activateMs: 0, prepareMs: 0), startMs: 0, inputPort: .builtIn, haptics: .allowed)))
    }
    func restartAfterInterruption(
        allowBluetooth: Bool,
        onPCM: @escaping @MainActor (Data, Int?) -> Void,
        onEnd: @escaping @MainActor (String) -> Void,
        onInterruption: @escaping @MainActor (NativeHoldInterruptionReason) -> Void,
        onChange: @escaping @MainActor (NativeHoldInputChange) -> Void,
        completion: @escaping @MainActor (Result<NativeHoldCapture.BeginTimings, NativeHoldCapture.StartError>) -> Void
    ) {
        completion(.success(.init(arm: .init(categoryMs: 0, activateMs: 0, prepareMs: 0), startMs: 0, inputPort: .builtIn, haptics: .allowed)))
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
        .init(categoryMs: 0, activateMs: 0, startMs: 0, inputPort: .builtIn, haptics: .allowed)
    }
    func stop(stopped: @escaping @MainActor () -> Void) { stopped() }
}
