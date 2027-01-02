import Foundation
import XCTest

/// Real-App-against-real-instance iOS CI gate (`ios-real-instance-gate.yml`).
///
/// Runs against the real `Avibe` App built with `DeviceChannelRelease.shipsV1 = true` on a clean hosted iOS 27.2 simulator:
/// 1. Seeds one deterministic closed day (yesterday: 4321 steps, 420 min asleepCore)
///    using the test-only `AvibeHealthSeedHelper` app.
/// 2. Launches `Avibe`, signs in via the bundled onboarding password form using
///    `GATE_EMAIL` / `GATE_PASSWORD` (never logged, never screenshotted, never
///    forwarded into `Avibe`'s launch environment), and opens the target instance
///    matching `GATE_INSTANCE_URL`.
/// 3. Unless `GATE_LEGS=through_open_instance` (which stops after Stage 3 for builds
///    without the device channel against a device-channel instance), keeps `Avibe` in
///    the foreground within a bounded window (`GATE_TIMEOUT_MINUTES`, default 20 min)
///    while the instance-side gate script issues:
///    - an alarm create request -> asserts confirmation overlay appears, taps Confirm,
///      and waits for overlay dismissal as the App sends its typed `permission_denied`
///      result on simulator;
///    - a Health connect request -> drives Avibe's native consent sheet (`health.allow`)
///      and iOS 27's `HealthPrivacyService` read sheet (Select All -> scroll -> Continue ->
///      "All Recorded Data and Future Data" -> Allow), then stays in foreground so the
///      page approval, consent POST, and upload of the seeded day finish cleanly.
final class RealInstanceGateUITests: RealGateUITestCase {
    func testRealInstanceGate() {
        let suiteStart = Date()
        let config = loadConfigOrFail()
        let globalDeadline = suiteStart.addingTimeInterval(TimeInterval(config.timeoutMinutes * 60))

        var summary: [String: Any] = [
            "startedAt": ISO8601DateFormatter().string(from: suiteStart),
            "instanceHost": config.instanceHost,
            "timeoutMinutes": config.timeoutMinutes,
            "legs": config.legs.rawValue,
            "deviceChannelLegsExercised": config.legs == .all,
        ]

        defer {
            summary["totalElapsedSeconds"] = roundElapsed(since: suiteStart)
            attachJSON(summary, named: "real-instance-gate-summary")
            if let data = try? JSONSerialization.data(withJSONObject: summary, options: [.prettyPrinted, .sortedKeys]),
               let text = String(data: data, encoding: .utf8) {
                print("REAL_INSTANCE_GATE_SUMMARY_BEGIN\n\(text)\nREAL_INSTANCE_GATE_SUMMARY_END")
            }
        }

        // Stage 1: Seed deterministic Health day (4321 steps, 420 min sleep for yesterday).
        let seedResult = XCTContext.runActivity(named: "01-health-seed") { _ in
            runHealthSeedStage(deadline: globalDeadline, allowRetry: true)
        }
        summary["healthSeed"] = seedResult

        // Stage 2: Launch real Avibe and complete password sign-in (NO screenshots, NO AX dumps).
        let avibe = XCUIApplication(bundleIdentifier: avibeBundleID)
        avibe.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        avibe.launch()
        defer { avibe.terminate() }

        guard avibe.wait(for: .runningForeground, timeout: 30) else {
            XCTFail("Stage 2 (sign-in): Avibe did not reach runningForeground within 30s (state=\(avibe.state.rawValue))")
            return
        }

        let signInResult = XCTContext.runActivity(named: "02-sign-in") { _ in
            runPasswordSignInStage(in: avibe, config: config, deadline: globalDeadline)
        }
        summary["signIn"] = signInResult

        // Stage 3: Select and open the target instance (NO screenshots of instance list).
        let openResult = XCTContext.runActivity(named: "03-open-instance") { _ in
            runOpenInstanceStage(in: avibe, host: config.instanceHost, deadline: globalDeadline, captureEvidence: true)
        }
        summary["openInstance"] = openResult

        // Verify the AI consent sheet contract without failing pre-#7819 master builds:
        // first opening shows at most one sheet, and when it appeared, a second opening in
        // the same run must not show it again. (Tightened to `== 1` after #7819 merges.)
        let firstOpenAIConsentCount = (openResult["aiConsentCount"] as? Int) ?? 0
        summary["firstOpenAIConsentCount"] = firstOpenAIConsentCount
        var secondOpenOK = true
        if (openResult["ok"] as? Bool) == true {
            XCTAssertLessThanOrEqual(
                firstOpenAIConsentCount,
                1,
                "Stage 3 (open-instance): AI consent sheet appeared more than once on first open (saw \(firstOpenAIConsentCount))"
            )
            if firstOpenAIConsentCount > 0 {
                let secondOpen = XCTContext.runActivity(named: "03b-second-open-no-ai-consent") { _ in
                    verifySecondOpenSkipsAIConsent(in: avibe, host: config.instanceHost, deadline: globalDeadline)
                }
                summary["secondOpen"] = secondOpen
                let secondCount = (secondOpen["aiConsentCount"] as? Int) ?? 0
                summary["secondOpenAIConsentCount"] = secondCount
                XCTAssertEqual(
                    secondCount,
                    0,
                    "Stage 3 (open-instance): AI consent sheet must not appear on second opening in the same run (saw \(secondCount))"
                )
                secondOpenOK = (secondOpen["ok"] as? Bool) == true
                    && firstOpenAIConsentCount == 1
                    && secondCount == 0
            } else {
                summary["secondOpenSkipped"] = true
            }
        }

        if config.legs == .throughOpenInstance {
            let stagesOK = (seedResult["ok"] as? Bool) == true
                && (signInResult["ok"] as? Bool) == true
                && (openResult["ok"] as? Bool) == true
                && secondOpenOK
            summary["verdict"] = stagesOK ? "stages_01_03_passed" : "failed"
            summary["note"] = "device-channel legs not exercised"
            summary["foregroundGate"] = [
                "skipped": true,
                "reason": "device-channel legs not exercised",
            ]
            if stagesOK {
                print("[real-gate] legs=through_open_instance stages_01_03_passed=true")
            }
            return
        }

        // Between Stage 3 and the loop: give the first link a fixed window, then at most one
        // reactivation, as a person returning to the App would do. Closed-alphabet log lines.
        let linkedFirst = reactivateOnceIfNoSign(in: avibe, deadline: globalDeadline)
        // Then, if returning to the App did not link either, one cold relaunch with the session kept.
        coldRelaunchOnceIfNoSign(in: avibe, linkedAlready: linkedFirst, deadline: globalDeadline)

        // Stage 4 & 5: Bounded foreground gate loop for Alarm leg + Health leg.
        let gateResult = XCTContext.runActivity(named: "04-05-foreground-gate-loop") { _ in
            runForegroundGateLoop(in: avibe, deadline: globalDeadline, timeoutMinutes: config.timeoutMinutes)
        }
        summary["foregroundGate"] = gateResult
        let allOK = (seedResult["ok"] as? Bool) == true
            && (signInResult["ok"] as? Bool) == true
            && (openResult["ok"] as? Bool) == true
            && secondOpenOK
            && (gateResult["ok"] as? Bool) == true
        summary["verdict"] = allOK ? "all_stages_passed" : "failed"
        if allOK {
            print("[real-gate] legs=all all_stages_passed=true")
        }
    }
}

extension RealInstanceGateUITests {
    /// How long the first leg's sign may take before the one reactivation.
    static let linkWaitSeconds: TimeInterval = 60
    /// How long the sign may take after that reactivation before the one cold relaunch.
    static let postReactivationWaitSeconds: TimeInterval = 60
    /// How long the cold-relaunched App may take to show the workbench again.
    static let workbenchWaitSeconds: TimeInterval = 90

    /// Polls (no-wait `exists` checks only) until the alarm confirmation card or the Health consent
    /// shows, or `seconds` (bounded by `deadline`) pass. Returns whether a sign appeared.
    func waitForFirstSign(in app: XCUIApplication, seconds: TimeInterval, deadline: Date) -> Bool {
        let waitEnd = min(deadline, Date().addingTimeInterval(seconds))
        var linked = isAlarmOverlayVisible(in: app) || isHealthConsentVisible(in: app)
        while !linked && Date() < waitEnd {
            Thread.sleep(forTimeInterval: 0.5)
            linked = isAlarmOverlayVisible(in: app) || isHealthConsentVisible(in: app)
        }
        return linked
    }

    /// Waits up to `linkWaitSeconds` for the first sign, prints `linkedBeforeReactivation`, and,
    /// only when no sign appeared, presses Home, returns to the App once and prints `reactivated`.
    /// Never repeats: it runs once per test, outside any loop. The lines carry booleans only,
    /// nothing read from the screen. Returns whether the link showed before any reactivation.
    @discardableResult
    func reactivateOnceIfNoSign(in app: XCUIApplication, deadline: Date) -> Bool {
        let linked = waitForFirstSign(in: app, seconds: Self.linkWaitSeconds, deadline: deadline)
        print("[real-gate] linkedBeforeReactivation=\(linked)")
        guard !linked else {
            print("[real-gate] reactivated=false")
            return true
        }
        XCUIDevice.shared.press(.home)
        Thread.sleep(forTimeInterval: 2)
        app.activate()
        _ = app.wait(for: .runningForeground, timeout: 30)
        print("[real-gate] reactivated=true")
        return false
    }

    /// After the reactivation step: waits up to `postReactivationWaitSeconds` for the first sign
    /// (skipped when it already showed) and prints `linkedAfterReactivation` (true also when the
    /// link showed before any reactivation, so every run has all four lines). Only when no sign
    /// appeared: ONE cold relaunch with the signed-in state kept (terminate, `activate()` starts
    /// the process again, no `launch()`), a wait for the workbench, one evidence line without a
    /// screenshot, and `coldRelaunched=true`. Straight-line code: never repeats.
    func coldRelaunchOnceIfNoSign(in app: XCUIApplication, linkedAlready: Bool, deadline: Date) {
        let linked = linkedAlready
            || waitForFirstSign(in: app, seconds: Self.postReactivationWaitSeconds, deadline: deadline)
        print("[real-gate] linkedAfterReactivation=\(linked)")
        guard !linked else {
            print("[real-gate] coldRelaunched=false")
            return
        }
        app.terminate()
        Thread.sleep(forTimeInterval: 2)
        app.activate()
        _ = app.wait(for: .runningForeground, timeout: 30)
        let workbenchEnd = min(deadline, Date().addingTimeInterval(Self.workbenchWaitSeconds))
        while classifyGateScreen(in: app) != .workbench && Date() < workbenchEnd {
            _ = acceptAIConsentIfPresent(in: app, captureScreenshot: false)
            Thread.sleep(forTimeInterval: 1)
        }
        reportScreenEvidence(in: app, screenshotName: GateEvidence.timeoutShot, allowWorkbenchShot: false)
        print("[real-gate] coldRelaunched=true")
    }

    /// Reopens the remembered Avibe once in the same run (keeping signed-in state and consent)
    /// and verifies the AI consent sheet does not appear on the second opening.
    func verifySecondOpenSkipsAIConsent(in app: XCUIApplication, host: String, deadline: Date) -> [String: Any] {
        let start = Date()
        let before = aiConsentAcceptedCount
        app.terminate()
        Thread.sleep(forTimeInterval: 1.5)
        app.activate()
        guard app.wait(for: .runningForeground, timeout: 30) else {
            XCTFail("Stage 3b (second-open): Avibe did not reach runningForeground within 30s")
            return [
                "ok": false,
                "aiConsentCount": aiConsentAcceptedCount - before,
                "elapsedSeconds": roundElapsed(since: start),
            ]
        }
        let webView = app.webViews.firstMatch
        let reopenBudget: TimeInterval = 45
        let reopenEnd = min(deadline, Date().addingTimeInterval(reopenBudget))
        var tappedFromList = false
        var sawWorkbench = false
        while Date() < reopenEnd {
            _ = dismissSystemAlertsIfPresent()
            if acceptAIConsentIfPresent(in: app, captureScreenshot: false) {
                continue
            }
            let screen = classifyGateScreen(in: app)
            if screen == .workbench {
                sawWorkbench = true
                break
            }
            if screen == .instanceList, !tappedFromList,
               let row = findInstanceRow(matchingHost: host, in: webView),
               row.isHittable {
                row.tap()
                tappedFromList = true
            }
            Thread.sleep(forTimeInterval: 0.5)
        }
        if !sawWorkbench {
            XCTFail("Stage 3b (second-open): workbench did not reappear within \(Int(reopenBudget))s")
        }
        return [
            "ok": sawWorkbench,
            "aiConsentCount": aiConsentAcceptedCount - before,
            "elapsedSeconds": roundElapsed(since: start),
        ]
    }
}

/// Shared stages and drivers for the `AvibeRealGateUITests` target (the real-instance gate,
/// `HealthRecordingSetupUITests`, and `HealthRecordedFlowUITests`). It declares no test methods,
/// so it runs nothing by itself.
class RealGateUITestCase: XCTestCase {
    let avibeBundleID = "bot.avibe.ios"
    private let seedHelperBundleID = "bot.avibe.ios.health-seed-helper"
    private let springboard = XCUIApplication(bundleIdentifier: "com.apple.springboard")
    let healthPrivacy = XCUIApplication(bundleIdentifier: "com.apple.HealthPrivacyService")

    /// Expected deterministic values written by `AvibeHealthSeedHelper`.
    private let expectedSeededSteps = 4321.0
    private let expectedSeededSleepMinutes = 420

    /// Foreground dwell after the iOS Health sheet dismisses so page approval,
    /// consent POST, manifest, recent-first Health upload, and claim settlement finish.
    private let postHealthUploadDwellSeconds: TimeInterval = 45

    /// Whether `attachScreenshot` records anything; a subclass that must keep the
    /// signed-in surfaces out of its result bundle turns it off.
    var capturesScreenshots: Bool { true }

    /// Tracks how many times the shared helper accepted the native AI-consent sheet
    /// during this test run, and ensures its screenshot is taken at most once.
    private(set) var aiConsentAcceptedCount = 0
    private var aiConsentShotCaptured = false

    enum GateLegs: String {
        case all
        case throughOpenInstance = "through_open_instance"
    }

    struct GateConfig {
        let email: String
        let password: String
        let instanceURL: String
        let instanceHost: String
        let timeoutMinutes: Int
        let legs: GateLegs
    }

    override func setUp() {
        super.setUp()
        continueAfterFailure = false
        aiConsentAcceptedCount = 0
        aiConsentShotCaptured = false
        XCUIDevice.shared.orientation = .portrait
    }

    /// True when the native "Before you start" AI-service consent sheet is currently on screen.
    func isAIConsentVisible(in app: XCUIApplication) -> Bool {
        app.buttons["ai-consent-agree"].firstMatch.exists
    }

    /// Shared helper for every real-App UI test suite: when the native AI-service consent sheet
    /// appears while opening an Avibe, captures its screenshot once (when `captureScreenshot` and
    /// `capturesScreenshots` are both true), taps "Agree and Continue" (`ai-consent-agree`), and
    /// waits briefly for dismissal. Harmless no-op returning `false` when no sheet is shown.
    @discardableResult
    func acceptAIConsentIfPresent(
        in app: XCUIApplication,
        captureScreenshot: Bool = true
    ) -> Bool {
        let agree = app.buttons["ai-consent-agree"].firstMatch
        guard agree.exists else { return false }
        if captureScreenshot && !aiConsentShotCaptured {
            aiConsentShotCaptured = true
            attachScreenshot(named: GateEvidence.aiConsentShot)
        }
        let hittableEnd = Date().addingTimeInterval(3)
        while !agree.isHittable && agree.exists && Date() < hittableEnd {
            Thread.sleep(forTimeInterval: 0.2)
        }
        guard agree.exists else { return true }
        agree.tap()
        aiConsentAcceptedCount += 1
        let dismissEnd = Date().addingTimeInterval(5)
        while agree.exists && Date() < dismissEnd {
            Thread.sleep(forTimeInterval: 0.2)
        }
        return true
    }

    // MARK: - Configuration

    func loadConfigOrFail(requireCredentials: Bool = true) -> GateConfig {
        let env = ProcessInfo.processInfo.environment
        let email = (env["GATE_EMAIL"] ?? env["TEST_RUNNER_GATE_EMAIL"] ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let password = env["GATE_PASSWORD"] ?? env["TEST_RUNNER_GATE_PASSWORD"] ?? ""
        let instanceURL = (env["GATE_INSTANCE_URL"] ?? env["TEST_RUNNER_GATE_INSTANCE_URL"] ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let rawTimeout = (env["GATE_TIMEOUT_MINUTES"] ?? env["TEST_RUNNER_GATE_TIMEOUT_MINUTES"] ?? "20")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let rawLegs = (env["GATE_LEGS"] ?? env["TEST_RUNNER_GATE_LEGS"] ?? GateLegs.all.rawValue)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let normalizedLegs = rawLegs.isEmpty ? GateLegs.all.rawValue : rawLegs

        if requireCredentials && email.isEmpty {
            XCTFail("Stage 0 (config): GATE_EMAIL environment variable is missing or empty")
        }
        if requireCredentials && password.isEmpty {
            XCTFail("Stage 0 (config): GATE_PASSWORD environment variable is missing or empty")
        }
        guard let legs = GateLegs(rawValue: normalizedLegs) else {
            XCTFail("Stage 0 (config): GATE_LEGS must be 'all' or 'through_open_instance'")
            return GateConfig(email: "", password: "", instanceURL: "", instanceHost: "", timeoutMinutes: 20, legs: .all)
        }
        guard let parsed = URL(string: instanceURL),
              parsed.scheme?.lowercased() == "https",
              let host = parsed.host?.lowercased(),
              !host.isEmpty else {
            XCTFail("Stage 0 (config): GATE_INSTANCE_URL must be a valid https:// origin")
            return GateConfig(email: "", password: "", instanceURL: "", instanceHost: "", timeoutMinutes: 20, legs: legs)
        }
        let parsedTimeout = Int(rawTimeout) ?? 20
        let timeoutMinutes = max(5, min(30, parsedTimeout))
        return GateConfig(
            email: email,
            password: password,
            instanceURL: instanceURL,
            instanceHost: host,
            timeoutMinutes: timeoutMinutes,
            legs: legs
        )
    }

    // MARK: - Stage 1: Seed Health Day

    /// What one seed attempt did. The attempt never calls `XCTFail`: the stage decides outside the
    /// attempt, so an `XCTExpectFailure` around the attempt can only ever see the helper crash.
    struct HealthSeedAttempt {
        var result: [String: Any]
        var failure: String?
        /// `timeout` or `crash` when the failure is one of the two retryable host flakes, else nil.
        var retryReason: String?
    }

    /// HealthKit's own text for an authorization session that ran out (`Code=100`); matched whole,
    /// nothing broader retries.
    static let seedAuthorizationTimeoutError =
        "Domain=com.apple.healthkit Code=100 \"Authorization session timed out\""

    /// Runs Stage 1. With `allowRetry` (the real gate and the Health recording's phase A) the attempt
    /// runs at most twice: a second attempt follows only a first attempt that ended with the HealthKit
    /// authorization timeout or a helper crash. The first attempt alone is wrapped in `XCTExpectFailure`
    /// (non-strict, matching only an issue that names the helper's bundle id and either "crashed" or
    /// "Failed to terminate"); the second runs unwrapped, so a second flake, or any other failure, fails
    /// the run as before.
    func runHealthSeedStage(deadline: Date, allowRetry: Bool = false) -> [String: Any] {
        var attempts = 1
        var attempt: HealthSeedAttempt
        func printAttempts() {
            guard allowRetry else { return }
            if attempts == 2 {
                print("[real-gate] seed attempts=2")
            } else {
                print("[real-gate] seed attempts=1")
            }
        }
        if allowRetry {
            let options = XCTExpectedFailure.Options()
            options.isStrict = false
            options.issueMatcher = seedHelperIssueMatcher(includingCrash: true)
            // An expected failure may still stop a test that does not continue after failures.
            let continuing = continueAfterFailure
            continueAfterFailure = true
            attempt = XCTExpectFailure("health seed first attempt", options: options) {
                attemptHealthSeed(deadline: deadline, insideExpectedFailure: true)
            }
            continueAfterFailure = continuing
        } else {
            attempt = attemptHealthSeed(deadline: deadline)
        }

        // An attempt ends with the helper terminated. A helper that is still running (hung, so the
        // terminate that was allowed to fail did not end it) must not go on into a second attempt or
        // past Stage 1, whatever the attempt reported.
        if seedHelperIsRunning() {
            printAttempts()
            XCTFail(Self.seedHelperStillRunningFailure)
            return attempt.result
        }

        if allowRetry, attempt.failure != nil, let reason = attempt.retryReason {
            if reason == "timeout" {
                print("[real-gate] seed retry=timeout")
            } else {
                print("[real-gate] seed retry=crash")
            }
            Thread.sleep(forTimeInterval: 3)
            attempts = 2
            attempt = attemptHealthSeed(deadline: deadline, replaceExisting: true)
        }
        printAttempts()

        if let failure = attempt.failure {
            XCTFail(failure)
        }
        if seedHelperIsRunning() {
            XCTFail(Self.seedHelperStillRunningFailure)
        }
        return attempt.result
    }

    /// Fixed text of the failure for a seed helper that is still running after its terminate.
    static let seedHelperStillRunningFailure = "Stage 1 (health-seed): the seed helper is still running after terminate"

    private func seedHelperIsRunning() -> Bool {
        XCUIApplication(bundleIdentifier: seedHelperBundleID).state != .notRunning
    }

    /// Issues about the seed helper's own process: XCTest's "<bundle id> crashed" (first attempt only)
    /// and "Failed to terminate <bundle id>" (a helper that is already gone). Nothing else matches:
    /// both texts must name the helper's bundle id, so another app's crash or our own failures pass.
    private func seedHelperIssueMatcher(includingCrash: Bool) -> (XCTIssue) -> Bool {
        let helperID = seedHelperBundleID
        return { issue in
            let text = issue.compactDescription
            guard text.contains(helperID) else { return false }
            return text.contains("Failed to terminate \(helperID)") || (includingCrash && text.contains("crashed"))
        }
    }

    /// A helper that is already gone (crashed, or ended by the system after it finished) must not turn
    /// into a new failure: nothing is done when it is not running, and a terminate that still fails
    /// because the process vanished in between is an expected failure, for that one text only. Inside
    /// the first attempt's own expected failure the plain call is used (no nesting).
    private func terminateSeedHelper(_ helper: XCUIApplication, insideExpectedFailure: Bool) {
        guard helper.state != .notRunning else { return }
        if insideExpectedFailure {
            helper.terminate()
            return
        }
        let options = XCTExpectedFailure.Options()
        options.isStrict = false
        options.issueMatcher = seedHelperIssueMatcher(includingCrash: false)
        let continuing = continueAfterFailure
        continueAfterFailure = true
        XCTExpectFailure("seed helper already gone", options: options) {
            helper.terminate()
        }
        continueAfterFailure = continuing
    }

    /// `replaceExisting` (the retry only) makes the helper delete its own earlier samples first, so a
    /// crash that came after HealthKit committed the day cannot leave two writes behind.
    func attemptHealthSeed(
        deadline: Date,
        replaceExisting: Bool = false,
        insideExpectedFailure: Bool = false
    ) -> HealthSeedAttempt {
        let stageStart = Date()
        let helper = XCUIApplication(bundleIdentifier: seedHelperBundleID)
        helper.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_US"]
        if replaceExisting {
            helper.launchArguments += ["-SeedReplaceExisting", "YES"]
        }
        helper.launch()
        // Nothing may be left running before a second attempt; a crashed helper is already gone.
        defer { terminateSeedHelper(helper, insideExpectedFailure: insideExpectedFailure) }

        // The helper never exits by itself, so "not running" before it reports `done` is a crash.
        func crashed() -> Bool { helper.state == .notRunning }
        func crashedAttempt(_ failure: String, _ extra: [String: Any]) -> HealthSeedAttempt {
            // Give the runner a moment to report the crash while this attempt is still wrapped.
            Thread.sleep(forTimeInterval: 3)
            var result: [String: Any] = ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
            result.merge(extra) { _, new in new }
            return HealthSeedAttempt(result: result, failure: failure, retryReason: "crash")
        }

        let button = helper.buttons["seed-authorize-and-write"]
        guard button.waitForExistence(timeout: 20) else {
            if crashed() {
                return crashedAttempt("Stage 1 (health-seed): AvibeHealthSeedHelper crashed before its button appeared", [:])
            }
            attachScreenshot(named: "01-health-seed-missing-button")
            return HealthSeedAttempt(
                result: ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)],
                failure: "Stage 1 (health-seed): AvibeHealthSeedHelper button 'seed-authorize-and-write' did not appear",
                retryReason: nil
            )
        }
        button.tap()

        let statusNode = helper.otherElements["seed-status"]
        let sheetTimeout = min(90, max(10, deadline.timeIntervalSinceNow))
        let driveReport = driveHealthPermissionSheet(
            labelPrefix: "01-health-seed-sheet",
            captureTreeText: false,
            isDone: {
                if helper.state == .notRunning { return true }
                guard let status = self.readStatusJSON(from: statusNode) else { return false }
                return (status["done"] as? Bool) == true
            },
            timeout: sheetTimeout
        )

        if crashed() {
            return crashedAttempt(
                "Stage 1 (health-seed): AvibeHealthSeedHelper crashed before completing sample write",
                ["sheetDrive": driveReport]
            )
        }
        attachScreenshot(named: "01-health-seed-result")
        guard let status = readStatusJSON(from: statusNode),
              (status["done"] as? Bool) == true else {
            return HealthSeedAttempt(
                result: ["ok": false, "sheetDrive": driveReport, "elapsedSeconds": roundElapsed(since: stageStart)],
                failure: "Stage 1 (health-seed): AvibeHealthSeedHelper timed out before completing sample write",
                retryReason: nil
            )
        }
        guard (status["ok"] as? Bool) == true else {
            let err = status["error"] as? String ?? "unknown error"
            return HealthSeedAttempt(
                result: ["ok": false, "status": status, "sheetDrive": driveReport, "elapsedSeconds": roundElapsed(since: stageStart)],
                failure: "Stage 1 (health-seed): AvibeHealthSeedHelper failed: \(err)",
                retryReason: err.contains(Self.seedAuthorizationTimeoutError) ? "timeout" : nil
            )
        }

        let steps = (status["stepsWritten"] as? NSNumber)?.doubleValue ?? 0
        let sleepMinutes = (status["sleepMinutesWritten"] as? NSNumber)?.intValue ?? 0
        var failure: String?
        if steps != expectedSeededSteps || sleepMinutes != expectedSeededSleepMinutes {
            failure = "Stage 1 (health-seed): unexpected seeded values (steps=\(steps), sleepMinutes=\(sleepMinutes))"
        }

        return HealthSeedAttempt(
            result: [
                "ok": true,
                "day": status["day"] as? String ?? "",
                "timezone": status["timezone"] as? String ?? "",
                "stepsWritten": steps,
                "sleepMinutesWritten": sleepMinutes,
                "sheetDrive": driveReport,
                "elapsedSeconds": roundElapsed(since: stageStart),
            ],
            failure: failure,
            retryReason: nil
        )
    }

    // MARK: - Stage 2: Password Sign-In (Zero Screenshots / Zero AX Dumps)

    func runPasswordSignInStage(
        in app: XCUIApplication,
        config: GateConfig,
        deadline: Date
    ) -> [String: Any] {
        let stageStart = Date()
        let webView = app.webViews.firstMatch
        guard webView.waitForExistence(timeout: 30) else {
            XCTFail("Stage 2 (sign-in): Avibe onboarding WebView did not appear within 30s")
            return ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
        }

        // Wait for Welcome, Email form, or already-signed-in Instances page.
        // Use WebKit's 120s cold-start budget on hosted CI simulators.
        let readyDeadline = min(deadline, Date().addingTimeInterval(120))
        var landedOnInstances = false
        var landedOnEmailStep = false
        while Date() < readyDeadline {
            _ = dismissSystemAlertsIfPresent()
            if isOnInstancesOrEmptyScreen(in: webView) {
                landedOnInstances = true
                break
            }
            let continueEmail = webView.buttons["Continue with email"].firstMatch
            if continueEmail.exists && continueEmail.isHittable {
                continueEmail.tap()
                landedOnEmailStep = true
                break
            }
            if webView.buttons["Sign in with password"].firstMatch.exists
                || webView.secureTextFields.firstMatch.exists {
                landedOnEmailStep = true
                break
            }
            Thread.sleep(forTimeInterval: 0.4)
        }

        if landedOnInstances {
            return ["ok": true, "alreadySignedIn": true, "elapsedSeconds": roundElapsed(since: stageStart)]
        }
        guard landedOnEmailStep else {
            XCTFail("Stage 2 (sign-in): neither Welcome ('Continue with email') nor Email entry screen appeared within 45s")
            return ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
        }

        // Switch from email-code mode into password mode if needed.
        let passwordModeDeadline = min(deadline, Date().addingTimeInterval(25))
        while Date() < passwordModeDeadline {
            if webView.secureTextFields.firstMatch.exists {
                break
            }
            let switchToPassword = webView.buttons["Sign in with password"].firstMatch
            if switchToPassword.exists {
                if !switchToPassword.isHittable {
                    webView.swipeUp(velocity: .slow)
                    Thread.sleep(forTimeInterval: 0.3)
                }
                if switchToPassword.isHittable {
                    switchToPassword.tap()
                    Thread.sleep(forTimeInterval: 0.6)
                    break
                }
            }
            Thread.sleep(forTimeInterval: 0.3)
        }

        // Fill Email field.
        let emailField = webView.textFields["Email"].firstMatch.exists
            ? webView.textFields["Email"].firstMatch
            : webView.textFields.firstMatch
        guard emailField.waitForExistence(timeout: 15) else {
            XCTFail("Stage 2 (sign-in): Email text field did not appear on password sign-in form")
            return ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
        }
        if !emailField.isHittable {
            webView.swipeDown(velocity: .slow)
            Thread.sleep(forTimeInterval: 0.3)
        }
        emailField.tap()
        Thread.sleep(forTimeInterval: 0.25)
        emailField.typeText(config.email)
        Thread.sleep(forTimeInterval: 0.15)

        // Verify email field readback (counts and booleans only; never log the value or element dump).
        if let rawEmailValue = emailField.value as? String {
            let placeholder = emailField.placeholderValue
            let isPlaceholder = (placeholder != nil && !placeholder!.isEmpty && rawEmailValue == placeholder && rawEmailValue != config.email)
            let isEmpty = rawEmailValue.isEmpty || isPlaceholder
            let actualLength = isPlaceholder ? 0 : rawEmailValue.count
            let expectedLength = config.email.count
            let containsAt = !isPlaceholder && rawEmailValue.contains("@")
            let equalsExpected = !isPlaceholder && (rawEmailValue == config.email)
            print(
                "[real-gate] email field after typing: "
                    + "length=\(actualLength) expected=\(expectedLength) "
                    + "contains_at=\(containsAt) equals_expected=\(equalsExpected) "
                    + "is_empty=\(isEmpty) is_placeholder=\(isPlaceholder)"
            )
            if !equalsExpected {
                XCTFail(
                    "Stage 2 (sign-in): the email field did not hold the typed address "
                        + "(length \(actualLength), expected \(expectedLength))"
                )
                return ["ok": false, "error": "email_field_mismatch", "elapsedSeconds": roundElapsed(since: stageStart)]
            }
        } else {
            // XCUITest may return nil for WKWebView text field values; fall back to clearing and retyping once.
            print(
                "[real-gate] email field after typing: "
                    + "readable=false expected=\(config.email.count)"
            )
            clearTextField(emailField, in: app, fallbackDeleteCount: max(config.email.count + 8, 32))
            Thread.sleep(forTimeInterval: 0.2)
            emailField.typeText(config.email)
            print("[real-gate] email retyped")
        }

        // Fill Password field — strictly require a SecureTextField so characters remain masked.
        let passwordField = webView.secureTextFields["Password"].firstMatch.exists
            ? webView.secureTextFields["Password"].firstMatch
            : webView.secureTextFields.firstMatch
        guard passwordField.waitForExistence(timeout: 15) else {
            XCTFail("Stage 2 (sign-in): Password SecureTextField did not appear on password sign-in form")
            return ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
        }
        XCTAssertEqual(
            passwordField.elementType,
            .secureTextField,
            "Stage 2 (sign-in): password input must be a SecureTextField"
        )
        if !passwordField.isHittable {
            webView.swipeUp(velocity: .slow)
            Thread.sleep(forTimeInterval: 0.3)
        }
        passwordField.tap()
        Thread.sleep(forTimeInterval: 0.25)
        passwordField.typeText(config.password)
        Thread.sleep(forTimeInterval: 0.15)

        // Check password field non-emptiness and masked bullet length (booleans only; never log value or exact length).
        let expectedPasswordLength = config.password.count
        if let rawPasswordValue = passwordField.value as? String {
            let placeholder = passwordField.placeholderValue
            let isPlaceholder = (placeholder != nil && !placeholder!.isEmpty && rawPasswordValue == placeholder)
            let isEmpty = rawPasswordValue.isEmpty || isPlaceholder
            let maskChars: Set<Character> = ["\u{2022}", "\u{25CF}", "*"]
            let isBulletMask = !isEmpty && rawPasswordValue.allSatisfy { maskChars.contains($0) }
            let lengthMatches = isBulletMask && (rawPasswordValue.count == expectedPasswordLength)
            print(
                "[real-gate] password field after typing: "
                    + "non_empty=\(!isEmpty) length_matches=\(lengthMatches)"
            )
        } else {
            print(
                "[real-gate] password field after typing: "
                    + "readable=false non_empty=false length_matches=false"
            )
        }

        // Submit the sign-in form.
        let signInButton = webView.buttons["Sign in"].firstMatch
        guard signInButton.waitForExistence(timeout: 10) else {
            XCTFail("Stage 2 (sign-in): 'Sign in' button did not appear")
            return ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
        }
        if !signInButton.isHittable {
            webView.swipeUp(velocity: .slow)
            Thread.sleep(forTimeInterval: 0.3)
        }
        if signInButton.isHittable {
            signInButton.tap()
        } else {
            // Fallback: tap keyboard Go / Return key if the button sits under the keyboard.
            let goKey = app.keyboards.buttons["Go"].firstMatch
            let returnKey = app.keyboards.buttons["Return"].firstMatch
            if goKey.exists && goKey.isHittable {
                goKey.tap()
            } else if returnKey.exists && returnKey.isHittable {
                returnKey.tap()
            } else {
                signInButton.tap()
            }
        }

        // Wait for sign-in completion (handle optional Save Password alert and WeakPasswordNotice).
        let postSignInDeadline = min(deadline, Date().addingTimeInterval(60))
        var dismissedWeakPassword = false
        while Date() < postSignInDeadline {
            _ = dismissSystemAlertsIfPresent()

            if isOnInstancesOrEmptyScreen(in: webView) {
                return [
                    "ok": true,
                    "alreadySignedIn": false,
                    "dismissedWeakPassword": dismissedWeakPassword,
                    "elapsedSeconds": roundElapsed(since: stageStart),
                ]
            }

            // One-time weak-password interstitial ("Time for a new password." -> "Continue").
            if webView.staticTexts["Time for a new password."].firstMatch.exists {
                let continueButton = webView.buttons["Continue"].firstMatch
                if continueButton.exists && continueButton.isHittable {
                    continueButton.tap()
                    dismissedWeakPassword = true
                    Thread.sleep(forTimeInterval: 0.8)
                    continue
                }
            }

            // Detect explicit sign-in errors immediately (never echoing credentials).
            if let errorReason = detectSignInError(in: webView) {
                XCTFail("Stage 2 (sign-in): password sign-in rejected by avibe.bot (\(errorReason))")
                return ["ok": false, "error": errorReason, "elapsedSeconds": roundElapsed(since: stageStart)]
            }

            Thread.sleep(forTimeInterval: 0.5)
        }

        XCTFail("Stage 2 (sign-in): timed out after 60s waiting for signed-in instance list")
        return ["ok": false, "elapsedSeconds": roundElapsed(since: stageStart)]
    }

    func isOnInstancesOrEmptyScreen(in webView: XCUIElement) -> Bool {
        if webView.staticTexts["Where shall we begin?"].firstMatch.exists { return true }
        if webView.staticTexts["Bring your work along."].firstMatch.exists { return true }
        if webView.buttons["Refresh instances"].firstMatch.exists { return true }
        if webView.staticTexts["You’re in"].firstMatch.exists { return true }
        return false
    }

    private func detectSignInError(in webView: XCUIElement) -> String? {
        let knownErrors: [(String, String)] = [
            ("Wrong email or password", "invalid_credentials"),
            ("Enter a valid email address", "invalid_email"),
            ("isn’t confirmed yet", "email_unconfirmed"),
            ("Too many attempts", "rate_limited"),
            ("Two-step verification", "unexpected_two_factor"),
            ("Turn on two-step verification", "unexpected_two_factor_setup"),
            ("Couldn’t sign in", "sign_in_failed"),
        ]
        for (needle, code) in knownErrors {
            let match = webView.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", needle)).firstMatch
            if match.exists {
                return code
            }
        }
        return nil
    }

    private func clearTextField(
        _ field: XCUIElement,
        in app: XCUIApplication,
        fallbackDeleteCount: Int
    ) {
        field.press(forDuration: 1.0)
        let selectAllMenuItem = app.menuItems["Select All"].firstMatch
        let selectAllButton = app.buttons["Select All"].firstMatch
        if selectAllMenuItem.waitForExistence(timeout: 2) && selectAllMenuItem.isHittable {
            selectAllMenuItem.tap()
            field.typeText(XCUIKeyboardKey.delete.rawValue)
        } else if selectAllButton.exists && selectAllButton.isHittable {
            selectAllButton.tap()
            field.typeText(XCUIKeyboardKey.delete.rawValue)
        } else {
            field.tap()
            let deletes = String(
                repeating: XCUIKeyboardKey.delete.rawValue,
                count: max(fallbackDeleteCount, 1)
            )
            field.typeText(deletes)
        }
    }

    // MARK: - Stage 3: Open Target Instance

    func runOpenInstanceStage(
        in app: XCUIApplication,
        host: String,
        deadline: Date,
        captureEvidence: Bool = false,
        reopenOnceOnSignIn: Bool = false
    ) -> [String: Any] {
        let stageStart = Date()
        let webView = app.webViews.firstMatch
        let aiConsentBefore = aiConsentAcceptedCount
        var openIterations = 0
        // Only the Health recording's phase A sets `reopenOnceOnSignIn`; the real gate never does
        // and keeps reporting the sign-in page as a failure.
        var reopened = false

        // Every exit goes through here so the screen evidence line is printed whether Stage 3
        // passes or fails. Only the real gate (`captureEvidence`) asks for it on a pass and may
        // take a screenshot (`03-after-open`, on failure only); a failure prints the line for
        // every caller (the recordings too), never with a screenshot unless the gate asked.
        // The last line says how many open-wait iterations the host allowed and how long it took.
        func finish(_ failure: String?, _ extra: [String: Any] = [:]) -> [String: Any] {
            if captureEvidence || failure != nil {
                reportScreenEvidence(
                    in: app,
                    screenshotName: GateEvidence.afterOpenShot,
                    allowWorkbenchShot: captureEvidence && failure != nil
                )
            }
            if reopenOnceOnSignIn && !reopened {
                print("[real-gate] stage3 reopen=false")
            }
            print("[real-gate] stage3 iterations=\(openIterations) elapsed=\(Int(Date().timeIntervalSince(stageStart)))")
            var result: [String: Any] = ["elapsedSeconds": roundElapsed(since: stageStart)]
            if let failure {
                XCTFail(failure)
                result["ok"] = false
            } else {
                result["ok"] = true
            }
            result.merge(extra) { _, new in new }
            return result
        }

        // Poll (and refresh) up to `budget` for the instance host to appear online in the catalog,
        // accommodating slight startup overlap with the instance-side account-add script, and tap
        // its row once. Returns whether the row was tapped.
        var seenOffline = false
        func tapInstanceRow(budget: TimeInterval) -> Bool {
            let catalogDeadline = min(deadline, Date().addingTimeInterval(budget))
            var lastRefreshAt = Date.distantPast
            while Date() < catalogDeadline {
                _ = dismissSystemAlertsIfPresent()

                if let match = findInstanceRow(matchingHost: host, in: webView) {
                    let label = match.label
                    if label.localizedCaseInsensitiveContains("Offline ·") || label.localizedCaseInsensitiveContains("is offline") {
                        seenOffline = true
                    } else {
                        if !match.isHittable {
                            webView.swipeUp(velocity: .slow)
                            Thread.sleep(forTimeInterval: 0.3)
                        }
                        match.tap()
                        return true
                    }
                }

                if Date().timeIntervalSince(lastRefreshAt) >= 6 {
                    let refreshButton = webView.buttons["Refresh instances"].firstMatch
                    let pairedRefresh = webView.buttons["Done · Refresh"].firstMatch
                    if refreshButton.exists && refreshButton.isHittable {
                        refreshButton.tap()
                        lastRefreshAt = Date()
                    } else if pairedRefresh.exists && pairedRefresh.isHittable {
                        pairedRefresh.tap()
                        lastRefreshAt = Date()
                    }
                }

                Thread.sleep(forTimeInterval: 0.6)
            }
            return false
        }
        let tappedInstance = tapInstanceRow(budget: 90)

        guard tappedInstance else {
            let reason = seenOffline
                ? "target instance '\(host)' stayed Offline in the catalog"
                : "target instance '\(host)' did not appear in the instance catalog within 90s"
            return finish("Stage 3 (open-instance): \(reason)", ["seenOffline": seenOffline])
        }

        // Wait for the Main Bot workbench. Passing needs its composer: "not on the list, nothing
        // loading, a WebView exists" also holds on avibe.bot's consent page.
        // The open wait is bounded by `GateEvidence.openBudgetSeconds` (a bound for the host).
        var openDeadline = min(deadline, Date().addingTimeInterval(GateEvidence.openBudgetSeconds))
        // The workbench counts as open once it has been observed continuously for
        // `GateEvidence.stableWorkbenchSeconds` by wall clock, however many iterations that takes.
        var stableSince: Date?
        var stableObservations = 0
        var consentTappedAt: Date?
        var leftConsentAfterTap = false
        var awaitingUserSince: Date?
        while Date() < openDeadline {
            openIterations += 1
            _ = dismissSystemAlertsIfPresent()

            // Handle the native "Before you start" AI-service consent sheet when shown;
            // time spent on the sheet is excluded from open-budget and stability checks.
            let sheetStart = Date()
            if acceptAIConsentIfPresent(in: app, captureScreenshot: captureEvidence) {
                openDeadline = min(deadline, openDeadline.addingTimeInterval(Date().timeIntervalSince(sheetStart)))
                stableSince = nil
                stableObservations = 0
                awaitingUserSince = nil
                continue
            }

            // Fail fast on explicit native/instance-open failures.
            if app.descendants(matching: .any)["listener-recovery-failure"].firstMatch.exists {
                return finish("Stage 3 (open-instance): native listener recovery failure screen appeared while opening '\(host)'")
            }
            if app.descendants(matching: .any)["runtime-open-timeout-notice"].firstMatch.exists {
                return finish("Stage 3 (open-instance): runtime-open-timeout-notice appeared while opening '\(host)'")
            }

            let screen = classifyGateScreen(in: app)

            // A member who is not the owner reaches avibe.bot's consent page for this instance.
            // A person taps Continue, so the gate does too: once per run, and only when the
            // page names the gate's instance (host compared in code, never printed).
            if screen == .consent {
                stableSince = nil
                stableObservations = 0
                awaitingUserSince = nil
                if let tappedAt = consentTappedAt {
                    // Still there after the tap, or back again: Continue did not get through.
                    if leftConsentAfterTap || Date().timeIntervalSince(tappedAt) > GateEvidence.consentSettleSeconds {
                        return finish(GateEvidence.consentNotPassed)
                    }
                } else {
                    guard consentNames(host: host, in: webView) else {
                        return finish(GateEvidence.consentNotPassed)
                    }
                    let continueButton = webView.buttons["Continue"].firstMatch
                    if continueButton.exists && continueButton.isHittable {
                        continueButton.tap()
                        consentTappedAt = Date()
                    }
                }
                Thread.sleep(forTimeInterval: 0.6)
                continue
            }
            if consentTappedAt != nil { leftConsentAfterTap = true }

            // Interactive sign-in requested by the App; give a page that is still arriving a moment.
            if app.descendants(matching: .any)["runtime-open-awaiting-user"].firstMatch.exists {
                let since = awaitingUserSince ?? Date()
                awaitingUserSince = since
                if Date().timeIntervalSince(since) > GateEvidence.awaitingUserSeconds {
                    // The recording's phase A does what a person would: Cancel on the banner goes
                    // back to the instance list, then the same row is tapped once more. Once only.
                    if reopenOnceOnSignIn && !reopened {
                        reopened = true
                        print("[real-gate] stage3 reopen=true")
                        let banner = app.descendants(matching: .any)["runtime-open-awaiting-user"].firstMatch
                        let cancel = banner.buttons["Cancel"].firstMatch
                        if cancel.exists && cancel.isHittable {
                            cancel.tap()
                            if tapInstanceRow(budget: GateEvidence.reopenListSeconds) {
                                openDeadline = min(deadline, Date().addingTimeInterval(GateEvidence.openBudgetSeconds))
                                awaitingUserSince = nil
                                stableSince = nil
                                stableObservations = 0
                                continue
                            }
                        }
                    }
                    return finish("Stage 3 (open-instance): instance OIDC requested interactive user sign-in (runtime-open-awaiting-user)")
                }
            } else {
                awaitingUserSince = nil
            }
            if screen == .error {
                return finish("Stage 3 (open-instance): the app reported it could not open '\(host)'")
            }

            let loadingOverlay = app.descendants(matching: .any)["runtime-open-progress"].firstMatch.exists
                || app.descendants(matching: .any)["listener-recovery-progress"].firstMatch.exists
                || app.descendants(matching: .any)["held-retry-progress"].firstMatch.exists
                || app.descendants(matching: .any)["runtime-skeleton"].firstMatch.exists

            if screen == .workbench && !loadingOverlay && app.state == .runningForeground {
                let observedAt = Date()
                let since = stableSince ?? observedAt
                stableSince = since
                stableObservations += 1
                if stableObservations >= GateEvidence.minStableObservations
                    && observedAt.timeIntervalSince(since) >= GateEvidence.stableWorkbenchSeconds {
                    return finish(nil, [
                        "host": host,
                        "consentTapped": consentTappedAt != nil,
                        "aiConsentCount": aiConsentAcceptedCount - aiConsentBefore,
                    ])
                }
            } else {
                stableSince = nil
                stableObservations = 0
            }

            Thread.sleep(forTimeInterval: 0.6)
        }

        return finish("Stage 3 (open-instance): timed out after \(Int(GateEvidence.openBudgetSeconds))s waiting for '\(host)' runtime page to finish loading")
    }

    // MARK: - Screen classification and evidence

    /// Closed alphabet for what the instance WebView shows; the raw values are what gets printed.
    enum GateScreen: String {
        case consent
        case workbench
        case instanceList = "instance-list"
        case signIn = "sign-in"
        case error
        case unknown
    }

    enum GateEvidence {
        static let afterOpenShot = "03-after-open"
        /// Shares the `"03-after-open"` prefix already allowlisted in `ios-real-instance-gate.yml`.
        static let aiConsentShot = "03-after-open-ai-consent"
        static let timeoutShot = "04-timeout"
        static let consentNotPassed = "Stage 3 (open-instance): consent page not passed"
        /// avibe.bot's consent page: "<instance> isn't one of your instances. If you continue, ..."
        /// (the apostrophe differs between renderings, so only the tail is matched).
        static let consentMarker = "one of your instances"
        /// The consent page prints the bare instance host in its own element; matched exactly
        /// (`qa.avibe.bot.evil.com` or an Agent message that mentions the host must not count).
        static let hostMatchFormat = "label ==[c] %@"
        /// Screens that may be screenshotted. Never `consent` (it shows the signed-in account's
        /// email), `sign-in`, `instance-list`, `unknown` or `error`.
        static let screenshotScreens = ["workbench"]
        /// First match wins: a screen with the Main Bot composer is the workbench even when an
        /// Agent message quotes the consent text.
        static let classificationOrder = ["workbench", "error", "consent", "instance-list", "sign-in"]
        static let consentSettleSeconds: TimeInterval = 8
        /// Budget of Stage 3's open wait only (not the catalog wait, not any other stage). It is a
        /// bound for the host, not for the product: on a slow host one iteration of the loop can take
        /// 20 s (every XCUITest query 0.5 to 5 s), and the old 90 s allowed about four of them.
        static let openBudgetSeconds: TimeInterval = 180
        /// How long the workbench must have been observed continuously (every observation in
        /// between true; a flicker resets) before the open counts as done, with at least
        /// `minStableObservations` observations.
        static let stableWorkbenchSeconds: TimeInterval = 3
        static let minStableObservations = 2
        /// After the recording's one Cancel on the sign-in banner: how long to wait for the instance
        /// list and its row before the failure stands.
        static let reopenListSeconds: TimeInterval = 30
        static let awaitingUserSeconds: TimeInterval = 15
    }

    /// The Main Bot composer, as the Health recording test reads it: placeholder "Message {{name}}…"
    /// when idle, "{{name}} is on it — …" while a turn runs (the recording flows reopen a busy Bot).
    private var gateComposerPredicate: NSPredicate {
        NSPredicate(
            format: "label BEGINSWITH %@ OR placeholderValue BEGINSWITH %@ OR label CONTAINS %@ OR placeholderValue CONTAINS %@",
            "Message ", "Message ", " is on it", " is on it"
        )
    }

    private func composerExists(in webView: XCUIElement) -> Bool {
        webView.textViews.matching(gateComposerPredicate).firstMatch.exists
            || webView.textFields.matching(gateComposerPredicate).firstMatch.exists
    }

    private func consentShown(in webView: XCUIElement) -> Bool {
        webView.staticTexts.matching(
            NSPredicate(format: "label CONTAINS[c] %@", GateEvidence.consentMarker)
        ).firstMatch.exists
    }

    /// Whether an element on the consent page is exactly the gate's instance host.
    func consentNames(host: String, in webView: XCUIElement) -> Bool {
        webView.descendants(matching: .any).matching(
            NSPredicate(format: GateEvidence.hostMatchFormat, host)
        ).firstMatch.exists
    }

    func classifyGateScreen(in app: XCUIApplication) -> GateScreen {
        let webView = app.webViews.firstMatch
        guard webView.exists else { return .unknown }
        for name in GateEvidence.classificationOrder {
            guard let candidate = GateScreen(rawValue: name) else { continue }
            switch candidate {
            case .workbench where composerExists(in: webView):
                return .workbench
            case .error where webView.staticTexts.matching(
                NSPredicate(format: "label CONTAINS %@", "Couldn’t open")
            ).firstMatch.exists:
                return .error
            case .consent where consentShown(in: webView):
                return .consent
            case .instanceList where isOnInstancesOrEmptyScreen(in: webView):
                return .instanceList
            case .signIn where webView.buttons["Continue with email"].firstMatch.exists
                || webView.buttons["Sign in with password"].firstMatch.exists
                || webView.secureTextFields.firstMatch.exists:
                return .signIn
            default:
                continue
            }
        }
        return .unknown
    }

    /// Prints ONE line of booleans, a closed class and counts (no label text, host or email), and
    /// attaches ONE screenshot only for an allowed `workbench`. `consent` shows the signed-in
    /// account's email, and `sign-in`, `unknown`, `error` and `instance-list` can too, so they
    /// never get one, nor does a screen with a system alert over it.
    func reportScreenEvidence(
        in app: XCUIApplication,
        screenshotName: String,
        allowWorkbenchShot: Bool = true
    ) {
        let webView = app.webViews.firstMatch
        let screen = classifyGateScreen(in: app)
        let composerFound = webView.exists && composerExists(in: webView)
        let consentIsShown = webView.exists && consentShown(in: webView)
        let awaitingBanner = app.descendants(matching: .any)["runtime-open-awaiting-user"].firstMatch.exists
        let alertShown = springboard.alerts.firstMatch.exists || app.alerts.firstMatch.exists
        let buttons = webView.exists ? webView.buttons.count : 0
        let statics = webView.exists ? webView.staticTexts.count : 0
        print(
            "[real-gate] screen=\(screen.rawValue) composerFound=\(composerFound) "
                + "consentShown=\(consentIsShown) awaitingBanner=\(awaitingBanner) "
                + "alertShown=\(alertShown) buttons=\(buttons) statics=\(statics)"
        )
        let shootable = GateEvidence.screenshotScreens.contains(screen.rawValue) && allowWorkbenchShot
        if shootable && !alertShown {
            attachScreenshot(named: screenshotName)
        }
    }

    func findInstanceRow(matchingHost host: String, in webView: XCUIElement) -> XCUIElement? {
        let predicate = NSPredicate(format: "label CONTAINS[c] %@", host)
        let button = webView.buttons.matching(predicate).firstMatch
        if button.exists {
            return button
        }
        return nil
    }

    // MARK: - Stage 4 & 5: Bounded Foreground Gate Loop (Alarm + Health)

    func runForegroundGateLoop(
        in app: XCUIApplication,
        deadline: Date,
        timeoutMinutes: Int
    ) -> [String: Any] {
        let loopStart = Date()
        var alarmEvents: [[String: Any]] = []
        var healthEvents: [[String: Any]] = []
        var alertsDismissed: [String] = []
        var alarmLegDone = false
        var healthLegDone = false
        var healthUploadSettleDeadline: Date?

        while Date() < deadline {
            if app.state != .runningForeground {
                // Keep Avibe strictly in front unless HealthPrivacyService is active.
                if !hasHealthSheetIndicators(in: healthPrivacy) {
                    app.activate()
                    Thread.sleep(forTimeInterval: 0.5)
                }
            }

            if let dismissed = dismissSystemAlertsIfPresent() {
                alertsDismissed.append(dismissed)
                Thread.sleep(forTimeInterval: 0.4)
                continue
            }

            // Detect Health error alerts from HealthConsentHost.
            if let healthAlertMessage = inspectHealthAlert(in: app) {
                if healthAlertMessage.localizedCaseInsensitiveContains("will ask again") {
                    healthEvents.append([
                        "kind": "retryable_alert",
                        "message": healthAlertMessage,
                        "elapsedSeconds": roundElapsed(since: loopStart),
                    ])
                    // Reset settle deadline so we catch the re-asked consent sheet.
                    healthUploadSettleDeadline = nil
                    healthLegDone = false
                    Thread.sleep(forTimeInterval: 0.5)
                    continue
                } else {
                    XCTFail("Stage 5 (health-connect): Avibe displayed Health error alert: \(healthAlertMessage)")
                    return [
                        "ok": false,
                        "alarmLegDone": alarmLegDone,
                        "healthLegDone": healthLegDone,
                        "alarmEvents": alarmEvents,
                        "healthEvents": healthEvents,
                        "elapsedSeconds": roundElapsed(since: loopStart),
                    ]
                }
            }

            // Leg A: Alarm confirmation overlay (`system-schedule-confirmation`).
            if isAlarmOverlayVisible(in: app) {
                let event = handleAlarmConfirmation(in: app, index: alarmEvents.count + 1, deadline: deadline)
                alarmEvents.append(event)
                if (event["ok"] as? Bool) == true {
                    alarmLegDone = true
                }
                continue
            }

            // Leg B: Avibe Health consent sheet (`health.allow`) -> iOS 27 Health sheet -> upload dwell.
            if isHealthConsentVisible(in: app) {
                let event = handleHealthConnect(in: app, index: healthEvents.count + 1, deadline: deadline)
                healthEvents.append(event)
                if (event["ok"] as? Bool) == true {
                    healthUploadSettleDeadline = min(
                        deadline,
                        Date().addingTimeInterval(postHealthUploadDwellSeconds)
                    )
                }
                continue
            }

            // Complete Health leg once the post-Health foreground upload dwell elapses cleanly.
            if let settleDeadline = healthUploadSettleDeadline, Date() >= settleDeadline {
                healthLegDone = true
                healthUploadSettleDeadline = nil
            }

            if alarmLegDone && healthLegDone {
                return [
                    "ok": true,
                    "alarmLegDone": true,
                    "healthLegDone": true,
                    "alarmEvents": alarmEvents,
                    "healthEvents": healthEvents,
                    "alertsDismissed": alertsDismissed,
                    "elapsedSeconds": roundElapsed(since: loopStart),
                ]
            }

            Thread.sleep(forTimeInterval: 0.5)
        }

        let waitingFor: String
        if !alarmLegDone && !healthLegDone {
            waitingFor = "neither alarm confirmation ('system-schedule-confirmation') nor Health consent ('health.allow') completed"
        } else if !alarmLegDone {
            waitingFor = "alarm confirmation ('system-schedule-confirmation') did not arrive"
        } else if healthUploadSettleDeadline != nil {
            waitingFor = "post-Health foreground upload settle window did not finish before deadline"
        } else {
            waitingFor = "Health consent sheet ('health.allow') did not arrive"
        }

        // A workbench screenshot here is allowed only while neither leg ever started: once the
        // instance drives the alarm or Health legs, the Bot's page can hold Agent content.
        reportScreenEvidence(
            in: app,
            screenshotName: GateEvidence.timeoutShot,
            allowWorkbenchShot: alarmEvents.isEmpty && healthEvents.isEmpty && !alarmLegDone && !healthLegDone
        )
        XCTFail(
            "Stage 4/5 (foreground-gate): timed out after \(timeoutMinutes)m — "
                + "alarmLegDone=\(alarmLegDone), healthLegDone=\(healthLegDone) (\(waitingFor))"
        )
        return [
            "ok": false,
            "alarmLegDone": alarmLegDone,
            "healthLegDone": healthLegDone,
            "alarmEvents": alarmEvents,
            "healthEvents": healthEvents,
            "alertsDismissed": alertsDismissed,
            "elapsedSeconds": roundElapsed(since: loopStart),
        ]
    }

    // MARK: - Alarm Leg

    func isAlarmOverlayVisible(in app: XCUIApplication) -> Bool {
        app.buttons["system-schedule-confirm"].firstMatch.exists
            || app.descendants(matching: .any)["system-schedule-confirmation"].firstMatch.exists
    }

    func isHealthConsentVisible(in app: XCUIApplication) -> Bool {
        app.buttons["health.allow"].firstMatch.exists
    }

    private func handleAlarmConfirmation(
        in app: XCUIApplication,
        index: Int,
        deadline: Date
    ) -> [String: Any] {
        let start = Date()
        Thread.sleep(forTimeInterval: 0.4)

        let confirmButton = app.buttons["system-schedule-confirm"].firstMatch
        guard confirmButton.waitForExistence(timeout: 10) && confirmButton.isHittable else {
            XCTFail("Stage 4 (alarm-leg): 'system-schedule-confirmation' appeared but 'system-schedule-confirm' button was not hittable")
            return ["ok": false, "index": index, "elapsedSeconds": roundElapsed(since: start)]
        }

        let confirmLabel = confirmButton.label
        confirmButton.tap()

        // On iOS 27.2 simulator, LiveSystemSchedulePlatform receives AlarmKit `.denied`
        // without a prompt, dismisses the confirmation overlay, and settles the claim
        // with the typed `permission_denied` result.
        let dismissDeadline = min(deadline, Date().addingTimeInterval(30))
        var dismissed = false
        while Date() < dismissDeadline {
            _ = dismissSystemAlertsIfPresent()
            if !app.buttons["system-schedule-confirm"].firstMatch.exists
                && !app.descendants(matching: .any)["system-schedule-submitting"].firstMatch.exists
                && !app.descendants(matching: .any)["system-schedule-confirmation"].firstMatch.exists {
                dismissed = true
                break
            }
            Thread.sleep(forTimeInterval: 0.3)
        }

        guard dismissed else {
            XCTFail("Stage 4 (alarm-leg): 'system-schedule-confirmation' did not dismiss within 30s after tapping '\(confirmLabel)'")
            return ["ok": false, "index": index, "confirmLabel": confirmLabel, "elapsedSeconds": roundElapsed(since: start)]
        }

        return [
            "ok": true,
            "index": index,
            "confirmLabel": confirmLabel,
            "dismissed": true,
            "elapsedSeconds": roundElapsed(since: start),
        ]
    }

    // MARK: - Health Leg

    func handleHealthConnect(
        in app: XCUIApplication,
        index: Int,
        deadline: Date
    ) -> [String: Any] {
        let start = Date()
        Thread.sleep(forTimeInterval: 0.4)
        attachScreenshot(named: "05-health-consent-\(index)")

        let allowButton = app.buttons["health.allow"].firstMatch
        guard allowButton.waitForExistence(timeout: 10) && allowButton.isHittable else {
            XCTFail("Stage 5 (health-connect): Avibe Health consent 'health.allow' button was not hittable")
            return ["ok": false, "index": index, "elapsedSeconds": roundElapsed(since: start)]
        }
        allowButton.tap()

        // Wait up to 20s for iOS 27's HealthPrivacyService read sheet to appear.
        // On a retry (`index > 1`), Health read permission was already granted on attempt 1,
        // so iOS may skip the system sheet and return directly to Avibe.
        let appearDeadline = min(deadline, Date().addingTimeInterval(index == 1 ? 20 : 8))
        var sheetAppeared = false
        while Date() < appearDeadline {
            if hasHealthSheetIndicators(in: healthPrivacy) {
                sheetAppeared = true
                break
            }
            if index > 1 && !app.buttons["health.allow"].firstMatch.exists && app.state == .runningForeground {
                break
            }
            Thread.sleep(forTimeInterval: 0.4)
        }

        if !sheetAppeared {
            if index > 1 && !app.buttons["health.allow"].firstMatch.exists && app.state == .runningForeground {
                return [
                    "ok": true,
                    "index": index,
                    "alreadyAuthorizedOnRetry": true,
                    "elapsedSeconds": roundElapsed(since: start),
                ]
            }
            XCTFail("Stage 5 (health-connect): iOS HealthPrivacyService sheet did not appear within 20s after tapping 'health.allow'")
            return ["ok": false, "index": index, "elapsedSeconds": roundElapsed(since: start)]
        }

        // Drive the proven iOS 27 8-topic Health Read sheet:
        // Select All N Topics -> scroll -> Continue (UIA.Health.Allow.Button) ->
        // "All Recorded Data and Future Data" -> Allow -> sheet dismissed back to Avibe.
        var consecutiveDismissedChecks = 0
        let driveTimeout = min(90, max(15, deadline.timeIntervalSinceNow))
        let driveReport = driveHealthPermissionSheet(
            labelPrefix: "06-health-sheet-\(index)",
            captureTreeText: false,
            isDone: {
                if self.hasHealthSheetIndicators(in: self.healthPrivacy) {
                    consecutiveDismissedChecks = 0
                    return false
                }
                if app.state == .runningForeground && !app.buttons["health.allow"].firstMatch.exists {
                    consecutiveDismissedChecks += 1
                    return consecutiveDismissedChecks >= 2
                }
                return false
            },
            timeout: driveTimeout
        )

        guard (driveReport["completed"] as? Bool) == true else {
            XCTFail("Stage 5 (health-connect): iOS 27 Health permission sheet did not complete and dismiss within \(Int(driveTimeout))s")
            return [
                "ok": false,
                "index": index,
                "sheetDrive": driveReport,
                "elapsedSeconds": roundElapsed(since: start),
            ]
        }

        return [
            "ok": true,
            "index": index,
            "sheetDrive": driveReport,
            "elapsedSeconds": roundElapsed(since: start),
        ]
    }

    func inspectHealthAlert(in app: XCUIApplication) -> String? {
        let alert = app.alerts["Connect Apple Health"].firstMatch
        guard alert.exists else { return nil }
        var alertTexts: [String] = []
        if let root = try? alert.snapshot() {
            var stack: [XCUIElementSnapshot] = [root]
            while let node = stack.popLast() {
                for child in node.children.reversed() {
                    stack.append(child)
                }
                if node.elementType == .staticText {
                    let label = node.label.trimmingCharacters(in: .whitespacesAndNewlines)
                    if !label.isEmpty && label != "Connect Apple Health" && label != "OK" {
                        alertTexts.append(label)
                    }
                }
            }
        }
        let message = alertTexts.isEmpty ? "unknown Health alert" : alertTexts.joined(separator: " ")
        let okButton = alert.buttons["OK"].firstMatch
        if okButton.exists && okButton.isHittable {
            okButton.tap()
        }
        return message
    }

    // MARK: - System Alert Handling (Notifications / Save Password)

    /// Called on every polling tick (each alert check); the gate does nothing here, and a
    /// recording subclass samples the screen.
    func observeScreen() {}

    func dismissSystemAlertsIfPresent() -> String? {
        observeScreen()
        let alert = springboard.alerts.firstMatch
        guard alert.exists else { return nil }
        let title = alert.label
        let lower = title.lowercased()
        let preferredButtons: [String]
        if lower.contains("password") || lower.contains("autofill") || lower.contains("keychain") {
            preferredButtons = ["Not Now", "Never for This Website", "Cancel"]
        } else if lower.contains("notification") {
            preferredButtons = ["Allow", "Don’t Allow", "Don't Allow"]
        } else {
            // "Allow Full Access": iOS's prompt for the first reminder.
            preferredButtons = ["Not Now", "Allow Full Access", "Allow", "OK", "Continue", "Cancel"]
        }
        for candidate in preferredButtons {
            let button = alert.buttons[candidate].firstMatch
            if button.exists && button.isHittable {
                button.tap()
                return "\(title) -> \(candidate)"
            }
        }
        return nil
    }

    // MARK: - iOS 27 Health Permission Sheet Driver (Proven in Phase 1 Probe)

    private func driveHealthPermissionSheet(
        labelPrefix: String,
        captureTreeText: Bool,
        isDone: () -> Bool,
        timeout: TimeInterval
    ) -> [String: Any] {
        let start = Date()
        let deadline = start.addingTimeInterval(timeout)
        var screenIndex = 0
        var lastSignature = ""
        var actions: [[String: Any]] = []
        var screens: [[String: Any]] = []
        var tappedSelectAllOnSignature = Set<String>()
        var tappedDataRangeOnSignature = Set<String>()
        var swipeCountOnSignature: [String: Int] = [:]

        Thread.sleep(forTimeInterval: 1.2)

        while Date() < deadline {
            if isDone() { break }

            if let alertAction = dismissSystemAlertsIfPresent() {
                actions.append(["kind": "alert", "detail": alertAction])
                Thread.sleep(forTimeInterval: 0.6)
                continue
            }

            guard let (surface, surfaceName) = activeHealthSheetContainer() else {
                // No active HealthPrivacyService surface (e.g. animating in or
                // already dismissed while waiting for the confirmation poll):
                // never capture or inspect the underlying host app page.
                Thread.sleep(forTimeInterval: 0.5)
                continue
            }
            let snapshotSummary = snapshotControls(in: surface)
            let signature = "\(surfaceName)|\(snapshotSummary.signature)"

            if !snapshotSummary.isEmpty && signature != lastSignature {
                lastSignature = signature
                screenIndex += 1
                attachScreenshot(named: "\(labelPrefix)-screen-\(screenIndex)")
                if captureTreeText {
                    attachText(surface.debugDescription, named: "\(labelPrefix)-screen-\(screenIndex)-tree")
                }
                screens.append([
                    "screen": screenIndex,
                    "surface": surfaceName,
                    "navBars": snapshotSummary.navBars,
                    "buttons": snapshotSummary.buttons,
                    "switches": snapshotSummary.switches,
                    "cells": Array(snapshotSummary.cells.prefix(20)),
                    "staticTexts": Array(snapshotSummary.staticTexts.prefix(25)),
                ])
            }

            // 1. Tap iOS 27 "Select All N Topics" (UIA.Health.AuthSheet.AllCategoryButton)
            //    or legacy "Turn On All" ONLY while it says "Select All"/"Turn On All"
            //    (never tap once it changes to "Deselect N Topics" — off-screen cells in
            //    the UITableView keep value=0 until scrolled into view).
            let alreadySelectedAll = snapshotSummary.staticTexts.contains {
                $0.hasPrefix("Deselect") || $0 == "Turn Off All"
            }
            if !alreadySelectedAll,
               !tappedSelectAllOnSignature.contains(signature),
               let (selectAll, selectAllName) = findSelectAllControl(in: surface, snapshot: snapshotSummary) {
                selectAll.tap()
                tappedSelectAllOnSignature.insert(signature)
                actions.append(["screen": screenIndex, "surface": surfaceName, "action": "tap \(selectAllName)"])
                Thread.sleep(forTimeInterval: 0.8)
                continue
            }

            // 2. Only flip individual switches when there is no "Deselect ..." state.
            let offSwitchIDs = alreadySelectedAll ? [] : snapshotSummary.offSwitchIdentifiers
            if !offSwitchIDs.isEmpty {
                var flipped = 0
                for id in offSwitchIDs {
                    let sw = surface.switches[id].firstMatch
                    if sw.exists && sw.isHittable && (sw.value as? String) == "0" {
                        sw.tap()
                        flipped += 1
                        Thread.sleep(forTimeInterval: 0.3)
                    }
                }
                if flipped > 0 {
                    actions.append(["screen": screenIndex, "surface": surfaceName, "action": "flipped \(flipped) switches"])
                    Thread.sleep(forTimeInterval: 0.8)
                    continue
                }
            }

            // 3. On iOS 27's HKAuthorizationTimeBoundedView, select
            //    "All Recorded Data and Future Data" before tapping Allow.
            if !tappedDataRangeOnSignature.contains(signature),
               let (choiceElement, choiceLabel) = findDataRangeAllOption(in: surface, snapshot: snapshotSummary) {
                choiceElement.tap()
                tappedDataRangeOnSignature.insert(signature)
                actions.append(["screen": screenIndex, "surface": surfaceName, "action": "tap data-range \(choiceLabel)"])
                Thread.sleep(forTimeInterval: 0.8)
                continue
            }

            // 4. Advance/confirm: exact identifiers/labels only so we never match "Don't Allow".
            //    On iOS 27's 8-topic Read sheet, UIA.Health.Allow.Button lives below the fold
            //    and only materializes once scrolled into view.
            if let (confirmButton, confirmLabel) = findConfirmButton(in: surface) {
                if confirmButton.isEnabled && confirmButton.isHittable {
                    confirmButton.tap()
                    actions.append(["screen": screenIndex, "surface": surfaceName, "action": "tap \(confirmLabel)"])
                    Thread.sleep(forTimeInterval: 1.2)
                    continue
                } else if (swipeCountOnSignature[signature] ?? 0) < 4 {
                    let scrollTarget = surface.tables.firstMatch.exists ? surface.tables.firstMatch : surface
                    scrollTarget.swipeUp()
                    swipeCountOnSignature[signature, default: 0] += 1
                    actions.append(["screen": screenIndex, "surface": surfaceName, "action": "swipeUp (\(confirmLabel) not ready)"])
                    Thread.sleep(forTimeInterval: 0.8)
                    continue
                }
            } else if alreadySelectedAll && (swipeCountOnSignature[signature] ?? 0) < 4 {
                let scrollTarget = surface.tables.firstMatch.exists ? surface.tables.firstMatch : surface
                scrollTarget.swipeUp()
                swipeCountOnSignature[signature, default: 0] += 1
                actions.append(["screen": screenIndex, "surface": surfaceName, "action": "swipeUp (reveal Allow button)"])
                Thread.sleep(forTimeInterval: 0.8)
                continue
            }

            Thread.sleep(forTimeInterval: 0.5)
        }

        return [
            "completed": isDone(),
            "screensSeen": screens,
            "actions": actions,
            "elapsedSeconds": roundElapsed(since: start),
        ]
    }

    private func activeHealthSheetContainer() -> (XCUIApplication, String)? {
        if hasHealthSheetIndicators(in: healthPrivacy) {
            return (healthPrivacy, "HealthPrivacyService")
        }
        return nil
    }

    func hasHealthSheetIndicators(in app: XCUIApplication) -> Bool {
        let summary = snapshotControls(in: app)
        if summary.navBars.contains(where: { $0.contains("Health") }) { return true }
        if summary.buttonIdentifiers.contains(where: { $0.hasPrefix("UIA.Health.") }) { return true }
        if summary.cellIdentifiers.contains(where: { $0.hasPrefix("UIA.Health.") }) { return true }
        if !summary.switches.isEmpty { return true }
        if summary.buttonLabels.contains("Allow") || summary.buttonLabels.contains("Turn On All")
            || summary.buttonLabels.contains("Continue") || summary.buttonLabels.contains("Next") {
            return true
        }
        return false
    }

    private struct ControlSummary {
        let navBars: [String]
        let buttons: [String]
        let buttonLabels: [String]
        let buttonIdentifiers: [String]
        let switches: [String]
        let offSwitchIdentifiers: [String]
        let cells: [String]
        let cellIdentifiers: [String]
        let staticTexts: [String]
        var isEmpty: Bool { navBars.isEmpty && buttons.isEmpty && switches.isEmpty && cells.isEmpty && staticTexts.isEmpty }
        var signature: String {
            [
                navBars.joined(separator: ","),
                buttons.joined(separator: ","),
                switches.joined(separator: ","),
                cellIdentifiers.joined(separator: ","),
            ].joined(separator: "|")
        }
    }

    /// Atomic snapshot walk: never throws `Element at index N disappeared` when
    /// HealthPrivacyService updates its UI mid-query.
    private func snapshotControls(in app: XCUIApplication) -> ControlSummary {
        guard let root = try? app.snapshot() else {
            return ControlSummary(
                navBars: [], buttons: [], buttonLabels: [], buttonIdentifiers: [],
                switches: [], offSwitchIdentifiers: [], cells: [], cellIdentifiers: [], staticTexts: []
            )
        }
        var navBars: [String] = []
        var buttons: [String] = []
        var buttonLabels: [String] = []
        var buttonIdentifiers: [String] = []
        var switches: [String] = []
        var offSwitchIdentifiers: [String] = []
        var cells: [String] = []
        var cellIdentifiers: [String] = []
        var staticTexts: [String] = []

        var stack: [XCUIElementSnapshot] = [root]
        while let node = stack.popLast() {
            for child in node.children.reversed() {
                stack.append(child)
            }
            let id = node.identifier
            let label = node.label
            switch node.elementType {
            case .navigationBar:
                let name = !id.isEmpty ? id : label
                if !name.isEmpty { navBars.append(name) }
            case .button:
                let desc = !id.isEmpty ? "\(id):\(label)(enabled=\(node.isEnabled))" : "\(label)(enabled=\(node.isEnabled))"
                buttons.append(desc)
                if !label.isEmpty { buttonLabels.append(label) }
                if !id.isEmpty { buttonIdentifiers.append(id) }
            case .switch:
                let val = (node.value as? String) ?? String(describing: node.value ?? "nil")
                let key = !id.isEmpty ? id : label
                switches.append("\(key)=\(val)")
                if val == "0" && !key.isEmpty {
                    offSwitchIdentifiers.append(key)
                }
            case .cell:
                let cellText = !id.isEmpty ? "\(id):\(label)" : label
                if !cellText.isEmpty { cells.append(cellText) }
                if !id.isEmpty { cellIdentifiers.append(id) }
            case .staticText:
                if !label.isEmpty { staticTexts.append(label) }
            default:
                break
            }
        }
        return ControlSummary(
            navBars: navBars,
            buttons: buttons,
            buttonLabels: buttonLabels,
            buttonIdentifiers: buttonIdentifiers,
            switches: switches,
            offSwitchIdentifiers: offSwitchIdentifiers,
            cells: cells,
            cellIdentifiers: cellIdentifiers,
            staticTexts: staticTexts
        )
    }

    private func findSelectAllControl(in app: XCUIApplication, snapshot: ControlSummary) -> (XCUIElement, String)? {
        if snapshot.cellIdentifiers.contains("UIA.Health.AuthSheet.AllCategoryButton") {
            let hasSelectAllText = snapshot.staticTexts.contains { $0.hasPrefix("Select All") || $0 == "Turn On All" }
            if hasSelectAllText {
                let cell = app.cells["UIA.Health.AuthSheet.AllCategoryButton"].firstMatch
                if cell.exists && cell.isHittable {
                    return (cell, "UIA.Health.AuthSheet.AllCategoryButton")
                }
            }
        }
        if let legacy = findExactControl(named: "Turn On All", in: app) {
            return (legacy, "Turn On All")
        }
        return nil
    }

    private func findExactControl(named label: String, in app: XCUIApplication) -> XCUIElement? {
        let button = app.buttons[label].firstMatch
        if button.exists && button.isHittable { return button }
        let cell = app.cells.containing(.staticText, identifier: label).firstMatch
        if cell.exists && cell.isHittable { return cell }
        let text = app.staticTexts[label].firstMatch
        if text.exists && text.isHittable { return text }
        return nil
    }

    private func findDataRangeAllOption(in app: XCUIApplication, snapshot: ControlSummary) -> (XCUIElement, String)? {
        let excluded: Set<String> = ["Allow", "Don't Allow", "Don’t Allow", "Turn On All", "Turn Off All"]
        let exactCandidates = [
            "All Recorded Data and Future Data",
            "All Data",
            "All Health Data",
            "All Historical Data",
            "All Records",
            "All Time",
            "Share All Data",
            "Allow All Data",
            "All Available Data",
        ]
        for label in exactCandidates {
            if let element = findExactControl(named: label, in: app) {
                return (element, label)
            }
        }
        for text in snapshot.staticTexts {
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty, !excluded.contains(trimmed), !trimmed.hasSuffix("?") else { continue }
            let lower = trimmed.lowercased()
            let matchesAllRange = lower.contains("all recorded")
                || lower.contains("all data")
                || lower.contains("all health")
                || lower.contains("all historical")
                || lower.contains("all records")
                || lower.contains("all time")
                || lower.contains("all available")
            if matchesAllRange && !lower.contains("select all") && !lower.contains("deselect all")
                && !lower.contains("unselect all") && !lower.contains("topics") {
                if let element = findExactControl(named: trimmed, in: app) {
                    return (element, trimmed)
                }
            }
        }
        return nil
    }

    private func findConfirmButton(in app: XCUIApplication) -> (XCUIElement, String)? {
        let healthAllow = app.buttons["UIA.Health.Allow.Button"].firstMatch
        if healthAllow.exists {
            return (healthAllow, "UIA.Health.Allow.Button")
        }
        for label in ["Continue", "Next", "Allow", "Done", "OK"] {
            let navButton = app.navigationBars.buttons[label].firstMatch
            if navButton.exists {
                return (navButton, label)
            }
            let button = app.buttons[label].firstMatch
            if button.exists {
                return (button, label)
            }
        }
        return nil
    }

    // MARK: - Helpers

    private func readStatusJSON(from element: XCUIElement) -> [String: Any]? {
        guard element.exists,
              let raw = element.value as? String,
              let data = raw.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        return object
    }

    func roundElapsed(since start: Date) -> Double {
        (Date().timeIntervalSince(start) * 100).rounded() / 100
    }

    private func attachScreenshot(named name: String) {
        guard capturesScreenshots else { return }
        let attachment = XCTAttachment(screenshot: XCUIScreen.main.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    private func attachText(_ text: String, named name: String) {
        let attachment = XCTAttachment(string: text)
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    func attachJSON(_ object: [String: Any], named name: String) {
        guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted, .sortedKeys]) else {
            return
        }
        let attachment = XCTAttachment(data: data, uniformTypeIdentifier: "public.json")
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
