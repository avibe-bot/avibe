import AVFAudio
import CryptoKit
import Foundation
import UIKit
import WebKit

typealias LiveActivityAction = @MainActor (NativeBridgeRequest, WebOrigin) async throws -> [String: Any]

typealias HealthConnectAction = @MainActor (String, String, WebOrigin, HealthConnectionOptions) async -> String

/// Why the primary WebView started a full load of the instance's page.
/// Closed set; one load, one reason. Declared here so `AvibeSheetFixture`
/// (which compiles `NativeBridge.swift` without `DirectPathUse.swift`) resolves
/// the bridge types; `DirectPathUse` typealiases them.
enum DirectPageLoadReason: String, CaseIterable, Sendable {
    case first
    case processEnded = "process_ended"
    case cutWhileLoading = "cut_while_loading"
    case staleReplacement = "stale_replacement"
    case `return` = "return"
    case user
    case other
}

/// Why the page told the App it was about to reload or redirect itself.
enum DirectPageReloadReason: String, CaseIterable, Sendable {
    case upgradeReload = "upgrade_reload"
    case loginRedirect = "login_redirect"
    case errorReload = "error_reload"
}

/// Why the page's live `/api/events` stream completed a reconnect cycle.
enum DirectStreamReconnectReason: String, CaseIterable, Sendable {
    case linkEnded = "link_ended"
    case error
    case liveness
    case other
}

/// Pure-observation bridge callbacks for page-initiated reloads and live stream
/// reconnects (`pageDiagnostics` v1). Counts only; no URLs, hosts or ids.
struct DirectPageDiagnosticsProvider {
    let pageReloadReason: @MainActor (WebOrigin, DirectPageReloadReason) -> Void
    let streamReconnect: @MainActor (WebOrigin, DirectStreamReconnectReason) -> Void
}

struct NativeBridgePolicy {
    let instanceOrigin: WebOrigin

    func allows(isMainFrame: Bool, origin: WebOrigin?) -> Bool {
        isMainFrame && origin == instanceOrigin
    }
}

struct NativeShellMetadata: Equatable {
    static let contract = 1
    static let platform = "ios"
    /// Every shell's capabilities. `direct` is added only when the App has a
    /// direct transport registered (`withDirect(_:)`).
    static let capabilities = [
        "accountPresentation": 2,
        "app": 1,
        "showHomeScreen": 1,
        "appLock": 1,
        "attachmentProgress": 1,
        "badge": 1,
        "c1.share_draft": 1,
        "device": 1,
        "haptics": 1,
        "health": 2,
        // A page of an Avibe under `avibe.bot` may ask for a passkey whose
        // relying party is its own host: the App is associated with
        // `*.avibe.bot` (`Avibe.entitlements`).
        "homePasskey": 1,
        "instancePresentation": 1,
        "keyboardResizesViewport": 1,
        "lockScreenProgress": 2,
        "network": 1,
        "notifications": 1,
        "push": 1,
        "systemSchedule": 1,
        "turnObservation": 1,
        "viewport": 1,
        "voice": 1,
        // 1: adds `voice.requestPermission` so the page can ask for iOS
        // microphone permission natively (including under Lockdown Mode).
        "voicePermissionRequest": 1,
        // 2: adds `voice.captureKeepAwake` to keep the screen awake while a
        // locked take runs.
        "voiceCapture": 2,
        // The App recognises a hold on the page's surfaces itself
        // (`voice.holdSurfaces`, `voice.holdAdopt`, `voice.holdReject`).
        // 2: a tap is never taken for a hold, however late the App learns
        // that the finger lifted. The page names surfaces only from 2 on;
        // the one build that announced 1 (TestFlight 50.1) could give a tap
        // on the composer the hold's cue.
        // 4: the vibration and `{phase: "live"}` wait for the first real
        // captured audio at or after recognition, never earlier.
        "voiceHold": 4,
    ]

    let shellVersion: String
    let userAgentVersion: String
    /// Whether this shell offers `direct` (docs/plans/ios-app.md section 4).
    let direct: Bool
    /// Whether it also answers `direct.handover`: `direct` version 2.
    let directHandover: Bool
    /// Whether `direct.status` takes the page's word that it holds its
    /// writes, and says when the yes is owed: `direct` version 4.
    let directReadAhead: Bool
    /// Whether it answers `direct.preference` and `direct.setPreference`:
    /// the `directPreference` capability.
    let directPreference: Bool
    /// Whether that choice includes 「仅直连和中继」 (`direct`):
    /// `directPreference` version 2.
    let directOnly: Bool
    /// Whether it answers `direct.measure()`: the `directMeasure` capability.
    let directMeasure: Bool
    /// Whether it answers `page.reloadReason` and `page.streamReconnect`: the
    /// `pageDiagnostics` capability.
    let pageDiagnostics: Bool
    /// Whether it answers `device.linkChallenge` and `device.linkRedeem`: the
    /// `deviceLink` capability (#4510).
    var deviceLink = DeviceChannelRelease.shipsV1

    init(
        shellVersion: String,
        userAgentVersion: String,
        direct: Bool = false,
        directHandover: Bool = false,
        directPreference: Bool = false,
        directOnly: Bool = false,
        directMeasure: Bool = false,
        pageDiagnostics: Bool = false,
        directReadAhead: Bool = false
    ) {
        self.shellVersion = shellVersion
        self.userAgentVersion = userAgentVersion
        self.direct = direct
        self.directHandover = direct && directHandover
        self.directReadAhead = direct && directHandover && directReadAhead
        self.directPreference = direct && directPreference
        self.directOnly = direct && directPreference && directOnly
        self.directMeasure = direct && directMeasure
        self.pageDiagnostics = pageDiagnostics
    }

    func withDirect(
        _ direct: Bool,
        handover: Bool = false,
        preference: Bool = false,
        directOnly: Bool = false,
        measure: Bool = false,
        pageDiagnostics: Bool = false,
        readAhead: Bool = false
    ) -> NativeShellMetadata {
        NativeShellMetadata(
            shellVersion: shellVersion,
            userAgentVersion: userAgentVersion,
            direct: direct,
            directHandover: handover,
            directPreference: preference,
            directOnly: directOnly,
            directMeasure: measure,
            pageDiagnostics: pageDiagnostics,
            directReadAhead: readAhead
        )
    }

    var capabilities: [String: Int] {
        var capabilities = Self.capabilities
        if direct {
            // Version 2 added `direct.handover`; version 3 reports the
            // kind of path (`path`) in the status and its events; version 4
            // takes the page's word that it holds its writes
            // (`direct.status({ writes: "held" })`) and says `yes: "owed"`.
            capabilities["direct"] = directHandover ? (directReadAhead ? 4 : 3) : 1
        }
        if directPreference {
            // This device's path choice for the instance: automatic, or the
            // Cloudflare tunnel only; version 2 adds 「仅直连和中继」 and
            // `reverted.from` and `pendingRelaunch` in its answers.
            capabilities["directPreference"] = directOnly ? 2 : 1
        }
        if directMeasure {
            // `direct.measure()`: both paths measured on demand.
            capabilities["directMeasure"] = 1
        }
        if pageDiagnostics {
            // `page.reloadReason` and `page.streamReconnect`: pure observation
            // counts added to the per-minute path-use report.
            capabilities["pageDiagnostics"] = 1
        }
        if deviceLink {
            // `device.linkChallenge` and `device.linkRedeem` (#4510).
            capabilities["deviceLink"] = 1
            // `device.openRequest` opens the native confirmation sheet for a pending schedule request.
            capabilities["deviceOpenRequest"] = 1
            // This App asks the page for Health's signed approval:
            // `window.avibeDevice.healthApproval({id, metrics, display_id})`
            // (#4510 D7, part b). The page exposes it only when this is set.
            capabilities["deviceHealthApproval"] = 1
        }
        return capabilities
    }

    init(bundle: Bundle = .main) {
        let version = bundle.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String
            ?? "0"
        let build = bundle.object(forInfoDictionaryKey: "CFBundleVersion") as? String
            ?? "0"
        self.init(
            shellVersion: "\(version) (\(build))",
            userAgentVersion: version
        )
    }

    var userAgentSuffix: String {
        "AvibeiOS/\(userAgentVersion)"
    }

    var jsonObject: [String: Any] {
        [
            "contract": Self.contract,
            "platform": Self.platform,
            "shellVersion": shellVersion,
            "capabilities": capabilities,
        ]
    }
}

/// What `device.describe` answers: who this iPhone is, for the instance's
/// device list (the page sends it to `POST /api/devices/self`). Display and
/// grouping only; it never authorizes anything. It goes nowhere but the
/// instance the page belongs to.
enum NativeDeviceDescription {
    /// The instance's id for this App installation: derived from the push
    /// installation's secret and the instance id, so two instances can't link
    /// the same iPhone and the push relay's own name for it never leaves the
    /// App. It is new after a reinstall, as the push installation is.
    static func installationID(secret: Data, instanceID: String) -> String? {
        guard !secret.isEmpty, !instanceID.isEmpty else { return nil }
        let code = HMAC<SHA256>.authenticationCode(
            for: Data(("avibe-device:v1:" + instanceID).utf8),
            using: SymmetricKey(data: secret)
        )
        return code.prefix(16).map { String(format: "%02x", $0) }.joined()
    }

    /// `aliases` name identifiers this instance already has for the same
    /// iPhone: Health's installation id (only from the instance Health is
    /// paired with) and the alarm and reminder device id.
    static func body(
        displayName: String,
        installationID: String?,
        healthInstallationID: String?,
        scheduleDeviceID: String?,
        appVersion: String,
        systemVersion: String
    ) -> [String: Any] {
        var aliases: [[String: String]] = []
        if let id = healthInstallationID?.trimmingCharacters(in: .whitespacesAndNewlines), !id.isEmpty {
            aliases.append(["source": "health", "id": id])
        }
        if let id = scheduleDeviceID?.trimmingCharacters(in: .whitespacesAndNewlines), !id.isEmpty {
            aliases.append(["source": "schedule", "id": id])
        }
        var body: [String: Any] = [
            "kind": "iphone_app",
            "display_name": displayName,
            "aliases": aliases,
            "app_version": appVersion,
            "system_version": systemVersion,
        ]
        if let installationID { body["installation_id"] = installationID }
        return body
    }

    /// This iPhone's hardware model identifier (`iPhone17,1`); the
    /// simulator reports the one it simulates.
    static var hardwareIdentifier: String {
        if let simulated = ProcessInfo.processInfo.environment["SIMULATOR_MODEL_IDENTIFIER"] {
            return simulated
        }
        var system = utsname()
        uname(&system)
        return withUnsafeBytes(of: &system.machine) { raw in
            String(decoding: raw.prefix { $0 != 0 }, as: UTF8.self)
        }
    }

    /// The model's name ("iPhone 16 Pro"). The name the user gave the
    /// iPhone needs an entitlement the App doesn't have; an identifier this
    /// table doesn't know yet (a newer iPhone) is plainly "iPhone".
    static func modelName(identifier: String) -> String {
        models[identifier] ?? "iPhone"
    }

    private static let models: [String: String] = [
        "iPhone11,2": "iPhone XS", "iPhone11,4": "iPhone XS Max", "iPhone11,6": "iPhone XS Max",
        "iPhone11,8": "iPhone XR",
        "iPhone12,1": "iPhone 11", "iPhone12,3": "iPhone 11 Pro", "iPhone12,5": "iPhone 11 Pro Max",
        "iPhone12,8": "iPhone SE (2nd generation)",
        "iPhone13,1": "iPhone 12 mini", "iPhone13,2": "iPhone 12", "iPhone13,3": "iPhone 12 Pro",
        "iPhone13,4": "iPhone 12 Pro Max",
        "iPhone14,4": "iPhone 13 mini", "iPhone14,5": "iPhone 13", "iPhone14,2": "iPhone 13 Pro",
        "iPhone14,3": "iPhone 13 Pro Max", "iPhone14,6": "iPhone SE (3rd generation)",
        "iPhone14,7": "iPhone 14", "iPhone14,8": "iPhone 14 Plus",
        "iPhone15,2": "iPhone 14 Pro", "iPhone15,3": "iPhone 14 Pro Max",
        "iPhone15,4": "iPhone 15", "iPhone15,5": "iPhone 15 Plus",
        "iPhone16,1": "iPhone 15 Pro", "iPhone16,2": "iPhone 15 Pro Max",
        "iPhone17,1": "iPhone 16 Pro", "iPhone17,2": "iPhone 16 Pro Max",
        "iPhone17,3": "iPhone 16", "iPhone17,4": "iPhone 16 Plus", "iPhone17,5": "iPhone 16e",
        "iPhone18,1": "iPhone 17 Pro", "iPhone18,2": "iPhone 17 Pro Max", "iPhone18,3": "iPhone 17",
        "iPhone18,4": "iPhone Air", "iPhone18,5": "iPhone 17e",
        "iPhone19,2": "iPhone 18 Pro", "iPhone19,3": "iPhone 18 Pro Max", "iPhone19,7": "iPhone 18 Pro Max",
        "iPhone19,4": "iPhone Duo",
    ]
}

/// The color scheme of what the primary instance document draws under the
/// status bar, as the shell's bridge script reads it.
enum PageColorScheme: String, Equatable {
    case light
    case dark
}

/// Single registration source for runtime bridge methods; contract invariants are guarded by `MobileOnboardingTests.testRuntimeBridgeKeepsCapabilityMethodsAndInternalHistorySignalClosed`.
enum NativeBridgeMethod: String, CaseIterable {
    case appearanceColorSchemeChanged = "appearance.colorSchemeChanged"
    case appInfo = "app.info"
    case appLockStatus = "appLock.status"
    case appLockSetPolicy = "appLock.setPolicy"
    case appOpenExternal = "app.openExternal"
    case appOpenShowInSafari = "app.openShowInSafari"
    case appSetAccountActionAvailable = "app.setAccountActionAvailable"
    case appShowAccount = "app.showAccount"
    case appShowInstances = "app.showInstances"
    case badgeSet = "badge.set"
    case deviceDescribe = "device.describe"
    case deviceLinkChallenge = "device.linkChallenge"
    case deviceLinkRedeem = "device.linkRedeem"
    case deviceOpenRequest = "device.openRequest"
    case directStatus = "direct.status"
    case directHandover = "direct.handover"
    case directPreference = "direct.preference"
    case directSetPreference = "direct.setPreference"
    case directMeasure = "direct.measure"
    case liveActivitySetting = "liveActivity.setting"
    case liveActivitySetSetting = "liveActivity.setSetting"
    case liveActivityObserve = "liveActivity.observe"
    case liveActivityStatus = "liveActivity.status"
    case liveActivityStart = "liveActivity.start"
    case liveActivityStop = "liveActivity.stop"
    case liveActivityOpenSettings = "liveActivity.openSettings"
    case healthConnect = "health.connect"
    case hapticsImpact = "haptics.impact"
    case hapticsNotify = "haptics.notify"
    case hapticsSelection = "haptics.selection"
    case navigationHistoryChanged = "navigation.historyChanged"
    case networkStatus = "network.status"
    case notificationsReconcile = "notifications.reconcile"
    case pageReloadReason = "page.reloadReason"
    case pageStreamReconnect = "page.streamReconnect"
    case pushStatus = "push.status"
    case pushSubscribe = "push.subscribe"
    case pushUnsubscribe = "push.unsubscribe"
    case pushOpenedAck = "push.openedAck"
    case systemScheduleCapabilities = "systemSchedule.capabilities"
    case systemScheduleRequest = "systemSchedule.request"
    case systemScheduleCancel = "systemSchedule.cancel"
    case viewportSetOuterScrollLocked = "viewport.setOuterScrollLocked"
    case voicePermission = "voice.permission"
    case voiceRequestPermission = "voice.requestPermission"
    case voiceCapturePrepare = "voice.capturePrepare"
    case voiceCaptureStart = "voice.captureStart"
    case voiceCaptureStop = "voice.captureStop"
    case voiceCaptureKeepAwake = "voice.captureKeepAwake"
    case voiceHoldSurfaces = "voice.holdSurfaces"
    case voiceHoldAdopt = "voice.holdAdopt"
    case voiceHoldReject = "voice.holdReject"
    case shareCapabilities = "share.capabilities"
    case sharePresent = "share.present"
}

/// The parameterized Account root belongs to instancePresentation v1;
/// an empty object keeps the legacy instances-first Account entry.
enum NativeAccountPresentation: Equatable {
    case instances
    case account

    static func parse(
        _ params: [String: Any], instancePresentation: Int?
    ) -> NativeAccountPresentation? {
        if params.isEmpty { return .instances }
        guard (instancePresentation ?? 0) >= 1,
              params.count == 1, params["start"] as? String == "account" else {
            return nil
        }
        return .account
    }
}

struct NativeBridgeRequest {
    let method: NativeBridgeMethod
    let params: [String: Any]

    static func parse(_ body: Any) -> Result<NativeBridgeRequest, NativeBridgeError> {
        guard
            let object = body as? [String: Any],
            let methodName = object["method"] as? String,
            !methodName.isEmpty
        else {
            return .failure(.invalidRequest)
        }
        guard let method = NativeBridgeMethod(rawValue: methodName) else {
            return .failure(.unsupported)
        }

        let rawParams = object["params"]
        guard
            rawParams == nil
                || rawParams is NSNull
                || rawParams is [String: Any]
        else {
            return .failure(.invalidRequest)
        }
        return .success(
            NativeBridgeRequest(
                method: method,
                params: rawParams as? [String: Any] ?? [:]
            )
        )
    }
}

enum NativeExternalURL {
    static func parse(_ rawValue: String) -> URL? {
        let value = rawValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard
            !value.isEmpty,
            let components = URLComponents(string: value),
            let scheme = components.scheme?.lowercased()
        else {
            return nil
        }

        switch scheme {
        case "http", "https":
            guard components.host?.isEmpty == false else {
                return nil
            }
        case "mailto", "tel":
            guard !components.path.isEmpty else {
                return nil
            }
        default:
            return nil
        }
        return components.url
    }
}

enum NativeBridgeError: Error, Equatable {
    case forbidden
    case invalidArgument(String)
    case invalidRequest
    case unsupported
    case failed(String)
    /// The same call is already running.
    case busy

    var code: String {
        switch self {
        case .busy:
            return "busy"
        case .forbidden:
            return "forbidden"
        case .invalidArgument:
            return "invalid_argument"
        case .invalidRequest:
            return "invalid_request"
        case .unsupported:
            return "unsupported"
        case .failed:
            return "failed"
        }
    }

    var message: String {
        switch self {
        case .forbidden:
            return "The native bridge is available only to the configured instance main frame."
        case .invalidArgument(let message):
            return message
        case .invalidRequest:
            return "The native bridge request is malformed."
        case .unsupported:
            return "The native bridge method is not supported by this shell."
        case .failed(let message):
            return message
        case .busy:
            return "The same call is already running."
        }
    }

    var jsonObject: [String: Any] {
        [
            "code": code,
            "message": message,
        ]
    }
}

enum NativeBridgeConfiguration {
    static let messageHandlerName = "avibeNative"

    static func make(
        instanceOrigin: WebOrigin,
        metadata: NativeShellMetadata = NativeShellMetadata(),
        websiteDataStore: WKWebsiteDataStore = .default(),
        setOuterScrollLocked: @escaping (WKWebView, Bool) -> Bool,
        setAccountActionAvailable: @escaping (WKWebView, Bool) -> Bool = { _, _ in false },
        historyDidChange: @escaping (WKWebView) -> Bool = { _ in false },
        colorSchemeDidChange: @escaping (WKWebView, PageColorScheme?) -> Bool = { _, _ in false },
        showAccount: @escaping () -> Void = {},
        showAccountRoot: @escaping () -> Void = {},
        showInstances: @escaping () -> Void = {},
        instanceName: @escaping () -> String? = { nil },
        instanceID: @escaping () -> String? = { nil },
        deviceID: @escaping () -> String? = { nil },
        deviceDescription: @escaping () -> [String: Any]? = { nil },
        healthBindingTicket: @escaping @MainActor () async -> String? = { nil },
        directStatus: DirectStatusProvider? = nil,
        networkStatus: NetworkStatusProvider? = nil,
        directHandover: DirectHandoverProvider? = nil,
        directPreference: DirectPreferenceProvider? = nil,
        directPageDiagnostics: DirectPageDiagnosticsProvider? = nil,
        liveActivity: @escaping LiveActivityAction = { _, _ in throw NativeBridgeError.unsupported },
        healthConnect: @escaping HealthConnectAction = { _, _, _, _ in "failed" },
        openShowInSafari: @escaping (WKWebView, URL) -> Bool = { _, _ in false },
        showShare: ShowShareCoordinator? = nil,
        appLock: AppLockBridging? = nil,
        voiceCapture: NativeHoldCapture? = nil,
        voicePermission: NativeVoicePermissionRequester? = nil,
        pushStatus: @escaping @MainActor (
            String?,
            WebOrigin
        ) async throws -> [String: Any] = { _, _ in
            ["state": "unavailable"]
        },
        pushSubscribe: @escaping @MainActor (
            String,
            Bool,
            WebOrigin
        ) async throws -> [String: Any] = { _, _, _ in
            throw NativePushError.unavailable
        },
        pushUnsubscribe: @escaping @MainActor (
            WebOrigin
        ) async throws -> [String: Any] = { _ in
            throw NativePushError.unavailable
        },
        pushOpenedAck: @escaping @MainActor (
            String,
            WebOrigin
        ) -> Bool = { _, _ in
            false
        },
        setBadgeCount: @escaping @MainActor (
            Int,
            WebOrigin
        ) -> Bool = { _, _ in
            false
        },
        reconcileNotifications: @escaping @MainActor (
            NotificationReconcile,
            WebOrigin
        ) -> Bool = { _, _ in
            false
        },
        systemScheduleAdmission: @escaping @MainActor (WKWebView, WebOrigin) -> SystemScheduleAdmission? = { _, _ in nil },
        systemScheduleCapabilities: @escaping @MainActor (
            WKWebView,
            WebOrigin
        ) -> [String: Any]? = { _, _ in
            nil
        },
        systemScheduleRequest: @escaping @MainActor (
            WKWebView,
            SystemScheduleRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]? = { _, _, _ in
            nil
        },
        systemScheduleCancel: @escaping @MainActor (
            WKWebView,
            SystemScheduleCancelRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]? = { _, _, _ in
            nil
        },
        deviceLinkAdmission: @escaping @MainActor (WKWebView, WebOrigin) -> DeviceLinkAdmission? = { _, _ in nil },
        deviceLinkEnabled: Bool = DeviceChannelRelease.shipsV1,
        onSelectionFollow: (@MainActor (WKWebView, Int, SelectionEndGuard.FollowMode) -> Void)? = nil,
        onComposerBottomInset: (@MainActor (WKWebView, ComposerBottomInset.Update) -> Void)? = nil
    ) -> WKWebViewConfiguration {
        // `direct` exists only with a provider: a shell with no direct
        // transport neither advertises it nor answers `direct.status`.
        var metadata = metadata.withDirect(
            directStatus != nil,
            handover: directHandover != nil,
            preference: directPreference != nil,
            directOnly: directPreference?.acceptsDirectOnly == true,
            measure: directPreference?.measure != nil,
            pageDiagnostics: directPageDiagnostics != nil,
            readAhead: directPreference?.writesHeld != nil
        )
        metadata.deviceLink = deviceLinkEnabled
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = websiteDataStore
        #if DEBUG
        DebugLockdownMode.apply(to: configuration)
        #endif
        let controller = WKUserContentController()
        let handler = NativeBridgeHandler(
            policy: NativeBridgePolicy(instanceOrigin: instanceOrigin),
            metadata: metadata,
            setOuterScrollLocked: setOuterScrollLocked,
            setAccountActionAvailable: setAccountActionAvailable,
            historyDidChange: historyDidChange,
            colorSchemeDidChange: colorSchemeDidChange,
            showAccount: showAccount,
            showAccountRoot: showAccountRoot,
            showInstances: showInstances,
            instanceName: instanceName,
            instanceID: instanceID,
            deviceID: deviceID,
            deviceDescription: deviceDescription,
            healthBindingTicket: healthBindingTicket,
            directStatus: directStatus,
            networkStatus: networkStatus,
            directHandover: directHandover,
            directPreference: directPreference,
            directPageDiagnostics: directPageDiagnostics,
            liveActivity: liveActivity,
            healthConnect: healthConnect,
            openShowInSafari: openShowInSafari,
            showShare: showShare,
            appLock: appLock,
            voiceCapture: voiceCapture,
            voicePermission: voicePermission,
            pushStatus: pushStatus,
            pushSubscribe: pushSubscribe,
            pushUnsubscribe: pushUnsubscribe,
            pushOpenedAck: pushOpenedAck,
            setBadgeCount: setBadgeCount,
            reconcileNotifications: reconcileNotifications,
            systemScheduleAdmission: systemScheduleAdmission,
            systemScheduleCapabilities: systemScheduleCapabilities,
            systemScheduleRequest: systemScheduleRequest,
            systemScheduleCancel: systemScheduleCancel,
            deviceLinkAdmission: deviceLinkAdmission
        )
        controller.addScriptMessageHandler(
            handler,
            contentWorld: .page,
            name: messageHandlerName
        )
        controller.addUserScript(
            WKUserScript(
                source: scriptSource(
                    instanceOrigin: instanceOrigin,
                    metadata: metadata
                ),
                injectionTime: .atDocumentStart,
                forMainFrameOnly: true,
                in: .page
            )
        )
        if let selectionScript = SelectionEndGuard.userScript(instanceOrigin: instanceOrigin) {
            controller.addUserScript(selectionScript)
        }
        if let onSelectionFollow {
            controller.add(
                SelectionEndGuard.FollowHandler(instanceOrigin: instanceOrigin, onFollow: onSelectionFollow),
                contentWorld: SelectionEndGuard.contentWorld,
                name: SelectionEndGuard.followMessageHandlerName
            )
        }
        if let onComposerBottomInset {
            controller.add(
                ComposerBottomInset.MessageHandler(instanceOrigin: instanceOrigin, onUpdate: onComposerBottomInset),
                contentWorld: ComposerBottomInset.contentWorld,
                name: ComposerBottomInset.messageHandlerName
            )
        }
        configuration.userContentController = controller
        configuration.applicationNameForUserAgent = metadata.userAgentSuffix
        return configuration
    }

    static func scriptSource(
        instanceOrigin: WebOrigin,
        metadata: NativeShellMetadata
    ) -> String {
        let payload: [String: Any] = [
            "instanceOrigin": instanceOrigin.serialized,
            "metadata": metadata.jsonObject,
            "messageHandler": messageHandlerName,
        ]
        let data = try! JSONSerialization.data(
            withJSONObject: payload,
            options: [.sortedKeys]
        )
        let json = String(decoding: data, as: UTF8.self)

        return """
        (() => {
          "use strict";
          const config = \(json);
          if (window !== window.top || window.location.origin !== config.instanceOrigin) return;
          if (Object.prototype.hasOwnProperty.call(window, "avibeNative")) return;

          // A document holding the outer-scroll lock is a Workbench AppShell,
          // which reserves every safe-area edge through env(). Declaring
          // viewport-fit=cover for exactly that document lets WebKit report
          // the Home indicator inset to it and drop the automatic scroll
          // inset, while every other document keeps its own declaration.
          const coveredViewports = new WeakMap();
          const declaresViewportFit = (content) => content
            .split(/[,;]/)
            .some((entry) => entry.split("=")[0].trim().toLowerCase() === "viewport-fit");
          const setViewportFitCover = (covered) => {
            for (const meta of document.querySelectorAll('meta[name="viewport"]')) {
              const content = meta.getAttribute("content") ?? "";
              const applied = coveredViewports.get(meta);
              if (covered) {
                if (applied || declaresViewportFit(content)) continue;
                const next = content.trim() ? `${content}, viewport-fit=cover` : "viewport-fit=cover";
                coveredViewports.set(meta, { original: content, next });
                meta.setAttribute("content", next);
              } else if (applied) {
                coveredViewports.delete(meta);
                if (content === applied.next) meta.setAttribute("content", applied.original);
              }
            }
          };

          const call = (method, params = {}) => {
            const handler = window.webkit?.messageHandlers?.[config.messageHandler];
            if (!handler || typeof handler.postMessage !== "function") {
              return Promise.reject({
                code: "unavailable",
                message: "The native bridge transport is unavailable."
              });
            }
            if (method === "viewport.setOuterScrollLocked" && typeof params?.locked === "boolean") {
              setViewportFitCover(params.locked);
            }
            return Promise.resolve(handler.postMessage({ method, params })).then((reply) => {
              if (reply?.ok === true) return reply.result;
              return Promise.reject(reply?.error ?? {
                code: "failed",
                message: "The native bridge call failed."
              });
            });
          };

          const notifyHistoryChanged = () => {
            window.setTimeout(() => {
              void call("navigation.historyChanged").catch(() => {});
            }, 0);
          };
          for (const method of ["pushState", "replaceState"]) {
            const original = window.history[method];
            Object.defineProperty(window.history, method, {
              configurable: true,
              writable: true,
              value(...args) {
                const result = original.apply(this, args);
                notifyHistoryChanged();
                return result;
              }
            });
          }

          const pushOpenedType = "avibe:native:push.opened";
          const pushOpenedHandlers = new Set();
          const deliveredPushOpenedIds = new Set();
          let pendingPushOpened = null;
          const deliverPushOpened = (detail, handler) => {
            const id = detail?.id;
            if (typeof id !== "string" || id.length === 0 || deliveredPushOpenedIds.has(id)) return;
            deliveredPushOpenedIds.add(id);
            handler(detail);
            void call("push.openedAck", { id }).catch(() => {});
          };
          window.addEventListener(pushOpenedType, (nativeEvent) => {
            if (pushOpenedHandlers.size === 0) {
              pendingPushOpened = nativeEvent.detail;
              return;
            }
            for (const handler of Array.from(pushOpenedHandlers)) {
              deliverPushOpened(nativeEvent.detail, handler);
            }
          });

          const on = (event, handler) => {
            if (typeof event !== "string" || typeof handler !== "function") return () => {};
            const type = `avibe:native:${event}`;
            if (event === "push.opened") {
              pushOpenedHandlers.add(handler);
              const pending = pendingPushOpened;
              pendingPushOpened = null;
              if (pending) {
                queueMicrotask(() => {
                  if (pushOpenedHandlers.has(handler)) deliverPushOpened(pending, handler);
                });
              }
              return () => pushOpenedHandlers.delete(handler);
            }
            const listener = (nativeEvent) => handler(nativeEvent.detail);
            window.addEventListener(type, listener);
            return () => window.removeEventListener(type, listener);
          };

          const metadata = config.metadata;
          Object.freeze(metadata.capabilities);
          Object.defineProperty(window, "avibeNative", {
            configurable: false,
            enumerable: false,
            writable: false,
            value: Object.freeze({
              contract: metadata.contract,
              platform: metadata.platform,
              shellVersion: metadata.shellVersion,
              capabilities: metadata.capabilities,
              call,
              on
            })
          });

          // The status bar text follows the scheme of what the page draws
          // under it: the computed color-scheme of the element at the top of
          // the viewport. That inherits the root's, which the stylesheet sets
          // per theme, unless a layer such as a dark image viewer declares
          // its own. Reading it here keeps deployed instances working with
          // no Web change. An unknown scheme is reported only once the
          // document has loaded, so a reload keeps the previous page's
          // scheme until the new one is known.
          let reportedScheme;
          let documentLoaded = false;
          let reportFrame = 0;
          const prefersDark = window.matchMedia("(prefers-color-scheme: dark)");
          const effectiveScheme = () => {
            const root = document.documentElement;
            if (!root) return null;
            const surface = document.body
              ? document.elementFromPoint(window.innerWidth / 2, 0) ?? root
              : root;
            const tokens = getComputedStyle(surface).getPropertyValue("color-scheme").toLowerCase().split(/\\s+/);
            const light = tokens.includes("light");
            const dark = tokens.includes("dark");
            if (light && dark) return prefersDark.matches ? "dark" : "light";
            return dark ? "dark" : light ? "light" : null;
          };
          const reportScheme = (force = false) => {
            let scheme;
            try {
              scheme = effectiveScheme();
            } catch {
              return;
            }
            if (scheme === null && !documentLoaded) return;
            if (!force && scheme === reportedScheme) return;
            reportedScheme = scheme;
            void call("appearance.colorSchemeChanged", { scheme }).catch(() => {});
          };
          // Coalesced to one read per frame, after layout has caught up.
          const scheduleReport = () => {
            if (reportFrame) return;
            reportFrame = window.requestAnimationFrame(() => {
              reportFrame = 0;
              reportScheme();
            });
          };
          // The root's theme attributes, and the body's own children: the
          // layers a dialog, viewer, or palette portals in and out.
          const observer = new MutationObserver(scheduleReport);
          let observingRoot = false;
          let observingBody = false;
          const observeDocument = () => {
            if (!observingRoot && document.documentElement) {
              observer.observe(document.documentElement, {
                attributes: true,
                attributeFilter: ["class", "data-theme", "style"]
              });
              observingRoot = true;
            }
            if (!observingBody && document.body) {
              observer.observe(document.body, { childList: true });
              observingBody = true;
            }
            scheduleReport();
          };
          observeDocument();
          document.addEventListener("readystatechange", observeDocument);
          document.addEventListener("DOMContentLoaded", observeDocument);
          prefersDark.addEventListener("change", scheduleReport);
          // Stylesheets that finish loading can set the root's scheme.
          document.addEventListener("load", (event) => {
            if (event.target instanceof HTMLLinkElement) scheduleReport();
          }, true);
          window.addEventListener("load", () => {
            documentLoaded = true;
            reportScheme();
          });
          // A page restored from the back-forward cache reports again after
          // the commit that restored it.
          window.addEventListener("pageshow", (event) => {
            if (event.persisted) reportScheme(true);
          });
        })();
        """
    }
}

private final class NativeBridgeHandler: NSObject, WKScriptMessageHandlerWithReply {
    private let policy: NativeBridgePolicy
    private let metadata: NativeShellMetadata
    private let setOuterScrollLocked: (WKWebView, Bool) -> Bool
    private let setAccountActionAvailable: (WKWebView, Bool) -> Bool
    private let historyDidChange: (WKWebView) -> Bool
    private let colorSchemeDidChange: (WKWebView, PageColorScheme?) -> Bool
    private let showAccount: () -> Void
    private let showAccountRoot: () -> Void
    private let showInstances: () -> Void
    private let instanceName: () -> String?
    private let liveActivity: LiveActivityAction
    private let healthConnect: HealthConnectAction
    private let instanceID: () -> String?
    private let deviceID: () -> String?
    private let deviceDescription: () -> [String: Any]?
    private let healthBindingTicket: @MainActor () async -> String?
    private let directStatus: DirectStatusProvider?
    private let networkStatus: NetworkStatusProvider?
    private let directHandover: DirectHandoverProvider?
    private let directPreference: DirectPreferenceProvider?
    private let openShowInSafari: (WKWebView, URL) -> Bool
    private let directPageDiagnostics: DirectPageDiagnosticsProvider?
    private let showShare: ShowShareCoordinator?
    private let appLock: AppLockBridging?
    private let voiceCapture: NativeHoldCapture?
    private let voicePermission: NativeVoicePermissionRequester?
    private let pushStatus: @MainActor (
        String?,
        WebOrigin
    ) async throws -> [String: Any]
    private let pushSubscribe: @MainActor (
        String,
        Bool,
        WebOrigin
    ) async throws -> [String: Any]
    private let pushUnsubscribe: @MainActor (
        WebOrigin
    ) async throws -> [String: Any]
    private let pushOpenedAck: @MainActor (
        String,
        WebOrigin
    ) -> Bool
    private let setBadgeCount: @MainActor (
        Int,
        WebOrigin
    ) -> Bool
    private let reconcileNotifications: @MainActor (
        NotificationReconcile,
        WebOrigin
    ) -> Bool
    private let systemScheduleAdmission: @MainActor (WKWebView, WebOrigin) -> SystemScheduleAdmission?
    private let systemScheduleCapabilities: @MainActor (
        WKWebView,
        WebOrigin
    ) -> [String: Any]?
    private let systemScheduleRequest: @MainActor (
        WKWebView,
        SystemScheduleRequest,
        SystemScheduleAdmission
    ) async -> [String: Any]?
    private let systemScheduleCancel: @MainActor (
        WKWebView,
        SystemScheduleCancelRequest,
        SystemScheduleAdmission
    ) async -> [String: Any]?
    private let deviceLinkAdmission: @MainActor (WKWebView, WebOrigin) -> DeviceLinkAdmission?

    init(
        policy: NativeBridgePolicy,
        metadata: NativeShellMetadata,
        setOuterScrollLocked: @escaping (WKWebView, Bool) -> Bool,
        setAccountActionAvailable: @escaping (WKWebView, Bool) -> Bool,
        historyDidChange: @escaping (WKWebView) -> Bool,
        colorSchemeDidChange: @escaping (WKWebView, PageColorScheme?) -> Bool,
        showAccount: @escaping () -> Void,
        showAccountRoot: @escaping () -> Void,
        showInstances: @escaping () -> Void,
        instanceName: @escaping () -> String?,
        instanceID: @escaping () -> String?,
        deviceID: @escaping () -> String?,
        deviceDescription: @escaping () -> [String: Any]? = { nil },
        healthBindingTicket: @escaping @MainActor () async -> String? = { nil },
        directStatus: DirectStatusProvider?,
        networkStatus: NetworkStatusProvider? = nil,
        directHandover: DirectHandoverProvider?,
        directPreference: DirectPreferenceProvider?,
        directPageDiagnostics: DirectPageDiagnosticsProvider? = nil,
        liveActivity: @escaping LiveActivityAction = { _, _ in throw NativeBridgeError.unsupported },
        healthConnect: @escaping HealthConnectAction,
        openShowInSafari: @escaping (WKWebView, URL) -> Bool,
        showShare: ShowShareCoordinator?,
        appLock: AppLockBridging?,
        voiceCapture: NativeHoldCapture? = nil,
        voicePermission: NativeVoicePermissionRequester? = nil,
        pushStatus: @escaping @MainActor (
            String?,
            WebOrigin
        ) async throws -> [String: Any],
        pushSubscribe: @escaping @MainActor (
            String,
            Bool,
            WebOrigin
        ) async throws -> [String: Any],
        pushUnsubscribe: @escaping @MainActor (
            WebOrigin
        ) async throws -> [String: Any],
        pushOpenedAck: @escaping @MainActor (
            String,
            WebOrigin
        ) -> Bool,
        setBadgeCount: @escaping @MainActor (
            Int,
            WebOrigin
        ) -> Bool,
        reconcileNotifications: @escaping @MainActor (
            NotificationReconcile,
            WebOrigin
        ) -> Bool,
        systemScheduleAdmission: @escaping @MainActor (WKWebView, WebOrigin) -> SystemScheduleAdmission? = { _, _ in nil },
        systemScheduleCapabilities: @escaping @MainActor (
            WKWebView,
            WebOrigin
        ) -> [String: Any]?,
        systemScheduleRequest: @escaping @MainActor (
            WKWebView,
            SystemScheduleRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]?,
        systemScheduleCancel: @escaping @MainActor (
            WKWebView,
            SystemScheduleCancelRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]?,
        deviceLinkAdmission: @escaping @MainActor (WKWebView, WebOrigin) -> DeviceLinkAdmission? = { _, _ in nil }
    ) {
        self.policy = policy
        self.deviceLinkAdmission = deviceLinkAdmission
        self.metadata = metadata
        self.setOuterScrollLocked = setOuterScrollLocked
        self.setAccountActionAvailable = setAccountActionAvailable
        self.historyDidChange = historyDidChange
        self.colorSchemeDidChange = colorSchemeDidChange
        self.showAccount = showAccount
        self.showAccountRoot = showAccountRoot
        self.showInstances = showInstances
        self.instanceName = instanceName
        self.instanceID = instanceID
        self.deviceID = deviceID
        self.deviceDescription = deviceDescription
        self.healthBindingTicket = healthBindingTicket
        self.directStatus = directStatus
        self.networkStatus = networkStatus
        self.directHandover = directHandover
        self.directPreference = directPreference
        self.directPageDiagnostics = directPageDiagnostics
        self.liveActivity = liveActivity
        self.healthConnect = healthConnect
        self.openShowInSafari = openShowInSafari
        self.showShare = showShare
        self.appLock = appLock
        self.voiceCapture = voiceCapture
        self.voicePermission = voicePermission
        self.pushStatus = pushStatus
        self.pushSubscribe = pushSubscribe
        self.pushUnsubscribe = pushUnsubscribe
        self.pushOpenedAck = pushOpenedAck
        self.setBadgeCount = setBadgeCount
        self.reconcileNotifications = reconcileNotifications
        self.systemScheduleAdmission = systemScheduleAdmission
        self.systemScheduleCapabilities = systemScheduleCapabilities
        self.systemScheduleRequest = systemScheduleRequest
        self.systemScheduleCancel = systemScheduleCancel
    }

    func userContentController(
        _ userContentController: WKUserContentController,
        didReceive message: WKScriptMessage,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        let origin = WebOrigin(
            scheme: message.frameInfo.securityOrigin.protocol,
            host: message.frameInfo.securityOrigin.host,
            port: message.frameInfo.securityOrigin.port == 0
                ? nil
                : message.frameInfo.securityOrigin.port
        )
        guard policy.allows(isMainFrame: message.frameInfo.isMainFrame, origin: origin) else {
            reply(replyHandler, error: .forbidden)
            return
        }

        switch NativeBridgeRequest.parse(message.body) {
        case .failure(let error):
            reply(replyHandler, error: error)
        case .success(let request):
            if request.method == .pushStatus
                || request.method == .pushSubscribe
                || request.method == .pushUnsubscribe
                || request.method == .pushOpenedAck
            {
                handlePush(
                    request,
                    instanceOrigin: policy.instanceOrigin,
                    replyHandler: replyHandler
                )
                return
            }
            if request.method == .deviceLinkChallenge || request.method == .deviceLinkRedeem {
                handleDeviceLink(
                    request,
                    sourceWebView: message.webView,
                    instanceOrigin: policy.instanceOrigin,
                    replyHandler: replyHandler
                )
                return
            }
            if request.method == .deviceOpenRequest {
                handleDeviceOpenRequest(
                    request,
                    sourceWebView: message.webView,
                    instanceOrigin: policy.instanceOrigin,
                    replyHandler: replyHandler
                )
                return
            }
            if request.method == .systemScheduleCapabilities
                || request.method == .systemScheduleRequest
                || request.method == .systemScheduleCancel
            {
                handleSystemSchedule(
                    request,
                    sourceWebView: message.webView,
                    instanceOrigin: policy.instanceOrigin,
                    replyHandler: replyHandler
                )
                return
            }
            handle(
                request,
                sourceWebView: message.webView,
                replyHandler: replyHandler
            )
        }
    }

    private func handlePush(
        _ request: NativeBridgeRequest,
        instanceOrigin: WebOrigin,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        switch request.method {
        case .pushStatus:
            guard
                request.params.isEmpty
                    || (
                        request.params.count == 1
                            && request.params["vapidPublicKey"] is String
                    )
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "push.status accepts an optional vapidPublicKey string."
                    )
                )
                return
            }
            let vapidPublicKey = request.params["vapidPublicKey"] as? String
            Task { @MainActor [weak self] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                do {
                    let result = try await self.pushStatus(
                        vapidPublicKey,
                        instanceOrigin
                    )
                    self.reply(replyHandler, result: result)
                } catch {
                    self.reply(
                        replyHandler,
                        error: .failed(
                            (error as? NativePushError)?.bridgeMessage
                                ?? "The native push status is unavailable."
                        )
                    )
                }
            }
        case .pushSubscribe:
            guard
                let vapidPublicKey = request.params["vapidPublicKey"] as? String,
                request.params.keys.allSatisfy({
                    $0 == "vapidPublicKey" || $0 == "forceResubscribe"
                }),
                request.params.count <= 2,
                request.params["forceResubscribe"] == nil
                    || request.params["forceResubscribe"] is Bool
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "push.subscribe requires a vapidPublicKey string and accepts an optional forceResubscribe boolean."
                    )
                )
                return
            }
            let forceResubscribe =
                request.params["forceResubscribe"] as? Bool ?? false
            Task { @MainActor [weak self] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                do {
                    let result = try await self.pushSubscribe(
                        vapidPublicKey,
                        forceResubscribe,
                        instanceOrigin
                    )
                    self.reply(replyHandler, result: result)
                } catch {
                    self.reply(
                        replyHandler,
                        error: .failed(
                            (error as? NativePushError)?.bridgeMessage
                                ?? "The native push subscription is unavailable."
                        )
                    )
                }
            }
        case .pushUnsubscribe:
            guard request.params.isEmpty else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "push.unsubscribe does not accept parameters."
                    )
                )
                return
            }
            Task { @MainActor [weak self] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                do {
                    let result = try await self.pushUnsubscribe(instanceOrigin)
                    self.reply(replyHandler, result: result)
                } catch {
                    self.reply(
                        replyHandler,
                        error: .failed(
                            (error as? NativePushError)?.bridgeMessage
                                ?? "The native push unsubscribe is unavailable."
                        )
                    )
                }
            }
        case .pushOpenedAck:
            guard
                request.params.count == 1,
                let id = request.params["id"] as? String,
                !id.isEmpty
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "push.openedAck requires a non-empty id string."
                    )
                )
                return
            }
            guard pushOpenedAck(id, instanceOrigin) else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: [:])
        default:
            reply(replyHandler, error: .unsupported)
        }
    }

    /// `device.linkChallenge` and `device.linkRedeem` (#4510): only the live
    /// primary document of the selected instance, on the settled account,
    /// in front (`DeviceLinkAdmission`); every outcome of the link itself is
    /// a result, and the page shows none of them.
    private func handleDeviceLink(
        _ request: NativeBridgeRequest,
        sourceWebView: WKWebView?,
        instanceOrigin: WebOrigin,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        guard metadata.deviceLink else {
            reply(replyHandler, error: .unsupported)
            return
        }
        var redeem: (attempt: String, code: String)?
        if request.method == .deviceLinkChallenge {
            guard request.params.isEmpty else {
                reply(replyHandler, error: .invalidArgument("device.linkChallenge does not accept parameters."))
                return
            }
        } else {
            guard
                request.params.count == 2,
                let attempt = request.params["attempt"] as? String,
                let code = request.params["code"] as? String,
                DeviceLinkEncoding.isBase64url(attempt, length: 22),
                DeviceLinkEncoding.isBase64url(code, length: 43)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument("device.linkRedeem requires exactly attempt and code from the link answer.")
                )
                return
            }
            redeem = (attempt, code)
        }
        guard let sourceWebView, let admission = deviceLinkAdmission(sourceWebView, instanceOrigin) else {
            reply(replyHandler, error: .forbidden)
            return
        }
        Task { @MainActor [weak self] in
            let outcome: DeviceLinkOutcome
            if let redeem {
                outcome = await admission.redeem(redeem.attempt, redeem.code)
            } else {
                outcome = await admission.challenge()
            }
            guard let self else {
                replyHandler(nil, nil)
                return
            }
            switch outcome {
            case .answer(let answer): self.reply(replyHandler, result: answer)
            case .forbidden: self.reply(replyHandler, error: .forbidden)
            case .busy: self.reply(replyHandler, error: .busy)
            }
        }
    }

    private static func isValidScheduleRequestID(_ value: String) -> Bool {
        guard
            value.hasPrefix("dreq_") || value.hasPrefix("ssr_"),
            (1...128).contains(value.utf8.count)
        else {
            return false
        }
        return value.utf8.allSatisfy { byte in
            (byte >= 0x30 && byte <= 0x39)
                || (byte >= 0x41 && byte <= 0x5A)
                || (byte >= 0x61 && byte <= 0x7A)
                || byte == 0x2D
                || byte == 0x5F
                || byte == 0x2E
        }
    }

    private func handleDeviceOpenRequest(
        _ request: NativeBridgeRequest,
        sourceWebView: WKWebView?,
        instanceOrigin: WebOrigin,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        guard metadata.deviceLink else {
            reply(replyHandler, error: .unsupported)
            return
        }
        guard
            request.params.count == 1,
            let requestID = request.params["requestId"] as? String,
            Self.isValidScheduleRequestID(requestID)
        else {
            reply(
                replyHandler,
                error: .invalidArgument("device.openRequest requires a valid schedule requestId.")
            )
            return
        }
        guard let sourceWebView, let admission = deviceLinkAdmission(sourceWebView, instanceOrigin) else {
            reply(replyHandler, error: .forbidden)
            return
        }
        Task { @MainActor [weak self] in
            let outcome = await admission.openRequest(requestID)
            guard let self else {
                replyHandler(nil, nil)
                return
            }
            self.reply(replyHandler, result: outcome.jsonObject)
        }
    }

    private func handleSystemSchedule(
        _ request: NativeBridgeRequest,
        sourceWebView: WKWebView?,
        instanceOrigin: WebOrigin,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        guard let sourceWebView else {
            reply(replyHandler, error: .forbidden)
            return
        }
        switch request.method {
        case .systemScheduleCapabilities:
            guard request.params.isEmpty else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "systemSchedule.capabilities does not accept parameters."
                    )
                )
                return
            }
            guard let result = systemScheduleCapabilities(
                sourceWebView,
                instanceOrigin
            ) else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: result)
        case .systemScheduleRequest:
            guard let schedule = SystemScheduleRequest.parse(request.params) else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "systemSchedule.request requires the version 1 product request with a null recurrence."
                    )
                )
                return
            }
            guard let admission = systemScheduleAdmission(sourceWebView, instanceOrigin) else {
                reply(replyHandler, error: .forbidden)
                return
            }
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self, let sourceWebView else {
                    replyHandler(nil, nil)
                    return
                }
                guard let result = await self.systemScheduleRequest(
                    sourceWebView,
                    schedule,
                    admission
                ) else {
                    self.reply(replyHandler, error: .forbidden)
                    return
                }
                self.reply(replyHandler, result: result)
            }
        case .systemScheduleCancel:
            guard let cancellation = SystemScheduleCancelRequest.parse(
                request.params
            ) else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "systemSchedule.cancel requires requestId, operationId, kind, and purpose."
                    )
                )
                return
            }
            guard let admission = systemScheduleAdmission(sourceWebView, instanceOrigin) else {
                reply(replyHandler, error: .forbidden)
                return
            }
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self, let sourceWebView else {
                    replyHandler(nil, nil)
                    return
                }
                guard let result = await self.systemScheduleCancel(
                    sourceWebView,
                    cancellation,
                    admission
                ) else {
                    self.reply(replyHandler, error: .forbidden)
                    return
                }
                self.reply(replyHandler, result: result)
            }
        default:
            reply(replyHandler, error: .unsupported)
        }
    }

    private func handle(
        _ request: NativeBridgeRequest,
        sourceWebView: WKWebView?,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        switch request.method {
        case .liveActivityStatus, .liveActivityStart, .liveActivityStop:
            reply(replyHandler, error: .unsupported)
        case .liveActivitySetting, .liveActivitySetSetting, .liveActivityObserve, .liveActivityOpenSettings:
            let origin = policy.instanceOrigin
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self, let url = sourceWebView?.url,
                      WebOrigin(url: url, requiresHTTPS: false) == origin else {
                    replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                    return
                }
                do {
                    let result = try await self.liveActivity(request, origin)
                    guard let url = sourceWebView?.url, WebOrigin(url: url, requiresHTTPS: false) == origin else {
                        self.reply(replyHandler, error: .forbidden)
                        return
                    }
                    self.reply(replyHandler, result: result)
                } catch {
                    self.reply(replyHandler, error: (error as? NativeBridgeError) ?? .failed("Live Activity request failed."))
                }
            }
        case .healthConnect:
            guard Set(request.params.keys).isSubset(of: ["requestId", "pairingCode", "supportedMetrics", "requestedMetrics", "expansion"]),
                  let requestID = request.params["requestId"] as? String, !requestID.isEmpty, requestID.count <= 256,
                  let code = request.params["pairingCode"] as? String, !code.isEmpty, code.count <= 256 else {
                reply(replyHandler, error: .invalidArgument("health.connect requires requestId and pairingCode."))
                return
            }
            var options = HealthConnectionOptions()
            if request.params["supportedMetrics"] != nil || request.params["requestedMetrics"] != nil || request.params["expansion"] != nil {
                guard let supported = request.params["supportedMetrics"] as? [String],
                      let requested = request.params["requestedMetrics"] as? [String],
                      let expansion = request.params["expansion"] as? Bool,
                      !supported.isEmpty, !requested.isEmpty,
                      supported.count <= 32, requested.count <= 32 else {
                    reply(replyHandler, error: .invalidArgument("Invalid Health metric capabilities."))
                    return
                }
                options = .init(supportedMetrics: supported, requestedMetrics: requested, expansion: expansion)
            }
            let origin = policy.instanceOrigin
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self, let sourceURL = sourceWebView?.url, WebOrigin(url: sourceURL, requiresHTTPS: false) == origin else {
                    replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                    return
                }
                let state = await self.healthConnect(requestID, code, origin, options)
                guard let replyURL = sourceWebView?.url, WebOrigin(url: replyURL, requiresHTTPS: false) == origin else {
                    self.reply(replyHandler, error: .forbidden)
                    return
                }
                self.reply(replyHandler, result: ["state": ["connected", "declined", "failed"].contains(state) ? state : "failed"])
            }
        case .shareCapabilities:
            guard request.params.isEmpty else {
                reply(replyHandler, error: .unsupported)
                return
            }
            reply(replyHandler, result: ShowShareCoordinator.capabilities)
        case .sharePresent:
            guard let sourceWebView else {
                reply(replyHandler, error: .unsupported)
                return
            }
            guard let share = ShowShareRequest.parse(request.params) else {
                reply(replyHandler, error: .invalidArgument("share.present requires operationId (UUIDv4), kind and sessionId."))
                return
            }
            (showShare ?? .shared).share(share, from: sourceWebView, origin: policy.instanceOrigin) { [weak self] result in
                self?.reply(replyHandler, result: result.jsonObject)
            }
        case .appLockStatus:
            guard request.params.isEmpty else {
                reply(replyHandler, error: .invalidArgument("appLock.status takes no parameters."))
                return
            }
            Task { @MainActor [weak self] in
                guard let self else { return }
                guard let owner = self.appLock ?? AppLockBridge.current else {
                    self.reply(replyHandler, error: .unsupported)
                    return
                }
                self.reply(replyHandler, result: owner.status())
            }
        case .appLockSetPolicy:
            guard request.params.count == 1,
                  let raw = request.params["policy"] as? String,
                  let policy = AppLockPolicy(rawValue: raw)
            else {
                reply(replyHandler, error: .invalidArgument("appLock.setPolicy requires policy: off, immediately, oneMinute or fiveMinutes."))
                return
            }
            Task { @MainActor [weak self] in
                guard let self else { return }
                guard let owner = self.appLock ?? AppLockBridge.current else {
                    self.reply(replyHandler, error: .unsupported)
                    return
                }
                let result = await owner.setPolicy(policy)
                self.reply(replyHandler, result: result)
            }
        case .appearanceColorSchemeChanged:
            let rawScheme = request.params["scheme"]
            let scheme = (rawScheme as? String).flatMap(PageColorScheme.init(rawValue:))
            guard
                request.params.count == 1,
                scheme != nil || rawScheme is NSNull
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "appearance.colorSchemeChanged requires a light, dark, or null scheme."
                    )
                )
                return
            }
            guard
                let sourceWebView,
                colorSchemeDidChange(sourceWebView, scheme)
            else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: NSNull())
        case .appInfo:
            var info = metadata.jsonObject
            let name = instanceName()?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            var instance: [String: String] = ["name": name.isEmpty ? "Avibe" : name]
            if let id = instanceID()?.trimmingCharacters(in: .whitespacesAndNewlines),
               !id.isEmpty
            {
                instance["id"] = id
            }
            info["instance"] = instance
            if let id = deviceID()?.trimmingCharacters(in: .whitespacesAndNewlines),
               !id.isEmpty
            {
                info["device"] = ["id": id]
            }
            reply(replyHandler, result: info)
        case .deviceDescribe:
            // `health_binding: true` (the page's report only) also asks the
            // paired instance for a one-use Health binding ticket.
            let healthBinding: Bool
            if request.params.isEmpty {
                healthBinding = false
            } else if request.params.count == 1,
                      let flag = request.params["health_binding"] as? NSNumber,
                      CFGetTypeID(flag) == CFBooleanGetTypeID(), flag.boolValue {
                healthBinding = true
            } else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "device.describe accepts only an optional health_binding: true."
                    )
                )
                return
            }
            // The instance this WebView was made for; nil once it is no
            // longer the selected one.
            guard let description = deviceDescription() else {
                reply(replyHandler, error: .forbidden)
                return
            }
            // A description the page can't report yet (no installation id)
            // asks for nothing: an unused ticket would hold the instance's
            // 30-second slot from the report that follows.
            guard healthBinding, description["installation_id"] != nil else {
                reply(replyHandler, result: description)
                return
            }
            Task { @MainActor [weak self] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                let ticket = await self.healthBindingTicket()
                // Described again after the wait: the same instance must
                // still be the selected one, on the same account.
                guard var fresh = self.deviceDescription() else {
                    self.reply(replyHandler, error: .forbidden)
                    return
                }
                if let ticket { fresh["health_binding_ticket"] = ticket }
                self.reply(replyHandler, result: fresh)
            }
        case .appOpenShowInSafari:
            guard let request = ShowHomeScreenRequest.parse(request.params), let sourceWebView else {
                reply(replyHandler, error: .invalidArgument("A credential-free HTTPS Show URL and sessionId are required."))
                return
            }
            let sourceURL = sourceWebView.url
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self, let sourceWebView else { replyHandler(nil, nil); return }
                do {
                    let raw = try await sourceWebView.callAsyncJavaScript(
                        ShowShareCoordinator.inspectScript,
                        arguments: ["sessionID": request.sessionID, "kind": "homeScreen",
                                    "origin": self.policy.instanceOrigin.serialized, "operationID": ""],
                        in: nil, contentWorld: .defaultClient
                    )
                    guard let state = raw as? [String: Any], state["allowed"] as? Bool == true,
                          state["url"] as? String == request.url.absoluteString,
                          sourceWebView.url == sourceURL,
                          sourceURL.flatMap({ WebOrigin(url: $0, requiresHTTPS: false) }) == self.policy.instanceOrigin,
                          sourceWebView.window != nil else {
                        self.reply(replyHandler, error: .forbidden)
                        return
                    }
                    self.reply(replyHandler, result: ["opened": self.openShowInSafari(sourceWebView, request.url)])
                } catch {
                    self.reply(replyHandler, error: .forbidden)
                }
            }
        case .appOpenExternal:
            guard
                let rawURL = request.params["url"] as? String,
                let url = NativeExternalURL.parse(rawURL)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "app.openExternal requires an absolute http, https, mailto, or tel URL."
                    )
                )
                return
            }
            UIApplication.shared.open(url, options: [:]) { opened in
                self.reply(replyHandler, result: ["opened": opened])
            }
        case .appSetAccountActionAvailable:
            guard let available = request.params["available"] as? Bool else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "app.setAccountActionAvailable requires a boolean available value."
                    )
                )
                return
            }
            guard
                let sourceWebView,
                setAccountActionAvailable(sourceWebView, available)
            else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: NSNull())
        case .appShowAccount:
            guard let presentation = NativeAccountPresentation.parse(
                request.params,
                instancePresentation: metadata.capabilities["instancePresentation"]
            ) else {
                reply(replyHandler, error: .invalidArgument(
                    "app.showAccount accepts no parameters or exactly {start: account} with instancePresentation."
                ))
                return
            }
            let present = presentation == .account ? showAccountRoot : showAccount
            reply(replyHandler, result: NSNull())
            DispatchQueue.main.async { present() }
        case .appShowInstances:
            guard request.params.isEmpty else {
                reply(replyHandler, error: .invalidArgument(
                    "app.showInstances does not accept parameters."
                ))
                return
            }
            reply(replyHandler, result: NSNull())
            DispatchQueue.main.async { [showInstances] in
                showInstances()
            }
        case .badgeSet:
            guard let count = NativeBadgeCount.parse(request.params) else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "badge.set requires a count number."
                    )
                )
                return
            }
            // The instance this WebView was made for, which the App checks
            // is still the selected one (as push.* does).
            guard setBadgeCount(count, policy.instanceOrigin) else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: NSNull())
        case .notificationsReconcile:
            guard let reconcile = NotificationReconcile.parse(request.params) else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "notifications.reconcile requires unreadSessions, at most \(NotificationReconcile.maximumSessions) distinct Session ids, and an asOf time in milliseconds."
                    )
                )
                return
            }
            // The instance this WebView was made for, which the App checks
            // is still the selected one (as badge.set does).
            guard reconcileNotifications(reconcile, policy.instanceOrigin) else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: NSNull())
        case .navigationHistoryChanged:
            guard request.params.isEmpty else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "navigation.historyChanged does not accept parameters."
                    )
                )
                return
            }
            guard
                let sourceWebView,
                historyDidChange(sourceWebView)
            else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: NSNull())
        case .networkStatus:
            guard request.params.isEmpty else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "network.status does not accept parameters."
                    )
                )
                return
            }
            guard let networkStatus else {
                reply(
                    replyHandler,
                    error: .failed("The native network status is unavailable.")
                )
                return
            }
            // The instance this WebView was made for. The answer may wait up
            // to two seconds for the first path, so re-check the WebView's
            // origin when it arrives.
            let instanceOrigin = policy.instanceOrigin
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                let status = await networkStatus(instanceOrigin)
                guard
                    let status,
                    let url = sourceWebView?.url,
                    WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
                else {
                    self.reply(
                        replyHandler,
                        error: .failed("The native network status is no longer current for this page.")
                    )
                    return
                }
                self.reply(replyHandler, result: status.jsonObject)
            }
        case .directStatus:
            guard let directStatus else {
                // No direct transport: no `direct` capability, no status.
                reply(replyHandler, error: .unsupported)
                return
            }
            // `direct` version 4: the page may say that it holds its writes.
            let writesHeld = request.params.count == 1 && request.params["writes"] as? String == "held"
            guard
                request.params.isEmpty
                    || (writesHeld && directHandover != nil && directPreference?.writesHeld != nil)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "direct.status accepts only { writes: \"held\" }."
                    )
                )
                return
            }
            // The instance this WebView was made for. The answer may be held
            // while the App returns from the background, so it is checked
            // again when it comes: the WebView must still show a document of
            // that origin.
            let instanceOrigin = policy.instanceOrigin
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                // The page's word is noted before its call is answered. It
                // counts only from the document this WebView was made for,
                // and only while that is the sole document of the store
                // with this host: another one has given no word, and its
                // requests would go the same way. Every other call takes
                // the word back.
                var holds = false
                if
                    writesHeld, let sourceWebView, let url = sourceWebView.url,
                    WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
                {
                    holds = DirectWebViewRegistry.shared.otherDocument(
                        than: sourceWebView,
                        host: instanceOrigin.host
                    ) == .sole
                }
                self.directPreference?.writesHeld?(instanceOrigin, holds)
                directStatus(instanceOrigin) { [weak self] status in
                    guard let self else {
                        replyHandler(nil, nil)
                        return
                    }
                    guard
                        let status,
                        let url = sourceWebView?.url,
                        WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
                    else {
                        self.reply(
                            replyHandler,
                            error: .failed("The direct status is no longer current for this page.")
                        )
                        return
                    }
                    self.reply(replyHandler, result: status.jsonObject)
                }
            }
        case .directHandover:
            guard let directHandover else {
                // `direct` version 1, or no direct transport.
                reply(replyHandler, error: .unsupported)
                return
            }
            guard request.params.isEmpty else {
                reply(
                    replyHandler,
                    error: .invalidArgument("direct.handover does not accept parameters.")
                )
                return
            }
            let instanceOrigin = policy.instanceOrigin
            Task { @MainActor [weak self, weak sourceWebView] in
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                guard
                    let sourceWebView,
                    let url = sourceWebView.url,
                    WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
                else {
                    self.reply(replyHandler, error: .failed("The page is no longer this instance's."))
                    return
                }
                // Relays of another document's connections are never closed
                // for this one: only the sole live document of the store with
                // this host loaded may hand over.
                let other = DirectWebViewRegistry.shared.otherDocument(
                    than: sourceWebView,
                    host: instanceOrigin.host
                )
                directHandover(instanceOrigin, other) { [weak self] outcome in
                    self?.reply(replyHandler, result: outcome.jsonObject)
                }
            }
        case .directPreference, .directSetPreference:
            guard let directPreference else {
                // No direct transport: nothing to choose between.
                reply(replyHandler, error: .unsupported)
                return
            }
            guard
                let sourceWebView,
                let url = sourceWebView.url,
                WebOrigin(url: url, requiresHTTPS: false) == policy.instanceOrigin
            else {
                reply(replyHandler, error: .failed("The page is no longer this instance's."))
                return
            }
            let preference: DirectPathPreference?
            if request.method == .directPreference {
                guard request.params.isEmpty else {
                    reply(
                        replyHandler,
                        error: .invalidArgument("direct.preference does not accept parameters.")
                    )
                    return
                }
                preference = directPreference.read(policy.instanceOrigin)
            } else {
                guard
                    request.params.count == 1,
                    let name = request.params["mode"] as? String,
                    let mode = DirectPathPreference.Mode(name: name),
                    // 「仅直连和中继」 only where it is enforced.
                    mode != .direct || directPreference.acceptsDirectOnly
                else {
                    reply(
                        replyHandler,
                        error: .invalidArgument(
                            directPreference.acceptsDirectOnly
                                ? "direct.setPreference requires mode automatic, tunnel or direct."
                                : "direct.setPreference requires mode automatic or tunnel."
                        )
                    )
                    return
                }
                preference = directPreference.write(policy.instanceOrigin, mode, url)
            }
            guard let preference else {
                reply(
                    replyHandler,
                    error: .failed("The page is not the open instance's.")
                )
                return
            }
            reply(replyHandler, result: preference.jsonObject)
        case .directMeasure:
            guard let measure = directPreference?.measure else {
                reply(replyHandler, error: .unsupported)
                return
            }
            guard request.params.isEmpty else {
                reply(
                    replyHandler,
                    error: .invalidArgument("direct.measure does not accept parameters.")
                )
                return
            }
            guard
                let sourceWebView,
                let url = sourceWebView.url,
                WebOrigin(url: url, requiresHTTPS: false) == policy.instanceOrigin
            else {
                reply(replyHandler, error: .failed("The page is no longer this instance's."))
                return
            }
            let instanceOrigin = policy.instanceOrigin
            Task { @MainActor [weak self] in
                let answer = await measure(instanceOrigin)
                guard let self else {
                    replyHandler(nil, nil)
                    return
                }
                switch answer {
                case .measured(let measurement):
                    self.reply(replyHandler, result: measurement.jsonObject)
                case .busy:
                    self.reply(replyHandler, error: .busy)
                case .timedOut:
                    self.reply(replyHandler, error: .failed("The measurement did not finish."))
                }
            }
        case .pageReloadReason:
            guard let directPageDiagnostics else {
                reply(replyHandler, error: .unsupported)
                return
            }
            guard
                request.params.count == 1,
                let rawReason = request.params["reason"] as? String,
                let reason = DirectPageReloadReason(rawValue: rawReason)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument("page.reloadReason requires a valid reason.")
                )
                return
            }
            guard
                let sourceWebView,
                let url = sourceWebView.url,
                WebOrigin(url: url, requiresHTTPS: false) == policy.instanceOrigin
            else {
                reply(replyHandler, error: .failed("The page is no longer this instance's."))
                return
            }
            directPageDiagnostics.pageReloadReason(policy.instanceOrigin, reason)
            reply(replyHandler, result: ["ok": true])
        case .pageStreamReconnect:
            guard let directPageDiagnostics else {
                reply(replyHandler, error: .unsupported)
                return
            }
            guard
                request.params.count == 1,
                let rawReason = request.params["reason"] as? String,
                let reason = DirectStreamReconnectReason(rawValue: rawReason)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument("page.streamReconnect requires a valid reason.")
                )
                return
            }
            guard
                let sourceWebView,
                let url = sourceWebView.url,
                WebOrigin(url: url, requiresHTTPS: false) == policy.instanceOrigin
            else {
                reply(replyHandler, error: .failed("The page is no longer this instance's."))
                return
            }
            directPageDiagnostics.streamReconnect(policy.instanceOrigin, reason)
            reply(replyHandler, result: ["ok": true])
        case .pushStatus, .pushSubscribe, .pushUnsubscribe, .pushOpenedAck,
             .systemScheduleCapabilities, .systemScheduleRequest,
             .systemScheduleCancel, .deviceLinkChallenge, .deviceLinkRedeem, .deviceOpenRequest:
            reply(replyHandler, error: .unsupported)
        case .hapticsImpact:
            guard
                let rawStyle = request.params["style"] as? String,
                let style = impactStyle(rawStyle)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "haptics.impact requires light, medium, heavy, soft, or rigid."
                    )
                )
                return
            }
            let generator = UIImpactFeedbackGenerator(style: style)
            generator.prepare()
            generator.impactOccurred()
            reply(replyHandler, result: NSNull())
        case .hapticsNotify:
            guard
                let rawType = request.params["type"] as? String,
                let type = notificationType(rawType)
            else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "haptics.notify requires success, warning, or error."
                    )
                )
                return
            }
            let generator = UINotificationFeedbackGenerator()
            generator.prepare()
            generator.notificationOccurred(type)
            reply(replyHandler, result: NSNull())
        case .hapticsSelection:
            let generator = UISelectionFeedbackGenerator()
            generator.prepare()
            generator.selectionChanged()
            reply(replyHandler, result: NSNull())
        case .viewportSetOuterScrollLocked:
            guard let locked = request.params["locked"] as? Bool else {
                reply(
                    replyHandler,
                    error: .invalidArgument(
                        "viewport.setOuterScrollLocked requires a boolean locked value."
                    )
                )
                return
            }
            guard
                let sourceWebView,
                setOuterScrollLocked(sourceWebView, locked)
            else {
                reply(replyHandler, error: .forbidden)
                return
            }
            reply(replyHandler, result: NSNull())
        case .voicePermission:
            reply(
                replyHandler,
                result: ["state": microphonePermissionState()]
            )
        case .voiceRequestPermission,
             .voiceCapturePrepare, .voiceCaptureStart, .voiceCaptureStop,
             .voiceCaptureKeepAwake,
             .voiceHoldSurfaces, .voiceHoldAdopt, .voiceHoldReject:
            handleVoiceCapture(request, sourceWebView: sourceWebView, replyHandler: replyHandler)
        }
    }

    /// The in-App hold's microphone (NativeHoldCapture): the instance's own
    /// document only, as `health.connect`.
    private func handleVoiceCapture(
        _ request: NativeBridgeRequest,
        sourceWebView: WKWebView?,
        replyHandler: @escaping (Any?, String?) -> Void
    ) {
        guard let sourceWebView,
              let sourceURL = sourceWebView.url,
              WebOrigin(url: sourceURL, requiresHTTPS: false) == policy.instanceOrigin
        else {
            reply(replyHandler, error: .forbidden)
            return
        }
        if request.method == .voiceRequestPermission {
            guard request.params.isEmpty else {
                reply(replyHandler, error: .invalidArgument("voice.requestPermission takes no parameters."))
                return
            }
            let origin = policy.instanceOrigin
            let requester = voicePermission ?? .shared
            sourceWebView.evaluateJavaScript(VoiceConsentMarker.script) { [weak self, weak sourceWebView] result, error in
                guard let self, let sourceWebView, let url = sourceWebView.url,
                      WebOrigin(url: url, requiresHTTPS: false) == origin
                else {
                    replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                    return
                }
                guard error == nil, VoiceConsentMarker(result: result) == .marked else {
                    self.reply(replyHandler, error: .failed("consent"))
                    return
                }
                requester.request { [weak self, weak sourceWebView] state in
                    guard let self, let sourceWebView, let url = sourceWebView.url,
                          WebOrigin(url: url, requiresHTTPS: false) == origin
                    else {
                        replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                        return
                    }
                    self.reply(replyHandler, result: ["state": state.rawValue])
                }
            }
            return
        }
        let capture = voiceCapture ?? .shared
        switch request.method {
        case .voiceCapturePrepare:
            guard request.params.isEmpty else {
                reply(replyHandler, error: .invalidArgument("voice.capturePrepare takes no parameters."))
                return
            }
            capture.prepare()
            reply(replyHandler, result: NSNull())
        case .voiceCaptureStart:
            guard request.params.count == 1, let take = NativeHoldCapture.isValidTake(request.params["take"]) else {
                reply(replyHandler, error: .invalidArgument("voice.captureStart requires take."))
                return
            }
            // The same document gate as WebKit's own microphone
            // (WebViewController's media capture decision): only a page that
            // asks each account before speech goes to a third-party AI service.
            let origin = policy.instanceOrigin
            sourceWebView.evaluateJavaScript(VoiceConsentMarker.script) { [weak self, weak sourceWebView] result, error in
                guard let self, let sourceWebView, let url = sourceWebView.url,
                      WebOrigin(url: url, requiresHTTPS: false) == origin
                else {
                    replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                    return
                }
                guard error == nil, VoiceConsentMarker(result: result) == .marked else {
                    self.reply(replyHandler, error: .failed("consent"))
                    return
                }
                switch capture.start(take: take, webView: sourceWebView) {
                case .success(let timings):
                    self.reply(replyHandler, result: [
                        "sampleRate": 16_000,
                        "activateMs": timings.activateMs,
                        "engineMs": timings.engineMs,
                        "haptics": timings.haptics.rawValue,
                        "inputPort": timings.inputPort.rawValue,
                    ])
                case .failure(.permission):
                    self.reply(replyHandler, error: .failed("permission"))
                case .failure(.busy):
                    self.reply(replyHandler, error: .failed("busy"))
                case .failure(.failed(let step)):
                    self.reply(replyHandler, error: .failed(step))
                }
            }
        case .voiceHoldSurfaces:
            // Where a hold may record now, in this WebView's points, and the
            // page's hold threshold; an empty list means the App follows no
            // press.
            let holdMs = NativeHoldCapture.holdMs(from: request.params["holdMs"])
            guard request.params.count == (request.params["holdMs"] == nil ? 1 : 2),
                  request.params["holdMs"] == nil || holdMs != nil,
                  let surfaces = NativeHoldCapture.surfaces(from: request.params["surfaces"])
            else {
                reply(replyHandler, error: .invalidArgument("voice.holdSurfaces requires surfaces, and takes holdMs."))
                return
            }
            // The page's calls take effect in the order it made them: a
            // list whose consent answer comes back after a later call, or
            // after its document went, is not applied.
            let request = capture.surfacesRequested(by: sourceWebView)
            guard !surfaces.isEmpty else {
                capture.setSurfaces([], for: sourceWebView)
                reply(replyHandler, result: NSNull())
                return
            }
            // A surface makes the App open the microphone on a touch: the
            // same document gate as `voice.captureStart`.
            let origin = policy.instanceOrigin
            sourceWebView.evaluateJavaScript(VoiceConsentMarker.script) { [weak self, weak sourceWebView] result, error in
                guard let self, let sourceWebView, let url = sourceWebView.url,
                      WebOrigin(url: url, requiresHTTPS: false) == origin
                else {
                    replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                    return
                }
                guard capture.isLatestSurfacesRequest(request, of: sourceWebView) else {
                    self.reply(replyHandler, error: .failed("superseded"))
                    return
                }
                guard error == nil, VoiceConsentMarker(result: result) == .marked else {
                    self.reply(replyHandler, error: .failed("consent"))
                    return
                }
                guard capture.setSurfaces(surfaces, holdMs: holdMs, for: sourceWebView) else {
                    // A WebView whose touches the App does not see (a popup).
                    self.reply(replyHandler, error: .failed("unwatched"))
                    return
                }
                self.reply(replyHandler, result: NSNull())
            }
        case .voiceHoldAdopt:
            guard request.params.count == 1, let take = NativeHoldCapture.isValidTake(request.params["take"]) else {
                reply(replyHandler, error: .invalidArgument("voice.holdAdopt requires take."))
                return
            }
            // The same document gate as `voice.captureStart`, asked before
            // any of the take's audio reaches the page.
            let origin = policy.instanceOrigin
            sourceWebView.evaluateJavaScript(VoiceConsentMarker.script) { [weak self, weak sourceWebView] result, error in
                guard let self, let sourceWebView, let url = sourceWebView.url,
                      WebOrigin(url: url, requiresHTTPS: false) == origin
                else {
                    replyHandler(["ok": false, "error": NativeBridgeError.forbidden.jsonObject], nil)
                    return
                }
                guard error == nil, VoiceConsentMarker(result: result) == .marked else {
                    capture.reject(take: take, webView: sourceWebView)
                    self.reply(replyHandler, error: .failed("consent"))
                    return
                }
                switch capture.adopt(take: take, webView: sourceWebView) {
                case .success(let timings):
                    self.reply(replyHandler, result: ["sampleRate": 16_000, "timings": timings])
                case .failure(.failed(let step)):
                    self.reply(replyHandler, error: .failed(step))
                case .failure:
                    self.reply(replyHandler, error: .failed("gone"))
                }
            }
        case .voiceHoldReject:
            guard request.params.count == 1, let take = NativeHoldCapture.isValidTake(request.params["take"]) else {
                reply(replyHandler, error: .invalidArgument("voice.holdReject requires take."))
                return
            }
            capture.reject(take: take, webView: sourceWebView)
            reply(replyHandler, result: NSNull())
        case .voiceCaptureKeepAwake:
            guard request.params.count == 1,
                  let flag = request.params["enabled"] as? NSNumber,
                  CFGetTypeID(flag) == CFBooleanGetTypeID()
            else {
                reply(replyHandler, error: .invalidArgument("voice.captureKeepAwake requires enabled."))
                return
            }
            capture.setKeepAwake(flag.boolValue, webView: sourceWebView)
            reply(replyHandler, result: NSNull())
        default:
            guard request.params.count == 1, let take = NativeHoldCapture.isValidTake(request.params["take"]) else {
                reply(replyHandler, error: .invalidArgument("voice.captureStop requires take."))
                return
            }
            capture.stop(take: take)
            reply(replyHandler, result: NSNull())
        }
    }

    private func reply(
        _ replyHandler: @escaping (Any?, String?) -> Void,
        result: Any
    ) {
        replyHandler(
            [
                "ok": true,
                "result": result,
            ],
            nil
        )
    }

    private func reply(
        _ replyHandler: @escaping (Any?, String?) -> Void,
        error: NativeBridgeError
    ) {
        replyHandler(
            [
                "ok": false,
                "error": error.jsonObject,
            ],
            nil
        )
    }

    private func impactStyle(_ rawValue: String) -> UIImpactFeedbackGenerator.FeedbackStyle? {
        switch rawValue {
        case "light":
            return .light
        case "medium":
            return .medium
        case "heavy":
            return .heavy
        case "soft":
            return .soft
        case "rigid":
            return .rigid
        default:
            return nil
        }
    }

    private func notificationType(
        _ rawValue: String
    ) -> UINotificationFeedbackGenerator.FeedbackType? {
        switch rawValue {
        case "success":
            return .success
        case "warning":
            return .warning
        case "error":
            return .error
        default:
            return nil
        }
    }

    private func microphonePermissionState() -> String {
        (voicePermission?.state() ?? NativeVoicePermissionRequester.systemState()).rawValue
    }
}

/// Coalesces in-App microphone permission prompts (`voice.requestPermission`).
///
/// Asks the system only when record permission is undetermined, the App is
/// active in front, and App Lock is not covering the page. Concurrent calls
/// that arrive while a question is already in flight join it before checking
/// active/covered state, because iOS moves the App to `.inactive` (and App
/// Lock may cover the App Switcher snapshot) while the system alert is up.
@MainActor
final class NativeVoicePermissionRequester {
    static let shared = NativeVoicePermissionRequester()

    enum State: String, Equatable {
        case granted
        case denied
        case prompt
    }

    private let currentState: @MainActor () -> State
    private let isActive: @MainActor () -> Bool
    private let isCovered: @MainActor () -> Bool
    private let askSystem: (@escaping @Sendable (Bool) -> Void) -> Void
    private var waiters: [@MainActor (State) -> Void] = []

    init(
        currentState: @escaping @MainActor () -> State = { NativeVoicePermissionRequester.systemState() },
        isActive: @escaping @MainActor () -> Bool = { UIApplication.shared.applicationState == .active },
        isCovered: @escaping @MainActor () -> Bool = { AppLockBridge.current?.isCovered ?? false },
        askSystem: @escaping (@escaping @Sendable (Bool) -> Void) -> Void = { completion in
            AVAudioApplication.requestRecordPermission(completionHandler: completion)
        }
    ) {
        self.currentState = currentState
        self.isActive = isActive
        self.isCovered = isCovered
        self.askSystem = askSystem
    }

    static func systemState() -> State {
        switch AVAudioApplication.shared.recordPermission {
        case .granted:
            return .granted
        case .denied:
            return .denied
        case .undetermined:
            return .prompt
        @unknown default:
            return .prompt
        }
    }

    func state() -> State {
        currentState()
    }

    func request(
        completion: @escaping @MainActor (State) -> Void
    ) {
        let state = currentState()
        guard state == .prompt else {
            completion(state)
            return
        }
        if !waiters.isEmpty {
            waiters.append(completion)
            return
        }
        guard isActive(), !isCovered() else {
            completion(.prompt)
            return
        }
        waiters.append(completion)
        askSystem { [weak self] granted in
            Task { @MainActor in
                guard let self else { return }
                let resolved: State = granted ? .granted : self.currentState()
                let pending = self.waiters
                self.waiters = []
                for waiter in pending {
                    waiter(resolved)
                }
            }
        }
    }
}

#if DEBUG
/// DEBUG builds only, and only under `-AvibeLockdownMode 1` (off by default):
/// turns WebKit's Lockdown Mode on for the App's WebViews so hosted simulator
/// runs can exercise the Lockdown Mode surface without a device toggle.
/// Neither this helper nor its launch argument exists in a Release build.
enum DebugLockdownMode {
    static func isEnabled(defaults: UserDefaults = .standard) -> Bool {
        defaults.integer(forKey: "AvibeLockdownMode") == 1
    }

    static func apply(to configuration: WKWebViewConfiguration, defaults: UserDefaults = .standard) {
        if isEnabled(defaults: defaults) {
            configuration.defaultWebpagePreferences.isLockdownModeEnabled = true
        }
    }
}
#endif
