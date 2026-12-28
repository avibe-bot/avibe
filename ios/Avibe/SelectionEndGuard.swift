import Foundation
import UIKit
import WebKit

/// Keeps iOS coarse long-press-drag selection able to stop beside a CJK or
/// full-width punctuation mark inside chat message bubbles.
///
/// The script runs only in an isolated `WKContentWorld` on the main frame of
/// the primary instance WebView. Native code sends only touch phase and
/// WebView coordinates; no selected text leaves the page and nothing is logged.
enum SelectionEndGuard {
    static var contentWorld: WKContentWorld {
        WKContentWorld.world(name: "avibe.selectionEnd")
    }

    static func scriptSource(instanceOrigin: WebOrigin, bundle: Bundle = .main) -> String? {
        guard
            let url = bundle.url(forResource: "SelectionEndGuard", withExtension: "js"),
            let body = try? String(contentsOf: url, encoding: .utf8),
            let originData = try? JSONSerialization.data(withJSONObject: [instanceOrigin.serialized]),
            let encodedArray = String(data: originData, encoding: .utf8),
            encodedArray.count >= 2
        else {
            return nil
        }
        let originLiteral = String(encodedArray.dropFirst().dropLast())
        return "const __AVIBE_INSTANCE_ORIGIN = \(originLiteral);\n" + body
    }

    static func userScript(instanceOrigin: WebOrigin, bundle: Bundle = .main) -> WKUserScript? {
        guard let source = scriptSource(instanceOrigin: instanceOrigin, bundle: bundle) else {
            return nil
        }
        return WKUserScript(
            source: source,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true,
            in: contentWorld
        )
    }

    @MainActor
    final class TouchForwarder {
        private let moveIntervalSeconds: TimeInterval
        private let now: () -> TimeInterval
        private let evaluate: @MainActor (WKWebView, String) -> Void
        private var lastMoveForwardTime: TimeInterval = -.infinity

        init(
            moveIntervalSeconds: TimeInterval = 0.020,
            now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
            evaluate: @escaping @MainActor (WKWebView, String) -> Void = { webView, script in
                webView.evaluateJavaScript(
                    script,
                    in: nil,
                    in: SelectionEndGuard.contentWorld,
                    completionHandler: nil
                )
            }
        ) {
            self.moveIntervalSeconds = moveIntervalSeconds
            self.now = now
            self.evaluate = evaluate
        }

        func handle(_ phase: NativeHoldTouchObserver.TouchPhase, at point: CGPoint, in webView: WKWebView) {
            guard point.x.isFinite, point.y.isFinite else { return }
            let jsPhase: String
            switch phase {
            case .began:
                lastMoveForwardTime = -.infinity
                jsPhase = "touchesBegan"
            case .moved:
                let current = now()
                guard current - lastMoveForwardTime >= moveIntervalSeconds else { return }
                lastMoveForwardTime = current
                jsPhase = "touchesMoved"
            case .ended:
                lastMoveForwardTime = -.infinity
                jsPhase = "touchesEnded"
            case .cancelled:
                lastMoveForwardTime = -.infinity
                jsPhase = "touchesCancelled"
            }
            let x = (Double(point.x) * 100.0).rounded() / 100.0
            let y = (Double(point.y) * 100.0).rounded() / 100.0
            evaluate(webView, "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\"\(jsPhase)\", \(x), \(y));")
        }
    }
}
