import Foundation
import XCTest

/// One round of `ios-first-open-rounds.yml`: a fresh install signs in with the CI account and opens
/// the instance, and the round says where that first open landed and, when it landed on avibe.bot's
/// sign-in, where a second open lands after what a person does about it, step by step.
///
/// The workflow uninstalls and reinstalls the App before every round, so each round starts from a
/// new website data store, as a new user does. The App launches with no DEBUG argument. The arm is
/// `ROUND_TAP_DELAY` (`TEST_RUNNER_ROUND_TAP_DELAY`), 0, 3 or 8: the first open's row is tapped no
/// sooner than that many seconds after the instance row was first seen online in the list (a person
/// reads the list before tapping; the test otherwise taps within a second). Nothing else differs
/// between the arms. A row listed offline at first does not count towards the delay, and the round
/// says for how long it was (`row_online_after`), so an arm whose delay ran out while the row was
/// offline shows.
///
/// The second open, once, only after a first open that landed on sign-in, with no tap delay: Cancel
/// on the sign-in banner (or, with no banner, the toolbar's Switch Instance), the instance list, the
/// same row again, and the same 60 s classification. After a first open that reached anything else
/// the second is `none`.
///
/// The round prints ONE closed line, `[rounds] round=<k> tap_delay=<0|3|8>
/// first=<workbench|signin|other> second=<workbench|signin|other|none> fresh=<true|false>
/// row_online_after=<whole seconds from the row first listed to first seen online>`, and,
/// only when the first open landed on sign-in, each step of the second open after it:
/// `cancel_found=<bool> back_via=<cancel|menu|none> back_at_list=<bool> row_found=<bool>
/// row_tapped=<bool> second_class=<workbench|signin|instance-list|consent|error|unknown|none>`
/// (`second_class` is the screen class at the end of the second open's wait, `none` when no way
/// back was found), and `second_from=<epoch seconds>`, when the second open began (the report reads
/// the first open's App log lines only before it). It never fails for where it landed: that is the measurement. It fails only when
/// it could not measure (configuration, sign-in, the instance row of the first open). No
/// screenshots, no attachments, no label text, host or address in any line.
final class FirstOpenRoundUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    /// How long the round waits for an open to land.
    static let outcomeSeconds: TimeInterval = 60
    /// The sign-in banner or page must stay this long to count (as in the gate's Stage 3).
    static let signInHoldSeconds: TimeInterval = GateEvidence.awaitingUserSeconds
    /// After the way back from the sign-in page: how long to wait for the instance list and its row.
    static let backToListSeconds: TimeInterval = GateEvidence.reopenListSeconds
    /// The arms: seconds between the instance row first seen online and the first open's tap.
    static let tapDelays = [0, 3, 8]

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

    func testOneRound() {
        let env = ProcessInfo.processInfo.environment
        let roundIndex = Int(env["ROUND_INDEX"] ?? env["TEST_RUNNER_ROUND_INDEX"] ?? "") ?? 0
        let tapDelay = Int(env["ROUND_TAP_DELAY"] ?? env["TEST_RUNNER_ROUND_TAP_DELAY"] ?? "") ?? -1
        guard (1...10).contains(roundIndex), Self.tapDelays.contains(tapDelay) else {
            XCTFail("Stage 0 (config): ROUND_INDEX must be 1-10 and ROUND_TAP_DELAY 0, 3 or 8")
            return
        }
        let config = loadConfigOrFail()
        let deadline = Date().addingTimeInterval(8 * 60)

        let avibe = XCUIApplication(bundleIdentifier: avibeBundleID)
        avibe.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        avibe.launch()
        defer { avibe.terminate() }
        guard avibe.wait(for: .runningForeground, timeout: 30) else {
            XCTFail("Stage 2 (sign-in): Avibe did not reach runningForeground within 30s")
            return
        }

        let signIn = runPasswordSignInStage(in: avibe, config: config, deadline: deadline)
        guard (signIn["ok"] as? Bool) == true else {
            return
        }
        let fresh = (signIn["alreadySignedIn"] as? Bool) == false

        let firstRow = tapInstanceRow(in: avibe, host: config.instanceHost, deadline: deadline,
                                      tapDelay: TimeInterval(tapDelay))
        guard firstRow.tapped else {
            XCTFail("Stage 3 (open-instance): the instance row did not appear online within 90s")
            return
        }
        let first = waitForLanding(in: avibe, host: config.instanceHost)
        let second: SecondOpen? = first == .signin ? secondOpen(in: avibe, host: config.instanceHost, deadline: deadline) : nil
        var line = "[rounds] round=\(roundIndex) tap_delay=\(tapDelay) first=\(first.rawValue) second=\(second?.landed.rawValue ?? "none") fresh=\(fresh) row_online_after=\(firstRow.onlineAfter)"
        if let second {
            line += " cancel_found=\(second.cancelFound) back_via=\(second.backVia) back_at_list=\(second.backAtList) row_found=\(second.rowFound) row_tapped=\(second.rowTapped) second_class=\(second.screenClass) second_from=\(second.startedAt)"
        }
        print(line)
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
    /// while the row is missing or offline, and no sooner than `tapDelay` seconds after the row was
    /// first seen online (while it waits out the delay nothing is tapped). With `watchList`, it also
    /// records whether the instance list's own markers showed.
    private func tapInstanceRow(in app: XCUIApplication, host: String, deadline: Date, budget: TimeInterval = 90,
                                tapDelay: TimeInterval = 0, watchList: Bool = false) -> RowWait {
        let webView = app.webViews.firstMatch
        let end = min(deadline, Date().addingTimeInterval(budget))
        var result = RowWait()
        var firstFound: Date?
        var firstOnline: Date?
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
                    let online = firstOnline ?? Date()
                    if firstOnline == nil {
                        firstOnline = online
                        result.onlineAfter = Int(online.timeIntervalSince(found))
                    }
                    let wait = tapDelay - Date().timeIntervalSince(online)
                    if wait > 0 {
                        Thread.sleep(forTimeInterval: max(0, min(wait, end.timeIntervalSinceNow)))
                        continue
                    }
                    if !row.isHittable {
                        webView.swipeUp(velocity: .slow)
                        Thread.sleep(forTimeInterval: 0.3)
                    }
                    row.tap()
                    result.tapped = true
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
        let webView = app.webViews.firstMatch
        let end = Date().addingTimeInterval(Self.outcomeSeconds)
        var workbenchSince: Date?
        var workbenchObservations = 0
        var signInSince: Date?
        var consentTapped = false
        while Date() < end {
            _ = dismissSystemAlertsIfPresent()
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
