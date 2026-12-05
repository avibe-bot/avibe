import Foundation
import XCTest

/// A one-off screen recording of the Apple Health flow for the App Review notes
/// (`ios-health-recording.yml`), in two phases run by separate `xcodebuild` invocations,
/// each selecting its own test class:
///
/// - `HealthRecordingSetupUITests` / `testRecordingSetup` (not recorded, the only phase that receives credentials):
///   seeds yesterday's deterministic Health day, signs in with the CI account and opens
///   the target instance, then leaves Avibe signed in.
/// - `HealthRecordedFlowUITests` / `testRecordedHealthFlow` (recorded by `simctl io recordVideo`, no credentials):
///   in the Main Bot's conversation asks to connect Apple Health, taps the card, holds
///   on the App's consent sheet, allows the iOS Health sheet, waits for the sync, asks
///   about sleep and steps and waits for the answer, then clears the Health data in
///   Settings > Devices.
///
/// No screenshots and no accessibility dumps: the only attachment is the report of step
/// timings and screen samples. Settings > Devices shows the account's address, so phase B
/// samples the screen often and records the frame of every element whose label or value
/// contains "@" (rectangles and times only, never text), and whether one of them is the
/// device dialog's sign-out line; the workflow blacks those areas out of the video, cuts it
/// to the first and last samples, and fails unless the sampler saw the address on the
/// Devices page and in the dialog. The Agent's reply is never printed (it
/// may carry Health numbers); the log says only whether it matched. Every label below is the shipped English string; its
/// catalog key (`ui/src/i18n/en.json`, or `ios/Avibe/Resources/Localizable.xcstrings`
/// for the native sheet) is quoted beside it.

private func epoch(_ date: Date) -> Double {
    (date.timeIntervalSince1970 * 1000).rounded() / 1000
}

// MARK: - Phase A (not recorded)

final class HealthRecordingSetupUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    private let foregroundBound: TimeInterval = 30
    private var timings: [[String: Any]] = []

    override func tearDown() {
        // `tearDown` still runs after a failure stops the test, so the timings always reach the log.
        let report: [String: Any] = ["phase": "setup", "steps": timings]
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]),
           let text = String(data: data, encoding: .utf8) {
            print("HEALTH_RECORDING_TIMINGS_BEGIN\n\(text)\nHEALTH_RECORDING_TIMINGS_END")
        }
        attachJSON(report, named: "health-recording-timings")
        super.tearDown()
    }

    func testRecordingSetup() {
        let config = loadConfigOrFail()
        let deadline = Date().addingTimeInterval(TimeInterval(config.timeoutMinutes * 60))

        step("seed-health-day") {
            let seed = runHealthSeedStage(deadline: deadline, allowRetry: true)
            guard (seed["ok"] as? Bool) == true else {
                XCTFail("Phase A (setup): the Health seed helper did not write the sample day")
                return
            }
        }

        let avibe = XCUIApplication(bundleIdentifier: avibeBundleID)
        avibe.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        avibe.launch()
        guard avibe.wait(for: .runningForeground, timeout: foregroundBound) else {
            XCTFail("Phase A (setup): Avibe did not reach runningForeground within \(Int(foregroundBound))s")
            return
        }
        step("sign-in") {
            let result = runPasswordSignInStage(in: avibe, config: config, deadline: deadline)
            guard (result["ok"] as? Bool) == true else {
                XCTFail("Phase A (setup): password sign-in did not finish")
                return
            }
        }
        step("open-instance") {
            let result = runOpenInstanceStage(
                in: avibe, host: config.instanceHost, deadline: deadline, reopenOnceOnSignIn: true
            )
            guard (result["ok"] as? Bool) == true else {
                XCTFail("Phase A (setup): the target instance did not open")
                return
            }
        }
        // Avibe stays signed in; phase B opens it again without resetting its state.
    }

    private func step(_ name: String, _ body: () -> Void) {
        let start = Date()
        let index = timings.count
        timings.append(["step": name, "startEpoch": epoch(start), "ok": false])
        body()
        timings[index]["endEpoch"] = epoch(Date())
        timings[index]["seconds"] = roundElapsed(since: start)
        timings[index]["ok"] = true
    }
}

// MARK: - Phase B (recorded)

final class HealthRecordedFlowUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    /// Every polling tick of phase B, including the shared stages', samples the screen.
    override func observeScreen() {
        screenTexts()
    }

    /// Named bounds of every wait in the recorded flow.
    private enum Bound {
        static let foreground: TimeInterval = 30
        static let runtimeReady: TimeInterval = 120
        static let composer: TimeInterval = 60
        static let authorizeCard: TimeInterval = 150
        static let consentSheet: TimeInterval = 30
        static let healthConnected: TimeInterval = 120
        /// The real gate's proven foreground dwell for the upload after the Health sheet.
        static let uploadDwell: TimeInterval = 45
        static let agentIdle: TimeInterval = 60
        static let agentReply: TimeInterval = 150
        static let replySettle: TimeInterval = 30
        static let navigation: TimeInterval = 45
        static let devicesRow: TimeInterval = 60
        static let clearResult: TimeInterval = 30
        /// How long to look for a hittable "Send" button after typing, and again after the one
        /// keyboard-dismiss recovery.
        static let sendButton: TimeInterval = 10
        static let sendRecovery: TimeInterval = 5
    }

    /// Short deliberate pauses so a person can follow the video.
    private enum Pause {
        static let step: TimeInterval = 1.2
        static let beforeTap: TimeInterval = 0.8
        static let consentHold: TimeInterval = 2.5
        static let resultHold: TimeInterval = 3
    }

    private let connectRequest = "Connect my Apple Health."
    private let sleepStepsQuestion = "How did I sleep this week, and how many steps did I take yesterday?"

    private var timings: [[String: Any]] = []
    /// Phase B's screen samples: epoch seconds and the frames (points) of elements showing "@".
    private var screenSamples: [[String: Any]] = []
    private var screenPoints: [Double] = []
    private lazy var recordedApp = XCUIApplication(bundleIdentifier: avibeBundleID)

    override func tearDown() {
        // `tearDown` still runs after a failure stops the test, so the timings always reach the log.
        let report: [String: Any] = ["phase": "recorded", "steps": timings, "screen": screenPoints, "samples": screenSamples]
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]),
           let text = String(data: data, encoding: .utf8) {
            print("HEALTH_RECORDING_TIMINGS_BEGIN\n\(text)\nHEALTH_RECORDING_TIMINGS_END")
        }
        attachJSON(report, named: "health-recording-timings")
        super.tearDown()
    }

    func testRecordedHealthFlow() {
        let config = loadConfigOrFail(requireCredentials: false)
        let deadline = Date().addingTimeInterval(TimeInterval(config.timeoutMinutes * 60))
        let avibe = recordedApp
        let webView = avibe.webViews.firstMatch
        // The positive control depends on this rule; prove it on every run (Linux cannot run it).
        guard Self.namesAccount(["This device is signed out of ci.bot", "@", "x.com and can no longer open your Avibe."]),
              Self.namesAccount(["This device is signed out of ci@x.com and can no longer open your Avibe."]),
              !Self.namesAccount(["Clear Health data"]) else {
            XCTFail("Phase B (self-test): the sign-out line rule is wrong")
            return
        }

        step("01-open-runtime") {
            // `activate`, not `launch`: the App keeps the signed-in state phase A left.
            avibe.activate()
            guard avibe.wait(for: .runningForeground, timeout: Bound.foreground) else {
                XCTFail("Phase B (open-runtime): Avibe did not reach runningForeground within \(Int(Bound.foreground))s")
                return
            }
            waitForRuntimeHome(in: avibe, host: config.instanceHost, deadline: deadline)
        }
        pause(Pause.step)

        step("02-ask-to-connect") {
            send(connectRequest, in: webView, what: "connect request")
        }

        step("03-authorize-card") {
            openConsentFromConversation(in: avibe)
        }

        step("04-consent-and-health-sheet") {
            // Hold on the App's own sheet so the video shows the destination instance and the data types.
            pause(Pause.consentHold)
            let result = handleHealthConnect(in: avibe, index: 1, deadline: deadline)
            guard (result["ok"] as? Bool) == true else {
                XCTFail("Phase B (consent): the consent sheet and the iOS Health sheet did not complete")
                return
            }
        }

        step("05-sync-finished") {
            waitForHealthConnected(in: avibe)
        }
        pause(Pause.step)

        step("06-ask-sleep-and-steps") {
            // Let the Agent finish its own turn about the sync first, so its text is not taken for the answer.
            _ = waitForComposerIdle(in: webView, within: Bound.agentIdle)
            let before = replyCandidates(in: webView)
            send(sleepStepsQuestion, in: webView, what: "sleep and steps question")
            waitForAgentReply(in: webView, excluding: before)
        }
        pause(Pause.resultHold)

        step("07-open-this-iphone") {
            openThisDeviceInSettings(in: avibe)
        }

        step("08-clear-health-data") {
            clearHealthData(in: avibe)
        }
        pause(Pause.resultHold)
        // The workflow cuts the video here: nothing after the last sample is kept.
        screenTexts()
    }

    // MARK: - Recorded steps

    /// Waits until the instance's runtime page shows a composer, opening the instance first
    /// if the relaunched App lands on its instance list. Sign-in must never be recorded.
    private func waitForRuntimeHome(in app: XCUIApplication, host: String, deadline: Date) {
        let webView = app.webViews.firstMatch
        let readyDeadline = Date().addingTimeInterval(Bound.runtimeReady)
        var openedFromList = false
        while Date() < readyDeadline {
            _ = dismissSystemAlertsIfPresent()
            // auth onboarding: "Continue with email", "Sign in with password", password field.
            if webView.buttons["Continue with email"].firstMatch.exists
                || webView.buttons["Sign in with password"].firstMatch.exists
                || webView.secureTextFields.firstMatch.exists {
                XCTFail("Phase B (open-runtime): Avibe is not signed in; testRecordingSetup must run first")
                return
            }
            if !openedFromList && isOnInstancesOrEmptyScreen(in: webView) {
                let result = runOpenInstanceStage(in: app, host: host, deadline: deadline)
                guard (result["ok"] as? Bool) == true else {
                    XCTFail("Phase B (open-runtime): the target instance did not open from the instance list")
                    return
                }
                openedFromList = true
                continue
            }
            if composer(in: webView) != nil {
                return
            }
            Thread.sleep(forTimeInterval: 0.5)
        }
        XCTFail("Phase B (open-runtime): no Main Bot composer within \(Int(Bound.runtimeReady))s")
    }

    // workbench.home.placeholder / bots.conversation.placeholder: "Message {{name}}…";
    // voice.composer.botPlaceholder: "Message {{name}}, or hold to talk".
    private let idleComposer = NSPredicate(format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@", "Message ", "Message ")
    // bots.conversation.working: "{{name}} is on it — you can keep talking…".
    private let busyComposer = NSPredicate(format: "label CONTAINS %@ OR placeholderValue CONTAINS %@", " is on it", " is on it")

    /// The Main Bot's composer, on the home or in its conversation.
    private func composer(in webView: XCUIElement) -> XCUIElement? {
        let either = NSCompoundPredicate(orPredicateWithSubpredicates: [idleComposer, busyComposer])
        for query in [webView.textViews, webView.textFields] {
            let match = query.matching(either).firstMatch
            if match.exists { return match }
        }
        return nil
    }

    /// Whether the Main Bot has no turn running (its composer shows the idle placeholder).
    private func waitForComposerIdle(in webView: XCUIElement, within seconds: TimeInterval) -> Bool {
        let idleDeadline = Date().addingTimeInterval(seconds)
        while Date() < idleDeadline {
            if composerState(in: webView) == .idle { return true }
            Thread.sleep(forTimeInterval: 1)
        }
        print("[health-recording] composer still busy after \(Int(seconds))s; continuing")
        return false
    }

    private func logSendFailureState(in webView: XCUIElement) {
        let match = composer(in: webView)
        let composerFound = match != nil
        let composerHittable = match?.isHittable ?? false
        let keyboardExists = recordedApp.keyboards.firstMatch.exists
        let sendButton = webView.buttons["Send"].firstMatch
        let sendExists = sendButton.exists
        let sendHittable = sendExists && sendButton.isHittable
        print(
            "[health-recording] send failure state: composerFound=\(composerFound) " +
            "composerHittable=\(composerHittable) keyboardExists=\(keyboardExists) " +
            "sendExists=\(sendExists) sendHittable=\(sendHittable)"
        )
    }

    private func send(_ text: String, in webView: XCUIElement, what: String) {
        let composerDeadline = Date().addingTimeInterval(Bound.composer)
        var field: XCUIElement?
        while Date() < composerDeadline {
            _ = dismissSystemAlertsIfPresent()
            if let match = composer(in: webView), match.isHittable {
                field = match
                break
            }
            Thread.sleep(forTimeInterval: 0.5)
        }
        guard let field else {
            logSendFailureState(in: webView)
            XCTFail("Phase B (\(what)): the Main Bot composer was not hittable within \(Int(Bound.composer))s")
            return
        }
        field.tap()
        pause(Pause.beforeTap)
        field.typeText(text)
        pause(Pause.step)
        // chat.compose.send: "Send".
        var sendButton = hittableSendButton(in: webView, within: Bound.sendButton)
        // The keyboard is up: say where Send is, hittable or not, before anything else changes.
        var probe = probeSend(in: webView, hittable: sendButton)
        var recovery = "none"
        if sendButton == nil {
            logSendFailureState(in: webView)
            logSendMatches(in: webView)
            // One bounded recovery: hide the keyboard with its own "Hide keyboard" key, which only
            // exists on some layouts and sends nothing; no tap elsewhere, no Return (it can send).
            let hide = recordedApp.keyboards.buttons["Hide keyboard"].firstMatch
            if hide.exists && hide.isHittable {
                hide.tap()
                recovery = "tried"
                sendButton = hittableSendButton(in: webView, within: Bound.sendRecovery)
                // The page can lay out again without the keyboard: the decision uses the latest frames.
                probe = probeSend(in: webView, hittable: sendButton)
            }
        }
        print("[health-recording] sendRecovery=\(recovery)")
        if let sendButton {
            sendButton.tap()
            pause(Pause.step)
            return
        }
        if recovery == "tried" {
            logSendMatches(in: webView)
        }
        // Not hittable. XCUITest often says so of a control that is tappable inside a web view, so
        // the frames decide: a coordinate tap only when Send is clear of the keyboard and inside the
        // web view; a covered or off-screen Send stops the run and is not tapped blindly.
        guard probe.sendMatches > 0 else {
            XCTFail("Phase B (\(what)): the 'Send' button was not hittable")
            return
        }
        if probe.intersectsKeyboard {
            XCTFail("Phase B (\(what)): the Send button is covered by the keyboard")
            return
        }
        guard probe.insideViewport else {
            XCTFail("Phase B (\(what)): the Send button is outside the visible viewport")
            return
        }
        // Element frames are in the screen's point space; the App's coordinate (0, 0) is its own
        // top-left corner, so the App's origin is subtracted.
        let origin = recordedApp.frame.origin
        recordedApp.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0))
            .withOffset(CGVector(dx: probe.sendFrame.midX - origin.x, dy: probe.sendFrame.midY - origin.y))
            .tap()
        print("[health-recording] sendTap=coordinate")
        pause(Pause.step)
    }

    private struct SendProbe {
        var sendMatches: Int
        var hittable: Bool
        var intersectsKeyboard: Bool
        var insideViewport: Bool
        var sendFrame: CGRect
    }

    /// Frames as `x;y;w;h` whole points: the public log filter has no comma.
    private func frameText(_ frame: CGRect) -> String {
        [frame.minX, frame.minY, frame.width, frame.height]
            .map { String($0.isFinite ? Int($0.rounded()) : 0) }
            .joined(separator: ";")
    }

    /// Closed alphabet: booleans and integers only. Uses the hittable match, else the first one.
    private func probeSend(in webView: XCUIElement, hittable: XCUIElement?) -> SendProbe {
        let matches = sendMatches(in: webView)
        let chosen = hittable ?? matches.first
        let sendFrame = chosen?.frame ?? .zero
        let keyboard = recordedApp.keyboards.firstMatch
        let keyboardFrame = keyboard.exists ? keyboard.frame : .zero
        let viewportFrame = webView.frame
        let intersectsKeyboard = keyboard.exists && sendFrame.intersects(keyboardFrame)
        let insideViewport = !sendFrame.isEmpty && viewportFrame.contains(sendFrame)
        let result = SendProbe(
            sendMatches: matches.count,
            hittable: hittable != nil,
            intersectsKeyboard: intersectsKeyboard,
            insideViewport: insideViewport,
            sendFrame: sendFrame
        )
        print(
            "[health-recording] send probe: sendMatches=\(result.sendMatches) hittable=\(result.hittable) " +
            "intersectsKeyboard=\(result.intersectsKeyboard) insideViewport=\(result.insideViewport) " +
            "sendFrame=\(frameText(sendFrame)) keyboardFrame=\(frameText(keyboardFrame)) " +
            "viewportFrame=\(frameText(viewportFrame))"
        )
        return result
    }

    /// Every button labelled "Send" is checked, not just the first match (a page can hold more
    /// than one, and the first can be off screen or covered); polls every 0.5 s for up to `seconds`
    /// and returns the first hittable one.
    private func hittableSendButton(in webView: XCUIElement, within seconds: TimeInterval) -> XCUIElement? {
        let end = Date().addingTimeInterval(seconds)
        repeat {
            _ = dismissSystemAlertsIfPresent()
            if let hit = sendMatches(in: webView).first(where: { $0.isHittable }) {
                return hit
            }
            Thread.sleep(forTimeInterval: 0.5)
        } while Date() < end
        return nil
    }

    private func sendMatches(in webView: XCUIElement) -> [XCUIElement] {
        webView.buttons.matching(NSPredicate(format: "label == %@", "Send")).allElementsBoundByIndex
    }

    /// Closed alphabet: integers and booleans only, no screen text. The first four matches.
    private func logSendMatches(in webView: XCUIElement) {
        let matches = sendMatches(in: webView)
        let composerHittable = composer(in: webView)?.isHittable ?? false
        print(
            "[health-recording] send diagnostics: sendMatches=\(matches.count) " +
            "keyboardExists=\(recordedApp.keyboards.firstMatch.exists) composerHittable=\(composerHittable)"
        )
        for (index, match) in matches.prefix(4).enumerated() {
            print(
                "[health-recording] send match \(index + 1): exists=\(match.exists) " +
                "hittable=\(match.isHittable) enabled=\(match.isEnabled)"
            )
        }
    }

    /// The Agent posts the Health request card; its button opens the App's consent sheet.
    /// Over the device channel the sheet may also come up by itself, so either counts.
    private func openConsentFromConversation(in app: XCUIApplication) {
        let webView = app.webViews.firstMatch
        // health.allow (Localizable.xcstrings): "Allow and Continue", identifier `health.allow`.
        let allow = app.buttons["health.allow"].firstMatch
        // health.authorize: "Authorize on iPhone".
        let authorize = webView.buttons.matching(NSPredicate(format: "label BEGINSWITH %@", "Authorize on iPhone")).firstMatch
        let cardDeadline = Date().addingTimeInterval(Bound.authorizeCard)
        var tapped = false
        while Date() < cardDeadline {
            _ = dismissSystemAlertsIfPresent()
            if allow.exists { break }
            if !tapped && authorize.exists {
                if !authorize.isHittable {
                    webView.swipeUp(velocity: .slow)
                    Thread.sleep(forTimeInterval: 0.4)
                    continue
                }
                pause(Pause.step)
                authorize.tap()
                tapped = true
                break
            }
            Thread.sleep(forTimeInterval: 0.5)
        }
        guard tapped || allow.exists else {
            XCTFail("Phase B (authorize-card): no 'Authorize on iPhone' card within \(Int(Bound.authorizeCard))s")
            return
        }
        // health.title (Localizable.xcstrings): "Connect Apple Health" is the sheet these buttons sit on.
        guard allow.waitForExistence(timeout: Bound.consentSheet) else {
            XCTFail("Phase B (authorize-card): the 'Connect Apple Health' sheet did not open within \(Int(Bound.consentSheet))s")
            return
        }
    }

    /// After both sheets, waits until the connection has settled. Over the device channel the
    /// request has no card in the conversation: the Main Bot's turn waits on the phone's result,
    /// so the signal is that turn ending with something new on the page. A legacy card's status
    /// also counts, and so does an idle Bot for the gate's upload dwell when no turn was seen.
    private func waitForHealthConnected(in app: XCUIApplication) {
        let webView = app.webViews.firstMatch
        // health.status.succeeded: "Sync complete"; health.status.connected: "Connected".
        let cardDone: Set<String> = ["Sync complete", "Connected"]
        let baseline = screenTexts()
        let settledStart = Date()
        var sawBusy = false
        let connectedDeadline = settledStart.addingTimeInterval(Bound.healthConnected)
        while Date() < connectedDeadline {
            if app.state != .runningForeground && !hasHealthSheetIndicators(in: healthPrivacy) {
                app.activate()
                Thread.sleep(forTimeInterval: 0.5)
            }
            _ = dismissSystemAlertsIfPresent()
            if inspectHealthAlert(in: app) != nil {
                XCTFail("Phase B (sync): Avibe showed a Health alert")
                return
            }
            let labels = screenTexts()
            if !labels.isDisjoint(with: cardDone) {
                print("[health-recording] sync settled: card status")
                return
            }
            switch composerState(in: webView) {
            case .busy:
                sawBusy = true
            case .idle:
                // The composer's own placeholder (a separate text in the editor) changes too; it is not news.
                let news = labels.subtracting(baseline).filter { !$0.hasPrefix("Message ") && !$0.contains(" is on it") }
                if sawBusy && !news.isEmpty {
                    print("[health-recording] sync settled: Bot turn ended")
                    return
                }
                if !sawBusy && Date().timeIntervalSince(settledStart) >= Bound.uploadDwell {
                    print("[health-recording] sync settled: idle for the upload dwell")
                    return
                }
            case .absent:
                break
            }
            Thread.sleep(forTimeInterval: 1)
        }
        XCTFail("Phase B (sync): neither a card status nor the end of the Bot's turn within \(Int(Bound.healthConnected))s (sawBusy=\(sawBusy))")
    }

    private enum ComposerState { case idle, busy, absent }

    private func composerState(in webView: XCUIElement) -> ComposerState {
        if webView.textViews.matching(busyComposer).firstMatch.exists
            || webView.textFields.matching(busyComposer).firstMatch.exists {
            return .busy
        }
        if webView.textViews.matching(idleComposer).firstMatch.exists
            || webView.textFields.matching(idleComposer).firstMatch.exists {
            return .idle
        }
        return .absent
    }

    /// Text on the page that could be an answer about sleep or steps: a digit and either word.
    private func replyCandidates(in webView: XCUIElement) -> Set<String> {
        screenTexts().filter { label in
            let lower = label.lowercased()
            return label.rangeOfCharacter(from: .decimalDigits) != nil
                && (lower.contains("sleep") || lower.contains("steps"))
        }
    }

    private func waitForAgentReply(in webView: XCUIElement, excluding before: Set<String>) {
        let replyDeadline = Date().addingTimeInterval(Bound.agentReply)
        while Date() < replyDeadline {
            _ = dismissSystemAlertsIfPresent()
            if !replyCandidates(in: webView).subtracting(before).isEmpty {
                // Never print the reply: it may carry Health numbers.
                print("[health-recording] agent reply matched=true")
                // Let the answer finish streaming before the hold.
                _ = waitForComposerIdle(in: webView, within: Bound.replySettle)
                return
            }
            Thread.sleep(forTimeInterval: 1)
        }
        print("[health-recording] agent reply matched=false")
        XCTFail("Phase B (reply): no Agent reply naming sleep or steps with a number within \(Int(Bound.agentReply))s")
    }

    private func openThisDeviceInSettings(in app: XCUIApplication) {
        let webView = app.webViews.firstMatch
        // chat.back: "Back" leaves the conversation for the home and its tab bar.
        if tapFirst([webView.buttons["Back"].firstMatch], within: 10) {
            pause(Pause.step)
        }

        // nav.settings / more.controlPanel / appShell.openControlPanel: "Settings".
        let settingsCandidates = [webView.links["Settings"].firstMatch, webView.buttons["Settings"].firstMatch]
        if !tapFirst(settingsCandidates, within: 5) {
            // nav.apps: "Apps" opens the phone's Dock drawer, whose chips include Settings.
            guard tapFirst([webView.buttons["Apps"].firstMatch], within: Bound.navigation) else {
                XCTFail("Phase B (settings): neither 'Settings' nor the 'Apps' tab was hittable within \(Int(Bound.navigation))s")
                return
            }
            pause(Pause.beforeTap)
            guard tapFirst(settingsCandidates, within: Bound.navigation) else {
                XCTFail("Phase B (settings): the 'Settings' chip was not hittable within \(Int(Bound.navigation))s")
                return
            }
        }
        pause(Pause.step)

        // settings.sections.remoteAccess: "Devices".
        let devices = [
            webView.links["Devices"].firstMatch,
            webView.buttons["Devices"].firstMatch,
            webView.staticTexts["Devices"].firstMatch,
        ]
        guard tapFirst(devices, within: Bound.navigation, scrolling: webView) else {
            XCTFail("Phase B (settings): the 'Devices' section was not hittable within \(Int(Bound.navigation))s")
            return
        }
        pause(Pause.step)

        // devices.list.thisDevice: "This device" is the badge on this iPhone's row.
        let thisDevice = webView.buttons.matching(NSPredicate(format: "label CONTAINS %@", "This device")).firstMatch
        guard tapFirst([thisDevice], within: Bound.devicesRow, scrolling: webView) else {
            XCTFail("Phase B (devices): the row marked 'This device' was not hittable within \(Int(Bound.devicesRow))s")
            return
        }
        pause(Pause.step)
    }

    private func clearHealthData(in app: XCUIApplication) {
        let webView = app.webViews.firstMatch
        // devices.health.clearAction: "Clear Health data".
        let clearAction = webView.buttons["Clear Health data"].firstMatch
        guard tapFirst([clearAction], within: Bound.navigation, scrolling: webView) else {
            XCTFail("Phase B (clear): 'Clear Health data' was not hittable within \(Int(Bound.navigation))s")
            return
        }
        // devices.confirm.healthClearTitle: "Clear Health data?".
        let confirmDeadline = Date().addingTimeInterval(Bound.navigation)
        var confirmOpen = false
        while Date() < confirmDeadline {
            if screenTexts().contains("Clear Health data?") {
                confirmOpen = true
                break
            }
            Thread.sleep(forTimeInterval: 0.4)
        }
        guard confirmOpen else {
            XCTFail("Phase B (clear): the 'Clear Health data?' confirmation did not open")
            return
        }
        pause(Pause.step)
        // devices.confirm.healthClearAction: "Clear".
        guard tapFirst([webView.buttons["Clear"].firstMatch], within: Bound.navigation) else {
            XCTFail("Phase B (clear): the confirmation's 'Clear' button was not hittable")
            return
        }
        // devices.health.clearedToast: "Cleared Health data" is shown only when the deletion succeeded;
        // the confirmation closes on a failure too, so its closing proves nothing.
        let clearedDeadline = Date().addingTimeInterval(Bound.clearResult)
        while Date() < clearedDeadline {
            if screenTexts().contains("Cleared Health data") {
                return
            }
            Thread.sleep(forTimeInterval: 0.5)
        }
        XCTFail("Phase B (clear): no 'Cleared Health data' confirmation within \(Int(Bound.clearResult))s after 'Clear'")
    }

    // MARK: - Helpers

    /// Taps the first candidate that becomes hittable within `seconds`, scrolling `container`
    /// when a candidate exists but sits off screen. Reports whether it tapped.
    private func tapFirst(_ candidates: [XCUIElement], within seconds: TimeInterval, scrolling container: XCUIElement? = nil) -> Bool {
        let tapDeadline = Date().addingTimeInterval(seconds)
        var swipes = 0
        while Date() < tapDeadline {
            _ = dismissSystemAlertsIfPresent()
            if let hit = candidates.first(where: { $0.exists && $0.isHittable }) {
                pause(Pause.beforeTap)
                hit.tap()
                screenTexts()
                return true
            }
            if let container, swipes < 6, candidates.contains(where: { $0.exists }) {
                container.swipeUp(velocity: .slow)
                swipes += 1
            }
            Thread.sleep(forTimeInterval: 0.5)
        }
        return false
    }

    /// One atomic snapshot of the whole App; returns its static texts and logs nothing. In phase B
    /// it also records the sample: when, and the frames of the deepest elements whose label or
    /// value contains "@" (a container is recorded only when no element inside it shows one).
    @discardableResult
    private func screenTexts() -> Set<String> {
        let before = Date()
        guard let root = try? recordedApp.snapshot() else { return [] }
        let at = before.addingTimeInterval(Date().timeIntervalSince(before) / 2)
        var labels = Set<String>()
        var frames: [[Double]] = []
        var signOut = false
        func record(_ frame: CGRect) {
            frames.append([frame.minX, frame.minY, frame.width, frame.height].map { (Double($0) * 10).rounded() / 10 })
        }
        /// Whether `node` is the deepest element showing "@" (its parent records it together
        /// with its neighbours: a nowrap span can split "ci@" from "example.com"), or holds one.
        enum Shows { case no, deepest, inside }
        func visit(_ node: XCUIElementSnapshot) -> Shows {
            let kids = node.children
            var inside = false
            for (i, child) in kids.enumerated() {
                switch visit(child) {
                case .no:
                    break
                case .inside:
                    inside = true
                case .deepest:
                    inside = true
                    var frame = child.frame
                    if i > 0 { frame = frame.union(kids[i - 1].frame) }
                    if i + 1 < kids.count { frame = frame.union(kids[i + 1].frame) }
                    record(frame)
                }
            }
            if node.elementType == .staticText, !node.label.isEmpty {
                labels.insert(node.label)
            }
            let shows = node.label.contains("@") || ((node.value as? String)?.contains("@") ?? false)
            if Self.namesAccount([node.label]) || Self.namesAccount(kids.map(\.label)) {
                signOut = true
            }
            if inside { return .inside }
            return shows ? .deepest : .no
        }
        if visit(root) == .deepest {
            record(root.frame)
        }
        if screenPoints.isEmpty {
            screenPoints = [Double(root.frame.width), Double(root.frame.height)]
        }
        screenSamples.append(["t": epoch(at), "rects": frames, "signOut": signOut])
        return labels
    }

    /// devices.detail.signOutOwn / signOutMember: "This device is signed out of {{account}} …"
    /// always names the account; the workflow requires the sampler to have seen it. KeptTail may
    /// split the sentence into several texts ("…signed out of ci.bot", "@", "x.com and can…"), so
    /// the texts of one paragraph are read together.
    static func namesAccount(_ labels: [String]) -> Bool {
        labels.joined().contains("signed out of") && labels.contains { $0.contains("@") }
    }

    private func step(_ name: String, _ body: () -> Void) {
        let start = Date()
        let index = timings.count
        timings.append(["step": name, "startEpoch": epoch(start), "ok": false])
        body()
        timings[index]["endEpoch"] = epoch(Date())
        timings[index]["seconds"] = roundElapsed(since: start)
        timings[index]["ok"] = true
    }

    /// A deliberate pause that keeps sampling the screen.
    private func pause(_ seconds: TimeInterval) {
        let until = Date().addingTimeInterval(seconds)
        repeat {
            screenTexts()
            let left = until.timeIntervalSinceNow
            if left > 0 { Thread.sleep(forTimeInterval: min(0.4, left)) }
        } while Date() < until
    }
}
