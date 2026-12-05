import Foundation
import XCTest

/// One round of `ios-first-open-rounds.yml`: a fresh install signs in with the CI account and opens
/// the instance once, and the round says where that first open landed.
///
/// The workflow uninstalls and reinstalls the App before every round, so each round starts from a
/// new website data store, as a new user does. `ROUND_ARM` (`TEST_RUNNER_ROUND_ARM`) is `delay` or
/// `plain`: the delay arm launches the Debug App with `-AvibeDirectBindDelayMs`, which holds the
/// direct path's first bind back so the first load goes ahead on WebKit's own path and the route is
/// written later (the "late route"); the plain arm passes nothing.
///
/// The round prints ONE closed line, `[rounds] round=<k> arm=<delay|plain>
/// landed=<workbench|signin|other> fresh=<true|false>`, and never fails for where it landed: that is
/// the measurement. It fails only when it could not measure (configuration, sign-in, the instance
/// row). No screenshots, no attachments, no label text, host or address in any line.
final class FirstOpenRoundUITests: RealGateUITestCase {
    override var capturesScreenshots: Bool { false }

    /// Past the direct path's 2 s first-load wait (`DirectPathTiming.listenerWaitSeconds`) and
    /// short of its 5 s foreground watchdog (`foregroundSeconds`), which fails a first bind still
    /// unconfirmed by then: a longer hold would end in a failed bind, not a late route.
    static let bindDelayMilliseconds = 3500
    /// How long the round waits for the first open to land.
    static let outcomeSeconds: TimeInterval = 60
    /// The sign-in banner or page must stay this long to count (as in the gate's Stage 3).
    static let signInHoldSeconds: TimeInterval = GateEvidence.awaitingUserSeconds

    enum Landed: String {
        case workbench
        case signin
        case other
    }

    func testOneRound() {
        let env = ProcessInfo.processInfo.environment
        let roundIndex = Int(env["ROUND_INDEX"] ?? env["TEST_RUNNER_ROUND_INDEX"] ?? "") ?? 0
        let arm = env["ROUND_ARM"] ?? env["TEST_RUNNER_ROUND_ARM"] ?? ""
        guard (1...12).contains(roundIndex), arm == "delay" || arm == "plain" else {
            XCTFail("Stage 0 (config): ROUND_INDEX must be 1-12 and ROUND_ARM delay or plain")
            return
        }
        let config = loadConfigOrFail()
        let deadline = Date().addingTimeInterval(8 * 60)

        let avibe = XCUIApplication(bundleIdentifier: avibeBundleID)
        avibe.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        if arm == "delay" {
            avibe.launchArguments += ["-AvibeDirectBindDelayMs", String(Self.bindDelayMilliseconds)]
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
        let landed = waitForLanding(in: avibe, host: config.instanceHost)
        print("[rounds] round=\(roundIndex) arm=\(arm) landed=\(landed.rawValue) fresh=\(fresh)")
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

    /// Where the first open landed within `outcomeSeconds`: the workbench (seen steadily for 3 s,
    /// nothing loading), avibe.bot's sign-in (the awaiting banner or the sign-in page, held for
    /// `signInHoldSeconds`), or anything else (an error, a page that never settled). The consent
    /// page of an instance the account does not own gets one Continue, as in the gate.
    private func waitForLanding(in app: XCUIApplication, host: String) -> Landed {
        let webView = app.webViews.firstMatch
        let end = Date().addingTimeInterval(Self.outcomeSeconds)
        var workbenchSince: Date?
        var workbenchObservations = 0
        var signInSince: Date?
        var consentTapped = false
        var last = Landed.other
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
                last = .other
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
                last = .signin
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
                last = .workbench
                if workbenchObservations >= GateEvidence.minStableObservations
                    && Date().timeIntervalSince(since) >= GateEvidence.stableWorkbenchSeconds {
                    return .workbench
                }
            } else {
                workbenchSince = nil
                workbenchObservations = 0
                if !(awaiting || screen == .signIn) {
                    last = .other
                }
            }
            Thread.sleep(forTimeInterval: 0.6)
        }
        // Out of time: what the screen showed last, if it was one of the two outcomes.
        return last
    }
}
