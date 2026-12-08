import Foundation
import XCTest

/// Exactly one review run, on a new simulator. XCTest's own output is private to the runner;
/// the workflow publishes only the report's typed records.
final class ReviewRehearsalUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    private enum Step: String {
        case signinPassword = "signin_password", listInstance = "list_instance", openInstance = "open_instance"
        case inboxAll = "inbox_all", openConversation = "open_conversation", sendMessage = "send_message"
        case agentReply = "agent_reply", voiceConsent = "voice_consent", accountAndData = "account_and_data"
        case privacyPolicy = "privacy_policy", deleteAccountEntry = "delete_account_entry"
    }

    private enum Detail: String {
        case ok, unavailable, config, notFound = "not_found", notHittable = "not_hittable"
        case consentStateUnproven = "consent_state_unproven", consentGranted = "consent_granted"
        case notSignedIn = "not_signed_in", wrongLanding = "wrong_landing", noBubble = "no_bubble"
        case noReply = "no_reply", afterFailure = "after_failure", testIssue = "test_issue"
    }

    private enum Result: String { case passed, failed, skipped }
    private typealias Outcome = (Result, Detail)

    private static let demoEmail = "demo@avibe.bot"
    private static let host = "demo-app.avibe.bot"
    private static let done = "Done"
    private static let launchLanguage = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
    private var failed = false
    private var issueCount = 0

    override func record(_ issue: XCTIssue) {
        issueCount += 1
        super.record(issue)
    }

    /// Run through the same secure field query and typeText call as sign-in, but on a local
    /// WebKit fixture with no submit button, credentials or network. The receipt checks that
    /// WebKit actually received the synthetic text before the workflow inspects XCTest's records.
    func testPasswordPreflight() {
        guard let marker = ProcessInfo.processInfo.environment["REHEARSAL_PREFLIGHT_MARKER"], marker.count == 32 else {
            XCTFail("Missing synthetic marker")
            return
        }
        let fixture = XCUIApplication(bundleIdentifier: "bot.avibe.ios.sheet-fixture")
        fixture.launchArguments = Self.launchLanguage
        fixture.launchEnvironment = ["AVIBE_FIXTURE_PASSWORD_PREFLIGHT": "1"]
        fixture.launch()
        defer { fixture.terminate() }
        let web = fixture.webViews.firstMatch
        guard typeSecureText(marker, in: web), text("Secure input received", in: web).waitForExistence(timeout: 15) else {
            XCTFail("Synthetic secure input did not complete")
            return
        }
        print("[rehearsal] synthetic_input=received")
    }

    func testReviewerPath() {
        continueAfterFailure = true // Convert a recorded XCTest issue to a closed step failure.
        let app = XCUIApplication(bundleIdentifier: avibeBundleID)
        let web = app.webViews.firstMatch
        let marker = "rehearsal-" + UUID().uuidString.lowercased().prefix(8)
        var launched = false
        defer { if launched { app.terminate() } }

        step(.signinPassword) {
            guard let password = ProcessInfo.processInfo.environment["REHEARSAL_PASSWORD"], !password.isEmpty else {
                return (.failed, .config)
            }
            app.launchArguments = Self.launchLanguage
            app.launch() // Do not put credentials in the App's launch environment.
            launched = true
            return signIn(app, web: web, password: password)
        }
        step(.listInstance) {
            awaitCondition(30) { text("Where shall we begin?", in: web).exists && instanceRow(in: web) != nil }
                ? (.passed, .ok) : (.failed, .notFound)
        }
        step(.openInstance) {
            guard awaitCondition(30, {
                guard let row = instanceRow(in: web, onlineOnly: true), hittable(row) else { return false }
                row.tap()
                return true
            }) else { return (.failed, .notHittable) }
            return waitForWorkbench(app) ? (.passed, .ok) : (.failed, .wrongLanding)
        }
        step(.inboxAll) {
            let inbox = [web.links["Inbox"].firstMatch, web.buttons["Inbox"].firstMatch]
            // The phone's conversation page hides the tab bar. Back restores it.
            if !inbox.contains(where: hittable) {
                _ = tap(web.buttons["Back"].firstMatch, within: 5)
            }
            guard tap(inbox, within: 15),
                  tap([web.radioButtons["All"].firstMatch, web.buttons["All"].firstMatch], within: 15)
            else { return (.failed, .notHittable) }
            return awaitCondition(30) { firstConversation(in: web) != nil }
                ? (.passed, .ok) : (.failed, .notFound)
        }
        step(.openConversation) {
            guard let row = firstConversation(in: web), tap(row, within: 15, scroll: web) else {
                return (.failed, .notHittable)
            }
            return awaitCondition(30) {
                !web.radioButtons["All"].firstMatch.exists && !web.buttons["All"].firstMatch.exists
                    && composer(in: web) != nil && web.buttons["Back"].firstMatch.exists
            } ? (.passed, .ok) : (.failed, .notFound)
        }
        step(.sendMessage) {
            guard let box = composer(in: web), isEmpty(box), markerCount(marker, in: web) == 0,
                  tap(box, within: 10) else { return (.failed, .notHittable) }
            box.typeText("Please reply with this marker: \(marker)")
            // Deliberately no coordinates, keyboard Return, retry of Send, or alternative send.
            guard tap(web.buttons["Send"].firstMatch, within: 10) else { return (.failed, .notHittable) }
            return awaitCondition(15) {
                guard let emptied = composer(in: web), isEmpty(emptied) else { return false }
                // The Agent may have already replied before the next accessibility poll.
                return markerCount(marker, in: web) >= 1
            } ? (.passed, .ok) : (.failed, .noBubble)
        }
        step(.agentReply) {
            awaitCondition(90) { markerCount(marker, in: web) >= 2 }
                ? (.passed, .ok) : (.failed, .noReply)
        }
        step(.voiceConsent) {
            // A fresh simulator does not reset account consent. A hold with a grant can record.
            let env = ProcessInfo.processInfo.environment
            let consentState = env["REHEARSAL_VOICE_CONSENT_STATE"]
            if consentState == "granted" { return (.skipped, .consentGranted) }
            guard env["REHEARSAL_VOICE_CONSENT_PROBE"] == "true", consentState == "not_granted" else {
                return (.skipped, .consentStateUnproven)
            }
            guard let box = composer(in: web), isEmpty(box), hittable(box) else { return (.skipped, .unavailable) }
            box.press(forDuration: 1.2)
            let consent = text("Turn on voice input?", in: web)
            guard consent.waitForExistence(timeout: 10) else { return (.skipped, .unavailable) }
            // Leave without tapping any dialog control. Reopening the same App restores the
            // instance with the existing session; this is not a sign-out or a consent answer.
            app.terminate()
            app.activate()
            return waitForWorkbench(app, allowInstanceConsent: false) ? (.passed, .ok) : (.failed, .wrongLanding)
        }
        step(.accountAndData) {
            let avatar = web.buttons.matching(NSPredicate(
                format: "label BEGINSWITH %@ OR label == %@", "Account (", "Account and Avibes"
            )).firstMatch
            if !hittable(avatar) { _ = tap(web.buttons["Back"].firstMatch, within: 10) }
            let accountContext = web.buttons.matching(NSPredicate(
                format: "label ENDSWITH %@", ", current instance. Switch instance"
            )).firstMatch
            guard hittable(accountContext), tap(avatar, within: 15) else { return (.failed, .notHittable) }
            let row = app.buttons["Account and data"].firstMatch
            guard tap(row, within: 20, scroll: app.webViews.firstMatch) else { return (.failed, .notFound) }
            return awaitCondition(15) { app.buttons["Privacy policy"].firstMatch.exists }
                ? (.passed, .ok) : (.failed, .notFound)
        }
        step(.privacyPolicy) {
            // This is the native modal's toolbar, not a title from the webpage. Its host appears
            // once WKWebView reports a URL; no request URL or document text is read out.
            let bar = app.navigationBars["avibe.bot"].firstMatch
            let close = bar.buttons[Self.done].firstMatch
            let viewCount = app.webViews.count
            guard !bar.exists, tap(app.buttons["Privacy policy"].firstMatch, within: 15) else {
                return (.failed, .notHittable)
            }
            guard awaitCondition(20, { hittable(close) && (app.webViews.count > viewCount || !app.buttons["Privacy policy"].firstMatch.exists && app.webViews.count > 0) })
            else { return (.failed, .notFound) }
            close.tap()
            return awaitCondition(10) { !bar.exists && app.buttons["Privacy policy"].firstMatch.exists }
                ? (.passed, .ok) : (.failed, .notFound)
        }
        step(.deleteAccountEntry) {
            // Existence only. Never open this row, even on a simulator.
            app.buttons["Delete account"].firstMatch.waitForExistence(timeout: 10)
                ? (.passed, .ok) : (.failed, .notFound)
        }
    }

    private func step(_ step: Step, _ run: () -> Outcome) {
        let start = ProcessInfo.processInfo.systemUptime
        let before = issueCount
        var outcome: Outcome = failed ? (.skipped, .afterFailure) : run()
        if issueCount != before { outcome = (.failed, .testIssue) }
        failed = failed || outcome.0 == .failed
        let ms = min(999_999, Int((ProcessInfo.processInfo.systemUptime - start) * 1_000))
        print("[rehearsal] step=\(step.rawValue) result=\(outcome.0.rawValue) ms=\(ms) detail=\(outcome.1.rawValue)")
    }

    private func signIn(_ app: XCUIApplication, web: XCUIElement, password: String) -> Outcome {
        guard app.wait(for: .runningForeground, timeout: 30),
              tap(web.buttons["Continue with email"].firstMatch, within: 90),
              tap(web.buttons["Sign in with password"].firstMatch, within: 25, scroll: web)
        else { return (.failed, .notHittable) }
        let email = web.textFields["Email"].firstMatch
        guard tap(email, within: 15) else { return (.failed, .notHittable) }
        email.typeText(Self.demoEmail)
        guard typeSecureText(password, in: web), tap(web.buttons["Sign in"].firstMatch, within: 15, scroll: web) else {
            return (.failed, .notHittable)
        }
        let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
        return awaitCondition(60) {
            // Handle only the password-save interstitial, never accept or save anything.
            let save = springboard.alerts.matching(NSPredicate(format: "label CONTAINS[c] %@", "password")).firstMatch
            if let button = [save.buttons["Not Now"].firstMatch, save.buttons["Never for This Website"].firstMatch]
                .first(where: hittable) { button.tap() }
            if text("Time for a new password.", in: web).exists {
                let proceed = web.buttons["Continue"].firstMatch
                if hittable(proceed) { proceed.tap() }
            }
            return isOnInstancesOrEmptyScreen(in: web)
        } ? (.passed, .ok) : (.failed, .notSignedIn)
    }

    private func typeSecureText(_ value: String, in web: XCUIElement) -> Bool {
        let field = web.secureTextFields.firstMatch
        guard tap(field, within: 15, scroll: web) else { return false }
        field.typeText(value)
        return true
    }

    private func instanceRow(in web: XCUIElement, onlineOnly: Bool = false) -> XCUIElement? {
        // Require the actual standalone host in the row, not a substring of the joined row
        // label (which includes the display name and owner). The deployed row renders its
        // host after its name and before the Online/Offline badge. Match that order and fail
        // closed on multiple candidates, including a name that happens to equal the host.
        let matches = web.buttons.containing(.staticText, identifier: Self.host).allElementsBoundByIndex.filter { row in
            let children = row.staticTexts
            let host = NSPredicate(format: "label == %@", Self.host)
            guard children.matching(host).count == 1, children.count >= 3,
                  children.element(boundBy: 1).exists,
                  host.evaluate(with: children.element(boundBy: 1)) else { return false }
            let state = NSPredicate(format: "label IN %@", onlineOnly ? ["Online"] : ["Online", "Offline"])
            return state.evaluate(with: children.element(boundBy: 2))
        }
        return matches.count == 1 ? matches[0] : nil
    }

    private func waitForWorkbench(_ app: XCUIApplication, allowInstanceConsent: Bool = true) -> Bool {
        let web = app.webViews.firstMatch
        var stableSince: TimeInterval?
        var signInSince: TimeInterval?
        var consentTapped = false
        var terminal = false
        var workbench = false
        _ = awaitCondition(60) {
            let screen = classifyGateScreen(in: app) // Also used by FirstOpenRoundUITests.
            let now = ProcessInfo.processInfo.systemUptime
            if screen == .error || shows("listener-recovery-failure", in: app) || shows("runtime-open-timeout-notice", in: app) {
                terminal = true
            } else if screen == .consent {
                if allowInstanceConsent && !consentTapped && consentNames(host: Self.host, in: web) {
                    let proceed = web.buttons["Continue"].firstMatch
                    if hittable(proceed) { proceed.tap(); consentTapped = true }
                }
                stableSince = nil
                signInSince = nil
            } else {
                let awaiting = shows("runtime-open-awaiting-user", in: app)
                signInSince = awaiting || screen == .signIn ? signInSince ?? now : nil
                terminal = signInSince.map { now - $0 >= GateEvidence.awaitingUserSeconds } ?? false
                let loading = ["runtime-open-progress", "listener-recovery-progress", "held-retry-progress", "runtime-skeleton"]
                    .contains { shows($0, in: app) }
                stableSince = screen == .workbench && !loading && !awaiting ? stableSince ?? now : nil
                workbench = stableSince.map { now - $0 >= GateEvidence.stableWorkbenchSeconds } ?? false
            }
            return terminal || workbench
        }
        return workbench
    }

    private func shows(_ id: String, in app: XCUIApplication) -> Bool {
        app.descendants(matching: .any)[id].firstMatch.exists
    }

    private func firstConversation(in web: XCUIElement) -> XCUIElement? {
        // The deployed InboxCard has a fixed Agent eyebrow and one real title link. Look for a
        // region with exactly those counts; never read the link title or use its session ID.
        for region in web.otherElements.containing(.staticText, identifier: "Agent").allElementsBoundByIndex {
            if region.staticTexts.matching(NSPredicate(format: "label ==[c] %@", "Agent")).count == 1,
               region.links.count == 1 {
                return region.links.firstMatch
            }
        }
        return nil
    }

    private func composer(in web: XCUIElement) -> XCUIElement? {
        let hint = NSCompoundPredicate(orPredicateWithSubpredicates: [
            NSPredicate(format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@ OR label CONTAINS %@ OR placeholderValue CONTAINS %@",
                        "Message ", "Message ", " is on it", " is on it"),
            NSPredicate(format: "label IN %@ OR placeholderValue IN %@",
                        ["Type a message…", "Type to queue while the agent works…", "Message, or hold to talk"],
                        ["Type a message…", "Type to queue while the agent works…", "Message, or hold to talk"]),
        ])
        return [web.textViews.matching(hint).firstMatch, web.textFields.matching(hint).firstMatch]
            .first { $0.exists }
    }

    private func isEmpty(_ box: XCUIElement) -> Bool {
        // A comparison inside the accessibility predicate, not a readback of the draft.
        NSPredicate(format: "value == nil OR value == '' OR value == placeholderValue").evaluate(with: box)
    }

    private func markerCount(_ marker: String, in web: XCUIElement) -> Int {
        // Only static text leaves, not composer values, container labels or a snapshot dump.
        web.staticTexts.matching(NSPredicate(format: "label CONTAINS[c] %@", marker)).count
    }

    private func text(_ label: String, in web: XCUIElement) -> XCUIElement {
        web.staticTexts.matching(NSPredicate(format: "label == %@", label)).firstMatch
    }

    private func hittable(_ element: XCUIElement) -> Bool {
        element.exists && element.isHittable && element.isEnabled
    }

    private func tap(_ element: XCUIElement, within seconds: TimeInterval, scroll: XCUIElement? = nil) -> Bool {
        tap([element], within: seconds, scroll: scroll)
    }

    private func tap(_ elements: [XCUIElement], within seconds: TimeInterval, scroll: XCUIElement? = nil) -> Bool {
        var swipes = 0
        return awaitCondition(seconds) {
            if let element = elements.first(where: hittable) {
                element.tap()
                return true
            }
            if let scroll, swipes < 3, elements.contains(where: { $0.exists }) {
                scroll.swipeUp(velocity: .slow)
                swipes += 1
            }
            return false
        }
    }

    private func awaitCondition(_ seconds: TimeInterval, _ condition: () -> Bool) -> Bool {
        let deadline = ProcessInfo.processInfo.systemUptime + seconds
        let before = issueCount
        while ProcessInfo.processInfo.systemUptime < deadline && before == issueCount {
            if condition() { return before == issueCount }
            Thread.sleep(forTimeInterval: 0.4)
        }
        return false
    }
}
