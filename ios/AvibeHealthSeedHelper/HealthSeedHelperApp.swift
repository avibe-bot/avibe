import Foundation
import HealthKit
import UIKit

/// Test-only CI simulator helper that requests HealthKit write access and writes
/// one deterministic closed day (yesterday) of step and sleep samples so the
/// read-only Avibe App has known Health data to read and upload, plus earlier
/// days in the shapes a real phone produces (`realPhoneShapes`).
/// Never embedded in or shipped with Avibe.app.
@main
final class HealthSeedAppDelegate: UIResponder, UIApplicationDelegate {
    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil
    ) -> Bool {
        true
    }

    func application(
        _ application: UIApplication,
        configurationForConnecting connectingSceneSession: UISceneSession,
        options: UIScene.ConnectionOptions
    ) -> UISceneConfiguration {
        let configuration = UISceneConfiguration(name: nil, sessionRole: connectingSceneSession.role)
        configuration.delegateClass = HealthSeedSceneDelegate.self
        return configuration
    }
}

final class HealthSeedSceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(
        _ scene: UIScene,
        willConnectTo session: UISceneSession,
        options connectionOptions: UIScene.ConnectionOptions
    ) {
        guard let scene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: scene)
        window.rootViewController = HealthSeedRootViewController()
        window.makeKeyAndVisible()
        self.window = window
    }
}

@MainActor
private final class HealthSeedRootViewController: UIViewController {
    static let seededSteps: Double = 4321
    static let seededSleepMinutes: Int = 420

    private let statusNode = UIView()
    private let summaryLabel = UILabel()
    private let seedButton = UIButton(type: .system)
    private var inFlight = false

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground

        statusNode.translatesAutoresizingMaskIntoConstraints = false
        statusNode.isAccessibilityElement = true
        statusNode.accessibilityIdentifier = "seed-status"
        view.addSubview(statusNode)

        summaryLabel.translatesAutoresizingMaskIntoConstraints = false
        summaryLabel.numberOfLines = 0
        summaryLabel.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
        summaryLabel.textAlignment = .center
        summaryLabel.text = "Ready to seed Health samples"

        var config = UIButton.Configuration.filled()
        config.title = "Seed Health Samples"
        seedButton.configuration = config
        seedButton.accessibilityIdentifier = "seed-authorize-and-write"
        seedButton.addTarget(self, action: #selector(handleSeedTap), for: .touchUpInside)

        let stack = UIStackView(arrangedSubviews: [seedButton, summaryLabel])
        stack.translatesAutoresizingMaskIntoConstraints = false
        stack.axis = .vertical
        stack.spacing = 16
        stack.alignment = .center
        view.addSubview(stack)

        NSLayoutConstraint.activate([
            statusNode.topAnchor.constraint(equalTo: view.safeAreaLayoutGuide.topAnchor),
            statusNode.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            statusNode.widthAnchor.constraint(equalToConstant: 4),
            statusNode.heightAnchor.constraint(equalToConstant: 4),
            stack.centerYAnchor.constraint(equalTo: view.centerYAnchor),
            stack.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: 24),
            stack.trailingAnchor.constraint(equalTo: view.trailingAnchor, constant: -24),
        ])

        publish(["done": false, "stage": "idle"])
    }

    @objc private func handleSeedTap() {
        guard !inFlight else { return }
        inFlight = true
        publish(["done": false, "stage": "running"])
        Task { @MainActor in
            await runSeed()
            inFlight = false
        }
    }

    private func runSeed() async {
        let started = ProcessInfo.processInfo.systemUptime
        guard HKHealthStore.isHealthDataAvailable() else {
            publish([
                "done": true,
                "ok": false,
                "healthDataAvailable": false,
                "elapsedMs": Int((ProcessInfo.processInfo.systemUptime - started) * 1000),
                "error": "HKHealthStore.isHealthDataAvailable() returned false",
            ])
            return
        }

        let store = HKHealthStore()
        let stepType = HKQuantityType(.stepCount)
        let sleepType = HKCategoryType(.sleepAnalysis)
        // Every type the App reads that an app may write. Exercise time is
        // HealthKit's own (no app may write it), so `activity` stays empty here.
        let shapeTypes: [HKSampleType] = [
            HKQuantityType(.activeEnergyBurned), HKQuantityType(.distanceWalkingRunning), HKObjectType.workoutType(),
            HKQuantityType(.heartRate), HKQuantityType(.restingHeartRate), HKQuantityType(.heartRateVariabilitySDNN),
        ]
        let shareTypes = Set<HKSampleType>([stepType, sleepType] + shapeTypes)
        let readTypes: Set<HKObjectType> = []

        do {
            try await store.requestAuthorization(toShare: shareTypes, read: readTypes)
        } catch {
            publish([
                "done": true,
                "ok": false,
                "stage": "authorize",
                "healthDataAvailable": true,
                "elapsedMs": Int((ProcessInfo.processInfo.systemUptime - started) * 1000),
                "error": String(reflecting: error),
            ])
            return
        }

        // A retry after a crash passes `-SeedReplaceExisting YES`: the crashed attempt may already have
        // committed its samples, so this app's own step and sleep samples are removed first and the
        // seeded day stays exactly one write (the cumulative reads would otherwise double it).
        if UserDefaults.standard.bool(forKey: "SeedReplaceExisting") {
            do {
                try await Self.deleteOwnSamples(of: [stepType, sleepType] + shapeTypes, from: store)
            } catch {
                publish([
                    "done": true,
                    "ok": false,
                    "stage": "replace",
                    "healthDataAvailable": true,
                    "elapsedMs": Int((ProcessInfo.processInfo.systemUptime - started) * 1000),
                    "error": String(reflecting: error),
                ])
                return
            }
        }

        let authElapsedMs = Int((ProcessInfo.processInfo.systemUptime - started) * 1000)
        let stepAuth = Self.authName(store.authorizationStatus(for: stepType))
        let sleepAuth = Self.authName(store.authorizationStatus(for: sleepType))

        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = .current
        let now = Date()
        let todayStart = calendar.startOfDay(for: now)
        let yesterdayStart = calendar.date(byAdding: .day, value: -1, to: todayStart)!
        let twoDaysAgoStart = calendar.date(byAdding: .day, value: -2, to: todayStart)!

        let dayFormatter = DateFormatter()
        dayFormatter.calendar = calendar
        dayFormatter.locale = Locale(identifier: "en_US_POSIX")
        dayFormatter.timeZone = calendar.timeZone
        dayFormatter.dateFormat = "yyyy-MM-dd"
        let targetDay = dayFormatter.string(from: yesterdayStart)

        let stepStart = calendar.date(bySettingHour: 10, minute: 0, second: 0, of: yesterdayStart)!
        let stepEnd = calendar.date(bySettingHour: 10, minute: 30, second: 0, of: yesterdayStart)!
        let sleepStart = calendar.date(bySettingHour: 23, minute: 0, second: 0, of: twoDaysAgoStart)!
        let sleepEnd = calendar.date(bySettingHour: 6, minute: 0, second: 0, of: yesterdayStart)!

        let stepSample = HKQuantitySample(
            type: stepType,
            quantity: HKQuantity(unit: .count(), doubleValue: Self.seededSteps),
            start: stepStart,
            end: stepEnd
        )
        let sleepSample = HKCategorySample(
            type: sleepType,
            value: HKCategoryValueSleepAnalysis.asleepCore.rawValue,
            start: sleepStart,
            end: sleepEnd
        )

        do {
            try await Self.save([stepSample, sleepSample] + Self.realPhoneShapes(todayStart: todayStart, calendar: calendar), to: store)
            let totalElapsedMs = Int((ProcessInfo.processInfo.systemUptime - started) * 1000)
            publish([
                "done": true,
                "ok": true,
                "healthDataAvailable": true,
                "day": targetDay,
                "timezone": calendar.timeZone.identifier,
                "stepsWritten": Self.seededSteps,
                "sleepMinutesWritten": Self.seededSleepMinutes,
                "stepAuth": stepAuth,
                "sleepAuth": sleepAuth,
                "authElapsedMs": authElapsedMs,
                "elapsedMs": totalElapsedMs,
            ])
        } catch {
            let totalElapsedMs = Int((ProcessInfo.processInfo.systemUptime - started) * 1000)
            publish([
                "done": true,
                "ok": false,
                "stage": "save",
                "healthDataAvailable": true,
                "day": targetDay,
                "stepAuth": stepAuth,
                "sleepAuth": sleepAuth,
                "authElapsedMs": authElapsedMs,
                "elapsedMs": totalElapsedMs,
                "error": String(reflecting: error),
            ])
        }
    }

    /// Earlier days as a real phone records them, never touching yesterday's
    /// deterministic values: fractional quantities everywhere; steps that
    /// cross midnight (HealthKit splits them into fractional day sums); two
    /// overlapping recording devices (one app can only write as itself, so
    /// they differ by `HKDevice`); an empty day; and a very large day.
    /// Day -2: overlapping devices, a run, heart data. Day -3: the start of a
    /// walk that crosses into day -2. Day -4: nothing. Day -5: very large.
    private static func realPhoneShapes(todayStart: Date, calendar: Calendar) -> [HKObject] {
        func at(_ daysAgo: Int, _ hour: Int, _ minute: Int = 0) -> Date {
            let day = calendar.date(byAdding: .day, value: -daysAgo, to: todayStart)!
            return calendar.date(byAdding: .minute, value: hour * 60 + minute, to: day)!
        }
        let watch = HKDevice(name: "Seed Watch", manufacturer: "Avibe CI", model: "Watch", hardwareVersion: nil,
                             firmwareVersion: nil, softwareVersion: nil, localIdentifier: "seed-watch", udiDeviceIdentifier: nil)
        let phone = HKDevice(name: "Seed iPhone", manufacturer: "Avibe CI", model: "iPhone", hardwareVersion: nil,
                             firmwareVersion: nil, softwareVersion: nil, localIdentifier: "seed-phone", udiDeviceIdentifier: nil)
        let bpm = HKUnit.count().unitDivided(by: .minute())
        func quantity(_ identifier: HKQuantityTypeIdentifier, _ unit: HKUnit, _ value: Double,
                      _ start: Date, _ end: Date, _ device: HKDevice = phone) -> HKQuantitySample {
            HKQuantitySample(type: HKQuantityType(identifier), quantity: HKQuantity(unit: unit, doubleValue: value),
                             start: start, end: end, device: device, metadata: nil)
        }
        func run(_ start: Date, seconds: TimeInterval, kcal: Double, meters: Double) -> HKWorkout {
            HKWorkout(activityType: .running, start: start, end: start.addingTimeInterval(seconds), duration: seconds,
                      totalEnergyBurned: HKQuantity(unit: .kilocalorie(), doubleValue: kcal),
                      totalDistance: HKQuantity(unit: .meter(), doubleValue: meters), metadata: nil)
        }
        var samples: [HKObject] = [
            // A walk from 23:40 on day -3 to 00:20 on day -2.
            quantity(.stepCount, .count(), 1234.5, at(3, 23, 40), at(2, 0, 20)),
            // The same morning recorded by two devices, overlapping.
            quantity(.stepCount, .count(), 2000.5, at(2, 8), at(2, 9), watch),
            quantity(.stepCount, .count(), 1500.25, at(2, 8, 30), at(2, 9, 30)),
            quantity(.activeEnergyBurned, .kilocalorie(), 312.75, at(2, 7), at(2, 7, 42), watch),
            run(at(2, 7), seconds: 2550, kcal: 402.5, meters: 6012.4),
            quantity(.heartRate, bpm, 61.5, at(2, 6), at(2, 6), watch),
            quantity(.heartRate, bpm, 72.25, at(2, 12), at(2, 12)),
            quantity(.heartRate, bpm, 148.75, at(2, 7, 20), at(2, 7, 20), watch),
            quantity(.restingHeartRate, bpm, 58.5, at(2, 9), at(2, 9), watch),
            quantity(.heartRateVariabilitySDNN, .secondUnit(with: .milli), 41.375, at(2, 3), at(2, 3), watch),
            quantity(.heartRateVariabilitySDNN, .secondUnit(with: .milli), 38.5, at(2, 4), at(2, 4), watch),
            HKCategorySample(type: HKCategoryType(.sleepAnalysis), value: HKCategoryValueSleepAnalysis.asleepDeep.rawValue,
                             start: at(3, 23, 30), end: at(2, 6, 15), device: watch, metadata: nil),
            // Day -5: a very large day; its night is long and staged.
            HKCategorySample(type: HKCategoryType(.sleepAnalysis), value: HKCategoryValueSleepAnalysis.asleepCore.rawValue,
                             start: at(6, 20), end: at(5, 4, 30), device: watch, metadata: nil),
            HKCategorySample(type: HKCategoryType(.sleepAnalysis), value: HKCategoryValueSleepAnalysis.awake.rawValue,
                             start: at(5, 4, 30), end: at(5, 4, 45), device: watch, metadata: nil),
            HKCategorySample(type: HKCategoryType(.sleepAnalysis), value: HKCategoryValueSleepAnalysis.asleepREM.rawValue,
                             start: at(5, 4, 45), end: at(5, 9, 5), device: watch, metadata: nil),
            quantity(.restingHeartRate, bpm, 49.5, at(5, 8), at(5, 8), watch),
            quantity(.activeEnergyBurned, .kilocalorie(), 2875.125, at(5, 5), at(5, 21), watch),
        ]
        // 98765.5 steps in 16 hourly samples; heart rate every 5 minutes; 12 workouts.
        for hour in 5..<21 {
            samples.append(quantity(.stepCount, .count(), 98765.5 / 16, at(5, hour), at(5, hour + 1), watch))
        }
        for slot in 0..<288 {
            let time = at(5, 0, slot * 5)
            samples.append(quantity(.heartRate, bpm, 52.5 + Double(slot % 97) * 0.75, time, time, watch))
        }
        for index in 0..<12 {
            samples.append(run(at(5, 6, index * 75), seconds: 3_330.5, kcal: 380.25, meters: 8_402.7))
        }
        return samples
    }

    private static func deleteOwnSamples(of types: [HKSampleType], from store: HKHealthStore) async throws {
        for type in types {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                store.deleteObjects(of: type, predicate: HKQuery.predicateForObjects(from: HKSource.default())) { _, _, error in
                    if let error {
                        continuation.resume(throwing: error)
                    } else {
                        continuation.resume(returning: ())
                    }
                }
            }
        }
    }

    private static func save(_ objects: [HKObject], to store: HKHealthStore) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            store.save(objects) { success, error in
                if let error {
                    continuation.resume(throwing: error)
                } else if success {
                    continuation.resume(returning: ())
                } else {
                    continuation.resume(throwing: NSError(
                        domain: "bot.avibe.ios.health-seed-helper",
                        code: 1,
                        userInfo: [NSLocalizedDescriptionKey: "HKHealthStore.save returned false without an error"]
                    ))
                }
            }
        }
    }

    private static func authName(_ status: HKAuthorizationStatus) -> String {
        switch status {
        case .notDetermined: return "notDetermined"
        case .sharingDenied: return "sharingDenied"
        case .sharingAuthorized: return "sharingAuthorized"
        @unknown default: return "unknown(\(status.rawValue))"
        }
    }

    private func publish(_ payload: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
              let json = String(data: data, encoding: .utf8) else { return }
        statusNode.accessibilityValue = json
        summaryLabel.text = json
        NSLog("[health-seed-helper] %@", json)
    }
}
