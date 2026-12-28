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
            setOuterScrollLocked: { _, _ in true }
        )
        let matchingScripts = config.userContentController.userScripts.filter {
            $0.source.contains("__AVIBE_INSTANCE_ORIGIN")
        }
        XCTAssertEqual(matchingScripts.count, 1)
        XCTAssertTrue(matchingScripts[0].isForMainFrameOnly)
    }

    func testTouchForwarderSkipsMovesDuringScrollAndForwardsAfterHold() {
        var now: TimeInterval = 10.0
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            moveIntervalSeconds: 0.020,
            holdDurationSeconds: 0.40,
            holdSlopPoints: 10.0,
            now: { now },
            evaluate: { _, js in calls.append(js) }
        )
        let webView = WKWebView(frame: .zero)

        // 1) Ordinary scroll: moves > 10 pt before 0.4 s -> zero moves forwarded for the whole scroll.
        forwarder.handle(.began, at: CGPoint(x: 100, y: 300), in: webView)
        now += 0.05
        forwarder.handle(.moved, at: CGPoint(x: 100, y: 280), in: webView)
        now += 0.50
        forwarder.handle(.moved, at: CGPoint(x: 100, y: 120), in: webView)
        forwarder.handle(.ended, at: CGPoint(x: 100, y: 120), in: webView)

        XCTAssertEqual(calls.count, 2)
        XCTAssertTrue(calls[0].contains("\"touchesBegan\", 100.0, 300.0"))
        XCTAssertTrue(calls[1].contains("\"touchesEnded\", 100.0, 120.0"))

        // 2) Long-press-then-drag: stays within 10 pt for 0.4 s, then forwards throttled moves + lift.
        calls.removeAll()
        now = 20.0
        forwarder.handle(.began, at: CGPoint(x: 30, y: 200), in: webView)
        now += 0.20
        forwarder.handle(.moved, at: CGPoint(x: 33, y: 202), in: webView) // still inside 0.4 s hold
        now += 0.25
        forwarder.handle(.moved, at: CGPoint(x: 40, y: 202), in: webView) // 0.45 s -> eligible, forwarded
        now += 0.010
        forwarder.handle(.moved, at: CGPoint(x: 45, y: 202), in: webView) // throttled (< 20 ms)
        now += 0.015
        forwarder.handle(.moved, at: CGPoint(x: 50, y: 202), in: webView) // allowed
        forwarder.handle(.ended, at: CGPoint(x: 98, y: 202), in: webView)
        forwarder.handle(.cancelled, at: CGPoint(x: 98, y: 202), in: webView)

        XCTAssertEqual(calls.count, 5)
        XCTAssertTrue(calls[0].contains("\"touchesBegan\", 30.0, 200.0"))
        XCTAssertTrue(calls[1].contains("\"touchesMoved\", 40.0, 202.0"))
        XCTAssertTrue(calls[2].contains("\"touchesMoved\", 50.0, 202.0"))
        XCTAssertTrue(calls[3].contains("\"touchesEnded\", 98.0, 202.0"))
        XCTAssertTrue(calls[4].contains("\"touchesCancelled\", 98.0, 202.0"))
    }

    func testPassiveObserverKeepsPressToTalkPassiveFlagsWithTouchCallback() {
        let observer = NativeHoldTouchObserver { _, _, _ in }
        let other = UIPanGestureRecognizer()
        XCTAssertFalse(observer.cancelsTouchesInView)
        XCTAssertFalse(observer.delaysTouchesBegan)
        XCTAssertFalse(observer.delaysTouchesEnded)
        XCTAssertFalse(observer.canPrevent(other))
        XCTAssertFalse(observer.canBePrevented(by: other))
        XCTAssertTrue(observer.gestureRecognizer(observer, shouldRecognizeSimultaneouslyWith: other))
    }
}
