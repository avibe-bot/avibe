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

    static func allowsFollowOrigin(
        isMainFrame: Bool,
        scheme: String,
        host: String,
        port: Int,
        instanceOrigin: WebOrigin
    ) -> Bool {
        guard isMainFrame else { return false }
        let origin = WebOrigin(
            scheme: scheme,
            host: host,
            port: port == 0 ? nil : port
        )
        return origin == instanceOrigin
    }

    enum FollowMode: Equatable { case coarse, handle }
    struct FollowRequest: Equatable { let seq: Int; let mode: FollowMode }

    static func parseFollowRequest(_ body: Any) -> FollowRequest? {
        guard
            let dict = body as? [String: Any],
            let seqNumber = dict["seq"] as? NSNumber,
            CFGetTypeID(seqNumber) != CFBooleanGetTypeID(),
            let seq = Int(exactly: seqNumber.doubleValue),
            seq > 0
        else { return nil }
        let mode: FollowMode
        if let rawMode = dict["mode"] {
            guard let s = rawMode as? String, s == "coarse" || s == "handle" else { return nil }
            mode = s == "handle" ? .handle : .coarse
        } else {
            mode = .coarse
        }
        return FollowRequest(seq: seq, mode: mode)
    }

    final class FollowHandler: NSObject, WKScriptMessageHandler {
        private let instanceOrigin: WebOrigin
        private let onFollow: @MainActor (WKWebView, Int, FollowMode) -> Void

        init(instanceOrigin: WebOrigin, onFollow: @escaping @MainActor (WKWebView, Int, FollowMode) -> Void) {
            self.instanceOrigin = instanceOrigin
            self.onFollow = onFollow
        }

        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            guard
                message.name == SelectionEndGuard.followMessageHandlerName,
                let webView = message.webView,
                SelectionEndGuard.allowsFollowOrigin(
                    isMainFrame: message.frameInfo.isMainFrame,
                    scheme: message.frameInfo.securityOrigin.protocol,
                    host: message.frameInfo.securityOrigin.host,
                    port: message.frameInfo.securityOrigin.port,
                    instanceOrigin: instanceOrigin
                ),
                let req = SelectionEndGuard.parseFollowRequest(message.body)
            else {
                return
            }
            MainActor.assumeIsolated {
                onFollow(webView, req.seq, req.mode)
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

        private let minTouchAgeSeconds: TimeInterval
        private let postLiftGraceSeconds: TimeInterval
        private let now: () -> TimeInterval
        private let isHoldFollowingPress: @MainActor () -> Bool
        private let evaluate: Evaluator

        private weak var activeWebView: WKWebView?
        private var isDown = false
        private var downTime: TimeInterval = -.infinity
        private var downPoint: CGPoint?
        private var currentPoint: CGPoint?
        private var following = false
        private var followMode: FollowMode = .coarse
        private var activeFollowSeq: Int?

        private var lastEndedWebViewID: ObjectIdentifier?
        private var lastEndedDownPoint: CGPoint?
        private var lastEndedLiftPoint: CGPoint?
        private var lastEndedTime: TimeInterval = -.infinity

        private var generation = 0
        private var inFlight = false
        private var pendingMove: CGPoint?

        init(
            minTouchAgeSeconds: TimeInterval = 0.150,
            postLiftGraceSeconds: TimeInterval = 0.150,
            now: @escaping () -> TimeInterval = { ProcessInfo.processInfo.systemUptime },
            isHoldFollowingPress: @escaping @MainActor () -> Bool = { NativeHoldCapture.shared.followsPress },
            evaluate: @escaping Evaluator = { webView, script, done in
                webView.evaluateJavaScript(script, in: nil, in: SelectionEndGuard.contentWorld) { _ in
                    done()
                }
            }
        ) {
            self.minTouchAgeSeconds = minTouchAgeSeconds
            self.postLiftGraceSeconds = postLiftGraceSeconds
            self.now = now
            self.isHoldFollowingPress = isHoldFollowingPress
            self.evaluate = evaluate
        }

        func reset(for webView: WKWebView) {
            if activeWebView === webView {
                generation &+= 1
                activeWebView = nil
                clearActive()
                inFlight = false
            }
            if lastEndedWebViewID == ObjectIdentifier(webView) {
                lastEndedWebViewID = nil
                lastEndedDownPoint = nil
                lastEndedLiftPoint = nil
                lastEndedTime = -.infinity
            }
        }

        func handle(_ phase: NativeHoldTouchObserver.TouchPhase, at point: CGPoint, in webView: WKWebView) {
            switch phase {
            case .began:
                guard point.x.isFinite, point.y.isFinite else { return }
                generation &+= 1
                activeWebView = webView
                isDown = true
                downTime = now()
                downPoint = point
                currentPoint = point
                following = false
                followMode = .coarse
                activeFollowSeq = nil
                inFlight = false
                pendingMove = nil
                lastEndedTime = -.infinity
            case .moved:
                guard isDown, activeWebView === webView, point.x.isFinite, point.y.isFinite else { return }
                currentPoint = point
                guard following, followMode == .coarse, let seq = activeFollowSeq else { return }
                if inFlight {
                    pendingMove = point
                    return
                }
                dispatchMove(Self.jsCall("move", seq: seq, point: point), to: webView)
            case .ended:
                guard isDown, activeWebView === webView, point.x.isFinite, point.y.isFinite else { return }
                let wasFollowing = following
                let seq = activeFollowSeq
                if wasFollowing {
                    lastEndedTime = -.infinity
                } else {
                    lastEndedWebViewID = ObjectIdentifier(webView)
                    lastEndedDownPoint = downPoint
                    lastEndedLiftPoint = point
                    lastEndedTime = now()
                }
                clearActive()
                guard wasFollowing, let seq else { return }
                sendTerminalImmediately(.ended(point), seq: seq, to: webView)
            case .cancelled:
                let wasFollowing = following
                let seq = activeFollowSeq
                let targetWebView = activeWebView ?? webView
                lastEndedTime = -.infinity
                clearActive()
                guard wasFollowing, let seq else { return }
                sendTerminalImmediately(.cancelled, seq: seq, to: targetWebView)
            }
        }

        func follow(seq: Int, mode: FollowMode = .coarse, in webView: WKWebView) {
            guard seq > 0 else { return }
            if isHoldFollowingPress() {
                sendImmediate(Self.jsCancelCall(seq: seq), to: webView)
                return
            }
            if isDown, activeWebView === webView, let down = downPoint, let cur = currentPoint {
                // Ignore duplicate or stale follow; a newer seq replaces an older one on this touch.
                if following {
                    guard let activeSeq = activeFollowSeq, seq > activeSeq else { return }
                }
                // A coarse selection cannot come from a touch younger than 150 ms;
                // a handle drag can start immediately on touch-down.
                if mode == .coarse, now() - downTime < minTouchAgeSeconds {
                    sendImmediate(Self.jsCancelCall(seq: seq), to: webView)
                    return
                }
                if following {
                    generation &+= 1
                    inFlight = false
                }
                following = true
                followMode = mode
                activeFollowSeq = seq
                pendingMove = nil
                if mode == .coarse {
                    dispatchMove(Self.jsCall("start", seq: seq, point: cur, down: down), to: webView)
                }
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
                sendImmediate(Self.jsCall("ended", seq: seq, point: lift, down: down), to: webView)
                return
            }
            sendImmediate(Self.jsCancelCall(seq: seq), to: webView)
        }

        private func clearActive() {
            isDown = false
            downTime = -.infinity
            downPoint = nil
            currentPoint = nil
            following = false
            followMode = .coarse
            activeFollowSeq = nil
            pendingMove = nil
        }

        /// Terminal events ("ended" / "cancelled") go at once without waiting for any
        /// in-flight move callback; WKWebView preserves FIFO execution order in WebContent.
        private func sendTerminalImmediately(_ terminal: Terminal, seq: Int, to webView: WKWebView) {
            generation &+= 1
            inFlight = false
            pendingMove = nil
            sendImmediate(Self.jsTerminalCall(terminal, seq: seq), to: webView)
        }

        private func sendImmediate(_ script: String, to webView: WKWebView) {
            evaluate(webView, script) {}
        }

        private func dispatchMove(_ script: String, to webView: WKWebView) {
            let gen = generation
            inFlight = true
            evaluate(webView, script) { [weak self, weak webView] in
                guard let self, self.generation == gen else { return }
                if self.following, let seq = self.activeFollowSeq, let move = self.pendingMove, let webView {
                    self.pendingMove = nil
                    self.dispatchMove(Self.jsCall("move", seq: seq, point: move), to: webView)
                    return
                }
                self.inFlight = false
            }
        }

        private static func jsCancelCall(seq: Int) -> String {
            "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\(seq), \"cancelled\", 0, 0);"
        }

        private static func jsTerminalCall(_ terminal: Terminal, seq: Int) -> String {
            switch terminal {
            case .ended(let pt):
                return jsCall("ended", seq: seq, point: pt)
            case .cancelled:
                return jsCancelCall(seq: seq)
            }
        }

        private static func jsCall(_ phase: String, seq: Int, point: CGPoint, down: CGPoint? = nil) -> String {
            let x = rounded(point.x)
            let y = rounded(point.y)
            if let down {
                return "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\(seq), \"\(phase)\", \(x), \(y), \(rounded(down.x)), \(rounded(down.y)));"
            }
            return "window.__avibeSelectionTouch && window.__avibeSelectionTouch(\(seq), \"\(phase)\", \(x), \(y));"
        }

        private static func rounded(_ value: CGFloat) -> Double {
            (Double(value) * 100.0).rounded() / 100.0
        }
    }
}
