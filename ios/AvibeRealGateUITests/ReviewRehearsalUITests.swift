import CoreGraphics
import Foundation
import XCTest

/// Exactly one review run, on a new simulator. XCTest's own output is private to the runner;
/// the workflow publishes only the report's typed records.
/// Known limit: a hung XCUITest accessibility snapshot is bounded only by XCTest's own timeout
/// and the workflow's 12-minute step cap.
final class ReviewRehearsalUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    private enum Step: String {
        case signinPassword = "signin_password", listInstance = "list_instance", openInstance = "open_instance"
        case openConversation = "open_conversation", sendMessage = "send_message"
        case agentReply = "agent_reply", voiceConsent = "voice_consent", accountAndData = "account_and_data"
        case privacyPolicy = "privacy_policy", deleteAccountEntry = "delete_account_entry"
    }

    private enum Detail: String {
        case ok, unavailable, config, notFound = "not_found", notHittable = "not_hittable"
        case passwordFieldNotFocused = "password_field_not_focused"
        case newConversationUnavailable = "new_conversation_unavailable"
        case consentStateUnproven = "consent_state_unproven", consentGranted = "consent_granted"
        case notSignedIn = "not_signed_in", wrongLanding = "wrong_landing", noBubble = "no_bubble"
        case noReply = "no_reply", afterFailure = "after_failure", testIssue = "test_issue"
    }

    private enum Result: String { case passed, failed, skipped }
    private typealias Outcome = (Result, Detail)

    private static let demoEmail = "demo@avibe.bot"
    private static let host = "demo-app.avibe.bot"
    private static let done = "Done"
    private static let newSessionPlaceholder = "Describe what you want the agent to do…"
    private static let launchLanguage = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
    // Public XCTest predicate query against XCElementSnapshot's keyboard-focus attribute
    // (no private selector or KVC call). If focus cannot be proven, typing is skipped.
    private static let keyboardFocusPredicate = NSPredicate(format: "hasKeyboardFocus == true")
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
        let env = ProcessInfo.processInfo.environment
        guard let marker = env["REHEARSAL_PREFLIGHT_MARKER"],
              (32...1024).contains(marker.utf16.count),
              marker.unicodeScalars.allSatisfy({ $0.isASCII && (0x20...0x7E).contains($0.value) }) else {
            XCTFail("Missing or invalid synthetic marker")
            return
        }
        let fixture = XCUIApplication(bundleIdentifier: "bot.avibe.ios.sheet-fixture")
        fixture.launchArguments = Self.launchLanguage
        // Pass only the expected length to the fixture, never the synthetic marker.
        fixture.launchEnvironment = [
            "AVIBE_FIXTURE_PASSWORD_PREFLIGHT": "1",
            "AVIBE_FIXTURE_PASSWORD_PREFLIGHT_LENGTH": String(marker.utf16.count),
        ]
        fixture.launch()
        defer { fixture.terminate() }
        let web = fixture.webViews.firstMatch
        guard typeSecureText(marker, in: web, app: fixture),
              text("Secure input received", in: web).waitForExistence(timeout: 15) else {
            XCTFail("Synthetic secure input did not complete")
            return
        }
        print("[rehearsal] synthetic_input=received")
        if env["REHEARSAL_PREFLIGHT_EXPECT_FAILURE"] == "1" {
            print("[rehearsal] synthetic_case=expected_failure")
            XCTFail("Expected synthetic failure case")
        }
    }

    func testReviewerPath() {
        continueAfterFailure = true // Convert a recorded XCTest issue to a closed step failure.
        let env = ProcessInfo.processInfo.environment
        let app = XCUIApplication(bundleIdentifier: avibeBundleID)
        let web = app.webViews.firstMatch
        let marker = "rehearsal-" + UUID().uuidString.lowercased().prefix(8)
        let message = "Hello! Please reply with the code \(marker)."
        var launched = false
        defer { if launched { app.terminate() } }

        step(.signinPassword) {
            guard let password = env["REHEARSAL_PASSWORD"], !password.isEmpty else {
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
        step(.openConversation) {
            openNewConversation(in: web)
        }
        step(.sendMessage) {
            let sheetTitle = text("New session", in: web)
            guard sheetTitle.exists,
                  let box = newSessionComposer(in: web, below: sheetTitle),
                  box.isEnabled,
                  let initialSend = sheetSendButton(in: web, below: sheetTitle),
                  !initialSend.isEnabled,
                  exactMessageStaticTextCount(message, in: web) == 0,
                  markerCount(marker, in: web) == 0,
                  tap(box, within: 10) else { return (.failed, .notHittable) }
            box.typeText(message)
            // Re-identify by exact typed draft while the New session sheet stays open (a locator
            // that matched value == placeholder no longer matches after typing), then tap the
            // sheet's own unique Send button once. No coordinates, Return, retry, or fallback send.
            guard tapSheetSendOnceAfterDraft(message, in: web, below: sheetTitle, within: 10) else {
                return (.failed, .notHittable)
            }
            return awaitCondition(30) {
                let back = web.buttons["Back"].firstMatch
                guard !sheetTitle.exists,
                      back.exists,
                      let chatBox = chatComposer(in: web) else { return false }
                // Confirm the exact full sent line appears as static text in the chat transcript
                // between the header Back control and the bottom composer.
                return transcriptExactMessageCount(message, in: web, below: back, above: chatBox) >= 1
            } ? (.passed, .ok) : (.failed, .noBubble)
        }
        step(.agentReply) {
            awaitCondition(90) { markerCount(marker, in: web) >= 2 }
                ? (.passed, .ok) : (.failed, .noReply)
        }
        step(.voiceConsent) {
            // A fresh simulator does not reset account consent. A hold with a grant can record.
            let consentState = env["REHEARSAL_VOICE_CONSENT_STATE"]
            if consentState == "granted" { return (.skipped, .consentGranted) }
            guard env["REHEARSAL_VOICE_CONSENT_PROBE"] == "true", consentState == "declined" else {
                return (.skipped, .consentStateUnproven)
            }
            guard let box = chatComposer(in: web), isEmpty(box), hittable(box) else { return (.skipped, .unavailable) }
            box.press(forDuration: 1.2)
            let consent = text("Turn on voice input?", in: web)
            guard consent.waitForExistence(timeout: 10) else { return (.skipped, .unavailable) }
            // Leave without tapping any dialog control. Relaunching with the same language
            // arguments restores the instance with the existing session; this is not a sign-out
            // or a consent answer.
            app.terminate()
            app.launchArguments = Self.launchLanguage
            app.launch()
            guard app.wait(for: .runningForeground, timeout: 30) else { return (.failed, .wrongLanding) }
            return waitForWorkbench(app) ? (.passed, .ok) : (.failed, .wrongLanding)
        }
        step(.accountAndData) {
            let avatar = web.buttons.matching(NSPredicate(
                format: "label BEGINSWITH %@ OR label == %@", "Account (", "Account and Avibes"
            )).firstMatch
            if !hittable(avatar) { _ = tap(web.buttons["Back"].firstMatch, within: 10) }
            let accountContext = web.buttons.matching(NSPredicate(
                format: "label ENDSWITH %@", ", current instance. Switch instance"
            )).firstMatch
            guard awaitCondition(15, { hittable(accountContext) && hittable(avatar) }),
                  tap(avatar, within: 15) else { return (.failed, .notHittable) }
            // Scroll the presented `#sheet-account` web view, not the runtime web view behind it.
            let accountSheet = app.webViews.containing(.button, identifier: "Account and data").firstMatch
            let row = accountSheet.buttons["Account and data"].firstMatch
            guard tap(row, within: 20, scroll: accountSheet) else { return (.failed, .notFound) }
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
        guard app.wait(for: .runningForeground, timeout: 30) else { return (.failed, .notHittable) }
        reportIPadWindowSizeIfNeeded(in: app)
        guard tap(web.buttons["Continue with email"].firstMatch, within: 90),
              tap(web.buttons["Sign in with password"].firstMatch, within: 25, scroll: web)
        else { return (.failed, .notHittable) }
        let email = web.textFields["Email"].firstMatch
        guard tap(email, within: 15) else { return (.failed, .notHittable) }
        email.typeText(Self.demoEmail)
        guard typeSecureText(password, in: web, app: app) else {
            return (.failed, .passwordFieldNotFocused)
        }
        guard tap(web.buttons["Sign in"].firstMatch, within: 15, scroll: web) else {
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

    private func typeSecureText(_ value: String, in web: XCUIElement, app: XCUIApplication) -> Bool {
        let fields = web.secureTextFields.matching(identifier: "Password")
        var swipes = 0
        guard awaitCondition(15, {
            guard fields.count == 1, web.secureTextFields.count == 1 else { return false }
            let field = fields.firstMatch
            guard field.elementType == .secureTextField else { return false }
            if unobstructedHittable(field, in: app, web: web) { return true }
            if swipes < 3, field.exists {
                web.swipeUp(velocity: .slow)
                swipes += 1
            }
            return false
        }) else { return false }
        let field = fields.firstMatch
        guard fields.count == 1, web.secureTextFields.count == 1,
              field.elementType == .secureTextField,
              unobstructedHittable(field, in: app, web: web) else { return false }
        field.tap()
        // Wait for keyboard focus on the Password field (screens.tsx scrolls on focus) and fail
        // closed without typing on any doubt, so a password can never land in the Email field.
        guard awaitCondition(5, {
            fields.count == 1
                && web.secureTextFields.count == 1
                && fields.matching(Self.keyboardFocusPredicate).count == 1
                && web.textFields.matching(Self.keyboardFocusPredicate).count == 0
        }) else { return false }
        guard fields.count == 1,
              web.secureTextFields.count == 1,
              fields.matching(Self.keyboardFocusPredicate).count == 1,
              web.textFields.matching(Self.keyboardFocusPredicate).count == 0 else { return false }
        field.typeText(value)
        return true
    }

    private func instanceRow(in web: XCUIElement, onlineOnly: Bool = false) -> XCUIElement? {
        // InstanceListRow (`ui/src/mobile/InstanceList.tsx`) renders 2 text spans (name and subline:
        // `<host>`, `Shared by <owner> · <host>`, or `Offline · <host>`) plus an `aria-label="Online"`
        // dot when online. In iOS WebKit AX, `<button>` flattens those into its accessible label
        // ending with the host (proven by SendProbeUITests). Match the exact host at the end of the
        // row's label (or a child staticText ending with `· <host>` / equal to `<host>` if not
        // flattened), fail closed on ambiguity, and never read or print the label.
        let exactHost = NSRegularExpression.escapedPattern(for: Self.host)
        let hostLabel = NSPredicate(format: "label MATCHES[c] %@", "(?s)(?:.*(?:\\s|·))?\(exactHost)\\s*")
        let byLabel = web.buttons.matching(hostLabel)
        let labelCount = byLabel.count
        if labelCount > 1 { return nil }
        if labelCount == 1 {
            guard onlineOnly else { return byLabel.firstMatch }
            let onlineLabel = NSCompoundPredicate(andPredicateWithSubpredicates: [
                hostLabel,
                NSPredicate(format: "NOT (label MATCHES[c] %@) AND NOT (label CONTAINS[c] %@)",
                            "(?s).*Offline\\s*·\\s*\(exactHost)\\s*", "is offline"),
            ])
            return web.buttons.matching(onlineLabel).count == 1 ? byLabel.firstMatch : nil
        }

        let hostText = NSPredicate(format: "label ==[c] %@ OR label ENDSWITH[c] %@", Self.host, "· \(Self.host)")
        let byChild = web.buttons.containing(hostText)
        guard byChild.count == 1 else { return nil }
        let row = byChild.firstMatch
        if onlineOnly {
            let offlineText = NSPredicate(format: "label ==[c] %@ OR label CONTAINS[c] %@",
                                          "Offline · \(Self.host)", "is offline")
            guard row.staticTexts.matching(offlineText).count == 0 else { return nil }
        }
        return row
    }

    private func waitForWorkbench(_ app: XCUIApplication) -> Bool {
        var stableSince: TimeInterval?
        var signInSince: TimeInterval?
        var terminal = false
        var workbench = false
        _ = awaitCondition(60) {
            let screen = classifyRehearsalScreen(in: app)
            let now = ProcessInfo.processInfo.systemUptime
            if screen == .error || shows("listener-recovery-failure", in: app) || shows("runtime-open-timeout-notice", in: app) {
                terminal = true
            } else if screen == .consent {
                // The separate HTTP login proved this path needed no interaction. If that
                // changes, stop rather than create or refresh an OIDC grant from the UI.
                terminal = true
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

    private func classifyRehearsalScreen(in app: XCUIApplication) -> GateScreen {
        // RealInstanceGateUITests.classifyGateScreen only recognises Main Bot placeholders
        // ("Message " / " is on it"). Recognise every real Workbench composer placeholder first
        // (keeping the same workbench-first classification order) before falling back.
        let web = app.webViews.firstMatch
        if web.exists, workbenchComposer(in: web) != nil {
            return .workbench
        }
        return classifyGateScreen(in: app)
    }

    private func shows(_ id: String, in app: XCUIApplication) -> Bool {
        app.descendants(matching: .any)[id].firstMatch.exists
    }

    private func openNewConversation(in web: XCUIElement) -> Outcome {
        // Directly locate the member account's center `+` ("New") button in the bottom tab bar
        // (`WorkbenchMobileTabBar` -> `NewSessionCenter`) on the Workbench landing page without
        // touching Inbox, existing conversations, or any owner/Main Bot fallback.
        let inboxTabs = [web.links["Inbox"].firstMatch, web.buttons["Inbox"].firstMatch]
        if !inboxTabs.contains(where: hittable) {
            _ = tap(web.buttons["Back"].firstMatch, within: 5)
        }
        if text("No projects yet — add one before starting a chat", in: web).exists {
            return (.failed, .newConversationUnavailable)
        }
        var tappedCenter = false
        _ = awaitCondition(15) {
            guard !text("No projects yet — add one before starting a chat", in: web).exists,
                  let center = centerNewTabButton(in: web, inboxTabs: inboxTabs) else { return false }
            center.tap()
            tappedCenter = true
            return true
        }
        guard tappedCenter else { return (.failed, .newConversationUnavailable) }
        // `NewSessionSheet` automatically selects `projects[0]` and the default agent once loaded;
        // if no project is available or loading fails, fail closed instead of guessing.
        let sheetReady = awaitCondition(15) {
            let sheetTitle = text("New session", in: web)
            guard sheetTitle.exists,
                  !text("Couldn't load projects — close and reopen to retry.", in: web).exists,
                  !text("No projects yet — add one before starting a chat", in: web).exists,
                  let box = newSessionComposer(in: web, below: sheetTitle),
                  box.isEnabled,
                  let send = sheetSendButton(in: web, below: sheetTitle) else { return false }
            // Avoid an AX emptiness/placeholderValue gate; an initially disabled Send button
            // proves the newly opened sheet holds no retained draft before typing.
            return !send.isEnabled
        }
        return sheetReady ? (.passed, .ok) : (.failed, .newConversationUnavailable)
    }

    private func centerNewTabButton(in web: XCUIElement, inboxTabs: [XCUIElement]) -> XCUIElement? {
        // Disambiguate the bottom tab bar's `+` ("New") from ProjectPicker's "New" project chip
        // (which shares the label "New" when project creation is allowed) by requiring vertical
        // alignment with the bottom tab bar's Inbox item and an exact match count of 1.
        guard let inboxTab = inboxTabs.first(where: hittable) else { return nil }
        let barFrame = inboxTab.frame
        guard validFrame(barFrame) else { return nil }
        let bandMinY = barFrame.minY - 24
        let bandMaxY = barFrame.maxY + 24
        let candidates = web.buttons.matching(NSPredicate(format: "label == %@", "New"))
            .allElementsBoundByIndex.filter { button in
                guard hittable(button) else { return false }
                let frame = button.frame
                return validFrame(frame) && frame.midY >= bandMinY && frame.midY <= bandMaxY
            }
        return candidates.count == 1 ? candidates[0] : nil
    }

    private func chatComposer(in web: XCUIElement) -> XCUIElement? {
        let exact = [
            "Type a message…",
            "Type to queue while the agent works…",
            "Message, or hold to talk",
        ]
        let hint = NSCompoundPredicate(orPredicateWithSubpredicates: [
            NSPredicate(format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@ OR label CONTAINS %@ OR placeholderValue CONTAINS %@",
                        "Message ", "Message ", " is on it", " is on it"),
            NSPredicate(format: "label IN %@ OR placeholderValue IN %@", exact, exact),
        ])
        return matchingComposer(hint, in: web)
    }

    private func workbenchComposer(in web: XCUIElement) -> XCUIElement? {
        if let chat = chatComposer(in: web) { return chat }
        let home = [
            "Tell the agent what you want…",
            "Tell the agent what you want, or hold to talk",
        ]
        let hint = NSPredicate(format: "label IN %@ OR placeholderValue IN %@", home, home)
        return matchingComposer(hint, in: web)
    }

    private func newSessionComposer(in web: XCUIElement, below sheetTitle: XCUIElement) -> XCUIElement? {
        // Scope to the open "New session" sheet and require a unique text control matching the
        // exact closed placeholder across label, placeholderValue, or value (without requiring
        // placeholderValue to be populated by WebKit).
        guard sheetTitle.exists else { return nil }
        let hint = NSPredicate(
            format: "label == %@ OR placeholderValue == %@ OR value == %@",
            Self.newSessionPlaceholder, Self.newSessionPlaceholder, Self.newSessionPlaceholder
        )
        return uniqueSheetTextControl(matching: hint, in: web, below: sheetTitle)
    }

    private func hasUniqueTypedNewSessionDraft(
        _ message: String,
        in web: XCUIElement,
        below sheetTitle: XCUIElement
    ) -> Bool {
        let draft = NSPredicate(format: "value == %@", message)
        return uniqueSheetTextControl(matching: draft, in: web, below: sheetTitle) != nil
    }

    private func uniqueSheetTextControl(
        matching predicate: NSPredicate,
        in web: XCUIElement,
        below sheetTitle: XCUIElement
    ) -> XCUIElement? {
        guard sheetTitle.exists else { return nil }
        let views = web.textViews.matching(predicate)
        let fields = web.textFields.matching(predicate)
        let viewCount = views.count
        let fieldCount = fields.count
        guard viewCount + fieldCount == 1 else { return nil }
        let candidate = viewCount == 1 ? views.firstMatch : fields.firstMatch
        let titleFrame = sheetTitle.frame
        let candidateFrame = candidate.frame
        if validFrame(titleFrame), validFrame(candidateFrame), candidateFrame.minY < titleFrame.minY {
            return nil
        }
        return candidate.exists ? candidate : nil
    }

    private func sheetSendButton(in web: XCUIElement, below sheetTitle: XCUIElement) -> XCUIElement? {
        guard sheetTitle.exists else { return nil }
        let titleFrame = sheetTitle.frame
        let sends = web.buttons.matching(NSPredicate(format: "label == %@", "Send"))
            .allElementsBoundByIndex.filter { button in
                guard button.exists else { return false }
                let frame = button.frame
                if validFrame(titleFrame), validFrame(frame), frame.minY < titleFrame.minY {
                    return false
                }
                return true
            }
        return sends.count == 1 ? sends[0] : nil
    }

    private func tapSheetSendOnceAfterDraft(
        _ message: String,
        in web: XCUIElement,
        below sheetTitle: XCUIElement,
        within seconds: TimeInterval
    ) -> Bool {
        awaitCondition(seconds) {
            guard sheetTitle.exists,
                  hasUniqueTypedNewSessionDraft(message, in: web, below: sheetTitle),
                  let send = sheetSendButton(in: web, below: sheetTitle),
                  hittable(send) else { return false }
            send.tap()
            return true
        }
    }

    private func exactMessageStaticTextCount(_ message: String, in web: XCUIElement) -> Int {
        let match = NSPredicate(format: "label == %@ OR value == %@", message, message)
        return web.staticTexts.matching(match).count
    }

    private func transcriptExactMessageCount(
        _ message: String,
        in web: XCUIElement,
        below headerControl: XCUIElement,
        above composer: XCUIElement
    ) -> Int {
        let viewport = web.frame
        let headerFrame = headerControl.frame
        let composerFrame = composer.frame
        guard validFrame(viewport), validFrame(headerFrame), validFrame(composerFrame),
              headerFrame.maxY < composerFrame.minY else { return 0 }
        let match = NSPredicate(format: "label == %@ OR value == %@", message, message)
        return web.staticTexts.matching(match).allElementsBoundByIndex.filter { element in
            let frame = element.frame
            return validFrame(frame)
                && viewport.insetBy(dx: -2, dy: -2).contains(frame)
                && frame.minY >= headerFrame.maxY
                && frame.maxY <= composerFrame.minY
        }.count
    }

    private func matchingComposer(_ predicate: NSPredicate, in web: XCUIElement) -> XCUIElement? {
        [web.textViews.matching(predicate).firstMatch, web.textFields.matching(predicate).firstMatch]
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

    /// Measure the App's own portrait window (not the iPad panel or test runner screen) right after
    /// first launch before any keyboard appears, matching `SendProbeUITests.measureScreen`.
    private func reportIPadWindowSizeIfNeeded(in app: XCUIApplication) {
        let env = ProcessInfo.processInfo.environment
        let device = env["REHEARSAL_DEVICE"].flatMap { $0.isEmpty ? nil : $0 }
            ?? env["TEST_RUNNER_REHEARSAL_DEVICE"]
        guard device == "ipad-a16" else { return }
        if let size = measurePortraitWindow(in: app) {
            print("[rehearsal] screen_w=\(size.width) screen_h=\(size.height)")
        }
    }

    private func measurePortraitWindow(in app: XCUIApplication) -> (width: Int, height: Int)? {
        let window = app.windows.firstMatch
        var measured: (width: Int, height: Int)?
        _ = awaitCondition(10) {
            guard window.exists else { return false }
            let size = window.frame.size
            let w = size.width.rounded(), h = size.height.rounded()
            guard w.isFinite, h.isFinite, (1...4096).contains(w), (1...4096).contains(h), w < h else { return false }
            measured = (Int(w), Int(h))
            return true
        }
        return measured
    }

    private func validFrame(_ frame: CGRect) -> Bool {
        !frame.isEmpty && !frame.isInfinite
            && frame.minX.isFinite && frame.minY.isFinite
            && frame.maxX.isFinite && frame.maxY.isFinite
    }

    private func unobstructedHittable(_ element: XCUIElement, in app: XCUIApplication, web: XCUIElement) -> Bool {
        guard hittable(element) else { return false }
        let frame = element.frame
        guard validFrame(frame) else { return false }
        let webFrame = web.frame
        if validFrame(webFrame), !webFrame.insetBy(dx: -2, dy: -2).contains(frame) { return false }
        let keyboard = app.keyboards.firstMatch
        if keyboard.exists {
            let keyboardFrame = keyboard.frame
            if validFrame(keyboardFrame), frame.intersects(keyboardFrame) { return false }
        }
        return true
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
