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

    private enum OpenLanding: String {
        case workbench
        case signInPage = "sign_in_page"
        case consentPage = "consent_page"
        case welcomeOrList = "welcome_or_list"
        case other
        case unread
    }

    private enum AccountSignedIn: String {
        case `true`
        case `false`
        case unknown
    }

    private enum OpenIssuePhase: String {
        case none
        case rowLookup = "row_lookup"
        case tap
        case landingProbe = "landing_probe"
    }

    private enum OpenIssueType: String {
        case none
        case assertion
        case thrown
        case system
        case timeout
        case other
    }

    private enum ConsentOutcome: String {
        case passed
        case notPassed = "not_passed"
        case notShown = "not_shown"
    }

    private enum ObservationStatus: String {
        case valid
        case axIssue = "ax_issue"
    }

    private struct OAuthConsentTrace {
        var shown = false
        var tapped = false

        func outcome(reachedStableWorkbench: Bool) -> ConsentOutcome {
            guard shown else { return .notShown }
            return (tapped && reachedStableWorkbench) ? .passed : .notPassed
        }
    }

    private struct PostIssueReadState {
        var cancelTapped = false
        var accountTapped = false
        var sawAuthorizedList = false
        var navigatedByObservation: Bool { cancelTapped || accountTapped }
    }

    private struct OpenInstanceObservation {
        let issuePhase: OpenIssuePhase
        let issueType: OpenIssueType
        let consentTapped: Bool
        let consentOutcome: ConsentOutcome
        let landingReads: Int?
        let landing: OpenLanding?
        let accountSignedIn: AccountSignedIn?
        let observation: ObservationStatus?

        var suffix: String {
            var parts = " issue_phase=\(issuePhase.rawValue) issue_type=\(issueType.rawValue)"
                + " consent_tapped=\(consentTapped ? "true" : "false")"
                + " consent_outcome=\(consentOutcome.rawValue)"
            if let landingReads {
                parts += " landing_reads=\(landingReads)"
            }
            guard let landing else { return parts }
            parts += " landing=\(landing.rawValue)"
            if landing != .workbench, let accountSignedIn {
                parts += " account_signed_in=\(accountSignedIn.rawValue)"
            }
            if let observation {
                parts += " observation=\(observation.rawValue)"
            }
            return parts
        }
    }

    private static let demoEmail = "demo@avibe.bot"
    private static let host = "demo-app.avibe.bot"
    private static let done = "Done"
    private static let launchLanguage = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
    // Public XCTest predicate query against XCElementSnapshot's keyboard-focus attribute
    // (no private selector or KVC call). If focus cannot be proven, typing is skipped.
    private static let keyboardFocusPredicate = NSPredicate(format: "hasKeyboardFocus == true")
    private var failed = false
    private var issueCount = 0
    private var diagnosticObservationActive = false
    private var activeOpenIssuePhase: OpenIssuePhase?
    private var firstOpenIssuePhase: OpenIssuePhase?
    private var firstOpenIssueType: OpenIssueType?

    private final class IssueFlag: @unchecked Sendable {
        var raised = false
    }

    private static func mapIssueType(_ type: XCTIssue.IssueType) -> OpenIssueType {
        // Apple's public `XCTIssue.IssueType` has no dedicated timeout or snapshot case.
        // Never infer from issue descriptions, associatedError, or rawValue.
        switch type {
        case .assertionFailure:
            return .assertion
        case .thrownError:
            return .thrown
        case .system:
            return .system
        case .performanceRegression, .uncaughtException, .unmatchedExpectedFailure:
            return .other
        @unknown default:
            return .other
        }
    }

    override func record(_ issue: XCTIssue) {
        if !diagnosticObservationActive {
            issueCount += 1
            if firstOpenIssuePhase == nil, let phase = activeOpenIssuePhase {
                firstOpenIssuePhase = phase
                firstOpenIssueType = Self.mapIssueType(issue.type)
            }
        }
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
        var launched = false
        defer { if launched { app.terminate() } }

        step(.signinPassword) {
            guard let password = env["REHEARSAL_PASSWORD"], !password.isEmpty else {
                return (.failed, .config)
            }
            app.launchArguments = Self.launchLanguage + [
                "-AvibeRehearsalStageProbe", "1",
                "-AvibeCookieProbes", "1",
            ]
            app.launch() // Do not put credentials in the App's launch environment.
            launched = true
            return signIn(app, web: web, password: password)
        }
        step(.listInstance) {
            awaitCondition(30) { text("Where shall we begin?", in: web).exists && instanceRow(in: web) != nil }
                ? (.passed, .ok) : (.failed, .notFound)
        }
        var openObservation: OpenInstanceObservation?
        step(.openInstance, suffix: { openObservation?.suffix ?? "" }) {
            defer {
                activeOpenIssuePhase = nil
                let endMs = Int64((Date().timeIntervalSince1970 * 1_000).rounded(.down))
                print("[rehearsal-stage-window] end_ms=\(endMs)")
            }
            let beforeTapIssues = issueCount
            firstOpenIssuePhase = nil
            firstOpenIssueType = nil
            activeOpenIssuePhase = .rowLookup

            var consent = OAuthConsentTrace()
            var tapInitiated = false
            _ = awaitCondition(30) {
                guard let row = instanceRow(in: web, onlineOnly: true), hittable(row) else { return false }
                guard issueCount == beforeTapIssues else { return false }
                activeOpenIssuePhase = .tap
                tapInitiated = true
                row.tap()
                return true
            }
            guard tapInitiated else {
                let hadIssue = issueCount != beforeTapIssues
                let phase: OpenIssuePhase = hadIssue ? (firstOpenIssuePhase ?? .rowLookup) : .none
                let issueType: OpenIssueType = hadIssue ? (firstOpenIssueType ?? .other) : .none
                openObservation = OpenInstanceObservation(
                    issuePhase: phase,
                    issueType: issueType,
                    consentTapped: false,
                    consentOutcome: .notShown,
                    landingReads: nil,
                    landing: nil,
                    accountSignedIn: nil,
                    observation: nil
                )
                return hadIssue ? (.failed, .testIssue) : (.failed, .notHittable)
            }

            var enteredLandingProbe = false
            let reachedWorkbench: Bool
            if issueCount == beforeTapIssues {
                activeOpenIssuePhase = .landingProbe
                enteredLandingProbe = true
                reachedWorkbench = waitForWorkbench(app, allowOAuthConsent: true, consent: &consent)
            } else {
                reachedWorkbench = false
            }
            activeOpenIssuePhase = nil

            if reachedWorkbench && issueCount == beforeTapIssues {
                let consentOutcome = consent.outcome(reachedStableWorkbench: true)
                if consentOutcome == .notPassed {
                    // OAuth consent was observed without tapping Continue, yet Workbench
                    // later stabilized on its own: fail closed without reading Account or
                    // tapping anything further, while truthfully reporting stable Workbench.
                    openObservation = OpenInstanceObservation(
                        issuePhase: .none,
                        issueType: .none,
                        consentTapped: consent.tapped,
                        consentOutcome: .notPassed,
                        landingReads: nil,
                        landing: .workbench,
                        accountSignedIn: nil,
                        observation: .valid
                    )
                    return (.failed, .wrongLanding)
                }
                openObservation = OpenInstanceObservation(
                    issuePhase: .none,
                    issueType: .none,
                    consentTapped: consent.tapped,
                    consentOutcome: consentOutcome,
                    landingReads: nil,
                    landing: .workbench,
                    accountSignedIn: nil,
                    observation: nil
                )
                return (.passed, .ok)
            }

            let hadIssue = issueCount != beforeTapIssues
            let phase: OpenIssuePhase = hadIssue
                ? (firstOpenIssuePhase ?? (enteredLandingProbe ? .landingProbe : .tap))
                : .none
            let issueType: OpenIssueType = hadIssue ? (firstOpenIssueType ?? .other) : .none

            // The open already failed (`wrong_landing` or `test_issue`). Isolate extra read-only
            // observations in narrow non-strict XCTExpectFailure scopes so diagnostic AX issues
            // cannot overwrite `wrong_landing` with `test_issue` or alter the recorded `issue_phase`.
            let landingReads: Int?
            let landing: OpenLanding
            let signedIn: AccountSignedIn?
            let observation: ObservationStatus
            if hadIssue && phase == .landingProbe {
                let multi = observeLandingProbePostIssue(in: app, web: web, consent: &consent)
                landingReads = multi.reads
                landing = multi.landing
                signedIn = multi.signedIn
                observation = multi.observation
            } else {
                var readState = PostIssueReadState()
                let single = observePostFailureOnce(
                    in: app,
                    web: web,
                    allowWorkbench: hadIssue,
                    deadline: ProcessInfo.processInfo.systemUptime + 12,
                    deferCancelWhileUnread: false,
                    state: &readState
                )
                if single.landing == .consentPage { consent.shown = true }
                landingReads = nil
                landing = single.landing
                signedIn = single.signedIn
                observation = single.observation
            }
            openObservation = OpenInstanceObservation(
                issuePhase: phase,
                issueType: issueType,
                consentTapped: consent.tapped,
                consentOutcome: consent.outcome(reachedStableWorkbench: false),
                landingReads: landingReads,
                landing: landing,
                accountSignedIn: signedIn,
                observation: observation
            )
            return hadIssue ? (.failed, .testIssue) : (.failed, .wrongLanding)
        }
        step(.openConversation) {
            openNewConversation(in: web)
        }
        step(.sendMessage) {
            guard let box = newSessionComposer(in: web), isEmpty(box), markerCount(marker, in: web) == 0,
                  tap(box, within: 10) else { return (.failed, .notHittable) }
            box.typeText("Hello! Please reply with the code \(marker).")
            // Deliberately no coordinates, keyboard Return, retry of Send, or alternative send.
            guard tapSendOnce(in: web, within: 10) else { return (.failed, .notHittable) }
            return awaitCondition(30) {
                guard !text("New session", in: web).exists,
                      web.buttons["Back"].firstMatch.exists,
                      let emptied = chatComposer(in: web), isEmpty(emptied) else { return false }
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

    private func step(_ step: Step, suffix: () -> String = { "" }, _ run: () -> Outcome) {
        let start = ProcessInfo.processInfo.systemUptime
        let before = issueCount
        var outcome: Outcome = failed ? (.skipped, .afterFailure) : run()
        if issueCount != before { outcome = (.failed, .testIssue) }
        failed = failed || outcome.0 == .failed
        let ms = min(999_999, Int((ProcessInfo.processInfo.systemUptime - start) * 1_000))
        print("[rehearsal] step=\(step.rawValue) result=\(outcome.0.rawValue) ms=\(ms) detail=\(outcome.1.rawValue)\(suffix())")
    }

    private func signIn(_ app: XCUIApplication, web: XCUIElement, password: String) -> Outcome {
        guard app.wait(for: .runningForeground, timeout: 30),
              tap(web.buttons["Continue with email"].firstMatch, within: 90),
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
        var ignored = OAuthConsentTrace()
        return waitForWorkbench(app, allowOAuthConsent: false, consent: &ignored)
    }

    private func waitForWorkbench(
        _ app: XCUIApplication,
        allowOAuthConsent: Bool,
        consent: inout OAuthConsentTrace
    ) -> Bool {
        var stableSince: TimeInterval?
        var signInSince: TimeInterval?
        var consentTappedAt: TimeInterval?
        var leftConsentAfterTap = false
        var terminal = false
        var workbench = false
        let web = app.webViews.firstMatch
        let beforeIssues = issueCount
        _ = awaitCondition(60) {
            let screen = classifyRehearsalScreen(in: app)
            guard issueCount == beforeIssues else { return false }
            let now = ProcessInfo.processInfo.systemUptime
            if screen == .error || shows("listener-recovery-failure", in: app) || shows("runtime-open-timeout-notice", in: app) {
                terminal = true
            } else if screen == .consent {
                stableSince = nil
                signInSince = nil
                guard allowOAuthConsent else {
                    terminal = true
                    return true
                }
                consent.shown = true
                if let tappedAt = consentTappedAt {
                    // Still there after the tap, or back again: Continue did not get through.
                    if leftConsentAfterTap || now - tappedAt > GateEvidence.consentSettleSeconds {
                        terminal = true
                    }
                } else {
                    // Tap Continue at most once only when the same WebView still shows the known
                    // consent marker (`GateEvidence.consentMarker`), names the exact approved host
                    // (`consentNames(host: Self.host, in: web)`), has a uniquely hittable Continue
                    // button, and no XCTest issue has been recorded.
                    let hostMatches = consentNames(host: Self.host, in: web)
                    guard issueCount == beforeIssues else { return false }
                    guard hostMatches else {
                        terminal = true
                        return true
                    }
                    let continues = web.buttons.matching(NSPredicate(format: "label == %@", "Continue"))
                    let continueCount = continues.count
                    guard issueCount == beforeIssues else { return false }
                    if continueCount > 1 {
                        terminal = true
                    } else if continueCount == 1 {
                        let button = continues.firstMatch
                        if hittable(button) {
                            guard issueCount == beforeIssues,
                                  web.exists,
                                  workbenchComposer(in: web) == nil,
                                  hasOAuthConsentMarker(in: web),
                                  consentNames(host: Self.host, in: web),
                                  continues.count == 1,
                                  hittable(button),
                                  issueCount == beforeIssues else { return false }
                            consent.tapped = true
                            consentTappedAt = ProcessInfo.processInfo.systemUptime
                            button.tap()
                        }
                    }
                }
            } else {
                if consentTappedAt != nil { leftConsentAfterTap = true }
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
        return workbench && issueCount == beforeIssues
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

    private func isWebLoginPage(in web: XCUIElement) -> Bool {
        // avibe.bot web login markers (also used by FirstOpenRoundUITests); never on bundled pages.
        web.descendants(matching: .any).matching(
            NSPredicate(format: "label CONTAINS[c] %@", "Back to avibe.bot")
        ).firstMatch.exists
            || web.buttons["Sign up with email + password"].firstMatch.exists
    }

    private func isBundledWelcomeScreen(in web: XCUIElement) -> Bool {
        // Bundled `WelcomeHero` / `SignInWelcome` (rendered only when signed out).
        let welcomeText = NSPredicate(
            format: "label CONTAINS %@ OR label BEGINSWITH %@",
            "I’m Vibey", "Your AI partner"
        )
        return web.staticTexts.matching(welcomeText).firstMatch.exists
            && web.buttons["Continue with email"].firstMatch.exists
    }

    private func hasOAuthConsentMarker(in web: XCUIElement) -> Bool {
        // Matches `RealInstanceGateUITests.consentShown(in:)` via `GateEvidence.consentMarker`.
        web.staticTexts.matching(
            NSPredicate(format: "label CONTAINS[c] %@", GateEvidence.consentMarker)
        ).firstMatch.exists
    }

    private func hasReadableWebContent(in web: XCUIElement) -> Bool {
        // Positive existence-only evidence that the WebView exposes loaded AX content
        // (never reads raw labels or text).
        web.staticTexts.firstMatch.exists
            || web.buttons.firstMatch.exists
            || web.links.firstMatch.exists
            || web.textFields.firstMatch.exists
            || web.textViews.firstMatch.exists
    }

    private func classifyFailedOpenLanding(
        in app: XCUIApplication,
        web: XCUIElement,
        allowWorkbench: Bool = false
    ) -> OpenLanding {
        if web.exists {
            if allowWorkbench, workbenchComposer(in: web) != nil { return .workbench }
            // Do not infer `sign_in_page` from `runtime-open-awaiting-user` alone: `AppModel` enters
            // `.awaitingUser` for any `.authentication` finish (including OIDC consent). Use actual
            // login/consent markers and `classifyRehearsalScreen`.
            if isWebLoginPage(in: web) { return .signInPage }
            if isOnInstancesOrEmptyScreen(in: web) || isBundledWelcomeScreen(in: web) { return .welcomeOrList }
            let screen = classifyRehearsalScreen(in: app)
            if allowWorkbench, screen == .workbench { return .workbench }
            if screen == .consent { return .consentPage }
            if screen == .signIn { return .signInPage }
            if screen == .error { return .other }
            if hasReadableWebContent(in: web) { return .other }
        }
        if shows("listener-recovery-failure", in: app) || shows("runtime-open-timeout-notice", in: app) {
            return .other
        }
        return .unread
    }

    private func hasAuthorizedInstanceList(in web: XCUIElement) -> Bool {
        guard !isBundledWelcomeScreen(in: web),
              !text("Bring your work along.", in: web).exists,
              !text("Couldn’t load instances", in: web).exists else { return false }
        if instanceRow(in: web) != nil { return true }
        let currentButton = web.buttons.matching(NSPredicate(
            format: "label ENDSWITH %@ OR (label BEGINSWITH %@ AND label ENDSWITH %@)",
            ", current instance. Return to it", "Open ", " again"
        )).firstMatch
        return text("You’re in", in: web).exists && currentButton.exists
    }

    private func hasSignedInAccountSurface(in web: XCUIElement) -> Bool {
        // Presence checks only: never read account email or tap Sign out / Delete account.
        text("Signed in as", in: web).exists
            && web.buttons["Sign out on this device"].firstMatch.exists
            && web.buttons["Account and data"].firstMatch.exists
    }

    /// Runs a failure-only read-only AX observation in a narrow non-strict `XCTExpectFailure`
    /// scope so diagnostic query issues never overwrite an already established `wrong_landing`.
    private func runDiagnosticObservation<T>(fallback: T, _ body: (IssueFlag) -> T) -> (value: T, hadIssue: Bool) {
        let flag = IssueFlag()
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = { _ in
            flag.raised = true
            return true
        }
        let continuing = continueAfterFailure
        let previousDiagnostic = diagnosticObservationActive
        continueAfterFailure = true
        diagnosticObservationActive = true
        defer {
            diagnosticObservationActive = previousDiagnostic
            continueAfterFailure = continuing
        }
        let result = XCTExpectFailure(
            "open_instance post-failure landing/account observation is diagnostic only",
            options: options
        ) {
            body(flag)
        }
        return (flag.raised ? fallback : result, flag.raised)
    }

    private func observePostFailureOnce(
        in app: XCUIApplication,
        web: XCUIElement,
        allowWorkbench: Bool,
        deadline: TimeInterval,
        deferCancelWhileUnread: Bool,
        state: inout PostIssueReadState,
        lockedLanding: OpenLanding? = nil
    ) -> (landing: OpenLanding, signedIn: AccountSignedIn?, observation: ObservationStatus) {
        let landing: OpenLanding
        let landingHadIssue: Bool
        if let lockedLanding {
            landing = lockedLanding
            landingHadIssue = false
        } else {
            let landingRead = runDiagnosticObservation(fallback: OpenLanding.unread) { _ in
                classifyFailedOpenLanding(in: app, web: web, allowWorkbench: allowWorkbench)
            }
            landing = landingRead.value
            landingHadIssue = landingRead.hadIssue
        }

        if landing == .workbench {
            return (.workbench, nil, .valid)
        }

        guard ProcessInfo.processInfo.systemUptime < deadline else {
            return (landing, .unknown, landingHadIssue ? .axIssue : .valid)
        }

        let allowNavigation = !deferCancelWhileUnread || landing != .unread
        let accountRead = runDiagnosticObservation(fallback: AccountSignedIn.unknown) { flag in
            observeAccountSignedIn(
                in: app,
                web: web,
                deadline: deadline,
                allowNavigation: allowNavigation,
                state: &state,
                issueFlag: flag
            )
        }
        let observation: ObservationStatus = (landingHadIssue || accountRead.hadIssue) ? .axIssue : .valid
        return (landing, accountRead.value, observation)
    }

    private func observeLandingProbePostIssue(
        in app: XCUIApplication,
        web: XCUIElement,
        consent: inout OAuthConsentTrace
    ) -> (reads: Int, landing: OpenLanding, signedIn: AccountSignedIn?, observation: ObservationStatus) {
        let maxRounds = 3
        let pollInterval: TimeInterval = 2
        let deadline = ProcessInfo.processInfo.systemUptime + 12
        var state = PostIssueReadState()
        var lockedLanding: OpenLanding?
        var reads = 0
        var lastResult: (landing: OpenLanding, signedIn: AccountSignedIn?, observation: ObservationStatus) =
            (.unread, .unknown, .axIssue)

        for round in 1...maxRounds {
            reads = round
            let hasAnotherRound = round < maxRounds
                && (ProcessInfo.processInfo.systemUptime + pollInterval < deadline)
            let result = observePostFailureOnce(
                in: app,
                web: web,
                allowWorkbench: true,
                deadline: deadline,
                deferCancelWhileUnread: hasAnotherRound,
                state: &state,
                lockedLanding: lockedLanding
            )
            if result.landing == .consentPage { consent.shown = true }
            if state.navigatedByObservation, lockedLanding == nil {
                lockedLanding = result.landing
            }
            lastResult = result

            let landingSettled = result.landing == .workbench
                || (result.landing != .other && result.landing != .unread)
                || state.navigatedByObservation
            let accountSettled = result.landing == .workbench
                || (result.signedIn != nil && result.signedIn != .unknown)
            if result.observation == .valid && landingSettled && accountSettled {
                break
            }
            guard round < maxRounds,
                  ProcessInfo.processInfo.systemUptime + pollInterval < deadline else {
                break
            }
            Thread.sleep(forTimeInterval: pollInterval)
        }
        return (reads, lastResult.landing, lastResult.signedIn, lastResult.observation)
    }

    /// Scoped lookup for the native `RuntimeOpenAwaitingUserBanner` Cancel button.
    /// SwiftUI `.accessibilityIdentifier("runtime-open-awaiting-user")` on the banner `HStack`
    /// propagates to leaf controls (giving the Cancel button that identifier directly), or may
    /// expose a container with a nested Cancel button. Check exact identifier+label first, then
    /// exact scoped descendant; fail closed on ambiguity and never fall back to global Cancel.
    private func awaitingUserCancelButton(in app: XCUIApplication) -> XCUIElement? {
        let direct = app.buttons.matching(NSPredicate(
            format: "identifier == %@ AND label == %@",
            "runtime-open-awaiting-user", "Cancel"
        ))
        let directCount = direct.count
        if directCount > 1 { return nil }
        if directCount == 1 {
            let button = direct.firstMatch
            return hittable(button) ? button : nil
        }

        let banners = app.descendants(matching: .any).matching(
            NSPredicate(format: "identifier == %@", "runtime-open-awaiting-user")
        )
        guard banners.count == 1 else { return nil }
        let nested = banners.firstMatch.buttons.matching(NSPredicate(format: "label == %@", "Cancel"))
        guard nested.count == 1 else { return nil }
        let button = nested.firstMatch
        return hittable(button) ? button : nil
    }

    /// Bounded read-only Account observation after a non-workbench `open_instance` landing:
    /// inspects an already-visible bundled surface or uses native `runtime-open-awaiting-user`
    /// Cancel -> `.onboarding(.instances)` -> bundled Brand `Account`. Anything else is `unknown`.
    private func observeAccountSignedIn(
        in app: XCUIApplication,
        web: XCUIElement,
        deadline: TimeInterval,
        allowNavigation: Bool,
        state: inout PostIssueReadState,
        issueFlag: IssueFlag
    ) -> AccountSignedIn {
        func remaining(_ cap: TimeInterval) -> TimeInterval {
            max(0, min(cap, deadline - ProcessInfo.processInfo.systemUptime))
        }
        func settled(_ value: AccountSignedIn) -> AccountSignedIn {
            issueFlag.raised ? .unknown : value
        }

        guard ProcessInfo.processInfo.systemUptime < deadline, !issueFlag.raised else { return .unknown }

        if state.accountTapped {
            guard web.exists, !shows("runtime-open-awaiting-user", in: app), !isWebLoginPage(in: web) else {
                return .unknown
            }
            if isBundledWelcomeScreen(in: web) { return settled(.false) }
            if state.sawAuthorizedList, hasSignedInAccountSurface(in: web) { return settled(.true) }
            return .unknown
        }

        if web.exists, !shows("runtime-open-awaiting-user", in: app), !isWebLoginPage(in: web) {
            if isBundledWelcomeScreen(in: web) { return settled(.false) }
            if allowNavigation, isOnInstancesOrEmptyScreen(in: web) {
                return settled(observeBundledInstancesAndAccount(in: web, deadline: deadline, state: &state, issueFlag: issueFlag))
            }
        }

        guard !state.cancelTapped, allowNavigation, ProcessInfo.processInfo.systemUptime < deadline else {
            return .unknown
        }
        guard let cancel = awaitingUserCancelButton(in: app),
              !issueFlag.raised,
              ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        state.cancelTapped = true
        cancel.tap()
        guard !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        var sawWelcome = false
        var sawInstances = false
        _ = awaitCondition(remaining(6), abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline }) {
            guard web.exists, !shows("runtime-open-awaiting-user", in: app) else { return false }
            if isBundledWelcomeScreen(in: web) {
                sawWelcome = true
                return true
            }
            if isOnInstancesOrEmptyScreen(in: web) {
                sawInstances = true
                return true
            }
            return text("Couldn’t load instances", in: web).exists
        }
        if sawWelcome { return settled(.false) }
        guard sawInstances, !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        return settled(observeBundledInstancesAndAccount(in: web, deadline: deadline, state: &state, issueFlag: issueFlag))
    }

    private func observeBundledInstancesAndAccount(
        in web: XCUIElement,
        deadline: TimeInterval,
        state: inout PostIssueReadState,
        issueFlag: IssueFlag
    ) -> AccountSignedIn {
        guard ProcessInfo.processInfo.systemUptime < deadline, !issueFlag.raised else { return .unknown }
        var sawWelcome = false
        var sawAuthorizedList = false
        let listBudget = max(0, min(4, deadline - ProcessInfo.processInfo.systemUptime))
        _ = awaitCondition(listBudget, abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline }) {
            if isBundledWelcomeScreen(in: web) {
                sawWelcome = true
                return true
            }
            if hasAuthorizedInstanceList(in: web) {
                sawAuthorizedList = true
                return true
            }
            return text("Bring your work along.", in: web).exists
                || text("Couldn’t load instances", in: web).exists
        }
        if sawWelcome { return issueFlag.raised ? .unknown : .false }
        guard sawAuthorizedList, !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else {
            return .unknown
        }
        state.sawAuthorizedList = true
        guard !state.accountTapped else { return .unknown }
        let accountButton = web.buttons["Account"].firstMatch
        let tapBudget = max(0, min(4, deadline - ProcessInfo.processInfo.systemUptime))
        guard tapBudget > 0, awaitCondition(
            tapBudget,
            abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline },
            {
                guard !state.accountTapped,
                      ProcessInfo.processInfo.systemUptime < deadline,
                      hasAuthorizedInstanceList(in: web),
                      hittable(accountButton),
                      !issueFlag.raised,
                      ProcessInfo.processInfo.systemUptime < deadline else { return false }
                state.accountTapped = true
                accountButton.tap()
                return true
            }
        ) else { return .unknown }
        guard !issueFlag.raised, ProcessInfo.processInfo.systemUptime < deadline else { return .unknown }
        var sawSignedInAccount = false
        let accountBudget = max(0, min(4, deadline - ProcessInfo.processInfo.systemUptime))
        _ = awaitCondition(accountBudget, abort: { issueFlag.raised || ProcessInfo.processInfo.systemUptime >= deadline }) {
            if isBundledWelcomeScreen(in: web) {
                sawWelcome = true
                return true
            }
            if hasSignedInAccountSurface(in: web) {
                sawSignedInAccount = true
                return true
            }
            return false
        }
        if issueFlag.raised { return .unknown }
        if sawWelcome { return .false }
        return sawSignedInAccount ? .true : .unknown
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
            guard text("New session", in: web).exists,
                  !text("Couldn't load projects — close and reopen to retry.", in: web).exists,
                  !text("No projects yet — add one before starting a chat", in: web).exists,
                  let box = newSessionComposer(in: web) else { return false }
            return box.isEnabled && isEmpty(box)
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

    private func newSessionComposer(in web: XCUIElement) -> XCUIElement? {
        let placeholder = "Describe what you want the agent to do…"
        let hint = NSPredicate(format: "label == %@ OR placeholderValue == %@", placeholder, placeholder)
        return matchingComposer(hint, in: web)
    }

    private func matchingComposer(_ predicate: NSPredicate, in web: XCUIElement) -> XCUIElement? {
        [web.textViews.matching(predicate).firstMatch, web.textFields.matching(predicate).firstMatch]
            .first { $0.exists }
    }

    private func tapSendOnce(in web: XCUIElement, within seconds: TimeInterval) -> Bool {
        let sends = web.buttons.matching(NSPredicate(format: "label == %@", "Send"))
        return awaitCondition(seconds) {
            guard let button = sends.allElementsBoundByIndex.first(where: hittable) else { return false }
            button.tap()
            return true
        }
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

    private func awaitCondition(
        _ seconds: TimeInterval,
        abort: () -> Bool = { false },
        _ condition: () -> Bool
    ) -> Bool {
        let deadline = ProcessInfo.processInfo.systemUptime + seconds
        let before = issueCount
        while ProcessInfo.processInfo.systemUptime < deadline && before == issueCount && !abort() {
            if condition() { return before == issueCount && !abort() }
            Thread.sleep(forTimeInterval: 0.4)
        }
        return false
    }
}
