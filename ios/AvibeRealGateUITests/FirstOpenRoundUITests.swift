import Foundation
import XCTest

/// One round of `ios-first-open-rounds.yml`: a fresh install signs in with the CI account and opens
/// the instance, and the round says where that first open landed and, when it landed on avibe.bot's
/// sign-in, where a second open lands after what a person does about it.
///
/// The workflow uninstalls and reinstalls the App before every round, so each round starts from a
/// new website data store, as a new user does. `ROUND_ARM` (`TEST_RUNNER_ROUND_ARM`) is `automatic`
/// or `webkit`: the webkit arm launches the Debug App with `-AvibeDirectPathMode webkit`, which keeps
/// the instance's host off the direct path's route for the process, so every load goes by WebKit's
/// own path; the automatic arm passes nothing.
///
/// The second open, once, only after a first open that landed on sign-in: Cancel on the sign-in
/// banner (or, with no banner, the toolbar's Switch Instance), the instance list, the same row
/// again, and the same 60 s classification. After a first open that reached anything else the
/// second is `none`.
///
/// The round prints ONE closed line, `[rounds] round=<k> arm=<automatic|webkit>
/// first=<workbench|signin|other> second=<workbench|signin|other|none> fresh=<true|false>`, and never
/// fails for where it landed: that is the measurement. It fails only when it could not measure
/// (configuration, sign-in, the instance row of the first open). No screenshots, no attachments, no
/// label text, host or address in any line.
final class FirstOpenRoundUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    /// How long the round waits for an open to land.
    static let outcomeSeconds: TimeInterval = 60
    /// The sign-in banner or page must stay this long to count (as in the gate's Stage 3).
    static let signInHoldSeconds: TimeInterval = GateEvidence.awaitingUserSeconds
    /// After the way back from the sign-in page: how long to wait for the instance list and its row.
    static let backToListSeconds: TimeInterval = GateEvidence.reopenListSeconds

    enum Landed: String {
        case workbench
        case signin
        case other
    }

    func testOneRound() {
        let env = ProcessInfo.processInfo.environment
        let roundIndex = Int(env["ROUND_INDEX"] ?? env["TEST_RUNNER_ROUND_INDEX"] ?? "") ?? 0
        let arm = env["ROUND_ARM"] ?? env["TEST_RUNNER_ROUND_ARM"] ?? ""
        guard (1...12).contains(roundIndex), arm == "automatic" || arm == "webkit" else {
            XCTFail("Stage 0 (config): ROUND_INDEX must be 1-12 and ROUND_ARM automatic or webkit")
            return
        }
        let config = loadConfigOrFail()
        let deadline = Date().addingTimeInterval(8 * 60)

        let avibe = XCUIApplication(bundleIdentifier: avibeBundleID)
        avibe.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        if arm == "webkit" {
            avibe.launchArguments += ["-AvibeDirectPathMode", "webkit"]
        }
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

        guard tapInstanceRow(in: avibe, host: config.instanceHost, deadline: deadline) else {
            XCTFail("Stage 3 (open-instance): the instance row did not appear online within 90s")
            return
        }
        let first = waitForLanding(in: avibe, host: config.instanceHost)
        let second: Landed? = first == .signin ? secondOpen(in: avibe, host: config.instanceHost, deadline: deadline) : nil
        print("[rounds] round=\(roundIndex) arm=\(arm) first=\(first.rawValue) second=\(second?.rawValue ?? "none") fresh=\(fresh)")
    }

    /// What a person does on avibe.bot's sign-in page, once: Cancel on the banner (the button inside
    /// the banner element only, never a Cancel of the page) or, with no banner, Switch Instance in
    /// the runtime toolbar's menu; then the same row of the instance list again, and where that open
    /// lands. No way back, or no row within 30 s, is `other`.
    private func secondOpen(in app: XCUIApplication, host: String, deadline: Date) -> Landed {
        let banner = app.descendants(matching: .any)["runtime-open-awaiting-user"].firstMatch
        let cancel = banner.buttons["Cancel"].firstMatch
        if banner.exists && cancel.exists && cancel.isHittable {
            cancel.tap()
        } else {
            // The App's own menu label; avibe.bot's sign-in page has no such button.
            let options = app.buttons["Instance options"].firstMatch
            guard options.exists && options.isHittable else {
                return .other
            }
            options.tap()
            let switchInstance = app.buttons["Switch Instance"].firstMatch
            guard switchInstance.waitForExistence(timeout: 5) && switchInstance.isHittable else {
                return .other
            }
            switchInstance.tap()
        }
        guard tapInstanceRow(in: app, host: host, deadline: min(deadline, Date().addingTimeInterval(Self.backToListSeconds))) else {
            return .other
        }
        return waitForLanding(in: app, host: host)
    }

    /// Taps the instance's row once it is listed and not offline, refreshing the list every 6 s.
    private func tapInstanceRow(in app: XCUIApplication, host: String, deadline: Date) -> Bool {
        let webView = app.webViews.firstMatch
        let end = min(deadline, Date().addingTimeInterval(90))
        var lastRefreshAt = Date.distantPast
        while Date() < end {
            _ = dismissSystemAlertsIfPresent()
            if let row = findInstanceRow(matchingHost: host, in: webView) {
                let label = row.label
                if !label.localizedCaseInsensitiveContains("Offline ·") && !label.localizedCaseInsensitiveContains("is offline") {
                    if !row.isHittable {
                        webView.swipeUp(velocity: .slow)
                        Thread.sleep(forTimeInterval: 0.3)
                    }
                    row.tap()
                    return true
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
        return false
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
