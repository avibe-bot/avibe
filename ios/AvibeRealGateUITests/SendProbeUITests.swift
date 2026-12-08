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

    func probeSend(in webView: XCUIElement, app: XCUIApplication, hittable: XCUIElement?) -> SendControlProbe {
        let matches = sendMatches(in: webView).filter { $0.exists }
        let chosen = hittable ?? matches.first(where: { $0.isEnabled }) ?? matches.first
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
        case config, signIn = "sign-in", openInstance = "open-instance", conversation, composer, keyboard, send, confirmation
    }
    private enum Tap: String { case hittable, coordinate, none }
    private enum Verdict: String { case reachable, covered, notFound = "not_found", blocked }

    // The editor is identified by its existing accessible name; comparisons of the fixed draft
    // and bubble are predicates evaluated by XCTest, never reads of value/label/text properties.
    private let message = "Keyboard probe."
    private var device: Device?
    private var stage: Stage = .config
    private var app: XCUIApplication?
    private var keyboard = false
    private var control: SendControlProbe?
    private var tap: Tap = .none
    private var sent: Bool?
    private var verdict: Verdict = .blocked

    override func tearDown() {
        if let device {
            func flag(_ value: Bool?) -> String { value.map { String($0) } ?? "unknown" }
            let blocked = verdict == .blocked ? " stage=\(stage.rawValue)" : ""
            print("[send-probe] device=\(device.rawValue) keyboard=\(keyboard) " +
                "send_found=\((control?.sendMatches ?? 0) > 0) send_enabled=\(control?.enabled ?? false) " +
                "send_hittable=\(control?.hittable ?? false) intersects_keyboard=\(flag(control?.intersectsKeyboard)) " +
                "inside_viewport=\(flag(control?.insideViewport)) tap=\(tap.rawValue) sent=\(flag(sent)) " +
                "verdict=\(verdict.rawValue)\(blocked)")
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
        stage = .signIn
        let app = XCUIApplication(bundleIdentifier: avibeBundleID)
        self.app = app
        app.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        app.launch()
        guard app.wait(for: .runningForeground, timeout: 30) else { return }
        let signIn = runPasswordSignInStage(in: app, config: config, deadline: deadline)
        guard (signIn["ok"] as? Bool) == true, (signIn["alreadySignedIn"] as? Bool) == false else { return }

        stage = .openInstance
        let open = runOpenInstanceStage(in: app, host: config.instanceHost, deadline: deadline)
        guard (open["ok"] as? Bool) == true else { return }
        let webView = app.webViews.firstMatch
        stage = .conversation
        let conversation = conversationMarker(in: webView)
        guard openMainBot(in: webView), conversation.waitForExistence(timeout: 25) else { return }

        stage = .composer
        let views = webView.textViews.matching(editorName)
        let fields = webView.textFields.matching(editorName)
        guard wait(until: 25, for: {
            views.firstMatch.exists && views.firstMatch.isHittable || fields.firstMatch.exists && fields.firstMatch.isHittable
        }) else { return }
        let editor = views.firstMatch.exists && views.firstMatch.isHittable ? views : fields
        let empty = NSPredicate(format: "value == nil OR value == %@ OR value == placeholderValue", "")
        guard editor.matching(empty).firstMatch.exists else { return }
        let bubble = webView.staticTexts.matching(NSPredicate(format: "label == %@ OR value == %@", message, message))
        let baseline = bubble.count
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
        let probe = probeSend(in: webView, app: app, hittable: hit)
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
        // The web client clears the draft and adds a bubble optimistically. The same proof must
        // survive a cold reopen, which discards the in-memory optimistic row.
        func hasSendEvidence() -> Bool {
            conversation.exists && editor.matching(empty).firstMatch.exists && bubble.count > baseline
        }
        let appeared = wait(until: 35, for: hasSendEvidence)
        if appeared {
            app.terminate()
            app.launch()
            guard app.wait(for: .runningForeground, timeout: 30),
                  openMainBot(in: webView, allowAlreadyOpen: true) else {
                if tap == .coordinate { verdict = .covered }
                return
            }
            sent = wait(until: 25, for: hasSendEvidence)
        } else {
            sent = false
        }
        if tap == .coordinate { verdict = .covered }
        else if sent == true { verdict = .reachable }
    }

    private var editorName: NSPredicate {
        NSPredicate(format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@ OR label CONTAINS %@",
                    "Message ", "Message ", " is on it")
    }

    private func conversationMarker(in webView: XCUIElement) -> XCUIElement {
        webView.buttons.matching(NSPredicate(format: "label ENDSWITH %@ OR label ENDSWITH %@",
                                             ", switch Bot", "，切换伙伴")).firstMatch
    }

    private func openMainBot(in webView: XCUIElement, allowAlreadyOpen: Bool = false) -> Bool {
        // The owner tab bar's center opens the Main Bot (the home composer is not the test).
        let mainBot = webView.buttons.matching(NSPredicate(format: "label ENDSWITH %@ OR label ENDSWITH %@",
                                                           ": tap to open, hold to speak", "：点一下打开对话，按住说话")).firstMatch
        let conversation = conversationMarker(in: webView)
        return wait(until: 35) {
            if allowAlreadyOpen && conversation.exists { return true }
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
