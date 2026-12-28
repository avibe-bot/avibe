import Foundation
import UIKit
import WebKit

/// Keeps iOS coarse long-press-drag selection able to stop beside a CJK or
/// full-width punctuation mark inside chat message bubbles.
///
/// The script runs in an isolated `WKContentWorld` on the main frame of primary
/// instance pages. It listens passively to `touchstart`, and only asks the App
/// to follow native touch points once a coarse selection starts in a chat
/// bubble — so taps, scrolls, typing, and press-to-talk send zero JS calls.
enum SelectionEndGuard {
    static let followMessageHandlerName = "avibeSelectionFollow"

    static var contentWorld: WKContentWorld {
        WKContentWorld.world(name: "avibe.selectionEnd")
    }

    static func scriptSource(instanceOrigin: WebOrigin, bundle: Bundle = .main) -> String? {
        guard
            let url = bundle.url(forResource: "SelectionEndGuard", withExtension: "js"),
            let body = try? String(contentsOf: url, encoding: .utf8),
            let originData = try? JSONSerialization.data(
                withJSONObject: [instanceOrigin.serialized],
                options: [.withoutEscapingSlashes]
            ),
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

    final class FollowHandler: NSObject, WKScriptMessageHandler {
        private let instanceOrigin: WebOrigin
        private let onFollow: @MainActor (WKWebView) -> Void

        init(instanceOrigin: WebOrigin, onFollow: @escaping @MainActor (WKWebView) -> Void) {
            self.instanceOrigin = instanceOrigin
            self.onFollow = onFollow
        }

        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            guard
                message.name == SelectionEndGuard.followMessageHandlerName,
                message.frameInfo.isMainFrame,
                let webView = message.webView,
                let url = message.frameInfo.request.url,
                let origin = WebOrigin(url: url, requiresHTTPS: instanceOrigin.scheme == "https"),
                origin == instanceOrigin
            else {
                return
            }
            MainActor.assumeIsolated {
                onFollow(webView)
            }
        }
    }

    @MainActor
    final class TouchForwarder {
        typealias Evaluator = @MainActor (WKWebView, String, @escaping @MainActor () -> Void) -> Void

        private enum Terminal {
            case ended(CGPoint)
            case cancelled
        }

        private let postLiftGraceSeconds: TimeInterval
        private let now: () -> TimeInterval
        private let evaluate: Evaluator

        private weak var activeWebView: WKWebView?
        private var isDown = false
        private var downPoint: CGPoint?
        private var currentPoint: CGPoint?
        private var following = false

        private var lastEndedWebViewID: ObjectIdentifier?
        private var lastEndedDownPoint: CGPoint?
        private var lastEndedLiftPoint: CGPoint?
        private var lastEndedTime: TimeInterval = -.infinity

        private var generation = 0
        private var inFlight = false
        private var pendingMove: CGPoint?
        private var pendingTerminal: Terminal?

        init(
            postLiftGraceSeconds: TimeInterval = 0.150,
            now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
            evaluate: @escaping Evaluator = { webView, script, done in
                webView.evaluateJavaScript(script, in: nil, in: SelectionEndGuard.contentWorld) { _ in
                    done()
                }
            }
        ) {
            self.postLiftGraceSeconds = postLiftGraceSeconds
            self.now = now
            self.evaluate = evaluate
        }

        func handle(_ phase: NativeHoldTouchObserver.TouchPhase, at point: CGPoint, in webView: WKWebView) {
            switch phase {
            case .began:
                guard point.x.isFinite, point.y.isFinite else { return }
                generation &+= 1
                activeWebView = webView
                isDown = true
                downPoint = point
                currentPoint = point
                following = false
                inFlight = false
                pendingMove = nil
                pendingTerminal = nil
                lastEndedTime = -.infinity
            case .moved:
                guard isDown, activeWebView === webView, point.x.isFinite, point.y.isFinite else { return }
                currentPoint = point
                guard following else { return }
                if inFlight {
                    pendingMove = point
                    return
                }
                dispatch(Self.jsCall("move", point: point), to: webView)
            case .ended:
                guard isDown, activeWebView === webView, point.x.isFinite, point.y.isFinite else { return }
                let wasFollowing = following
                lastEndedWebViewID = ObjectIdentifier(webView)
                lastEndedDownPoint = downPoint
                lastEndedLiftPoint = point
                lastEndedTime = now()
                clearActive()
                guard wasFollowing else { return }
                sendTerminal(.ended(point), to: webView)
            case .cancelled:
                let wasFollowing = following
                let targetWebView = activeWebView ?? webView
                lastEndedTime = -.infinity
                clearActive()
                guard wasFollowing else { return }
                sendTerminal(.cancelled, to: targetWebView)
            }
        }

        func follow(in webView: WKWebView) {
            if isDown, activeWebView === webView, let down = downPoint, let cur = currentPoint {
                following = true
                pendingMove = nil
                pendingTerminal = nil
                dispatch(Self.jsCall("start", point: cur, down: down), to: webView)
                return
            }
            if
                !isDown,
                lastEndedWebViewID == ObjectIdentifier(webView),
                let down = lastEndedDownPoint,
                let lift = lastEndedLiftPoint,
                now() - lastEndedTime <= postLiftGraceSeconds
            {
                lastEndedTime = -.infinity
                dispatch(Self.jsCall("ended", point: lift, down: down), to: webView)
                return
            }
            dispatch(Self.jsCancelCall, to: webView)
        }

        private func clearActive() {
            isDown = false
            downPoint = nil
            currentPoint = nil
            following = false
            pendingMove = nil
        }

        private func sendTerminal(_ terminal: Terminal, to webView: WKWebView) {
            pendingMove = nil
            if inFlight {
                pendingTerminal = terminal
                return
            }
            dispatch(Self.jsTerminalCall(terminal), to: webView)
        }

        private func dispatch(_ script: String, to webView: WKWebView) {
            let gen = generation
            inFlight = true
            evaluate(webView, script) { [weak self, weak webView] in
                guard let self, self.generation == gen else { return }
                if let terminal = self.pendingTerminal, let webView {
                    self.pendingTerminal = nil
                    self.pendingMove = nil
                    self.dispatch(Self.jsTerminalCall(terminal), to: webView)
                    return
                }
                if self.following, let move = self.pendingMove, let webView {
                    self.pendingMove = nil
                    self.dispatch(Self.jsCall("move", point: move), to: webView)
                    return
                }
                self.inFlight = false
            }
        }

        private static let jsCancelCall =
            "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\"cancelled\", 0, 0);"

        private static func jsTerminalCall(_ terminal: Terminal) -> String {
            switch terminal {
            case .ended(let pt):
                return jsCall("ended", point: pt)
            case .cancelled:
                return jsCancelCall
            }
        }

        private static func jsCall(_ phase: String, point: CGPoint, down: CGPoint? = nil) -> String {
            let x = rounded(point.x)
            let y = rounded(point.y)
            if let down {
                return "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\"\(phase)\", \(x), \(y), \(rounded(down.x)), \(rounded(down.y)));"
            }
            return "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\"\(phase)\", \(x), \(y));"
        }

        private static func rounded(_ value: CGFloat) -> Double {
            (Double(value) * 100.0).rounded() / 100.0
        }
    }
}
