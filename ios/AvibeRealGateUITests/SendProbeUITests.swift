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
    /// Fixed canonical order of known Workbench/ChatPage chrome controls (existence queries only).
    enum KnownBarKind: String {
        case back, switchBot = "switch-bot", actions, attach, voice, send
        case mainBot = "main-bot", new, inbox, workbench, projects, capabilities, apps, settings, account
    }

    /// Fixed-order existence predicates for known Workbench/ChatPage chrome controls only.
    /// Never enumerates or reads arbitrary button labels from user content.
    var knownBarControls: [(KnownBarKind, NSPredicate)] {
        [
            (.back, NSPredicate(format: "label == %@ OR label == %@ OR label == %@",
                                "Back", "Back to Inbox", "Back to providers")),
            (.switchBot, NSPredicate(format: "label ENDSWITH %@ OR label ENDSWITH %@",
                                     ", switch Bot", "，切换伙伴")),
            (.actions, NSPredicate(format: "label == %@", "Session actions")),
            (.attach, NSPredicate(format: "label == %@", "Attach files")),
            (.voice, NSPredicate(format: "label == %@ OR label == %@ OR label == %@",
                                 "Voice input", "Finish recording", "Cancel recording")),
            (.send, NSPredicate(format: "label == %@ OR label == %@ OR label == %@",
                                "Send", "Send to queue", "Stop")),
            (.mainBot, NSPredicate(format: "label ENDSWITH %@ OR label ENDSWITH %@",
                                   ": tap to open, hold to speak", "：点一下打开对话，按住说话")),
            (.new, NSPredicate(format: "label == %@ OR label == %@", "New", "New chat")),
            (.inbox, NSPredicate(format: "label == %@ OR label MATCHES %@", "Inbox", "^Inbox [0-9]+\\+?$")),
            (.workbench, NSPredicate(format: "label == %@", "Workbench")),
            (.projects, NSPredicate(format: "label == %@", "Projects")),
            (.capabilities, NSPredicate(format: "label == %@", "Capabilities")),
            (.apps, NSPredicate(format: "label == %@", "Apps")),
            (.settings, NSPredicate(format: "label == %@ OR label == %@ OR label == %@",
                                    "Settings", "Settings…", "More Settings")),
            (.account, NSPredicate(format: "label == %@ OR label == %@ OR label == %@ OR label BEGINSWITH %@ OR label ENDSWITH %@",
                                   "Account", "Account and Avibes", "Sign out", "Account (",
                                   ", current instance. Switch instance")),
        ]
    }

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
    private typealias BarKind = KnownBarKind
    private struct PageDiagnostics {
        let barKinds: [BarKind]
        let composerExists: Bool
        let keyboardUp: Bool

        var barKindsToken: String {
            barKinds.isEmpty ? "none" : barKinds.prefix(9).map(\.rawValue).joined(separator: ",")
        }
    }
    private struct HeartbeatSnapshot {
        var device: Device?
        var stage: Stage = .config
        var screen = (w: 0, h: 0)
        var conversationMarkerSeen = false
        var finished = false
    }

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
    private var conversationMarkerSeen = false
    private var conversationCounts: (mainBot: Int, bar: Int)?
    private var pageDiagnostics: PageDiagnostics?
    private var keyboard = false
    private var control: SendControlProbe?
    private var tap: Tap = .none
    private var sent: Bool?
    private var verdict: Verdict = .blocked
    private let heartbeatLock = NSLock()
    private var heartbeatState = HeartbeatSnapshot()
    private var heartbeatTimer: DispatchSourceTimer?

    private func setStage(_ newStage: Stage) {
        stage = newStage
        heartbeatLock.lock()
        heartbeatState.stage = newStage
        heartbeatLock.unlock()
    }

    private func markConversationMarkerSeen() {
        conversationMarkerSeen = true
        heartbeatLock.lock()
        heartbeatState.conversationMarkerSeen = true
        heartbeatLock.unlock()
    }

    private func startHeartbeatTimer(path: String) {
        let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
        timer.schedule(deadline: .now() + .seconds(480))
        timer.setEventHandler { [weak self] in
            self?.writeHeartbeat(to: path)
        }
        heartbeatTimer = timer
        timer.resume()
    }

    private func stopHeartbeatTimer() {
        heartbeatLock.lock()
        heartbeatState.finished = true
        heartbeatLock.unlock()
        heartbeatTimer?.cancel()
        heartbeatTimer = nil
    }

    private func writeHeartbeat(to path: String) {
        heartbeatLock.lock()
        let snap = heartbeatState
        heartbeatLock.unlock()
        guard !snap.finished, let device = snap.device else { return }
        let marker = snap.stage == .conversationMarker ? false : snap.conversationMarkerSeen
        let line = "[send-probe] device=\(device.rawValue) keyboard=false send_found=false send_enabled=false " +
            "send_hittable=false intersects_keyboard=unknown inside_viewport=unknown tap=none sent=unknown " +
            "screen_w=\(snap.screen.w) screen_h=\(snap.screen.h) conversation_marker=\(marker) " +
            "verdict=blocked stage=\(snap.stage.rawValue)\n"
        try? Data(line.utf8).write(to: URL(fileURLWithPath: path), options: .atomic)
    }

    override func tearDown() {
        stopHeartbeatTimer()
        if let device {
            func flag(_ value: Bool?) -> String { value.map { String($0) } ?? "unknown" }
            let blocked: String
            if verdict == .blocked {
                switch stage {
                case .mainBotTab:
                    if let counts = conversationCounts {
                        blocked = " stage=\(stage.rawValue) main_bot_buttons=\(counts.mainBot) bar_buttons=\(counts.bar)"
                    } else {
                        blocked = " stage=\(stage.rawValue)"
                    }
                case .conversationMarker:
                    if let counts = conversationCounts, let diag = pageDiagnostics {
                        blocked = " stage=\(stage.rawValue) main_bot_buttons=\(counts.mainBot) bar_buttons=\(counts.bar) " +
                            "bar_kinds=\(diag.barKindsToken) composer_exists=\(diag.composerExists) keyboard_up=\(diag.keyboardUp)"
                    } else {
                        blocked = " stage=\(stage.rawValue)"
                    }
                case .composer:
                    if let diag = pageDiagnostics {
                        blocked = " stage=\(stage.rawValue) bar_kinds=\(diag.barKindsToken) " +
                            "composer_exists=\(diag.composerExists) keyboard_up=\(diag.keyboardUp)"
                    } else {
                        blocked = " stage=\(stage.rawValue)"
                    }
                default:
                    blocked = " stage=\(stage.rawValue)"
                }
            } else {
                blocked = ""
            }
            let marker = (verdict == .blocked && stage == .conversationMarker) ? false : conversationMarkerSeen
            print("[send-probe] device=\(device.rawValue) keyboard=\(keyboard) " +
                "send_found=\((control?.sendMatches ?? 0) > 0) send_enabled=\(control?.enabled ?? false) " +
                "send_hittable=\(control?.hittable ?? false) intersects_keyboard=\(flag(control?.intersectsKeyboard)) " +
                "inside_viewport=\(flag(control?.insideViewport)) tap=\(tap.rawValue) sent=\(flag(sent)) " +
                "screen_w=\(screen.w) screen_h=\(screen.h) conversation_marker=\(marker) " +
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
        heartbeatLock.lock()
        heartbeatState.device = device
        heartbeatLock.unlock()
        if let heartbeatPath = env["SEND_PROBE_HEARTBEAT"] ?? env["TEST_RUNNER_SEND_PROBE_HEARTBEAT"],
           !heartbeatPath.isEmpty {
            startHeartbeatTimer(path: heartbeatPath)
        }
        let config = loadConfigOrFail()
        // Cooperative 6-minute deadline ahead of the 480 s heartbeat and 540 s shell cap.
        let deadline = Date().addingTimeInterval(6 * 60)
        func hasTime() -> Bool { deadline.timeIntervalSinceNow > 0 }
        func budget(_ cap: TimeInterval) -> TimeInterval { max(0, min(cap, deadline.timeIntervalSinceNow)) }

        setStage(.geometry)
        guard hasTime() else { return }
        let app = XCUIApplication(bundleIdentifier: avibeBundleID)
        self.app = app
        app.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        app.launch()
        guard app.wait(for: .runningForeground, timeout: budget(30)), measureScreen(in: app, deadline: deadline) else { return }

        setStage(.signIn)
        guard hasTime() else { return }
        let signIn = runPasswordSignInStage(in: app, config: config, deadline: deadline)
        guard (signIn["ok"] as? Bool) == true, (signIn["alreadySignedIn"] as? Bool) == false else { return }

        setStage(.openInstance)
        guard hasTime() else { return }
        let open = runOpenInstanceStage(in: app, host: config.instanceHost, deadline: deadline)
        guard (open["ok"] as? Bool) == true else { return }

        let webView = app.webViews.firstMatch
        let conversation = conversationMarker(in: webView)
        setStage(.mainBotTab)
        guard hasTime() else { return }
        guard openMainBot(in: webView, deadline: deadline) else {
            recordConversationCounts(in: webView)
            return
        }

        // Verify we actually navigated onto ChatPage (header Back present, Main Bot tab hidden)
        // before touching any composer. MainBotHome shares the `Message …` editor name and posts
        // to the same session, so typing or sending from Home must never count as evidence.
        setStage(.composer)
        guard hasTime() else { return }
        let views = webView.textViews.matching(editorName)
        let fields = webView.textFields.matching(editorName)
        var onConversationPage = false
        let editorReady = wait(until: budget(25)) {
            guard self.isOnConversationPage(in: webView) else { return false }
            onConversationPage = true
            if conversation.exists { self.markConversationMarkerSeen() }
            return views.firstMatch.exists && views.firstMatch.isHittable
                || fields.firstMatch.exists && fields.firstMatch.isHittable
        }
        if !onConversationPage { onConversationPage = isOnConversationPage(in: webView) }
        if onConversationPage, conversation.exists { markConversationMarkerSeen() }
        guard onConversationPage, editorReady else {
            if !onConversationPage || !conversationMarkerSeen {
                setStage(.conversationMarker)
                recordPageDiagnostics(in: webView, app: app, includeConversationCounts: true)
            } else {
                recordPageDiagnostics(in: webView, app: app, includeConversationCounts: false)
            }
            return
        }
        let editor = views.firstMatch.exists && views.firstMatch.isHittable ? views : fields
        let empty = NSPredicate(format: "value == nil OR value == %@ OR value == placeholderValue", "")
        guard editor.matching(empty).firstMatch.exists else {
            recordPageDiagnostics(in: webView, app: app, includeConversationCounts: false)
            return
        }
        guard matchingUserBubbles(in: webView) == 0 else {
            recordPageDiagnostics(in: webView, app: app, includeConversationCounts: false)
            return
        }
        guard isOnConversationPage(in: webView) else {
            if !conversationMarkerSeen { setStage(.conversationMarker) }
            recordPageDiagnostics(in: webView, app: app, includeConversationCounts: !conversationMarkerSeen)
            return
        }
        let softwareKeyboard = app.keyboards.firstMatch
        editor.firstMatch.tap()

        setStage(.keyboard)
        guard hasTime() else { return }
        keyboard = softwareKeyboard.waitForExistence(timeout: budget(10))
        guard keyboard else { return }

        setStage(.composer)
        guard hasTime() else { return }
        guard isOnConversationPage(in: webView) else {
            if !conversationMarkerSeen { setStage(.conversationMarker) }
            recordPageDiagnostics(in: webView, app: app, includeConversationCounts: !conversationMarkerSeen)
            return
        }
        editor.firstMatch.typeText(message)
        let draft = NSPredicate(format: "value == %@", message)
        guard editor.matching(draft).firstMatch.exists else {
            recordPageDiagnostics(in: webView, app: app, includeConversationCounts: false)
            return
        }

        setStage(.send)
        guard hasTime() else { return }
        guard isOnConversationPage(in: webView) else { return }
        let hit = hittableSendButton(in: webView, within: budget(6), dismissAlerts: false, requireEnabled: true)
        let probe = probeSend(in: webView, app: app, hittable: hit, preferEnabled: true)
        control = probe
        keyboard = probe.keyboard
        guard keyboard else { setStage(.keyboard); return }
        guard probe.sendMatches > 0, let button = probe.button else { verdict = .notFound; return }
        guard probe.enabled else { return }
        // Check again immediately before the one tap, and never dismiss the keyboard to recover.
        keyboard = softwareKeyboard.exists
        guard keyboard else { setStage(.keyboard); return }
        guard isOnConversationPage(in: webView) else { return }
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
            verdict = .covered
            probe.tapCoordinate(in: app)
        }

        setStage(.confirmation)
        guard hasTime() else { return }
        if conversation.exists { markConversationMarkerSeen() }
        let useMarker = conversationMarkerSeen
        let back = backButton(in: webView)
        func inConversation() -> Bool {
            isOnConversationPage(in: webView) && (!useMarker || conversation.exists)
        }
        // The web client clears the draft and adds a bubble optimistically. Back and re-enter
        // the same chat within the WebView: the route-local optimistic row is unmounted, but
        // the JS context and its in-flight POST survive. The returned chat can observe the
        // server's row when it arrives, including after a recovered draft is withdrawn.
        func hasSendEvidence() -> Bool {
            inConversation() && editor.matching(empty).firstMatch.exists && matchingUserBubbles(in: webView) == 1
        }
        // Wait for the composer to react to the tap, but don't require the first bubble to
        // still be visible: even before going back, the reply may have scrolled it away.
        guard wait(until: budget(20), for: { inConversation() && editor.matching(empty).firstMatch.exists }) else {
            if hasTime() { sent = false }
            return
        }
        guard hasTime() else { return }
        guard back.exists, back.isHittable else { return }
        back.tap()
        guard wait(until: budget(15), for: { !back.exists && (!useMarker || !conversation.exists) }),
              openMainBot(in: webView, deadline: deadline) else { return }
        guard wait(until: budget(15), for: {
            inConversation() && (views.firstMatch.exists || fields.firstMatch.exists)
        }) else { return }
        guard hasTime() else { return }
        sent = confirmAfterReopen(in: webView, keyboard: softwareKeyboard, deadline: deadline, evidence: hasSendEvidence)
        if tap == .hittable && sent == true { verdict = .reachable }
    }

    /// A long reply may hide the user bubble just above the live tail. Look back through
    /// the transcript itself, then return to the tail so a slow acknowledgement can still
    /// appear on the next pass. Never scroll or dismiss the keyboard to enable a Send tap.
    private func confirmAfterReopen(
        in webView: XCUIElement,
        keyboard: XCUIElement,
        deadline: Date,
        evidence: () -> Bool
    ) -> Bool? {
        let end = min(Date().addingTimeInterval(60), deadline)
        let upper = webView.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.27))
        let lower = webView.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.69))
        let tailButton = webView.buttons.matching(NSPredicate(format: "label == %@", "Scroll to latest")).firstMatch
        repeat {
            if wait(until: max(0, min(2, end.timeIntervalSinceNow)), for: evidence) { return true }
            if Date() >= end { break }
            guard !keyboard.exists else { continue }
            for _ in 0..<8 {
                if Date() >= end { break }
                upper.press(forDuration: 0.05, thenDragTo: lower)
                if evidence() { return true }
            }
            if Date() >= end { break }
            if tailButton.exists && tailButton.isHittable {
                tailButton.tap()
            } else {
                for _ in 0..<8 {
                    if Date() >= end { break }
                    lower.press(forDuration: 0.05, thenDragTo: upper)
                    if evidence() { return true }
                }
            }
        } while Date() < end
        return Date() >= deadline ? nil : false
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
    private func measureScreen(in app: XCUIApplication, deadline: Date) -> Bool {
        let window = app.windows.firstMatch
        return wait(until: max(0, min(10, deadline.timeIntervalSinceNow))) {
            guard window.exists else { return false }
            let size = window.frame.size
            let w = size.width.rounded(), h = size.height.rounded()
            guard w.isFinite, h.isFinite, (1...4096).contains(w), (1...4096).contains(h), w < h else { return false }
            screen = (Int(w), Int(h))
            heartbeatLock.lock()
            heartbeatState.screen = screen
            heartbeatLock.unlock()
            return true
        }
    }

    private var editorName: NSPredicate {
        NSPredicate(format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@ OR label CONTAINS %@",
                    "Message ", "Message ", " is on it")
    }

    private func backButton(in webView: XCUIElement) -> XCUIElement {
        webView.buttons.matching(NSPredicate(format: "label == %@", "Back")).firstMatch
    }

    /// Distinguishes ChatPage from MainBotHome: ChatPage renders the header Back button and hides
    /// WorkbenchMobileTabBar (no Main Bot tab); MainBotHome has no Back button and keeps the tab bar.
    private func isOnConversationPage(in webView: XCUIElement) -> Bool {
        backButton(in: webView).exists && !mainBotButtons(in: webView).firstMatch.exists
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

    private func recordPageDiagnostics(in webView: XCUIElement, app: XCUIApplication, includeConversationCounts: Bool) {
        let keyboardUp = app.keyboards.firstMatch.exists
        guard webView.exists else {
            if includeConversationCounts { conversationCounts = (mainBot: 0, bar: 0) }
            pageDiagnostics = PageDiagnostics(barKinds: [], composerExists: false, keyboardUp: keyboardUp)
            return
        }
        let bar = min(max(webView.buttons.count, 0), 99)
        if includeConversationCounts {
            let mainBot = min(max(mainBotButtons(in: webView).count, 0), 9)
            conversationCounts = (mainBot: mainBot, bar: bar)
        }
        let kinds: [BarKind] = bar == 0 ? [] : Array(knownBarControls.compactMap { kind, predicate in
            webView.buttons.matching(predicate).firstMatch.exists ? kind : nil
        }.prefix(9))
        let composerExists = webView.textViews.matching(editorName).firstMatch.exists
            || webView.textFields.matching(editorName).firstMatch.exists
        pageDiagnostics = PageDiagnostics(barKinds: kinds, composerExists: composerExists, keyboardUp: keyboardUp)
    }

    private func openMainBot(in webView: XCUIElement, deadline: Date) -> Bool {
        // The owner tab bar's center opens the Main Bot (the home composer is not the test).
        let mainBot = mainBotButtons(in: webView).firstMatch
        return wait(until: max(0, min(25, deadline.timeIntervalSinceNow))) {
            guard mainBot.exists, mainBot.isHittable else { return false }
            mainBot.tap()
            return true
        }
    }

    private func wait(until seconds: TimeInterval, for condition: () -> Bool) -> Bool {
        guard seconds > 0 else { return false }
        let end = Date().addingTimeInterval(seconds)
        repeat {
            if condition() { return true }
            let remaining = end.timeIntervalSinceNow
            if remaining <= 0 { break }
            Thread.sleep(forTimeInterval: min(0.5, remaining))
        } while Date() < end
        return false
    }
}
