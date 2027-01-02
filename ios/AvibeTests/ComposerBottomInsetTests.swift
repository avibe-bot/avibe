import CoreGraphics
import Foundation
import UIKit
import WebKit
import XCTest
@testable import Avibe

@MainActor
final class ComposerBottomInsetTests: XCTestCase {
    // MARK: - Padding geometry (no field, one line, many lines, keyboard up, fallback)

    func testBottomPaddingCoversNoFieldOneLineManyLinesKeyboardUpAndFallback() {
        // 1. No field (list/tab page or older home): falls back to 64 + 8 = 72 pt.
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: nil, webViewSafeAreaBottom: 34),
            72
        )
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: nil, webViewSafeAreaBottom: 0),
            72
        )

        // 2. One-line composer in conversation (94 pt above 34 pt safe area = 128 pt from viewport bottom).
        let oneLine = ComposerBottomInset.Measurement(
            distanceFromViewportBottom: 128,
            viewportHeight: 852
        )
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: oneLine, webViewSafeAreaBottom: 34),
            102,
            "card must sit 8 pt above a 94 pt one-line composer"
        )

        // 3. Many-line composer in conversation (176 pt above 34 pt safe area = 210 pt from viewport bottom).
        let manyLines = ComposerBottomInset.Measurement(
            distanceFromViewportBottom: 210,
            viewportHeight: 852
        )
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: manyLines, webViewSafeAreaBottom: 34),
            184,
            "card must sit 8 pt above a grown multi-line composer"
        )

        // 4. Keyboard up: KeyboardViewportLayoutController pins WebView bottom to keyboard top
        //    so webView.safeAreaInsets.bottom == 0 and viewportHeight shrinks (e.g. 852 -> 516).
        let keyboardOneLine = ComposerBottomInset.Measurement(
            distanceFromViewportBottom: 94,
            viewportHeight: 516
        )
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: keyboardOneLine, webViewSafeAreaBottom: 0),
            102,
            "with keyboard up, card sits 8 pt above composer above SwiftUI's keyboard safe area"
        )
        let keyboardManyLines = ComposerBottomInset.Measurement(
            distanceFromViewportBottom: 168,
            viewportHeight: 516
        )
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: keyboardManyLines, webViewSafeAreaBottom: 0),
            176
        )

        // 5. Fallback / clamping: invalid bounds fall back to 72; giant composer clamps below top reserve.
        let invalidZero = ComposerBottomInset.Measurement(distanceFromViewportBottom: 0, viewportHeight: 852)
        XCTAssertEqual(ComposerBottomInset.bottomPadding(measurement: invalidZero, webViewSafeAreaBottom: 34), 72)
        let invalidFull = ComposerBottomInset.Measurement(distanceFromViewportBottom: 852, viewportHeight: 852)
        XCTAssertEqual(ComposerBottomInset.bottomPadding(measurement: invalidFull, webViewSafeAreaBottom: 34), 72)

        let hugeComposer = ComposerBottomInset.Measurement(distanceFromViewportBottom: 460, viewportHeight: 516)
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: hugeComposer, webViewSafeAreaBottom: 0),
            516 - ComposerBottomInset.topReserve
        )
    }

    func testResolvedBottomPaddingHoldsPreviousValueDuringKeyboardTransitionViewportMismatch() {
        let preKeyboard = ComposerBottomInset.Measurement(
            distanceFromViewportBottom: 128,
            viewportHeight: 852
        )
        let before = ComposerBottomInset.resolvedBottomPadding(
            measurement: preKeyboard,
            webViewBoundsHeight: 852,
            webViewSafeAreaBottom: 34,
            previousPadding: 72
        )
        XCTAssertEqual(before, 102)

        // Mid-animation: UIKit already shrunk webView to 516 and zeroed safeAreaInsets.bottom,
        // while WebKit has not yet sent the new 516-px measurement. Must hold 102 (no +34 pt jump).
        let midTransition = ComposerBottomInset.resolvedBottomPadding(
            measurement: preKeyboard,
            webViewBoundsHeight: 516,
            webViewSafeAreaBottom: 0,
            previousPadding: before
        )
        XCTAssertEqual(midTransition, 102)

        // Once WebKit reports the updated 516-px viewport measurement, resolve normally.
        let postKeyboard = ComposerBottomInset.Measurement(
            distanceFromViewportBottom: 112,
            viewportHeight: 516
        )
        let after = ComposerBottomInset.resolvedBottomPadding(
            measurement: postKeyboard,
            webViewBoundsHeight: 516,
            webViewSafeAreaBottom: 0,
            previousPadding: midTransition
        )
        XCTAssertEqual(after, 120)

        // Clearing measurement (e.g. composer unmounted) always falls back to 72 immediately.
        let cleared = ComposerBottomInset.resolvedBottomPadding(
            measurement: nil,
            webViewBoundsHeight: 516,
            webViewSafeAreaBottom: 0,
            previousPadding: after
        )
        XCTAssertEqual(cleared, 72)
    }

    func testMessageParserAndOriginGuard() throws {
        XCTAssertEqual(ComposerBottomInset.parseMessage(["present": false]), .absent)
        XCTAssertEqual(
            ComposerBottomInset.parseMessage([
                "present": true,
                "distanceFromBottom": 128.5,
                "viewportHeight": 852,
            ]),
            .composer(.init(distanceFromViewportBottom: 128.5, viewportHeight: 852))
        )
        XCTAssertNil(ComposerBottomInset.parseMessage("bad"))
        XCTAssertNil(ComposerBottomInset.parseMessage(["present": 1, "distanceFromBottom": 100, "viewportHeight": 800]))
        XCTAssertNil(ComposerBottomInset.parseMessage(["present": true, "distanceFromBottom": true, "viewportHeight": 800]))
        XCTAssertNil(ComposerBottomInset.parseMessage(["present": true, "distanceFromBottom": -5, "viewportHeight": 800]))
        XCTAssertNil(ComposerBottomInset.parseMessage(["present": true, "distanceFromBottom": 900, "viewportHeight": 800]))

        let origin = try XCTUnwrap(WebOrigin(url: XCTUnwrap(URL(string: "https://home.example"))))
        XCTAssertTrue(
            ComposerBottomInset.allowsOrigin(
                isMainFrame: true, scheme: "https", host: "home.example", port: 0, instanceOrigin: origin
            )
        )
        XCTAssertFalse(
            ComposerBottomInset.allowsOrigin(
                isMainFrame: false, scheme: "https", host: "home.example", port: 0, instanceOrigin: origin
            )
        )
        XCTAssertFalse(
            ComposerBottomInset.allowsOrigin(
                isMainFrame: true, scheme: "https", host: "other.example", port: 0, instanceOrigin: origin
            )
        )
    }

    // MARK: - Real WKWebView isolated content-world observer

    func testRealWebViewObserverTracksNoFieldOneLineManyLinesKeyboardAndFallback() async throws {
        let baseURL = try XCTUnwrap(URL(string: "https://composer-inset.example/"))
        let origin = try XCTUnwrap(WebOrigin(url: baseURL))
        var updates: [ComposerBottomInset.Update] = []

        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let contentController = WKUserContentController()
        contentController.add(
            ComposerBottomInset.MessageHandler(instanceOrigin: origin) { _, update in
                updates.append(update)
            },
            contentWorld: ComposerBottomInset.contentWorld,
            name: ComposerBottomInset.messageHandlerName
        )
        configuration.userContentController = contentController

        let webView = WKWebView(frame: CGRect(x: 0, y: 0, width: 390, height: 852), configuration: configuration)
        let hostWindow: UIWindow
        if let scene = UIApplication.shared.connectedScenes.compactMap({ $0 as? UIWindowScene }).first {
            hostWindow = UIWindow(windowScene: scene)
        } else {
            hostWindow = UIWindow(frame: CGRect(x: 0, y: 0, width: 390, height: 852))
        }
        let rootVC = UIViewController()
        rootVC.view.frame = CGRect(x: 0, y: 0, width: 390, height: 852)
        rootVC.view.addSubview(webView)
        hostWindow.rootViewController = rootVC
        hostWindow.makeKeyAndVisible()
        let loader = ComposerProbeLoader()
        webView.navigationDelegate = loader
        defer {
            webView.stopLoading()
            webView.navigationDelegate = nil
            webView.removeFromSuperview()
            hostWindow.isHidden = true
            hostWindow.rootViewController = nil
            contentController.removeScriptMessageHandler(
                forName: ComposerBottomInset.messageHandlerName,
                contentWorld: ComposerBottomInset.contentWorld
            )
        }

        let html = """
        <!doctype html>
        <html>
        <head>
          <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
          <style>
            html, body { margin: 0; padding: 0; width: 100%; height: 100%; overflow: hidden; }
            #composer { position: fixed; left: 0; right: 0; bottom: 0; }
          </style>
        </head>
        <body><div id="app">tab bar page</div></body>
        </html>
        """
        try await loader.load(html: html, baseURL: baseURL, in: webView)

        // Start observer on a page with no [data-composer-root] (tab bar / older home fallback).
        _ = try await webView.evaluateJavaScript(
            ComposerBottomInset.startScript,
            in: nil,
            contentWorld: ComposerBottomInset.contentWorld
        )
        try await waitForUpdate(in: { updates }) { $0.last == .absent }
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: nil, webViewSafeAreaBottom: 34),
            72
        )

        // Mount one-line composer (94 pt box + 34 pt safe area = 128 px).
        _ = try await webView.evaluateJavaScript(
            """
            (() => {
              const el = document.createElement('div');
              el.id = 'composer';
              el.setAttribute('data-composer-root', '');
              el.style.height = '128px';
              document.getElementById('app').appendChild(el);
              return true;
            })();
            """,
            in: nil,
            contentWorld: .page
        )
        try await waitForUpdate(in: { updates }) { list in
            if case .composer(let m)? = list.last { return abs(m.distanceFromViewportBottom - 128) <= 2 }
            return false
        }
        guard case .composer(let oneLineMeasurement)? = updates.last else {
            return XCTFail("Expected one-line composer measurement")
        }
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: oneLineMeasurement, webViewSafeAreaBottom: 34),
            102,
            accuracy: 2
        )

        // Grow composer to many lines (176 pt box + 34 pt safe area = 210 px) via ResizeObserver.
        _ = try await webView.evaluateJavaScript(
            "(() => { document.getElementById('composer').style.height = '210px'; return true; })();",
            in: nil,
            contentWorld: .page
        )
        try await waitForUpdate(in: { updates }) { list in
            if case .composer(let m)? = list.last { return abs(m.distanceFromViewportBottom - 210) <= 2 }
            return false
        }
        guard case .composer(let manyLineMeasurement)? = updates.last else {
            return XCTFail("Expected multi-line composer measurement")
        }
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: manyLineMeasurement, webViewSafeAreaBottom: 34),
            184,
            accuracy: 2
        )

        // Keyboard up: first shrink WebView frame alone (testing window resize listener
        // independently of ResizeObserver), then shrink composer to 94 px above keyboard.
        webView.frame = CGRect(x: 0, y: 0, width: 390, height: 516)
        webView.layoutIfNeeded()
        try await waitForUpdate(in: { updates }) { list in
            if case .composer(let m)? = list.last {
                return abs(m.viewportHeight - 516) <= 2 && abs(m.distanceFromViewportBottom - 210) <= 2
            }
            return false
        }
        _ = try await webView.evaluateJavaScript(
            "(() => { document.getElementById('composer').style.height = '94px'; return true; })();",
            in: nil,
            contentWorld: .page
        )
        try await waitForUpdate(in: { updates }) { list in
            if case .composer(let m)? = list.last {
                return abs(m.viewportHeight - 516) <= 2 && abs(m.distanceFromViewportBottom - 94) <= 2
            }
            return false
        }
        guard case .composer(let keyboardMeasurement)? = updates.last else {
            return XCTFail("Expected keyboard-up composer measurement")
        }
        XCTAssertEqual(
            ComposerBottomInset.bottomPadding(measurement: keyboardMeasurement, webViewSafeAreaBottom: 0),
            102,
            accuracy: 2
        )

        // Restore full viewport height and remove the bottom-docked composer.
        webView.frame = CGRect(x: 0, y: 0, width: 390, height: 852)
        webView.layoutIfNeeded()
        _ = try await webView.evaluateJavaScript(
            "(() => { document.getElementById('composer').remove(); return true; })();",
            in: nil,
            contentWorld: .page
        )
        try await waitForUpdate(in: { updates }) { $0.last == .absent }

        // In-flow composer mid-screen inside a scrollable <main> above a tab bar (Home page):
        // when sitting > 48 px above the viewport bottom it must report .absent (72 pt fallback),
        // and scrolling <main> so it enters/leaves the bottom zone must update via capture-phase scroll.
        _ = try await webView.evaluateJavaScript(
            """
            (() => {
              const main = document.createElement('main');
              main.id = 'scroller';
              main.style.cssText = 'position:fixed;inset:0;overflow-y:auto;';
              const topSpacer = document.createElement('div');
              topSpacer.style.height = '852px';
              const homeComposer = document.createElement('div');
              homeComposer.id = 'home-composer';
              homeComposer.setAttribute('data-composer-root', '');
              homeComposer.style.height = '94px';
              const bottomSpacer = document.createElement('div');
              bottomSpacer.style.height = '400px';
              main.appendChild(topSpacer);
              main.appendChild(homeComposer);
              main.appendChild(bottomSpacer);
              document.getElementById('app').appendChild(main);
              // Place composer mid-screen: top ~ 400, bottom ~ 494 (vh - bottom = 358 > 48).
              main.scrollTop = 452;
              return true;
            })();
            """,
            in: nil,
            contentWorld: .page
        )
        try await Task.sleep(for: .milliseconds(120))
        XCTAssertEqual(updates.last, .absent, "mid-screen Home composer above tab bar must keep 72 pt fallback")

        // Scroll <main> so the composer's bottom sits 16 px above the viewport bottom (<= 48 px).
        _ = try await webView.evaluateJavaScript(
            "(() => { document.getElementById('scroller').scrollTop = 110; return true; })();",
            in: nil,
            contentWorld: .page
        )
        try await waitForUpdate(in: { updates }) { list in
            if case .composer(let m)? = list.last { return abs(m.distanceFromViewportBottom - 110) <= 4 }
            return false
        }

        // Scroll <main> again so the composer moves back up mid-screen (> 48 px above bottom) -> .absent.
        _ = try await webView.evaluateJavaScript(
            "(() => { document.getElementById('scroller').scrollTop = 452; return true; })();",
            in: nil,
            contentWorld: .page
        )
        try await waitForUpdate(in: { updates }) { $0.last == .absent }

        // Stopping disconnects observers and scroll listener so further DOM/scroll changes emit nothing.
        _ = try await webView.evaluateJavaScript(
            ComposerBottomInset.stopScript,
            in: nil,
            contentWorld: ComposerBottomInset.contentWorld
        )
        let countAfterStop = updates.count
        _ = try await webView.evaluateJavaScript(
            """
            (() => {
              document.getElementById('scroller').scrollTop = 110;
              const el2 = document.createElement('div');
              el2.setAttribute('data-composer-root', '');
              el2.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:128px;';
              document.getElementById('app').appendChild(el2);
              return true;
            })();
            """,
            in: nil,
            contentWorld: .page
        )
        try await Task.sleep(for: .milliseconds(150))
        XCTAssertEqual(updates.count, countAfterStop, "stopScript must disconnect observers")
    }

    private func waitForUpdate(
        in read: () -> [ComposerBottomInset.Update],
        timeout: Duration = .seconds(15),
        matching predicate: ([ComposerBottomInset.Update]) -> Bool
    ) async throws {
        let deadline = ContinuousClock.now.advanced(by: timeout)
        while ContinuousClock.now < deadline {
            if predicate(read()) { return }
            try await Task.sleep(for: .milliseconds(25))
        }
        XCTFail("Timed out waiting for composer inset update; received \(read())")
    }
}

@MainActor
private final class ComposerProbeLoader: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?

    func load(html: String, baseURL: URL, in webView: WKWebView) async throws {
        try await withCheckedThrowingContinuation { continuation in
            self.continuation = continuation
            webView.loadHTMLString(html, baseURL: baseURL)
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation?) {
        continuation?.resume()
        continuation = nil
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation?, withError error: Error) {
        continuation?.resume(throwing: error)
        continuation = nil
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation?, withError error: Error) {
        continuation?.resume(throwing: error)
        continuation = nil
    }
}
