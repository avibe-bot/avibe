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

    func testTouchForwarderThrottlesMovesAndPreservesLifecyclePhases() {
        var now: TimeInterval = 10.0
        var calls: [String] = []
        let forwarder = SelectionEndGuard.TouchForwarder(
            moveIntervalSeconds: 0.020,
            now: { now },
            evaluate: { _, js in calls.append(js) }
        )
        let webView = WKWebView(frame: .zero)

        forwarder.handle(.began, at: CGPoint(x: 12.345, y: 56.789), in: webView)
        forwarder.handle(.moved, at: CGPoint(x: 20, y: 56), in: webView)
        now += 0.010
        forwarder.handle(.moved, at: CGPoint(x: 25, y: 56), in: webView) // throttled
        now += 0.015
        forwarder.handle(.moved, at: CGPoint(x: 30, y: 56), in: webView) // allowed
        forwarder.handle(.ended, at: CGPoint(x: 30, y: 56), in: webView)
        forwarder.handle(.cancelled, at: CGPoint(x: 30, y: 56), in: webView)

        XCTAssertEqual(calls.count, 5)
        XCTAssertTrue(calls[0].contains("\"touchesBegan\", 12.35, 56.79"))
        XCTAssertTrue(calls[1].contains("\"touchesMoved\", 20.0, 56.0"))
        XCTAssertTrue(calls[2].contains("\"touchesMoved\", 30.0, 56.0"))
        XCTAssertTrue(calls[3].contains("\"touchesEnded\", 30.0, 56.0"))
        XCTAssertTrue(calls[4].contains("\"touchesCancelled\", 30.0, 56.0"))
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
