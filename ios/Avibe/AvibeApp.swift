import SwiftUI
import UIKit
import UserNotifications

extension Notification.Name {
    static let avibePushDidRegister = Notification.Name(
        "avibe.push.didRegister"
    )
    static let avibePushDidFailToRegister = Notification.Name(
        "avibe.push.didFailToRegister"
    )
    static let avibePushNotificationTapped = Notification.Name(
        "avibe.push.notificationTapped"
    )
}

/// What the App starts at launch.
///
/// Under XCTest the App is the unit tests' host. Its tests build their own
/// models, each with stand-ins; a live model here would share their main
/// thread while it reads avibe.bot, the keychain and the notification center
/// for real (on CI it once held that thread for 120 s and every fixture's
/// WebView waited). So the host starts none of it: no live model, no Health
/// sync, no App Lock.
struct LaunchServices: Equatable {
    /// The model reads avibe.bot, opens the selected instance and starts
    /// the direct path; otherwise it only exists.
    var liveModel: Bool
    var healthSync: Bool
    var appLock: Bool

    static func forProcess(runningTests: Bool) -> LaunchServices {
        LaunchServices(liveModel: !runningTests, healthSync: !runningTests, appLock: !runningTests)
    }

    /// This process's.
    static let current = forProcess(runningTests: AvibeAppDelegate.isRunningTests || showsOnlyAFixtureCard)

    /// A DEBUG launch that only shows a fixture Turn card starts nothing else
    /// (`TurnActivityFixtureLaunch`).
    private static var showsOnlyAFixtureCard: Bool {
        #if DEBUG
        TurnActivityFixtureLaunch.anyRequested
        #else
        false
        #endif
    }
}

final class AvibeAppDelegate: NSObject, UIApplicationDelegate,
    UNUserNotificationCenterDelegate
{
    static var isRunningTests: Bool {
        ProcessInfo.processInfo.environment["XCTestConfigurationFilePath"] != nil
            || ProcessInfo.processInfo.environment["XCTestBundlePath"] != nil
            || NSClassFromString("XCTestCase") != nil
    }
    @MainActor static let healthSync = HealthSyncCoordinator()

    func application(_ application: UIApplication, handleEventsForBackgroundURLSession identifier: String,
                     completionHandler: @escaping () -> Void) {
        guard identifier == HealthBackgroundUploader.identifier,
              let uploader = Self.healthSync.backgroundUploader else { completionHandler(); return }
        uploader.systemCompletion = completionHandler
        uploader.reconnect()
        Task { @MainActor in await Self.healthSync.resume(foreground: Self.applicationIsForeground) }
    }

    /// Read when a launch or background-session resume actually runs, as
    /// AppModel.bootstrap does; a constant would overwrite a foreground state
    /// that an earlier resume already applied.
    @MainActor private static var applicationIsForeground: Bool {
        UIApplication.shared.applicationState != .background
    }

    /// The tag the instance gives the test notification sent from Settings
    /// (`/api/web-push/test`); the notification service extension carries a
    /// push's tag into `threadIdentifier`.
    static let testNotificationThread = "web-push-test"

    /// What a notification that arrives while the App is in front shows.
    ///
    /// Only the test notification is shown, as a banner, in the list, and
    /// with its sound: the user sent it from Settings to see one, and could
    /// not otherwise. Every other notification stays silent in front, as iOS
    /// does by default: the Inbox and the badge in the App already show it,
    /// and a banner would cover the conversation being read. A notification
    /// the extension could not decrypt has no tag, so it stays silent too.
    ///
    /// The badge is never set from here. In front, the Web UI sets it from the
    /// live Inbox total through `badge.set` whenever its unread map changes; a
    /// push's count was computed when it was sent, so applying it could put
    /// an older number back (a message read in the App before its push
    /// lands), to stay until the Inbox next changes.
    static func foregroundPresentationOptions(
        for content: UNNotificationContent
    ) -> UNNotificationPresentationOptions {
        switch content.threadIdentifier {
        case testNotificationThread: [.banner, .list, .sound]
        // A failed voice start, posted while Avibe came forward to say why:
        // keep it in Notification Center so its line can be sent back.
        case VoiceCaptureFailureNotification.thread: [.list]
        default: []
        }
    }

    func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [
            UIApplication.LaunchOptionsKey: Any
        ]? = nil
    ) -> Bool {
        UNUserNotificationCenter.current().delegate = self
        // The start of a cold start's measured times (`ColdStartTimings`).
        MainActor.assumeIsolated { ColdStartTimings.shared.launched() }
        // Before any scene draws: a locked App opens behind its lock (docs/plans/app-lock.md).
        if LaunchServices.current.appLock {
            MainActor.assumeIsolated { AppLockController.shared.start() }
        }
        VoiceCaptureLaunch.markLaunched()
        MainActor.assumeIsolated { ShakeToUndo.shared.start() }
        #if DEBUG
        Task { @MainActor in
            await TurnActivityFixtureLaunch.run()
            await TurnActivityFixtureLaunch.runVoice()
        }
        let fixtureCard = TurnActivityFixtureLaunch.anyRequested
        #else
        let fixtureCard = false
        #endif
        // A Live Activity left by a process that is gone (killed while a
        // take ran) would otherwise show a timer no one can stop.
        Task { @MainActor in
            ShowShareCoordinator.shared.cleanAtLaunch()
            // A fixture voice card is not a leftover (DEBUG only).
            if !fixtureCard { await VoiceCaptureController.shared.endLeftoversAtLaunch() }
            await VoiceCaptureController.shared.restoreOutbox()
            if LaunchServices.current.healthSync { await Self.healthSync.resume(foreground: Self.applicationIsForeground) }
        }
        return true
    }

    func application(
        _ application: UIApplication,
        didRegisterForRemoteNotificationsWithDeviceToken deviceToken: Data
    ) {
        NotificationCenter.default.post(
            name: .avibePushDidRegister,
            object: nil,
            userInfo: ["deviceToken": deviceToken]
        )
    }

    func application(
        _ application: UIApplication,
        didFailToRegisterForRemoteNotificationsWithError error: Error
    ) {
        NotificationCenter.default.post(
            name: .avibePushDidFailToRegister,
            object: nil
        )
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (
            UNNotificationPresentationOptions
        ) -> Void
    ) {
        let content = notification.request.content
        // A device request (#4510): tried for an exact claim first, so its
        // decision comes up without a tap; a banner only if it did not.
        if DeviceChannelRelease.shipsV1,
           DeviceRequestNotice.parse(userInfo: content.userInfo) != nil
        {
            Task { @MainActor in
                let options = await DeviceRequestForeground.shared.options(for: content, enabled: true)
                completionHandler(options ?? Self.foregroundPresentationOptions(for: content))
            }
            return
        }
        completionHandler(Self.foregroundPresentationOptions(for: content))
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        // A voice-capture notice only opens Avibe; it is not an instance push.
        guard response.notification.request.content.threadIdentifier
            != VoiceCaptureFailureNotification.thread
        else {
            completionHandler()
            return
        }
        NotificationCenter.default.post(
            name: .avibePushNotificationTapped,
            object: nil,
            userInfo: ["payload": response.notification.request.content.userInfo]
        )
        completionHandler()
    }
}

@main
struct AvibeApp: App {
    @UIApplicationDelegateAdaptor(AvibeAppDelegate.self)
    private var appDelegate
    @StateObject private var appModel: AppModel
    /// The source is retained for the lifetime of the App because the
    /// transport's fetch closure intentionally captures it weakly.
    private let directRendezvousSource: DirectRendezvousWebViewSource

    init() {
        let source = DirectRendezvousWebViewSource(
            keptKeys: LaunchServices.current.liveModel ? DirectHomeKeys.shared : nil
        )
        let services = LaunchServices.current
        let model: AppModel
        if services.liveModel {
            var memory = DirectIrohMemory.kept(in: .shared, confirmer: DirectHomeConfirmer())
            memory.notHome = { [weak source] selection in
                source?.appModel?.reloadPageAfterFormerEndpoint(for: selection)
            }
            memory.publicSignIn = { [weak source] selection, tag in
                source?.appModel?.publicNameNamedSignIn(tag, for: selection)
            }
            memory.signInAsked = { [weak source] selection in
                source?.appModel?.publicNameAskedSignIn(for: selection)
            }
            memory.clean = { [weak source] selection in
                source?.appModel?.pageStoresAreClean(for: selection) ?? false
            }
            let transport = DirectIrohTransport(
                engine: DirectIrohBinding(),
                fetchRendezvous: source.fetch,
                keptKey: { selection in
                    DirectHomeKeys.shared.key(
                        for: DirectHomeBinding(accountID: selection.accountID, instanceID: selection.instanceID)
                    )
                },
                memory: memory
            )
            model = AppModel(
                directTransport: transport,
                directHomeKeys: .shared,
                healthSync: services.healthSync ? AvibeAppDelegate.healthSync : nil
            )
        } else {
            // The test host: a model that starts nothing (`LaunchServices`).
            model = AppModel(startsAtLaunch: false)
        }
        source.appModel = model
        directRendezvousSource = source
        _appModel = StateObject(wrappedValue: model)
    }

    var body: some Scene {
        WindowGroup {
            RootView()
                .modifier(
                    HealthConsentHost(
                        health: AvibeAppDelegate.healthSync,
                        pageColorScheme: {
                            appModel.effectivePageColorScheme(forInstanceID: $0)
                        }
                    )
                )
                .environmentObject(appModel)
                .onOpenURL { url in
                    // The hidden diagnostics switch (VoiceCaptureEndSwitch).
                    VoiceCaptureEndSwitch.handle(url)
                    // And the hold's "start at recognition" variant (NativeHoldQuietSwitch).
                    NativeHoldQuietSwitch.handle(url)
                    appModel.openLiveActivity(url)
                }
                .task {
                    // App Shortcuts (AppShortcuts.swift) reach the model here.
                    let appModel = appModel
                    InstancePathRequests.shared.attach { [weak appModel] path in
                        appModel?.openSelectedInstance(path: path)
                    }
                }
        }
    }
}
