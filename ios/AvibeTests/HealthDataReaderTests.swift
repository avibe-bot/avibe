import HealthKit
import SwiftUI
import UIKit
import XCTest
@testable import Avibe

/// Synthetic samples only. These tests never construct a reader or contact HKHealthStore.
final class HealthDataReaderTests: XCTestCase {
    /// Where the data may go next is said on the page itself, before Allow, not only behind
    /// the details button (Product, 11-30; Guideline 5.1.2(i)): after who can read it, and
    /// in both languages.
    func testTheConsentPageSaysWhereTheDataMayGoBeforeAllow() throws {
        XCTAssertEqual(HealthConsentView.disclosures, ["health.access_summary", "health.ai_services"])
        for language in ["en", "zh-Hans"] {
            let path = try XCTUnwrap(Bundle.main.path(forResource: language, ofType: "lproj"), language)
            let bundle = try XCTUnwrap(Bundle(path: path))
            for key in HealthConsentView.disclosures {
                let text = bundle.localizedString(forKey: key, value: nil, table: nil)
                XCTAssertNotEqual(text, key, "\(language) \(key)")
                XCTAssertFalse(text.isEmpty, "\(language) \(key)")
            }
        }
    }

    /// Observable contract: before the person taps Allow (and without opening
    /// Privacy details), the native Health consent sheet renders the target
    /// instance's name and origin alongside both required disclosures.
    /// Credible regression: dropping the destination fields from the Form or
    /// hiding the disclosures behind the details button. Existing coverage only
    /// checked non-zero view height, screenshots, or bundle-key existence.
    @MainActor
    func testNativeConsentSheetShowsTheDestinationAndDisclosuresBeforeAllow() async throws {
        let destinationName = "Consent Target 7F3A"
        let destinationOrigin = "https://consent-target-7f3a.example.invalid"
        let syncToLabel = String(localized: "health.sync_to")
        let expectedSummary = String.localizedStringWithFormat(String(localized: "health.summary"), destinationName)
        let allowLabel = String(localized: "health.allow")
        let detailsOnlyText = String(localized: "health.single_instance")
        let disclosureKeys = ["health.access_summary", "health.ai_services"]
        XCTAssertEqual(HealthConsentView.disclosures, disclosureKeys)
        let expectedDisclosures = disclosureKeys.map { key in
            (key: key, text: String(localized: String.LocalizationValue(key)))
        }
        for (key, text) in expectedDisclosures {
            XCTAssertNotEqual(text, key, key)
            XCTAssertFalse(text.isEmpty, key)
        }
        XCTAssertNotEqual(syncToLabel, "health.sync_to")
        XCTAssertTrue(expectedSummary.contains(destinationName), expectedSummary)
        XCTAssertNotEqual(allowLabel, "health.allow")
        XCTAssertNotEqual(detailsOnlyText, "health.single_instance")

        let restoreAutomation = try enableConsentAccessibilityAutomation()
        defer { restoreAutomation() }

        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first)
        let previous = scene.windows.first(where: \.isKeyWindow)
        let request = HealthConsentRequest(target: HealthConnectionTarget(
            accountID: "consent-test-account",
            instanceID: "consent-test-instance",
            name: destinationName,
            origin: destinationOrigin
        ))
        var answers: [Bool] = []
        let host = UIHostingController(rootView: HealthConsentView(request: request, answer: { answers.append($0) }))
        let window = UIWindow(windowScene: scene)
        window.frame = scene.coordinateSpace.bounds
        window.windowLevel = .normal + 1
        window.rootViewController = host
        window.makeKeyAndVisible()
        defer {
            window.isHidden = true
            window.rootViewController = nil
            previous?.makeKey()
        }

        func containsText(_ needle: String, in element: ConsentAccessibilityElement) -> Bool {
            element.label.contains(needle) || element.value.contains(needle)
        }

        func hasSyncToDestination(in elements: [ConsentAccessibilityElement]) -> Bool {
            let combined = elements.contains {
                !$0.frame.isEmpty && containsText(syncToLabel, in: $0) && containsText(destinationName, in: $0)
            }
            let separate = elements.contains { !$0.frame.isEmpty && $0.label == syncToLabel }
                && elements.contains { !$0.frame.isEmpty && ($0.label == destinationName || $0.value == destinationName) }
            return combined || separate
        }

        host.view.setNeedsLayout()
        var elements: [ConsentAccessibilityElement] = []
        _ = try await eventually(timeout: .seconds(10)) {
            window.layoutIfNeeded()
            elements = consentAccessibilityElements(in: window)
            let hasAllow = elements.contains {
                !$0.frame.isEmpty && ($0.identifier == "health.allow" || containsText(allowLabel, in: $0))
            }
            let hasOrigin = elements.contains { !$0.frame.isEmpty && containsText(destinationOrigin, in: $0) }
            let hasSummary = elements.contains { !$0.frame.isEmpty && containsText(expectedSummary, in: $0) }
            let hasDisclosures = expectedDisclosures.allSatisfy { disclosure in
                elements.contains { !$0.frame.isEmpty && containsText(disclosure.text, in: $0) }
            }
            return hasAllow && hasSyncToDestination(in: elements) && hasOrigin && hasSummary && hasDisclosures
        }

        let dump = elements.map {
            "id=\($0.identifier) label=\($0.label) value=\($0.value) frame=\($0.frame)"
        }.joined(separator: "\n")

        XCTAssertTrue(answers.isEmpty, "Consent must not answer before Allow is tapped")
        XCTAssertNil(host.presentedViewController, "Privacy details sheet must not be presented before Allow")
        XCTAssertTrue(
            elements.contains { !$0.frame.isEmpty && ($0.identifier == "health.allow" || containsText(allowLabel, in: $0)) },
            "Allow button missing on consent sheet:\n\(dump)"
        )
        XCTAssertFalse(
            elements.contains { containsText(detailsOnlyText, in: $0) },
            "Privacy-details-only copy should not appear on the main consent sheet:\n\(dump)"
        )
        XCTAssertTrue(
            hasSyncToDestination(in: elements),
            "Destination name '\(destinationName)' missing from '\(syncToLabel)' row:\n\(dump)"
        )
        XCTAssertTrue(
            elements.contains { !$0.frame.isEmpty && containsText(destinationOrigin, in: $0) },
            "Destination origin '\(destinationOrigin)' missing on consent sheet:\n\(dump)"
        )
        XCTAssertTrue(
            elements.contains { !$0.frame.isEmpty && containsText(expectedSummary, in: $0) },
            "Consent summary naming '\(destinationName)' missing on consent sheet:\n\(dump)"
        )
        for disclosure in expectedDisclosures {
            XCTAssertTrue(
                elements.contains { !$0.frame.isEmpty && containsText(disclosure.text, in: $0) },
                "Disclosure '\(disclosure.key)' missing before Allow:\n\(dump)"
            )
        }
    }

    /// Observable contract: the consent sheet before Allow guides to "All Recorded
    /// Data" (iOS 27+) only when the instance invites history, that is for a claim
    /// over the device link; a page-driven connect shows the released sheet, with
    /// the destination and both disclosures as in the test above. The "earlier
    /// records" sentence lives in the privacy details (and, before iOS 27, takes the
    /// place of the released one): its wording follows the same flag.
    /// Credible regression: the history wording promised to an instance that was
    /// never asked for it, and more uploaded than the sheet told.
    @MainActor
    func testNativeConsentSheetGuidesToAllRecordedDataOnlyWhenTheInstanceInvitesHistory() async throws {
        let hint = String(localized: "health.data_amount_hint")
        let allowLabel = String(localized: "health.allow")
        // The same bound as the destination test above.
        let settleBound: Duration = .seconds(10)
        let released = String(localized: "health.explanation")
        let earlier = String(localized: "health.explanation.history")
        XCTAssertNotEqual(hint, "health.data_amount_hint")
        XCTAssertNotEqual(allowLabel, "health.allow")
        XCTAssertNotEqual(released, earlier)
        let restoreAutomation = try enableConsentAccessibilityAutomation()
        defer { restoreAutomation() }
        let scene = try XCTUnwrap(UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.first)
        let previous = scene.windows.first(where: \.isKeyWindow)
        for invites in [false, true] {
            var request = HealthConsentRequest(target: HealthConnectionTarget(
                accountID: "consent-test-account", instanceID: "consent-test-instance",
                name: "Consent Target 7F3A", origin: "https://consent-target-7f3a.example.invalid"
            ))
            request.offersHistory = invites
            let view = HealthConsentView(request: request, answer: { _ in })
            XCTAssertEqual(view.history, invites)
            // The details wording, before iOS 27 (where it replaces the released sentence).
            XCTAssertEqual(HealthConsentView.explanation(history: view.history, asksHowMuchData: false), invites ? earlier : released)
            let host = UIHostingController(rootView: view)
            let window = UIWindow(windowScene: scene)
            window.frame = scene.coordinateSpace.bounds
            window.windowLevel = .normal + 1
            window.rootViewController = host
            window.makeKeyAndVisible()
            defer {
                window.isHidden = true
                window.rootViewController = nil
                previous?.makeKey()
            }
            let expectsHint = invites && HealthConsentView.asksHowMuchData
            var elements: [ConsentAccessibilityElement] = []
            // By label, as the destination test does: this host's accessibility tree
            // carries the texts but no identifiers.
            let settled = try await eventually(timeout: settleBound) {
                window.layoutIfNeeded()
                elements = consentAccessibilityElements(in: window)
                let hasAllow = elements.contains { !$0.frame.isEmpty && ($0.label.contains(allowLabel) || $0.value.contains(allowLabel)) }
                let hasHint = elements.contains { !$0.frame.isEmpty && ($0.label.contains(hint) || $0.value.contains(hint)) }
                return hasAllow && (!expectsHint || hasHint)
            }
            let dump = elements.map { "id=\($0.identifier) label=\($0.label)" }.joined(separator: "\n")
            XCTAssertTrue(settled, "invites=\(invites): sheet did not settle:\n\(dump)")
            let showsHint = elements.contains { $0.label.contains(hint) || $0.value.contains(hint) }
            XCTAssertEqual(showsHint, expectsHint, "invites=\(invites):\n\(dump)")
            if !invites {
                XCTAssertFalse(elements.contains { $0.label.contains(earlier) || $0.value.contains(earlier) }, dump)
            }
        }
    }

    /// The connect page and its privacy details claim nothing that is untrue on any instance
    /// version a phone can connect to (Product, 11-30): Health connects to organization
    /// instances too, and instances on 3.2.9 keep 30 days and delete the data when Health is
    /// turned off on the Devices page. So no "personal" instance, no "kept until you clear
    /// it", no "stays after you turn it off"; and the details still say it can be cleared.
    func testTheConnectPageAndItsDetailsClaimNoRetentionOrInstanceKindThatIsNotAlwaysTrue() throws {
        let keys = ["health.summary", "health.explanation", "health.explanation.history", "health.stop",
                    "health.ai_disclosure", "health.single_instance"] + HealthConsentView.disclosures
        let untrue = [
            "en": ["personal", "until you choose", "keep it there", "already synced stays", "only you", "your own"],
            "zh-Hans": ["个人实例", "直到你选择", "一直保留", "已同步的数据会保留", "只有你", "你自己的"],
        ]
        let clearable = ["en": "clear it at any time", "zh-Hans": "可随时清空"]
        for language in ["en", "zh-Hans"] {
            let path = try XCTUnwrap(Bundle.main.path(forResource: language, ofType: "lproj"), language)
            let bundle = try XCTUnwrap(Bundle(path: path))
            for key in keys {
                let text = bundle.localizedString(forKey: key, value: nil, table: nil)
                XCTAssertNotEqual(text, key, "\(language) \(key)")
                for claim in untrue[language]! {
                    XCTAssertFalse(text.localizedCaseInsensitiveContains(claim), "\(language) \(key): \(text)")
                }
            }
            for key in ["health.explanation", "health.explanation.history"] {
                let text = bundle.localizedString(forKey: key, value: nil, table: nil)
                XCTAssertTrue(text.contains(clearable[language]!), "\(language) \(key): \(text)")
            }
            // The Health permission prompt iOS shows right after this page.
            let prompt = bundle.localizedString(forKey: "NSHealthShareUsageDescription", value: nil, table: "InfoPlist")
            XCTAssertNotEqual(prompt, "NSHealthShareUsageDescription", language)
            for claim in untrue[language]! {
                XCTAssertFalse(prompt.localizedCaseInsensitiveContains(claim), "\(language) prompt: \(prompt)")
            }
            let summary = bundle.localizedString(forKey: "health.summary", value: nil, table: nil)
            XCTAssertTrue(String(format: summary, "Personal Workbench").contains("Personal Workbench"), "\(language) \(summary)")
        }
    }

    @MainActor
    func testHeartStatisticsQueryCombinesSourcesAndUsesTheLocalDSTCalendar() throws {
        let aggregation = try window(days: 2, now: "2026-11-02T12:00:00-08:00", timezone: "America/Los_Angeles")
        XCTAssertEqual(aggregation.days[0].end.timeIntervalSince(aggregation.days[0].start), 25 * 3600)
        let heart = HealthDataReader.heartStatisticsQuery(.heartRate, aggregation: aggregation)
        XCTAssertEqual(heart.options, [.discreteMin, .discreteAverage, .discreteMax])
        XCTAssertFalse(heart.options.contains(.separateBySource), "Use combined readable sources, not source subtotals")
        XCTAssertEqual(heart.intervalComponents.timeZone, aggregation.calendar.timeZone)
        XCTAssertEqual(heart.intervalComponents.day, 1)
        let hrv = HealthDataReader.heartStatisticsQuery(.heartRateVariabilitySDNN, aggregation: aggregation)
        XCTAssertEqual(hrv.options, .discreteAverage)
    }

    func testHeartDailySummariesPreserveEmptyRealZeroAndSampleFreshness() throws {
        let aggregation = try window(days: 2)
        let latest = date("2026-11-18T07:00:00+08:00")
        let values: [Date: HealthDayAggregation.HeartStatistics] = [aggregation.days[1].start:
            .init(minimum: 50, average: 72.5, maximum: 140, latest: latest)]
        let rows = aggregation.heart("heart_rate", statistics: values, queriedAt: aggregation.now)
        XCTAssertEqual(rows[0]["availability"] as? String, "empty")
        XCTAssertTrue(rows[0]["value"] is NSNull)
        XCTAssertEqual(try value(rows[1])["average_bpm"] as? Double, 72.5)
        XCTAssertEqual(Set(try value(rows[1]).keys), ["min_bpm", "average_bpm", "max_bpm"])
        XCTAssertEqual(rows[1]["latest_sample_end_at"] as? String, HealthDayAggregation.timestamp(latest))
        let hrv = aggregation.heart("hrv", statistics: [aggregation.days[1].start:
            .init(minimum: nil, average: 0, maximum: nil, latest: latest)], queriedAt: aggregation.now)
        XCTAssertEqual(try value(hrv[1])["sdnn_ms"] as? Double, 0)
        XCTAssertEqual(hrv[1]["availability"] as? String, "ok")
    }

    func testHeartAverageIsClampedBeforeBuildingTheUploadPayload() throws {
        let aggregation = try window(days: 1)
        for average in [Double(72).nextUp, Double(72).nextDown] {
            let rows = aggregation.heart("heart_rate", statistics: [aggregation.days[0].start:
                .init(minimum: 72, average: average, maximum: 72, latest: aggregation.now)], queriedAt: aggregation.now)
            XCTAssertEqual(try value(rows[0])["average_bpm"] as? Double, 72)
            XCTAssertEqual(rows[0]["availability"] as? String, "ok")
        }
    }

    func testRestingHeartRateUsesLatestDailyEstimateAndExcludesNextMidnight() throws {
        let aggregation = try window(days: 2)
        let type = HKQuantityType(.restingHeartRate)
        let unit = HKUnit.count().unitDivided(by: .minute())
        func sample(_ time: String, _ value: Double) -> HKQuantitySample {
            HKQuantitySample(type: type, quantity: HKQuantity(unit: unit, doubleValue: value),
                             start: date(time), end: date(time))
        }
        let samples = [sample("2026-11-17T09:00:00+08:00", 50), sample("2026-11-17T23:59:59+08:00", 55),
                       sample("2026-11-18T00:00:00+08:00", 60), sample("2026-11-19T00:00:00+08:00", 99)]
        let rows = aggregation.restingHeartRate(samples, queriedAt: aggregation.now)
        XCTAssertEqual(try value(rows[0])["bpm"] as? Double, 55)
        XCTAssertEqual(try value(rows[1])["bpm"] as? Double, 60)
        let empty = aggregation.restingHeartRate([], queriedAt: aggregation.now)
        XCTAssertTrue(empty.allSatisfy { $0["availability"] as? String == "empty" && $0["value"] is NSNull })
    }

    func testWorkoutActivityNamesIncludeModernTypesAndUnknownFallback() {
        XCTAssertEqual(HealthDayAggregation.activityName(.highIntensityIntervalTraining), "high_intensity_interval_training")
        XCTAssertEqual(HealthDayAggregation.activityName(.pickleball), "pickleball")
        XCTAssertEqual(HealthDayAggregation.activityName(.underwaterDiving), "underwater_diving")
        XCTAssertEqual(HealthDayAggregation.activityName(HKWorkoutActivityType(rawValue: 99999)!), "other_99999")
    }

    private func date(_ text: String) -> Date {
        ISO8601DateFormatter().date(from: text)!
    }

    private func window(
        days: Int = 1, now: String = "2026-11-18T12:00:00+08:00",
        timezone: String = "Asia/Shanghai"
    ) throws -> HealthDayAggregation {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: timezone)!
        return try HealthDayAggregation(days: days, now: date(now), calendar: calendar)
    }

    private func sleep(
        _ start: String, _ end: String,
        _ category: HKCategoryValueSleepAnalysis = .asleepCore, source: String = "watch"
    ) -> HealthDayAggregation.SleepSample {
        .init(start: date(start), end: date(end), category: category, source: source)
    }

    private func value(_ item: [String: Any]) throws -> [String: Any] {
        try XCTUnwrap(item["value"] as? [String: Any])
    }

    // Observable contract: inclusive calendar windows, not fixed second offsets.
    // Credible regression: subtracting 24 h mislabels dates around DST. No prior reader coverage exists.
    func testInitialAndRoutineWindowsIncludeTodayExactlyOnce() throws {
        let initial = try window(days: 30)
        XCTAssertEqual(initial.days.count, 30)
        XCTAssertEqual(initial.days.first?.name, "2026-10-20")
        XCTAssertEqual(initial.days.last?.name, "2026-11-18")
        let routine = try window(days: 8)
        XCTAssertEqual(routine.days.map(\.name), [
            "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-14",
            "2026-11-15", "2026-11-16", "2026-11-17", "2026-11-18",
        ])
        for count in [0, -1, 32] {
            XCTAssertThrowsError(try window(days: count))
        }
        XCTAssertEqual(try window(days: 31).days.count, 31)
    }

    func testSpringAndFallDaysUseTheCalendarTimezone() throws {
        let spring = try window(days: 2, now: "2026-03-09T12:00:00-07:00", timezone: "America/Los_Angeles")
        XCTAssertEqual(spring.days.map(\.name), ["2026-03-08", "2026-03-09"])
        XCTAssertEqual(spring.days[0].end.timeIntervalSince(spring.days[0].start), 23 * 3600)
        let fall = try window(days: 2, now: "2026-11-02T12:00:00-08:00", timezone: "America/Los_Angeles")
        XCTAssertEqual(fall.days.map(\.name), ["2026-11-01", "2026-11-02"])
        XCTAssertEqual(fall.days[0].end.timeIntervalSince(fall.days[0].start), 25 * 3600)
    }

    // Observable contract: unavailable components remain unknown, explicit recorded zero remains zero.
    // Credible regression: sumQuantity nil is converted to 0 or incomplete activity looks complete.
    func testQuantityAbsenceIsEmptyAndAnExplicitZeroIsPreserved() throws {
        let aggregation = try window(days: 2)
        let recordedEnd = date("2026-11-18T10:42:00+08:00")
        let rows = aggregation.steps([
            aggregation.days[1].start: .init(value: 0, latestSampleEnd: recordedEnd),
        ], queriedAt: aggregation.now)
        XCTAssertEqual(rows[0]["availability"] as? String, "empty")
        XCTAssertTrue(rows[0]["value"] is NSNull)
        XCTAssertTrue(rows[0]["latest_sample_end_at"] is NSNull)
        XCTAssertEqual(rows[1]["availability"] as? String, "ok")
        XCTAssertEqual(try value(rows[1])["count"] as? Int64, 0)
        XCTAssertEqual(rows[1]["latest_sample_end_at"] as? String, "2026-11-18T02:42:00Z")
        XCTAssertEqual(rows[1]["timezone"] as? String, "Asia/Shanghai")
        XCTAssertEqual(rows[0]["closed"] as? Bool, true)
        XCTAssertEqual(rows[1]["closed"] as? Bool, false)
    }

    // Observable contract: fractional HealthKit step sums (midnight splits /
    // merged sources) serialize as whole integer counts matching the server contract
    // (half-to-even rounding).
    // Credible regression: raw Double serializes with decimals and fails server 422,
    // or .5 tie-breaking diverges from server `round()`.
    func testFractionalStepSumsRoundToWholeIntegerCounts() throws {
        let aggregation = try window(days: 5)
        let end = date("2026-11-18T00:05:00+08:00")
        let rows = aggregation.steps([
            aggregation.days[0].start: .init(value: 4812.375, latestSampleEnd: end),
            aggregation.days[1].start: .init(value: 4812.5, latestSampleEnd: end),
            aggregation.days[2].start: .init(value: 4813.5, latestSampleEnd: end),
            aggregation.days[3].start: .init(value: 4812.6, latestSampleEnd: end),
            aggregation.days[4].start: .init(value: Double.nan, latestSampleEnd: end),
        ], queriedAt: aggregation.now)
        XCTAssertEqual(try value(rows[0])["count"] as? Int64, 4812)
        XCTAssertEqual(try value(rows[1])["count"] as? Int64, 4812)
        XCTAssertEqual(try value(rows[2])["count"] as? Int64, 4814)
        XCTAssertEqual(try value(rows[3])["count"] as? Int64, 4813)
        XCTAssertEqual(rows[4]["availability"] as? String, "empty")
        XCTAssertTrue(rows[4]["value"] is NSNull)
        XCTAssertTrue(rows[4]["latest_sample_end_at"] is NSNull)
        let encoded = try XCTUnwrap(String(
            data: try JSONSerialization.data(withJSONObject: rows, options: [.sortedKeys]),
            encoding: .utf8
        ))
        XCTAssertTrue(encoded.contains("\"count\":4812"), encoded)
        XCTAssertTrue(encoded.contains("\"count\":4813"), encoded)
        XCTAssertTrue(encoded.contains("\"count\":4814"), encoded)
        XCTAssertFalse(encoded.contains("4812.375"), encoded)
        XCTAssertFalse(encoded.contains("4812.5"), encoded)
        XCTAssertFalse(encoded.contains("4813.5"), encoded)
        XCTAssertFalse(encoded.contains("4812.6"), encoded)
    }

    // Observable contract: the App's own upload for real-phone shapes of all
    // seven metrics (fractional sums, steps split at midnight, two sources, an
    // empty and a very large day), built by its aggregation and serialised by
    // its outbox, is the checked-in fixture that `tests/test_mobile_health.py`
    // passes through the instance's contract. The fixture is the contract
    // between the two languages.
    // Credible regression: the App's output drifts from what the instance
    // accepts while each side's own tests pass (1.0 (78.1) sent fractional steps).
    func testARealShapedUploadIsTheCheckedInContractFixture() throws {
        let aggregation = try window(days: 5)
        let now = aggregation.now
        let d = aggregation.days.map(\.start)
        func q(_ value: Double, _ latest: String) -> HealthDayAggregation.Quantity {
            .init(value: value, latestSampleEnd: date(latest))
        }
        func run(_ start: Date, seconds: TimeInterval, kcal: Double, meters: Double) -> HKWorkout {
            HKWorkout(activityType: .running, start: start, end: start.addingTimeInterval(seconds), duration: seconds,
                      totalEnergyBurned: HKQuantity(unit: .kilocalorie(), doubleValue: kcal),
                      totalDistance: HKQuantity(unit: .meter(), doubleValue: meters), metadata: nil)
        }
        func resting(_ time: String, _ bpm: Double) -> HKQuantitySample {
            HKQuantitySample(type: HKQuantityType(.restingHeartRate),
                             quantity: HKQuantity(unit: HKUnit.count().unitDivided(by: .minute()), doubleValue: bpm),
                             start: date(time), end: date(time))
        }
        let largeDay = date("2026-11-14T06:00:00+08:00")
        let workouts = (0..<12).map { run(largeDay.addingTimeInterval(Double($0) * 75 * 60), seconds: 3330, kcal: 380.25, meters: 8402.75) }
            + [run(date("2026-11-16T07:00:00+08:00"), seconds: 2550, kcal: 402.5, meters: 6012.5),
               HKWorkout(activityType: .walking, start: date("2026-11-16T18:00:00+08:00"), end: date("2026-11-16T18:30:00+08:00"))]
        let results: [String: Result<[[String: Any]], Error>] = [
            // Day 15 is empty for every metric.
            "steps": .success(aggregation.steps([
                d[0]: q(98765.5, "2026-11-14T21:00:00+08:00"),
                // A walk across midnight plus two overlapping devices.
                d[2]: q(3284.6875, "2026-11-16T09:30:00+08:00"),
                d[3]: q(4320.5, "2026-11-17T10:30:00+08:00"),
                d[4]: q(1234.4999, "2026-11-18T11:45:00+08:00"),
            ], queriedAt: now)),
            "activity": .success(aggregation.activity(exercise: [
                d[0]: q(312.5, "2026-11-14T20:40:30+08:00"),
                d[2]: q(42.5, "2026-11-16T07:42:30+08:00"),
                d[3]: q(0, "2026-11-17T10:00:00+08:00"),
            ], energy: [
                d[0]: q(2875.125, "2026-11-14T21:00:00+08:00"),
                d[2]: q(312.75, "2026-11-16T07:42:00+08:00"),
                d[3]: q(55.5, "2026-11-17T18:00:00+08:00"),
                d[4]: q(120.25, "2026-11-18T11:00:00+08:00"),
            ], queriedAt: now)),
            "workouts": .success(aggregation.workouts(workouts, queriedAt: now)),
            "sleep": .success(aggregation.sleep([
                sleep("2026-11-13T20:00:00+08:00", "2026-11-14T04:30:00+08:00", .asleepCore),
                sleep("2026-11-14T04:30:00+08:00", "2026-11-14T04:45:00+08:00", .awake),
                sleep("2026-11-14T04:45:00+08:00", "2026-11-14T09:05:00+08:00", .asleepREM),
                sleep("2026-11-15T23:30:00+08:00", "2026-11-16T06:15:00+08:00", .asleepDeep),
                sleep("2026-11-15T23:00:00+08:00", "2026-11-16T05:00:00+08:00", .asleepCore, source: "ring"),
                sleep("2026-11-15T22:45:00+08:00", "2026-11-16T06:30:00+08:00", .inBed, source: "phone"),
                sleep("2026-11-16T23:10:00+08:00", "2026-11-17T06:40:00+08:00", .asleepUnspecified, source: "phone"),
                sleep("2026-11-17T13:00:00+08:00", "2026-11-17T13:20:30+08:00", .asleepCore),
                sleep("2026-11-17T23:00:00+08:00", "2026-11-18T07:00:00+08:00", .asleepCore),
            ], queriedAt: now)),
            "heart_rate": .success(aggregation.heart("heart_rate", statistics: [
                d[0]: .init(minimum: 52.5, average: 88.125, maximum: 124.5, latest: date("2026-11-14T23:55:00+08:00")),
                d[2]: .init(minimum: 61.5, average: 94.1875, maximum: 148.75, latest: date("2026-11-16T12:00:00+08:00")),
                d[3]: .init(minimum: 58, average: 71.25, maximum: 102, latest: date("2026-11-17T21:30:00+08:00")),
                d[4]: .init(minimum: 60.5, average: 66.75, maximum: 80.25, latest: date("2026-11-18T11:50:00+08:00")),
            ], queriedAt: now)),
            "resting_heart_rate": .success(aggregation.restingHeartRate([
                resting("2026-11-14T08:00:00+08:00", 49.5),
                // Two sources' estimates on one day: the latest one.
                resting("2026-11-16T07:00:00+08:00", 57.25), resting("2026-11-16T09:00:00+08:00", 58.5),
                resting("2026-11-17T08:30:00+08:00", 55),
            ], queriedAt: now)),
            "hrv": .success(aggregation.heart("hrv", statistics: [
                d[0]: .init(minimum: nil, average: 35.625, maximum: nil, latest: date("2026-11-14T03:00:00+08:00")),
                d[2]: .init(minimum: nil, average: 39.9375, maximum: nil, latest: date("2026-11-16T04:00:00+08:00")),
                d[4]: .init(minimum: nil, average: 44.5, maximum: nil, latest: date("2026-11-18T05:00:00+08:00")),
            ], queriedAt: now)),
        ]
        let upload = aggregation.window(results: results, computedAt: now, metrics: HealthQueryWindow.metrics)
        // Serialised as it is sent: through the outbox's own writer.
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let outbox = try HealthDeviceStore(directory: directory)
        let sent = try Data(contentsOf: outbox.file(try outbox.enqueue(upload.payload(sequence: 1))))
        let url = try XCTUnwrap(Bundle(for: Self.self).url(forResource: "mobile_health_real_shaped_upload", withExtension: "json"))
        let expected = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? NSDictionary)
        let actual = try XCTUnwrap(JSONSerialization.jsonObject(with: sent) as? NSDictionary)
        XCTAssertEqual(actual, expected, String(decoding: sent, as: UTF8.self))
    }

    func testActivityRequiresBothQuantitiesAndUsesTheirRealLatestSampleEnd() throws {
        let aggregation = try window(days: 3)
        let earlier = date("2026-11-16T07:01:00+08:00")
        let later = date("2026-11-16T17:05:00+08:00")
        let exercise: [Date: HealthDayAggregation.Quantity] = [
            aggregation.days[0].start: .init(value: 23, latestSampleEnd: earlier),
            aggregation.days[1].start: .init(value: 4, latestSampleEnd: earlier),
        ]
        let energy: [Date: HealthDayAggregation.Quantity] = [
            aggregation.days[0].start: .init(value: 156, latestSampleEnd: later),
            aggregation.days[2].start: .init(value: 55, latestSampleEnd: later),
        ]
        let rows = aggregation.activity(exercise: exercise, energy: energy, queriedAt: aggregation.now)
        XCTAssertEqual(try value(rows[0])["exercise_minutes"] as? Double, 23)
        XCTAssertEqual(try value(rows[0])["active_energy_kcal"] as? Double, 156)
        XCTAssertEqual(rows[0]["latest_sample_end_at"] as? String, "2026-11-16T09:05:00Z")
        for row in rows.dropFirst() {
            XCTAssertEqual(row["availability"] as? String, "empty")
            XCTAssertTrue(row["value"] is NSNull)
        }
    }

    // Observable contract: deduplicate across samples/stages/sources before summing asleep time.
    // Credible regression: duplicates and overlapping source summaries inflate sleep duration.
    func testSleepUnionsDuplicateOverlappingAndAdjacentSamples() throws {
        let aggregation = try window()
        let first = sleep("2026-11-17T22:00:00+08:00", "2026-11-18T02:00:00+08:00")
        let rows = aggregation.sleep([
            first, first,
            sleep("2026-11-18T01:00:00+08:00", "2026-11-18T03:00:00+08:00", .asleepDeep),
            sleep("2026-11-18T03:00:00+08:00", "2026-11-18T04:00:00+08:00", .asleepREM),
            sleep("2026-11-17T21:00:00+08:00", "2026-11-18T05:00:00+08:00", .inBed, source: "phone"),
            sleep("2026-11-17T21:00:00+08:00", "2026-11-18T05:00:00+08:00", .inBed, source: "watch"),
        ], queriedAt: aggregation.now)
        let result = try value(rows[0])
        XCTAssertEqual(result["asleep_minutes"] as? Double, 360)
        XCTAssertEqual(result["in_bed_minutes"] as? Double, 480)
        let stages = try XCTUnwrap(result["stages"] as? [String: Any])
        XCTAssertEqual(stages["core"] as? Double, 240)
        XCTAssertEqual(stages["deep"] as? Double, 120)
        XCTAssertEqual(stages["rem"] as? Double, 60)
        XCTAssertNil(stages["awake"])
        XCTAssertEqual(result["start_at"] as? String, "2026-11-17T13:00:00Z")
        XCTAssertEqual(result["end_at"] as? String, "2026-11-17T21:00:00Z")
    }

    func testMultipleStageSourcesSuppressStagesWithoutDuplicatingTotalSleep() throws {
        let aggregation = try window()
        let rows = aggregation.sleep([
            sleep("2026-11-17T22:00:00+08:00", "2026-11-18T03:00:00+08:00", .asleepCore),
            sleep("2026-11-17T23:00:00+08:00", "2026-11-18T04:00:00+08:00", .asleepDeep, source: "other"),
        ], queriedAt: aggregation.now)
        let result = try value(rows[0])
        XCTAssertEqual(result["asleep_minutes"] as? Double, 360)
        XCTAssertTrue(result["stages"] is NSNull)
        XCTAssertTrue(result["in_bed_minutes"] is NSNull)
    }

    func testUnspecifiedSleepFromAnotherSourceDoesNotSuppressTheOnlyStageSource() throws {
        let aggregation = try window()
        let rows = aggregation.sleep([
            sleep("2026-11-17T22:00:00+08:00", "2026-11-18T02:00:00+08:00", .asleepUnspecified, source: "phone"),
            sleep("2026-11-17T23:00:00+08:00", "2026-11-18T01:00:00+08:00", .asleepDeep),
        ], queriedAt: aggregation.now)
        let result = try value(rows[0])
        XCTAssertEqual(result["asleep_minutes"] as? Double, 240)
        let stages = try XCTUnwrap(result["stages"] as? [String: Any])
        XCTAssertEqual(stages["deep"] as? Double, 120)
    }

    func testSleepAbsenceAndInBedOnlyDoNotInventAsleepMinutes() throws {
        let aggregation = try window(days: 2)
        let rows = aggregation.sleep([
            sleep("2026-11-17T22:00:00+08:00", "2026-11-18T02:00:00+08:00", .inBed),
        ], queriedAt: aggregation.now)
        XCTAssertEqual(rows[0]["availability"] as? String, "empty")
        XCTAssertTrue(rows[0]["value"] is NSNull)
        let result = try value(rows[1])
        XCTAssertTrue(result["asleep_minutes"] is NSNull)
        XCTAssertEqual(result["in_bed_minutes"] as? Double, 240)
        XCTAssertTrue(result["stages"] is NSNull)
    }

    // Observable contract: the night ending on D belongs to D, clipped at 18:00 and the query time.
    // Credible regression: midnight bucketing, inclusive interval edges, or future durations leak in.
    func testSleepSplitsAtEighteenAndDoesNotCountAnAdjacentOrFutureSample() throws {
        let aggregation = try window(days: 2, now: "2026-11-18T19:00:00+08:00")
        let rows = aggregation.sleep([
            sleep("2026-11-16T17:00:00+08:00", "2026-11-16T18:00:00+08:00"),
            sleep("2026-11-17T17:00:00+08:00", "2026-11-17T19:00:00+08:00"),
            sleep("2026-11-18T18:00:00+08:00", "2026-11-18T19:00:00+08:00"),
        ], queriedAt: aggregation.now)
        XCTAssertEqual(try value(rows[0])["asleep_minutes"] as? Double, 60)
        XCTAssertEqual(try value(rows[1])["asleep_minutes"] as? Double, 60)
        XCTAssertEqual(rows[0]["closed"] as? Bool, true)
        XCTAssertEqual(rows[1]["closed"] as? Bool, true)
        // Freshness is the real sample end, even when the value was clipped to a window.
        XCTAssertEqual(rows[0]["latest_sample_end_at"] as? String, "2026-11-17T11:00:00Z")
    }

    func testSleepClipsAnOngoingSampleAtNowButKeepsItsRealEndTimestamp() throws {
        let aggregation = try window(now: "2026-11-18T06:00:00+08:00")
        let rows = aggregation.sleep([
            sleep("2026-11-17T22:00:00+08:00", "2026-11-18T08:00:00+08:00"),
            sleep("2026-11-18T07:00:00+08:00", "2026-11-18T09:00:00+08:00"),
        ], queriedAt: aggregation.now)
        let result = try value(rows[0])
        XCTAssertEqual(result["asleep_minutes"] as? Double, 480)
        XCTAssertEqual(result["end_at"] as? String, "2026-11-17T22:00:00Z")
        XCTAssertEqual(rows[0]["latest_sample_end_at"] as? String, "2026-11-18T00:00:00Z")
        XCTAssertEqual(rows[0]["closed"] as? Bool, false)
    }

    func testSleepAcrossBothDSTChangesCountsElapsedTimeAndKeepsEighteenOClockWindows() throws {
        for (now, start, end, minutes, windowHours) in [
            ("2026-03-08T19:00:00-07:00", "2026-03-07T22:00:00-08:00", "2026-03-08T08:00:00-07:00", 540.0, 23.0),
            ("2026-11-01T19:00:00-08:00", "2026-10-31T22:00:00-07:00", "2026-11-01T08:00:00-08:00", 660.0, 25.0),
        ] {
            let aggregation = try window(now: now, timezone: "America/Los_Angeles")
            let day = aggregation.days[0]
            XCTAssertEqual(aggregation.calendar.component(.hour, from: day.sleepStart), 18)
            XCTAssertEqual(aggregation.calendar.component(.hour, from: day.sleepEnd), 18)
            XCTAssertEqual(day.sleepEnd.timeIntervalSince(day.sleepStart) / 3600, windowHours)
            let rows = aggregation.sleep([sleep(start, end)], queriedAt: aggregation.now)
            XCTAssertEqual(try value(rows[0])["asleep_minutes"] as? Double, minutes)
        }
    }

    func testInvalidAndOutOfWindowSleepSamplesAreIgnored() throws {
        let aggregation = try window()
        let rows = aggregation.sleep([
            sleep("2026-11-16T22:00:00+08:00", "2026-11-17T06:00:00+08:00"),
            sleep("2026-11-18T01:00:00+08:00", "2026-11-18T01:00:00+08:00"),
            sleep("2026-11-18T03:00:00+08:00", "2026-11-18T02:00:00+08:00"),
        ], queriedAt: aggregation.now)
        XCTAssertEqual(rows[0]["availability"] as? String, "empty")
    }

    // Observable contract: workouts are assigned by start date, preserving actual duration/end.
    // Credible regression: splitting at midnight double counts a workout or fabricates energy.
    func testWorkoutsBelongToTheirStartDayAndKeepMissingOptionalQuantitiesAbsent() throws {
        let aggregation = try window(days: 2)
        let overnight = HKWorkout(
            activityType: .running, start: date("2026-11-17T23:30:00+08:00"),
            end: date("2026-11-18T00:30:00+08:00"), duration: 3000,
            totalEnergyBurned: nil, totalDistance: HKQuantity(unit: .meter(), doubleValue: 5000),
            metadata: nil
        )
        let outside = HKWorkout(
            activityType: .walking, start: date("2026-11-16T23:30:00+08:00"),
            end: date("2026-11-17T00:30:00+08:00")
        )
        let rows = aggregation.workouts([outside, overnight], queriedAt: aggregation.now)
        let workouts = try XCTUnwrap(try value(rows[0])["workouts"] as? [[String: Any]])
        XCTAssertEqual(workouts.count, 1)
        XCTAssertEqual(workouts[0]["activity"] as? String, "running")
        XCTAssertEqual(workouts[0]["duration_minutes"] as? Double, 50, "active duration, not wall time")
        XCTAssertEqual(workouts[0]["distance_m"] as? Double, 5000)
        XCTAssertNil(workouts[0]["active_energy_kcal"])
        XCTAssertEqual(rows[0]["latest_sample_end_at"] as? String, "2026-11-17T16:30:00Z")
        XCTAssertEqual(rows[1]["availability"] as? String, "empty")
        XCTAssertTrue(rows[1]["value"] is NSNull)
    }

    // Legacy workouts can have a total without associated quantity statistics.
    // The preceding missing-energy case cannot detect dropping such a recorded total.
    func testLegacyWorkoutEnergyIsPreservedWhenNoAssociatedStatisticsExist() throws {
        let aggregation = try window()
        let workout = HKWorkout(
            activityType: .walking, start: date("2026-11-18T07:00:00+08:00"),
            end: date("2026-11-18T07:30:00+08:00"), duration: 1800,
            totalEnergyBurned: HKQuantity(unit: .kilocalorie(), doubleValue: 123),
            totalDistance: nil, metadata: nil
        )
        let rows = aggregation.workouts([workout], queriedAt: aggregation.now)
        let workouts = try XCTUnwrap(try value(rows[0])["workouts"] as? [[String: Any]])
        XCTAssertEqual(workouts[0]["active_energy_kcal"] as? Double, 123)
        XCTAssertNil(workouts[0]["distance_m"])
    }

    // Observable contract: A2 emits each successful metric x day once, failures emit no rows.
    // Credible regression: a partial query failure replaces prior data with invented emptiness.
    func testPayloadHasCompleteSuccessfulMetricsAndNoItemsForFailedMetrics() throws {
        let aggregation = try window(days: 8)
        let locked = NSError(domain: HKErrorDomain, code: HKError.Code.errorDatabaseInaccessible.rawValue)
        let result = aggregation.window(results: [
            "steps": .success(aggregation.steps([:], queriedAt: aggregation.now)),
            "activity": .failure(locked),
            "workouts": .success(aggregation.workouts([], queriedAt: aggregation.now)),
            "sleep": .success(aggregation.sleep([], queriedAt: aggregation.now)),
        ], computedAt: aggregation.now)
        let payload = result.payload(sequence: 1042)
        XCTAssertEqual(payload["device_seq"] as? Int64, 1042)
        XCTAssertEqual(payload["computed_at"] as? String, "2026-11-18T04:00:00Z")
        let range = try XCTUnwrap(payload["window"] as? [String: Any])
        XCTAssertEqual(range["metrics"] as? [String], ["steps", "activity", "workouts", "sleep"])
        XCTAssertEqual(range["from"] as? String, "2026-11-11")
        XCTAssertEqual(range["to"] as? String, "2026-11-18")
        XCTAssertEqual(result.items.count, 24)
        for metric in ["steps", "workouts", "sleep"] {
            let items = result.items.filter { $0["metric"] as? String == metric }
            XCTAssertEqual(items.count, 8)
            XCTAssertEqual(Set(items.compactMap { $0["day"] as? String }).count, 8)
            XCTAssertEqual(result.metricStates[metric], "empty")
        }
        XCTAssertFalse(result.items.contains { $0["metric"] as? String == "activity" })
        XCTAssertEqual(result.failures.count, 1)
        XCTAssertEqual(result.failures[0]["metric"] as? String, "activity")
        XCTAssertEqual(result.failures[0]["code"] as? String, "protected_data_unavailable")
        XCTAssertEqual(result.metricStates["activity"], "protected_data_unavailable")
        XCTAssertNil(payload["metricStates"], "request result states are separate from A2")
        XCTAssertTrue(JSONSerialization.isValidJSONObject(payload))
        let encoded = try JSONSerialization.data(withJSONObject: payload)
        let decoded = try XCTUnwrap(try JSONSerialization.jsonObject(with: encoded) as? [String: Any])
        XCTAssertEqual((decoded["items"] as? [[String: Any]])?.count, 24)
    }

    func testMetricStateIsOkIfAnyDayHasDataAndMissingQueryResultIsAFailure() throws {
        let aggregation = try window(days: 2)
        let result = aggregation.window(results: [
            "steps": .success(aggregation.steps([
                aggregation.days[0].start: .init(value: 45, latestSampleEnd: aggregation.days[0].start),
            ], queriedAt: aggregation.now)),
        ], computedAt: aggregation.now)
        XCTAssertEqual(result.metricStates["steps"], "ok")
        XCTAssertEqual(result.items.count, 2)
        XCTAssertEqual(result.failures.count, 3)
        XCTAssertEqual(result.metricStates["sleep"], "internal")
        XCTAssertEqual(HealthReadError.code(for: HealthReadError.capabilityUnavailable), "capability_unavailable")
        XCTAssertEqual(
            HealthReadError.code(for: NSError(domain: HKErrorDomain, code: HKError.Code.errorHealthDataUnavailable.rawValue)),
            "capability_unavailable"
        )
        XCTAssertEqual(
            HealthReadError.code(for: NSError(domain: HKErrorDomain, code: HKError.Code.errorAuthorizationDenied.rawValue)),
            "internal", "read authorization state must not be inferred"
        )
        XCTAssertEqual(
            HealthReadError.code(for: NSError(domain: "other", code: HKError.Code.errorDatabaseInaccessible.rawValue)),
            "internal", "an unrelated domain must not look like a locked HealthKit database"
        )
    }

    // Observable contract: a day's freshness counts samples that start before
    // its end and end after its start, or an instant exactly at its start; a
    // span ending exactly at midnight belongs to the day before. The limit-1
    // HealthKit read uses this predicate instead of filtering every raw sample.
    // Credible regression: an overlap predicate counts the previous night's
    // span ending at 00:00, or a sample starting at the next midnight.
    func testLatestSamplePredicateMatchesTheDayFreshnessRule() {
        final class Span: NSObject {
            @objc let startDate: Date
            @objc let endDate: Date
            init(_ start: Date, _ end: Date) { startDate = start; endDate = end }
        }
        let start = date("2026-11-18T00:00:00+08:00")
        let end = date("2026-11-19T00:00:00+08:00")
        let predicate = HealthDataReader.latestSamplePredicate(from: start, before: end)
        let minute: TimeInterval = 60
        let cases: [(String, Span, Bool)] = [
            ("inside", Span(start + 10 * minute, start + 20 * minute), true),
            ("instant at start", Span(start, start), true),
            ("span ending at start", Span(start - 10 * minute, start), false),
            ("span crossing start", Span(start - 10 * minute, start + minute), true),
            ("instant at end", Span(end, end), false),
            ("span starting at end", Span(end, end + minute), false),
            ("span crossing end", Span(end - minute, end + minute), true),
            ("before", Span(start - 20 * minute, start - 10 * minute), false),
        ]
        for (name, span, expected) in cases {
            XCTAssertEqual(predicate.evaluate(with: span), expected, name)
        }
    }

    @MainActor
    private func eventually(
        timeout: Duration = .seconds(5),
        _ condition: () -> Bool
    ) async throws -> Bool {
        let deadline = ContinuousClock.now.advanced(by: timeout)
        while !condition() {
            guard ContinuousClock.now < deadline else { return false }
            try await Task.sleep(for: .milliseconds(20))
        }
        return true
    }
}

private struct ConsentAccessibilityElement {
    let identifier: String
    let label: String
    let value: String
    let frame: CGRect
}

/// Turns on the simulator's accessibility automation, as XCUITest does, and
/// returns what restores its previous value.
private func enableConsentAccessibilityAutomation() throws -> () -> Void {
    let root = ProcessInfo.processInfo.environment["IPHONE_SIMULATOR_ROOT"] ?? ""
    guard
        let handle = dlopen(root + "/usr/lib/libAccessibility.dylib", RTLD_NOW)
            ?? dlopen("/usr/lib/libAccessibility.dylib", RTLD_NOW),
        let isEnabledSymbol = dlsym(handle, "_AXSAutomationEnabled"),
        let setEnabledSymbol = dlsym(handle, "_AXSSetAutomationEnabled")
    else {
        throw NSError(
            domain: "AccessibilityAutomation",
            code: 1,
            userInfo: [NSLocalizedDescriptionKey: "libAccessibility is not available."]
        )
    }
    typealias IsEnabled = @convention(c) () -> Int32
    typealias SetEnabled = @convention(c) (Int32) -> Void
    let isEnabled = unsafeBitCast(isEnabledSymbol, to: IsEnabled.self)
    let setEnabled = unsafeBitCast(setEnabledSymbol, to: SetEnabled.self)
    let previous = isEnabled()
    setEnabled(1)
    return { setEnabled(previous) }
}

@MainActor
private func consentAccessibilityElements(in root: NSObject) -> [ConsentAccessibilityElement] {
    var found: [ConsentAccessibilityElement] = []
    var visited = Set<ObjectIdentifier>()
    func visit(_ object: NSObject, depth: Int) {
        guard depth < 64, visited.insert(ObjectIdentifier(object)).inserted else { return }
        if let view = object as? UIView, view.isHidden || view.alpha <= 0.01 { return }
        if object.isAccessibilityElement {
            found.append(ConsentAccessibilityElement(
                identifier: (object as? UIAccessibilityIdentification)?.accessibilityIdentifier ?? "",
                label: object.accessibilityLabel ?? "",
                value: object.accessibilityValue ?? "",
                frame: object.accessibilityFrame
            ))
        }
        if let children = object.accessibilityElements as? [NSObject], !children.isEmpty {
            for child in children {
                visit(child, depth: depth + 1)
            }
        } else {
            let count = object.accessibilityElementCount()
            if count != NSNotFound, count > 0 {
                for index in 0..<count {
                    if let child = object.accessibilityElement(at: index) as? NSObject {
                        visit(child, depth: depth + 1)
                    }
                }
            }
        }
        if let view = object as? UIView {
            for subview in view.subviews {
                visit(subview, depth: depth + 1)
            }
        }
    }
    visit(root, depth: 0)
    return found
}
