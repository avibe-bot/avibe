import Foundation
import XCTest

/// One round of `ios-first-open-rounds.yml`: a fresh install signs in with the CI account and opens
/// the instance, and the round says where that first open landed and, when it landed on avibe.bot's
/// sign-in, where a second open lands after what a person does about it, step by step.
///
/// The workflow uninstalls and reinstalls the App before every round, so each round starts from a
/// new website data store, as a new user does. The first open's row is tapped as soon as it is seen
/// online in the list (the round says how long it was listed offline first, `row_online_after`).
/// The arm is `ROUND_ARM` (`TEST_RUNNER_ROUND_ARM`), and it is the only difference between rounds:
/// `probes_off` launches the App with no argument, `probes_on` with the DEBUG-only
/// `-AvibeCookieProbes 1` (the App's cookie probes at the sign-in, the tap and before the first
/// load).
///
/// The second open, once, only after a first open that landed on sign-in: Cancel
/// on the sign-in banner (or, with no banner, the toolbar's Switch Instance), the instance list, the
/// same row again, and the same 60 s classification. After a first open that reached anything else
/// the second is `none`.
///
/// The round prints one closed line, `[rounds] round=<k> arm=<probes_off|probes_on>
/// first=<workbench|signin|other> second=<workbench|signin|other|none> fresh=<true|false>
/// row_online_after=<whole seconds from the row first listed to first seen online>
/// other_view=<`otherViews` token|none> other_view_count=<0...9>`, and,
/// only when the first open landed on sign-in, each step of the second open after it:
/// `cancel_found=<bool> back_via=<cancel|menu|none> back_at_list=<bool> row_found=<bool>
/// row_tapped=<bool> second_class=<workbench|signin|instance-list|consent|error|unknown|none>`
/// (`second_class` is the screen class at the end of the second open's wait, `none` when no way
/// back was found), and `second_from=<epoch seconds>`, when the second open began (the report reads
/// the first open's App log lines only before it), then what a person could reach on that sign-in
/// page, read once before the second open's first tap (booleans and counts clamped to 0...99, no
/// tap, no label text; read in the printed order within `reachableSeconds`, checked between reads;
/// a field not read in time, or whose query raised an XCTest issue, and every field after it, is
/// `none`; such an issue is an expected failure and does not end the round): `banner=<bool>` (the
/// banner's identifier anywhere in the App), `banner_button=<bool>` (a button that itself carries
/// that identifier: SwiftUI hands a parent's identifier to each child, so the banner may be no
/// container), `cancel_any=<bool>` (a button labelled Cancel anywhere), `cancel_in_web=<bool>`, `instance_options=<bool>`,
/// `refresh_instances=<bool>`, `back_button=<bool>` (a navigation bar back button or a button
/// labelled Back), `keyboard=<bool>`, `webview_count=<n>`, `signin_web_buttons=<n>`,
/// `signin_web_statics=<n>`, `onboarding_welcome=<bool>` (a text only the App's own onboarding
/// shows: its welcome greeting or title, or its email step's title), `app_list=<bool>` (the App's
/// instance list or empty page, as the gate reads it) and `web_login=<bool>` (a control only
/// avibe.bot's own login page has: its header's "Back to avibe.bot" or its "Sign up with email +
/// password" link; "Continue with email" and "Sign in with password" are on both pages).
/// A second closed line follows it, `[rounds] marks round=<k> arm=<arm> list_at=<epoch seconds>
/// tap_at=<epoch seconds> landed_at=<epoch seconds>`: when the instance row was first seen online,
/// when the first open's tap was made, and when the screen it landed on was first seen (before the
/// hold that decides it; the workflow reads the App's cookie files' modification time and count at
/// those moments).
/// `other_view` names what the App shows when the first open landed on `other` (`none` for any
/// other landing, and when nothing in the list was true): the first true of the `otherViews`
/// list in its fixed order, by existence queries on the App's own identifiers and on the gate's screen
/// class only (nothing is tapped, no label text is read or printed, no screenshot is taken);
/// `other_view_count` is how many of the list were true, clamped to 9. The read is bounded by
/// `otherViewSeconds`; a query that raised an XCTest issue ends it, as in the controls read.
/// It never fails for where it landed: that is the measurement. It fails only when
/// it could not measure (configuration, sign-in, the instance row of the first open).
/// When the test body does not emit a landing, teardown tries the same existence queries before
/// terminating the App. A missing App or incomplete read is `unknown`, not a guessed screen.
/// No screenshots, no attachments, no label text, host or address in any line.
final class FirstOpenRoundUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    /// How long the round waits for an open to land.
    static let outcomeSeconds: TimeInterval = 60
    /// The sign-in banner or page must stay this long to count (as in the gate's Stage 3).
    static let signInHoldSeconds: TimeInterval = GateEvidence.awaitingUserSeconds
    /// After the way back from the sign-in page: how long to wait for the instance list and its row.
    static let backToListSeconds: TimeInterval = GateEvidence.reopenListSeconds
    /// The arms and the DEBUG-only launch arguments each adds to every round's.
    static let armArguments: [String: [String]] = [
        "probes_off": [],
        "probes_on": ["-AvibeCookieProbes", "1"],
    ]
    /// The most the controls read may take (checked between reads; one read is bounded by XCTest).
    static let reachableSeconds: TimeInterval = 20
    /// The most the read of a landing on `other` may take (the same way).
    static let otherViewSeconds: TimeInterval = 20
    /// What a first open that landed on `other` can show, in the order the first true one is printed
    /// (the workflow's step reads exactly these tokens). `web-blank` is a web view with none of the
    /// web screens below it, `no-webview` has no web view at all.
    static let otherViews = [
        "system-alert", "not-foreground", "health-consent", "listener-failure", "open-timeout",
        "open-notice", "loading", "web-error", "consent", "instance-list", "signin-page",
        "onboarding-welcome", "workbench", "web-blank", "no-webview",
    ]
    /// A text only the App's own onboarding shows: its welcome greeting or title, or its email
    /// step's title.
    static var onboardingPredicate: NSPredicate {
        NSPredicate(
            format: "label CONTAINS %@ OR label BEGINSWITH %@ OR label == %@",
            "I’m Vibey", "Your AI partner", "It starts with an email."
        )
    }

    /// Epoch seconds: when the screen the last `waitForLanding` returned was first seen.
    private var landingSeenAt = 0
    /// Epoch seconds: when the AI-service consent sheet was accepted during `waitForLanding`
    /// (`0` if no sheet appeared), so opening time excludes the time the sheet stood.
    private var aiConsentAcceptedAt = 0
    private var roundIdentity: (index: Int, arm: String)?
    private var roundApp: XCUIApplication?
    private var printedLanding = false

    enum Landed: String {
        case workbench
        case signin
        case other
    }

    /// What the wait for the instance row saw: the list's own markers, the row, and the tap.
    struct RowWait {
        var listSeen = false
        var rowFound = false
        var tapped = false
        /// Whole seconds from the row first listed to first seen online.
        var onlineAfter = 0
        /// Epoch seconds: the row first seen online, and the tap.
        var onlineAt = 0
        var tappedAt = 0
    }

    /// The second open, step by step; the strings are the printed values.
    struct SecondOpen {
        var landed: Landed = .other
        var cancelFound = false
        var backVia = "none"
        var backAtList = false
        var rowFound = false
        var rowTapped = false
        var screenClass = "none"
        var startedAt = 0
    }

    /// What the App showed when the first open landed on `other`, as printed.
    struct OtherView {
        var name = "none"
        var count = 0
    }

    /// What a person could reach when a round landed on sign-in, as printed: `true`/`false` or a
    /// count, `none` when not read; the round line prints `text`.
    struct Reachable {
        var banner = "none"
        var bannerButton = "none"
        var cancelAny = "none"
        var cancelInWeb = "none"
        var instanceOptions = "none"
        var refreshInstances = "none"
        var backButton = "none"
        var keyboard = "none"
        var webViewCount = "none"
        var webButtons = "none"
        var webStatics = "none"
        var onboardingWelcome = "none"
        var appList = "none"
        var webLogin = "none"

        var text: String {
            "banner=\(banner) banner_button=\(bannerButton) cancel_any=\(cancelAny) cancel_in_web=\(cancelInWeb) instance_options=\(instanceOptions) refresh_instances=\(refreshInstances) back_button=\(backButton) keyboard=\(keyboard) webview_count=\(webViewCount) signin_web_buttons=\(webButtons) signin_web_statics=\(webStatics) onboarding_welcome=\(onboardingWelcome) app_list=\(appList) web_login=\(webLogin)"
        }
    }

    func testOneRound() {
        let env = ProcessInfo.processInfo.environment
        let roundIndex = Int(env["ROUND_INDEX"] ?? env["TEST_RUNNER_ROUND_INDEX"] ?? "") ?? 0
        let arm = env["ROUND_ARM"] ?? env["TEST_RUNNER_ROUND_ARM"] ?? ""
        guard (1...10).contains(roundIndex), let armArguments = Self.armArguments[arm] else {
            XCTFail("Stage 0 (config): ROUND_INDEX must be 1-10 and ROUND_ARM probes_off or probes_on")
            return
        }
        roundIdentity = (roundIndex, arm)
        let config = loadConfigOrFail()
        let deadline = Date().addingTimeInterval(8 * 60)

        let avibe = XCUIApplication(bundleIdentifier: avibeBundleID)
        roundApp = avibe
        avibe.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
            + armArguments
        avibe.launch()
        guard avibe.wait(for: .runningForeground, timeout: 30) else {
            XCTFail("Stage 2 (sign-in): Avibe did not reach runningForeground within 30s")
            return
        }

        let signIn = runPasswordSignInStage(in: avibe, config: config, deadline: deadline)
        guard (signIn["ok"] as? Bool) == true else {
            return
        }
        let fresh = (signIn["alreadySignedIn"] as? Bool) == false

        let firstRow = tapInstanceRow(in: avibe, host: config.instanceHost, deadline: deadline)
        guard firstRow.tapped else {
            XCTFail("Stage 3 (open-instance): the instance row did not appear online within 90s")
            return
        }
        let first = waitForLanding(in: avibe, host: config.instanceHost)
        // Exclude time the AI consent sheet stood from the measured opening window.
        let effectiveTapAt = max(firstRow.tappedAt, aiConsentAcceptedAt)
        // An open that settled on neither screen: when its wait ended.
        let landedAt = landingSeenAt > 0 ? landingSeenAt : Int(Date().timeIntervalSince1970)
        // The landing is read at once, while the screen is the one the wait ended on.
        let view = first == .other ? otherView(in: avibe) : OtherView()
        // Read before the second open's first tap, while the page is the one the round held.
        let reach: Reachable? = first == .signin ? reachable(in: avibe) : nil
        let second: SecondOpen? = first == .signin ? secondOpen(in: avibe, host: config.instanceHost, deadline: deadline) : nil
        var line = "[rounds] round=\(roundIndex) arm=\(arm) first=\(first.rawValue) second=\(second?.landed.rawValue ?? "none") fresh=\(fresh) row_online_after=\(firstRow.onlineAfter) other_view=\(view.name) other_view_count=\(view.count)"
        if let second {
            line += " cancel_found=\(second.cancelFound) back_via=\(second.backVia) back_at_list=\(second.backAtList) row_found=\(second.rowFound) row_tapped=\(second.rowTapped) second_class=\(second.screenClass) second_from=\(second.startedAt)"
        }
        if let reach {
            line += " " + reach.text
        }
        line += "\n[rounds] marks round=\(roundIndex) arm=\(arm) list_at=\(firstRow.onlineAt) tap_at=\(effectiveTapAt) landed_at=\(landedAt)"
        print(line)
        printedLanding = true
    }

    override func tearDown() {
        defer { super.tearDown() }
        // An assertion can stop the test body before it reaches its own failure branch. Read
        // here, before terminating the App, if XCTest could still run teardown.
        if !printedLanding, let round = roundIdentity {
            let view = roundApp.map { otherView(in: $0, requireComplete: true) } ?? OtherView(name: "unknown")
            print("[rounds] noresult round=\(round.index) arm=\(round.arm) noresult_view=\(view.name) noresult_view_count=\(view.count)")
        }
        if let app = roundApp, app.state != .notRunning {
            app.terminate()
        }
    }

    /// Set by the expected-failure matcher when a query inside the controls read raised an issue.
    final class IssueFlag: @unchecked Sendable {
        var raised = false
    }

    /// Which controls exist on the page a round landed on as sign-in, by closed predicates only:
    /// nothing is tapped, no label is read out, every count is clamped to 0...99. The fields are read
    /// in the printed order; the read stops at `reachableSeconds` or at the first query that raised an
    /// XCTest issue (a snapshot that timed out, say), leaving that field and the rest `none`. Such an
    /// issue is an expected failure here, so it never ends the round.
    private func reachable(in app: XCUIApplication) -> Reachable {
        let end = Date().addingTimeInterval(Self.reachableSeconds)
        let flag = IssueFlag()
        // An expected failure may still stop a test that does not continue after failures.
        let continuing = continueAfterFailure
        continueAfterFailure = true
        defer { continueAfterFailure = continuing }
        return XCTExpectFailure("the controls read is diagnostic only", options: Self.diagnosticOptions(flag)) { () -> Reachable in
            let bannerID = "runtime-open-awaiting-user"
            let cancel = NSPredicate(format: "label ==[c] %@", "Cancel")
            let webView = app.webViews.firstMatch
            var webExists = false
            func named(_ text: String) -> NSPredicate {
                NSPredicate(format: "identifier == %@ OR label == %@", text, text)
            }
            func clamped(_ count: Int) -> String {
                "\(min(max(count, 0), 99))"
            }
            // The web view first (not printed): with none, its fields are false and 0.
            let reads: [(WritableKeyPath<Reachable, String>?, () -> String)] = [
                (nil, { webExists = webView.exists; return "" }),
                (\.banner, { "\(app.descendants(matching: .any)[bannerID].firstMatch.exists)" }),
                (\.bannerButton, { "\(app.buttons.matching(identifier: bannerID).firstMatch.exists)" }),
                (\.cancelAny, { "\(app.buttons.matching(cancel).firstMatch.exists)" }),
                (\.cancelInWeb, { "\(webExists && webView.buttons.matching(cancel).firstMatch.exists)" }),
                (\.instanceOptions, { "\(app.buttons.matching(named("Instance options")).firstMatch.exists)" }),
                (\.refreshInstances, { "\(app.buttons.matching(named("Refresh instances")).firstMatch.exists)" }),
                (\.backButton, {
                    "\(app.navigationBars.buttons.matching(identifier: "BackButton").firstMatch.exists || app.buttons.matching(NSPredicate(format: "label ==[c] %@", "Back")).firstMatch.exists)"
                }),
                (\.keyboard, { "\(app.keyboards.firstMatch.exists)" }),
                (\.webViewCount, { clamped(app.webViews.count) }),
                (\.webButtons, { webExists ? clamped(webView.buttons.count) : "0" }),
                (\.webStatics, { webExists ? clamped(webView.staticTexts.count) : "0" }),
                // The App's own onboarding: the welcome greeting and title, the email step's title.
                (\.onboardingWelcome, {
                    "\(webExists && webView.staticTexts.matching(Self.onboardingPredicate).firstMatch.exists)"
                }),
                (\.appList, { "\(webExists && self.isOnInstancesOrEmptyScreen(in: webView))" }),
                // avibe.bot's own login page: its header link and its sign-up link (not in the App).
                (\.webLogin, {
                    "\(webExists && (webView.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS[c] %@", "Back to avibe.bot")).firstMatch.exists || webView.buttons.matching(NSPredicate(format: "label == %@", "Sign up with email + password")).firstMatch.exists))"
                }),
            ]
            var result = Reachable()
            for (field, read) in reads {
                guard Date() < end, !flag.raised else { break }
                let value = read()
                guard !flag.raised else { break }
                if let field {
                    result[keyPath: field] = value
                }
            }
            return result
        }
    }

    /// Options for a diagnostic read: an XCTest issue it raises is expected, and sets the flag.
    private static func diagnosticOptions(_ flag: IssueFlag) -> XCTExpectedFailure.Options {
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = { _ in
            flag.raised = true
            return true
        }
        return options
    }

    /// What the App shows after a first open that landed on `other`, by existence queries only
    /// (the App's own identifiers, and the gate's screen class): the first true token of
    /// `otherViews` in its order and how many were true. A token whose read did not happen in
    /// time, or after a query raised an XCTest issue, is not true, and the tokens before it were
    /// all read, so the name is the first true of those read.
    private func otherView(in app: XCUIApplication, requireComplete: Bool = false) -> OtherView {
        let end = Date().addingTimeInterval(Self.otherViewSeconds)
        let flag = IssueFlag()
        let continuing = continueAfterFailure
        continueAfterFailure = true
        defer { continueAfterFailure = continuing }
        return XCTExpectFailure("the landing read is diagnostic only", options: Self.diagnosticOptions(flag)) { () -> OtherView in
            func appCanBeQueried() -> Bool {
                let state = app.state
                return !flag.raised && state != .notRunning && state != .unknown
            }
            if requireComplete && !appCanBeQueried() {
                return OtherView(name: "unknown")
            }
            let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
            let webView = app.webViews.firstMatch
            var webExists = false
            var screen = "unknown"
            var onboarding = false
            func shown(_ identifier: String) -> Bool {
                app.descendants(matching: .any)[identifier].firstMatch.exists
            }
            // In `otherViews` order; the entry with no token reads the web view and its class once,
            // before the web tokens (the native ones need no web view).
            let reads: [(String?, () -> Bool)] = [
                ("system-alert", { springboard.alerts.firstMatch.exists || app.alerts.firstMatch.exists }),
                ("not-foreground", { app.state != .runningForeground }),
                ("health-consent", { shown("health.allow") }),
                ("listener-failure", { shown("listener-recovery-failure") }),
                ("open-timeout", { shown("runtime-open-timeout-notice") }),
                ("open-notice", { shown("runtime-open-slow") || shown("runtime-cached-offline") || shown("runtime-cached-timeout") }),
                ("loading", {
                    shown("runtime-open-progress") || shown("listener-recovery-progress")
                        || shown("held-retry-progress") || shown("runtime-skeleton")
                }),
                (nil, {
                    webExists = webView.exists
                    screen = self.classifyGateScreen(in: app).rawValue
                    onboarding = webExists && webView.staticTexts.matching(Self.onboardingPredicate).firstMatch.exists
                    return false
                }),
                ("web-error", { screen == "error" }),
                ("consent", { screen == "consent" }),
                ("instance-list", { screen == "instance-list" }),
                ("signin-page", { screen == "sign-in" }),
                ("onboarding-welcome", { onboarding }),
                ("workbench", { screen == "workbench" }),
                ("web-blank", { webExists && screen == "unknown" && !onboarding }),
                ("no-webview", { !webExists }),
            ]
            var result = OtherView()
            for (token, read) in reads {
                guard Date() < end, !flag.raised else {
                    if requireComplete { return OtherView(name: "unknown") }
                    break
                }
                let value = read()
                guard !flag.raised, let token, value else { continue }
                if result.name == "none" {
                    result.name = token
                }
                result.count += 1
            }
            if requireComplete && (flag.raised || result.count == 0 || !appCanBeQueried()) {
                return OtherView(name: "unknown")
            }
            result.count = min(result.count, 9)
            return result
        }
    }

    /// What a person does on avibe.bot's sign-in page, once: Cancel on the banner (the button inside
    /// the banner element only, never a Cancel of the page) or, with no banner, Switch Instance in
    /// the runtime toolbar's menu; then the same row of the instance list again, and where that open
    /// lands. No way back, or no row within 30 s, is `other`. Each step is recorded; nothing is
    /// tapped that v2 did not tap.
    private func secondOpen(in app: XCUIApplication, host: String, deadline: Date) -> SecondOpen {
        var result = SecondOpen()
        result.startedAt = Int(Date().timeIntervalSince1970)
        let banner = app.descendants(matching: .any)["runtime-open-awaiting-user"].firstMatch
        let cancel = banner.buttons["Cancel"].firstMatch
        result.cancelFound = banner.exists && cancel.exists && cancel.isHittable
        if result.cancelFound {
            cancel.tap()
            result.backVia = "cancel"
        } else {
            // The App's own menu label; avibe.bot's sign-in page has no such button.
            let options = app.buttons["Instance options"].firstMatch
            guard options.exists && options.isHittable else {
                return result
            }
            options.tap()
            let switchInstance = app.buttons["Switch Instance"].firstMatch
            guard switchInstance.waitForExistence(timeout: 5) && switchInstance.isHittable else {
                return result
            }
            switchInstance.tap()
            result.backVia = "menu"
        }
        let row = tapInstanceRow(in: app, host: host, deadline: deadline, budget: Self.backToListSeconds, watchList: true)
        result.backAtList = row.listSeen
        result.rowFound = row.rowFound
        result.rowTapped = row.tapped
        if row.tapped {
            result.landed = waitForLanding(in: app, host: host)
        }
        result.screenClass = screenClass(in: app)
        return result
    }

    /// The gate's screen class, printed as the round line spells it.
    private func screenClass(in app: XCUIApplication) -> String {
        switch classifyGateScreen(in: app) {
        case .signIn: return "signin"
        case let screen: return screen.rawValue
        }
    }

    /// Taps the instance's row once it is listed and not offline, refreshing the list every 6 s
    /// while the row is missing or offline. With `watchList`, it also records whether the instance
    /// list's own markers showed.
    private func tapInstanceRow(in app: XCUIApplication, host: String, deadline: Date, budget: TimeInterval = 90,
                                watchList: Bool = false) -> RowWait {
        let webView = app.webViews.firstMatch
        let end = min(deadline, Date().addingTimeInterval(budget))
        var result = RowWait()
        var firstFound: Date?
        var lastRefreshAt = Date.distantPast
        while Date() < end {
            _ = dismissSystemAlertsIfPresent()
            if watchList && !result.listSeen && isOnInstancesOrEmptyScreen(in: webView) {
                result.listSeen = true
            }
            if let row = findInstanceRow(matchingHost: host, in: webView) {
                result.rowFound = true
                let found = firstFound ?? Date()
                firstFound = found
                let label = row.label
                if !label.localizedCaseInsensitiveContains("Offline ·") && !label.localizedCaseInsensitiveContains("is offline") {
                    result.onlineAfter = Int(Date().timeIntervalSince(found))
                    result.onlineAt = Int(Date().timeIntervalSince1970)
                    if !row.isHittable {
                        webView.swipeUp(velocity: .slow)
                        Thread.sleep(forTimeInterval: 0.3)
                    }
                    row.tap()
                    result.tapped = true
                    result.tappedAt = Int(Date().timeIntervalSince1970)
                    return result
                }
            }
            if Date().timeIntervalSince(lastRefreshAt) >= 6 {
                let refresh = webView.buttons["Refresh instances"].firstMatch
                if refresh.exists && refresh.isHittable {
                    refresh.tap()
                    lastRefreshAt = Date()
                }
            }
            Thread.sleep(forTimeInterval: 0.6)
        }
        return result
    }

    /// Where an open landed within `outcomeSeconds`: the workbench (seen steadily for 3 s,
    /// nothing loading), avibe.bot's sign-in (the awaiting banner or the sign-in page, held for
    /// `signInHoldSeconds`), or anything else (an error, a page that never settled, an outcome
    /// that showed too late to be held before the time ran out). The consent
    /// page of an instance the account does not own gets one Continue, as in the gate.
    private func waitForLanding(in app: XCUIApplication, host: String) -> Landed {
        landingSeenAt = 0
        aiConsentAcceptedAt = 0
        let webView = app.webViews.firstMatch
        var end = Date().addingTimeInterval(Self.outcomeSeconds)
        var workbenchSince: Date?
        var workbenchObservations = 0
        var signInSince: Date?
        var consentTapped = false
        while Date() < end {
            _ = dismissSystemAlertsIfPresent()
            // The native "Before you start" AI-consent sheet is not a failed or slow open;
            // accept it and exclude the time it stood from both `outcomeSeconds` and `tap_at`.
            let sheetStart = Date()
            if acceptAIConsentIfPresent(in: app, captureScreenshot: false) {
                end = end.addingTimeInterval(Date().timeIntervalSince(sheetStart))
                aiConsentAcceptedAt = Int(Date().timeIntervalSince1970)
                workbenchSince = nil
                workbenchObservations = 0
                signInSince = nil
                continue
            }
            if app.descendants(matching: .any)["listener-recovery-failure"].firstMatch.exists
                || app.descendants(matching: .any)["runtime-open-timeout-notice"].firstMatch.exists {
                return .other
            }
            let screen = classifyGateScreen(in: app)
            if screen == .error {
                return .other
            }
            if screen == .consent {
                workbenchSince = nil
                workbenchObservations = 0
                signInSince = nil
                if !consentTapped && consentNames(host: host, in: webView) {
                    let proceed = webView.buttons["Continue"].firstMatch
                    if proceed.exists && proceed.isHittable {
                        proceed.tap()
                        consentTapped = true
                    }
                }
                Thread.sleep(forTimeInterval: 0.6)
                continue
            }

            let awaiting = app.descendants(matching: .any)["runtime-open-awaiting-user"].firstMatch.exists
            if awaiting || screen == .signIn {
                let since = signInSince ?? Date()
                signInSince = since
                if Date().timeIntervalSince(since) >= Self.signInHoldSeconds {
                    landingSeenAt = Int(since.timeIntervalSince1970)
                    return .signin
                }
            } else {
                signInSince = nil
            }

            let loading = app.descendants(matching: .any)["runtime-open-progress"].firstMatch.exists
                || app.descendants(matching: .any)["listener-recovery-progress"].firstMatch.exists
                || app.descendants(matching: .any)["held-retry-progress"].firstMatch.exists
                || app.descendants(matching: .any)["runtime-skeleton"].firstMatch.exists
            if screen == .workbench && !loading && !awaiting {
                let since = workbenchSince ?? Date()
                workbenchSince = since
                workbenchObservations += 1
                if workbenchObservations >= GateEvidence.minStableObservations
                    && Date().timeIntervalSince(since) >= GateEvidence.stableWorkbenchSeconds {
                    landingSeenAt = Int(since.timeIntervalSince1970)
                    return .workbench
                }
            } else {
                workbenchSince = nil
                workbenchObservations = 0
            }
            Thread.sleep(forTimeInterval: 0.6)
        }
        // Out of time before either outcome was held: neither counts.
        return .other
    }
}
