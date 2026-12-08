import CoreGraphics
import Foundation
import XCTest

/// The test-only #4933 Send diagnosis, shared by the Health recording and the keyboard gate.
/// Geometry is unknown when the relevant accessibility frame is empty or unavailable.
struct SendControlProbe {
    let sendMatches: Int
    let button: XCUIElement?
    let hittable: Bool
    let enabled: Bool
    let keyboard: Bool
    let intersectsKeyboard: Bool?
    let insideViewport: Bool?
    let sendFrame: CGRect
    let keyboardFrame: CGRect
    let viewportFrame: CGRect

    func tapCoordinate(in app: XCUIApplication) {
        let origin = app.frame.origin
        app.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0))
            .withOffset(CGVector(dx: sendFrame.midX - origin.x, dy: sendFrame.midY - origin.y))
            .tap()
    }
}

extension RealGateUITestCase {
    func sendMatches(in webView: XCUIElement) -> [XCUIElement] {
        webView.buttons.matching(NSPredicate(format: "label == %@", "Send")).allElementsBoundByIndex
    }

    /// A page can hold more than one match, and the first can be off screen or covered.
    func hittableSendButton(in webView: XCUIElement, within seconds: TimeInterval,
                            dismissAlerts: Bool = true, requireEnabled: Bool = false) -> XCUIElement? {
        let end = Date().addingTimeInterval(seconds)
        repeat {
            if dismissAlerts { _ = dismissSystemAlertsIfPresent() }
            if let hit = sendMatches(in: webView).first(where: { $0.isHittable && (!requireEnabled || $0.isEnabled) }) {
                return hit
            }
            Thread.sleep(forTimeInterval: 0.5)
        } while Date() < end
        return nil
    }

    func probeSend(in webView: XCUIElement, app: XCUIApplication, hittable: XCUIElement?,
                   preferEnabled: Bool = false) -> SendControlProbe {
        let matches = sendMatches(in: webView)
        let chosen = hittable ?? (preferEnabled ? matches.first(where: { $0.isEnabled }) : nil) ?? matches.first
        let sendFrame = chosen?.frame ?? .zero
        let keyboard = app.keyboards.firstMatch
        let keyboardExists = keyboard.exists
        let keyboardFrame = keyboardExists ? keyboard.frame : .zero
        let viewportFrame = webView.frame
        func valid(_ frame: CGRect) -> Bool {
            !frame.isEmpty && !frame.isInfinite && frame.minX.isFinite && frame.minY.isFinite
                && frame.maxX.isFinite && frame.maxY.isFinite
        }
        return SendControlProbe(
            sendMatches: matches.count,
            button: chosen,
            hittable: chosen?.isHittable ?? false,
            enabled: chosen?.isEnabled ?? false,
            keyboard: keyboardExists,
            intersectsKeyboard: valid(sendFrame) && valid(keyboardFrame) ? sendFrame.intersects(keyboardFrame) : nil,
            insideViewport: valid(sendFrame) && valid(viewportFrame) ? viewportFrame.contains(sendFrame) : nil,
            sendFrame: sendFrame,
            keyboardFrame: keyboardFrame,
            viewportFrame: viewportFrame
        )
    }
}

/// Drives the real demo Workbench; prints one line of enums and booleans, even on an XCTest
/// issue if teardown can still run. No screenshots, screen recordings, or attachments.
final class SendProbeUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    private enum Device: String { case iphone17e = "iphone-17e", proMax = "iphone-18-pro-max", ipad = "ipad-a16" }
    private enum Stage: String {
        case config, geometry, signIn = "sign-in", openInstance = "open-instance"
        case mainBotTab = "main_bot_tab", conversationMarker = "conversation_marker"
        case composer, keyboard, send, confirmation
    }
    private enum Tap: String { case hittable, coordinate, none }
    private enum Verdict: String { case reachable, covered, notFound = "not_found", blocked }

    /// Only the probe sends a message; the general gate's substring lookup is not enough.
    /// In the owner's available-instance row, the host is the final field of its accessible name.
    /// Require the entire field and a single matching button; never print the label or host.
    override func findInstanceRow(matchingHost host: String, in webView: XCUIElement) -> XCUIElement? {
        let exactHost = NSRegularExpression.escapedPattern(for: host)
        let row = webView.buttons.matching(NSPredicate(format: "label MATCHES[c] %@",
                                                       "(?s)(?:.*\\s)?\(exactHost)\\s*"))
        guard row.count == 1 else { return nil }
        return row.firstMatch
    }

    // The editor is identified by its existing accessible name. Matching the probe text is a
    // predicate evaluated by XCTest, not a read of the element's value/label/text properties.
    private let message = "Probe " + UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12).lowercased()
    private var device: Device?
    private var stage: Stage = .config
    private var app: XCUIApplication?
    // (0, 0) is reserved for geometry not observed; no origins or physical pixel sizes are emitted.
    private var screen = (w: 0, h: 0)
    private var conversationCounts: (mainBot: Int, bar: Int)?
    private var keyboard = false
    private var control: SendControlProbe?
    private var tap: Tap = .none
    private var sent: Bool?
    private var verdict: Verdict = .blocked

    override func tearDown() {
        if let device {
            func flag(_ value: Bool?) -> String { value.map { String($0) } ?? "unknown" }
            let blocked: String
            if verdict == .blocked {
                if stage == .mainBotTab || stage == .conversationMarker {
                    let counts = conversationCounts ?? (mainBot: 0, bar: 0)
                    blocked = " stage=\(stage.rawValue) main_bot_buttons=\(counts.mainBot) bar_buttons=\(counts.bar)"
                } else {
                    blocked = " stage=\(stage.rawValue)"
                }
            } else {
                blocked = ""
            }
            print("[send-probe] device=\(device.rawValue) keyboard=\(keyboard) " +
                "send_found=\((control?.sendMatches ?? 0) > 0) send_enabled=\(control?.enabled ?? false) " +
                "send_hittable=\(control?.hittable ?? false) intersects_keyboard=\(flag(control?.intersectsKeyboard)) " +
                "inside_viewport=\(flag(control?.insideViewport)) tap=\(tap.rawValue) sent=\(flag(sent)) " +
                "screen_w=\(screen.w) screen_h=\(screen.h) verdict=\(verdict.rawValue)\(blocked)")
        }
        if let app, app.state != .notRunning { app.terminate() }
        super.tearDown()
    }

    func testSendWithKeyboardUp() {
        let env = ProcessInfo.processInfo.environment
        guard let device = Device(rawValue: env["SEND_PROBE_DEVICE"] ?? env["TEST_RUNNER_SEND_PROBE_DEVICE"] ?? "") else {
            XCTFail("Send probe device is not allowlisted")
            return
        }
        self.device = device
        let config = loadConfigOrFail()
        let deadline = Date().addingTimeInterval(8 * 60)
        stage = .geometry
        let app = XCUIApplication(bundleIdentifier: avibeBundleID)
        self.app = app
        app.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        app.launch()
        guard app.wait(for: .runningForeground, timeout: 30), measureScreen(in: app) else { return }
        stage = .signIn
        let signIn = runPasswordSignInStage(in: app, config: config, deadline: deadline)
        guard (signIn["ok"] as? Bool) == true, (signIn["alreadySignedIn"] as? Bool) == false else { return }

        stage = .openInstance
        let open = runOpenInstanceStage(in: app, host: config.instanceHost, deadline: deadline)
        guard (open["ok"] as? Bool) == true else { return }
        let webView = app.webViews.firstMatch
        let conversation = conversationMarker(in: webView)
        stage = .mainBotTab
        guard openMainBot(in: webView) else {
            recordConversationCounts(in: webView)
            return
        }
        stage = .conversationMarker
        guard conversation.waitForExistence(timeout: 25) else {
            recordConversationCounts(in: webView)
            return
        }

        stage = .composer
        let views = webView.textViews.matching(editorName)
        let fields = webView.textFields.matching(editorName)
        guard wait(until: 25, for: {
            views.firstMatch.exists && views.firstMatch.isHittable || fields.firstMatch.exists && fields.firstMatch.isHittable
        }) else { return }
        let editor = views.firstMatch.exists && views.firstMatch.isHittable ? views : fields
        let empty = NSPredicate(format: "value == nil OR value == %@ OR value == placeholderValue", "")
        guard editor.matching(empty).firstMatch.exists else { return }
        guard matchingUserBubbles(in: webView) == 0 else { return }
        let softwareKeyboard = app.keyboards.firstMatch
        editor.firstMatch.tap()
        stage = .keyboard
        keyboard = softwareKeyboard.waitForExistence(timeout: 10)
        guard keyboard else { return }

        stage = .composer
        editor.firstMatch.typeText(message)
        let draft = NSPredicate(format: "value == %@", message)
        guard editor.matching(draft).firstMatch.exists else { return }
        stage = .send
        let hit = hittableSendButton(in: webView, within: 6, dismissAlerts: false, requireEnabled: true)
        let probe = probeSend(in: webView, app: app, hittable: hit, preferEnabled: true)
        control = probe
        keyboard = probe.keyboard
        guard keyboard else { stage = .keyboard; return }
        guard probe.sendMatches > 0, let button = probe.button else { verdict = .notFound; return }
        guard probe.enabled else { return }
        // Check again immediately before the one tap, and never dismiss the keyboard to recover.
        keyboard = softwareKeyboard.exists
        guard keyboard else { stage = .keyboard; return }
        if probe.hittable {
            tap = .hittable
            button.tap()
        } else {
            // A safe diagnostic fallback never taps through the keyboard or outside the WebView.
            guard probe.intersectsKeyboard == false, probe.insideViewport == true else {
                verdict = .covered
                return
            }
            tap = .coordinate
            probe.tapCoordinate(in: app)
        }

        stage = .confirmation
        // The web client clears the draft and adds a bubble optimistically. Back and re-enter
        // the same chat within the WebView: the route-local optimistic row is unmounted, but
        // the JS context and its in-flight POST survive. The returned chat can observe the
        // server's row when it arrives, including after a recovered draft is withdrawn.
        func hasSendEvidence() -> Bool {
            conversation.exists && editor.matching(empty).firstMatch.exists && matchingUserBubbles(in: webView) == 1
        }
        if tap == .coordinate { verdict = .covered }
        // Wait for the composer to react to the tap, but don't require the first bubble to
        // still be visible: even before going back, the reply may have scrolled it away.
        guard wait(until: 20, for: { conversation.exists && editor.matching(empty).firstMatch.exists }) else {
            sent = false
            return
        }
        let back = webView.buttons.matching(NSPredicate(format: "label == %@", "Back")).firstMatch
        guard back.exists, back.isHittable else { return }
        back.tap()
        guard wait(until: 15, for: { !conversation.exists }), openMainBot(in: webView) else { return }
        guard conversation.waitForExistence(timeout: 15) else { return }
        sent = confirmAfterReopen(in: webView, keyboard: softwareKeyboard, evidence: hasSendEvidence)
        if tap == .hittable && sent == true { verdict = .reachable }
    }

    /// A long reply may hide the user bubble just above the live tail. Look back through
    /// the transcript itself, then return to the tail so a slow acknowledgement can still
    /// appear on the next pass. Never scroll or dismiss the keyboard to enable a Send tap.
    private func confirmAfterReopen(in webView: XCUIElement, keyboard: XCUIElement, evidence: () -> Bool) -> Bool {
        let end = Date().addingTimeInterval(60)
        let upper = webView.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.27))
        let lower = webView.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.69))
        let tailButton = webView.buttons.matching(NSPredicate(format: "label == %@", "Scroll to latest")).firstMatch
        repeat {
            if wait(until: 2, for: evidence) { return true }
            guard !keyboard.exists else { continue }
            for _ in 0..<8 {
                if Date() >= end { return false }
                upper.press(forDuration: 0.05, thenDragTo: lower)
                if evidence() { return true }
            }
            if Date() < end, tailButton.exists && tailButton.isHittable {
                tailButton.tap()
            } else {
                for _ in 0..<8 {
                    if Date() >= end { return false }
                    lower.press(forDuration: 0.05, thenDragTo: upper)
                    if evidence() { return true }
                }
            }
        } while Date() < end
        return false
    }

    /// The Workbench renders user bubbles on the trailing (right, in this en-US run) side
    /// and agent messages on the left. WebKit does not expose data-message-id or the bubble's
    /// CSS classes in AX; admit just the exact attempt text on the user side of the open chat.
    /// Use the trailing edge, not the left edge: at large fonts a real user bubble can
    /// cross the viewport's midpoint. An exact echo in the leading-side column is not proof.
    private func matchingUserBubbles(in webView: XCUIElement) -> Int {
        let viewport = webView.frame
        guard !viewport.isEmpty else { return 0 }
        let match = NSPredicate(format: "label == %@ OR value == %@", message, message)
        return webView.staticTexts.matching(match).allElementsBoundByIndex.filter {
            let frame = $0.frame
            let trailingInset = viewport.maxX - frame.maxX
            let leadingInset = frame.minX - viewport.minX
            return !frame.isEmpty && viewport.contains(frame)
                && trailingInset <= max(52, viewport.width * 0.12) && trailingInset < leadingInset
        }.count
    }

    /// Use the App's own window, not the iPad panel or the test runner's screen. XCTest's
    /// accessibility frame reports screen coordinates in points; sample with no keyboard down
    /// over the window, so it measures the full portrait compatibility window on iPad.
    private func measureScreen(in app: XCUIApplication) -> Bool {
        let window = app.windows.firstMatch
        return wait(until: 10) {
            guard window.exists else { return false }
            let size = window.frame.size
            let w = size.width.rounded(), h = size.height.rounded()
            guard w.isFinite, h.isFinite, (1...4096).contains(w), (1...4096).contains(h), w < h else { return false }
            screen = (Int(w), Int(h))
            return true
        }
    }

    private var editorName: NSPredicate {
        NSPredicate(format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@ OR label CONTAINS %@",
                    "Message ", "Message ", " is on it")
    }

    private func conversationMarker(in webView: XCUIElement) -> XCUIElement {
        webView.buttons.matching(NSPredicate(format: "label ENDSWITH %@ OR label ENDSWITH %@",
                                             ", switch Bot", "，切换伙伴")).firstMatch
    }

    private func mainBotButtons(in webView: XCUIElement) -> XCUIElementQuery {
        webView.buttons.matching(NSPredicate(format: "label ENDSWITH %@ OR label ENDSWITH %@",
                                             ": tap to open, hold to speak", "：点一下打开对话，按住说话"))
    }

    /// Existence/count queries only; never read or print element labels.
    private func recordConversationCounts(in webView: XCUIElement) {
        guard webView.exists else {
            conversationCounts = (mainBot: 0, bar: 0)
            return
        }
        let mainBot = min(max(mainBotButtons(in: webView).count, 0), 9)
        let bar = min(max(webView.buttons.count, 0), 99)
        conversationCounts = (mainBot: mainBot, bar: bar)
    }

    private func openMainBot(in webView: XCUIElement) -> Bool {
        // The owner tab bar's center opens the Main Bot (the home composer is not the test).
        let mainBot = mainBotButtons(in: webView).firstMatch
        return wait(until: 25) {
            guard mainBot.exists, mainBot.isHittable else { return false }
            mainBot.tap()
            return true
        }
    }

    private func wait(until seconds: TimeInterval, for condition: () -> Bool) -> Bool {
        let end = Date().addingTimeInterval(seconds)
        repeat {
            if condition() { return true }
            Thread.sleep(forTimeInterval: 0.5)
        } while Date() < end
        return false
    }
}
