import CryptoKit
import SafariServices
import SwiftUI
import UIKit
import WebKit

/// Content inset adjustment stays with WebKit, which derives it from each
/// document's `viewport-fit`: an ordinary document gets the automatic safe-area
/// inset, and a `viewport-fit=cover` document gets none and reads the insets
/// through `env(safe-area-inset-*)`. A locked Workbench document is a cover
/// document because the bridge script declares it with the lock request.
/// Setting `contentInsetAdjustmentBehavior` here would end WebKit's ownership
/// for the rest of the WebView's life.
@MainActor
final class OuterScrollLockController {
    private struct UnlockedSettings {
        let isScrollEnabled: Bool
        let bounces: Bool
    }

    private weak var webView: WKWebView?
    private var unlockedSettings: UnlockedSettings?
    private(set) var isLocked = false

    init(webView: WKWebView) {
        self.webView = webView
    }

    @discardableResult
    func setLocked(_ locked: Bool) -> Bool {
        guard webView != nil else {
            return false
        }
        apply(locked)
        return true
    }

    func resetForNavigationCommit() {
        apply(false)
    }

    func resetContentOffsetForKeyboardChange() {
        guard isLocked, let webView else {
            return
        }
        resetDocumentViewport(in: webView)
    }

    private func apply(_ locked: Bool) {
        guard let webView else {
            return
        }
        let scrollView = webView.scrollView

        if locked {
            if !isLocked {
                unlockedSettings = UnlockedSettings(
                    isScrollEnabled: scrollView.isScrollEnabled,
                    bounces: scrollView.bounces
                )
            }
            isLocked = true
            scrollView.bounces = false
            resetDocumentViewport(in: webView)
            scrollView.isScrollEnabled = false
            return
        }

        guard isLocked else {
            return
        }
        if let unlockedSettings {
            scrollView.isScrollEnabled = unlockedSettings.isScrollEnabled
            scrollView.bounces = unlockedSettings.bounces
        }
        unlockedSettings = nil
        isLocked = false
    }

    private func resetDocumentViewport(in webView: WKWebView) {
        webView.scrollView.setContentOffset(.zero, animated: false)
        // WebKit can retain the document offset after the native scroll view reaches zero.
        DispatchQueue.main.async { [weak webView] in
            webView?.evaluateJavaScript("window.scrollTo(0, 0)")
        }
    }
}

@MainActor
final class KeyboardViewportLayoutController: NSObject {
    /// The edge a WebView's bottom rests on while no docked keyboard covers it.
    enum BottomEdge {
        /// The container's bottom edge, so the page also covers the Home
        /// indicator strip and reserves it through `env(safe-area-inset-bottom)`.
        case container
        /// The container's safe-area bottom, for content that is not expected
        /// to reserve the Home indicator strip itself.
        case safeArea
    }

    private struct Animation {
        let duration: TimeInterval
        let options: UIView.AnimationOptions
    }

    private weak var containerView: UIView?
    private let bottomEdge: BottomEdge
    let bottomConstraint: NSLayoutConstraint
    private var keyboardFrameInScreenCoordinates: CGRect?
    private var keyboardFrameWindowBounds: CGRect?

    init(
        contentView: UIView,
        containerView: UIView,
        bottomEdge: BottomEdge
    ) {
        self.containerView = containerView
        self.bottomEdge = bottomEdge
        switch bottomEdge {
        case .container:
            bottomConstraint = contentView.bottomAnchor.constraint(
                equalTo: containerView.bottomAnchor
            )
        case .safeArea:
            bottomConstraint = contentView.bottomAnchor.constraint(
                equalTo: containerView.safeAreaLayoutGuide.bottomAnchor
            )
        }
        super.init()
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(keyboardFrameWillChange(_:)),
            name: UIResponder.keyboardWillChangeFrameNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(keyboardFrameWillChange(_:)),
            name: UIResponder.keyboardWillHideNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(applicationDidEnterBackground),
            name: UIApplication.didEnterBackgroundNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(applicationWillEnterForeground),
            name: UIApplication.willEnterForegroundNotification,
            object: nil
        )
    }

    deinit {
        NotificationCenter.default.removeObserver(self)
    }

    func refreshForContainerGeometryChange() {
        guard let containerView else {
            return
        }
        let currentWindowBounds = containerView.window?.bounds
        if keyboardFrameInScreenCoordinates != nil,
           keyboardFrameWindowBounds != currentWindowBounds {
            clearKeyboardFrame()
        }
        applyKeyboardFrame(animation: nil)
    }

    @objc
    private func keyboardFrameWillChange(_ notification: Notification) {
        guard let containerView else {
            return
        }
        keyboardFrameInScreenCoordinates = (
            notification.userInfo?[UIResponder.keyboardFrameEndUserInfoKey]
                as? NSValue
        )?.cgRectValue
        keyboardFrameWindowBounds = containerView.window?.bounds
        applyKeyboardFrame(animation: animation(from: notification))
    }

    @objc
    private func applicationDidEnterBackground() {
        refreshForContainerGeometryChange()
    }

    @objc
    private func applicationWillEnterForeground() {
        refreshForContainerGeometryChange()
    }

    private func clearKeyboardFrame() {
        keyboardFrameInScreenCoordinates = nil
        keyboardFrameWindowBounds = nil
    }

    private func applyKeyboardFrame(animation: Animation?) {
        guard let containerView else {
            return
        }
        let convertedFrame = keyboardFrameInScreenCoordinates.flatMap { frame in
            containerView.window?.screen.coordinateSpace.convert(
                frame,
                to: containerView
            )
        }
        let overlap = Self.dockedOverlap(
            keyboardFrame: convertedFrame,
            bounds: containerView.bounds,
            safeAreaInsets: containerView.safeAreaInsets,
            bottomEdge: bottomEdge
        )
        let constant = -overlap
        guard abs(bottomConstraint.constant - constant) > 0.5 else {
            return
        }
        let changes = { [bottomConstraint] in
            bottomConstraint.constant = constant
        }
        if let animation {
            containerView.layoutIfNeeded()
            guard animation.duration > 0 else {
                changes()
                containerView.layoutIfNeeded()
                return
            }
            UIView.animate(
                withDuration: animation.duration,
                delay: 0,
                options: animation.options,
                animations: {
                    changes()
                    containerView.layoutIfNeeded()
                }
            )
        } else {
            changes()
            containerView.layoutIfNeeded()
        }
    }

    private func animation(from notification: Notification) -> Animation {
        let duration = (
            notification.userInfo?[UIResponder.keyboardAnimationDurationUserInfoKey]
                as? NSNumber
        )?.doubleValue ?? 0
        let curve = (
            notification.userInfo?[UIResponder.keyboardAnimationCurveUserInfoKey]
                as? NSNumber
        )?.uintValue ?? UInt(UIView.AnimationCurve.easeInOut.rawValue)
        let curveOptions = UIView.AnimationOptions(rawValue: curve << 16)
        return Animation(
            duration: duration,
            options: curveOptions.union([
                .allowUserInteraction,
                .beginFromCurrentState,
            ])
        )
    }

    /// A frame counts as docked when it covers the safe-area bottom, whichever
    /// edge the content rests on; floating and undocked frames never move it.
    /// The overlap is measured from that resting edge, so a docked keyboard
    /// always ends the content at the keyboard's top.
    private static func dockedOverlap(
        keyboardFrame: CGRect?,
        bounds: CGRect,
        safeAreaInsets: UIEdgeInsets,
        bottomEdge: BottomEdge
    ) -> CGFloat {
        guard let keyboardFrame, !keyboardFrame.isNull else {
            return 0
        }
        let safeAreaMinX = bounds.minX + safeAreaInsets.left
        let safeAreaMaxX = bounds.maxX - safeAreaInsets.right
        let safeAreaMinY = bounds.minY + safeAreaInsets.top
        let safeAreaBottom = bounds.maxY - safeAreaInsets.bottom
        let overlapsHorizontally = keyboardFrame.maxX > safeAreaMinX
            && keyboardFrame.minX < safeAreaMaxX
        let coversSafeAreaBottom = keyboardFrame.minY < safeAreaBottom
            && keyboardFrame.maxY >= safeAreaBottom
        guard overlapsHorizontally, coversSafeAreaBottom else {
            return 0
        }
        let restingBottom: CGFloat
        switch bottomEdge {
        case .container:
            restingBottom = bounds.maxY
        case .safeArea:
            restingBottom = safeAreaBottom
        }
        return min(
            max(restingBottom - keyboardFrame.minY, 0),
            max(restingBottom - safeAreaMinY, 0)
        )
    }
}

/// How far an installed WebView reaches vertically. Both edges follow one
/// fact, whether the page reserves the safe areas itself, because a document
/// does that only by declaring `viewport-fit=cover`, which applies to every
/// edge at once. A mixed extent would leave one edge unreserved or reserved
/// twice.
enum WebViewExtent {
    /// The container's top and bottom: the page draws behind the status bar
    /// and the Home indicator and reserves them through `env()`.
    case container
    /// The container's safe-area top and bottom, for documents the shell
    /// does not expect to reserve the safe areas.
    case safeArea

    var bottomEdge: KeyboardViewportLayoutController.BottomEdge {
        switch self {
        case .container:
            return .container
        case .safeArea:
            return .safeArea
        }
    }
}

@MainActor
final class WebViewFactory {
    private let instanceOrigin: WebOrigin
    private let websiteDataStore: WKWebsiteDataStore
    private let setAccountActionAvailable: (WKWebView, Bool) -> Bool
    private let historyDidChange: (WKWebView) -> Bool
    private let colorSchemeDidChange: (WKWebView, PageColorScheme?) -> Bool
    private let showAccount: () -> Void
    private let showAccountRoot: () -> Void
    private let showInstances: () -> Void
    private let instanceName: () -> String?
    private let liveActivity: LiveActivityAction
    private let healthConnect: HealthConnectAction
    private let openShowInSafari: (WKWebView, URL) -> Bool
    private let showShare = ShowShareCoordinator.shared
    private let instanceID: () -> String?
    private let deviceID: () -> String?
    private let deviceDescription: () -> [String: Any]?
    private let healthBindingTicket: @MainActor () async -> String?
    private let directStatus: DirectStatusProvider?
    private let networkStatus: NetworkStatusProvider?
    private let directHandover: DirectHandoverProvider?
    private let directPreference: DirectPreferenceProvider?
    private let directPageDiagnostics: DirectPageDiagnosticsProvider?
    private let pushCoordinator: NativePushCoordinator?
    private let pushOpenedAck: (String, WebOrigin) -> Bool
    private let setBadgeCount: (Int, WebOrigin) -> Bool
    private let reconcileNotifications: (NotificationReconcile, WebOrigin) -> Bool
    private let systemScheduleAdmission: (WKWebView, WebOrigin) -> SystemScheduleAdmission?
    private let systemScheduleCapabilities: (
        WKWebView,
        WebOrigin
    ) -> [String: Any]?
    private let systemScheduleRequest: (
        WKWebView,
        SystemScheduleRequest,
        SystemScheduleAdmission
    ) async -> [String: Any]?
    private let systemScheduleCancel: (
        WKWebView,
        SystemScheduleCancelRequest,
        SystemScheduleAdmission
    ) async -> [String: Any]?
    private let deviceLinkAdmission: (WKWebView, WebOrigin) -> DeviceLinkAdmission?
    private let deviceLinkEnabled: Bool
    private var outerScrollLockControllers: [
        ObjectIdentifier: OuterScrollLockController
    ] = [:]
    private var keyboardViewportLayoutControllers: [
        ObjectIdentifier: KeyboardViewportLayoutController
    ] = [:]
    let selectionTouchForwarder: SelectionEndGuard.TouchForwarder
    private let onComposerBottomInset: (@MainActor (WKWebView, ComposerBottomInset.Update) -> Void)?
    private lazy var nativeConfiguration = NativeBridgeConfiguration.make(
        instanceOrigin: instanceOrigin,
        websiteDataStore: websiteDataStore,
        setOuterScrollLocked: { [weak self] webView, locked in
            self?.setOuterScrollLocked(locked, in: webView) ?? false
        },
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
        pushStatus: { [weak self] vapidPublicKey, origin in
            guard let coordinator = self?.pushCoordinator else {
                return ["state": "unavailable"]
            }
            return try await coordinator.status(
                vapidPublicKey: vapidPublicKey,
                instanceOrigin: origin.serialized
            )
        },
        pushSubscribe: { [weak self] vapidPublicKey, forceResubscribe, origin in
            guard let coordinator = self?.pushCoordinator else {
                throw NativePushError.unavailable
            }
            return try await coordinator.subscribe(
                vapidPublicKey: vapidPublicKey,
                instanceOrigin: origin.serialized,
                forceReplacement: forceResubscribe
            )
        },
        pushUnsubscribe: { [weak self] origin in
            guard let coordinator = self?.pushCoordinator else {
                throw NativePushError.unavailable
            }
            return try await coordinator.unsubscribe(
                instanceOrigin: origin.serialized
            ).jsonObject
        },
        pushOpenedAck: { [weak self] id, origin in
            self?.pushOpenedAck(id, origin) ?? false
        },
        setBadgeCount: { [weak self] count, origin in
            self?.setBadgeCount(count, origin) ?? false
        },
        reconcileNotifications: { [weak self] reconcile, origin in
            self?.reconcileNotifications(reconcile, origin) ?? false
        },
        systemScheduleAdmission: { [weak self] webView, origin in
            self?.systemScheduleAdmission(webView, origin)
        },
        systemScheduleCapabilities: { [weak self] webView, origin in
            self?.systemScheduleCapabilities(webView, origin)
        },
        systemScheduleRequest: { [weak self] webView, request, origin in
            await self?.systemScheduleRequest(webView, request, origin)
        },
        systemScheduleCancel: { [weak self] webView, request, origin in
            await self?.systemScheduleCancel(webView, request, origin)
        },
        deviceLinkAdmission: { [weak self] webView, origin in
            self?.deviceLinkAdmission(webView, origin)
        },
        deviceLinkEnabled: deviceLinkEnabled,
        onSelectionFollow: { [weak self] webView, seq, mode in
            self?.selectionTouchForwarder.follow(seq: seq, mode: mode, in: webView)
        },
        onComposerBottomInset: { [weak self] webView, update in
            self?.onComposerBottomInset?(webView, update)
        }
    )

    init(
        instanceOrigin: WebOrigin,
        websiteDataStore: WKWebsiteDataStore,
        openShowInSafari: @escaping (WKWebView, URL) -> Bool = { _, _ in false },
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
        pushOpenedAck: @escaping (String, WebOrigin) -> Bool = { _, _ in false },
        setBadgeCount: @escaping (Int, WebOrigin) -> Bool = { _, _ in false },
        reconcileNotifications: @escaping (NotificationReconcile, WebOrigin) -> Bool = { _, _ in false },
        systemScheduleAdmission: @escaping (WKWebView, WebOrigin) -> SystemScheduleAdmission? = { _, _ in nil },
        systemScheduleCapabilities: @escaping (
            WKWebView,
            WebOrigin
        ) -> [String: Any]? = { _, _ in nil },
        systemScheduleRequest: @escaping (
            WKWebView,
            SystemScheduleRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]? = { _, _, _ in nil },
        systemScheduleCancel: @escaping (
            WKWebView,
            SystemScheduleCancelRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]? = { _, _, _ in nil },
        deviceLinkAdmission: @escaping (WKWebView, WebOrigin) -> DeviceLinkAdmission? = { _, _ in nil },
        deviceLinkEnabled: Bool = DeviceChannelRelease.shipsV1,
        pushCoordinator: NativePushCoordinator? = nil,
        selectionTouchForwarder: SelectionEndGuard.TouchForwarder? = nil,
        onComposerBottomInset: (@MainActor (WKWebView, ComposerBottomInset.Update) -> Void)? = nil
    ) {
        self.instanceOrigin = instanceOrigin
        self.websiteDataStore = websiteDataStore
        self.openShowInSafari = openShowInSafari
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
        self.pushOpenedAck = pushOpenedAck
        self.setBadgeCount = setBadgeCount
        self.reconcileNotifications = reconcileNotifications
        self.systemScheduleAdmission = systemScheduleAdmission
        self.systemScheduleCapabilities = systemScheduleCapabilities
        self.systemScheduleRequest = systemScheduleRequest
        self.systemScheduleCancel = systemScheduleCancel
        self.deviceLinkAdmission = deviceLinkAdmission
        self.deviceLinkEnabled = deviceLinkEnabled
        self.pushCoordinator = pushCoordinator
        self.selectionTouchForwarder = selectionTouchForwarder ?? SelectionEndGuard.TouchForwarder()
        self.onComposerBottomInset = onComposerBottomInset
    }

    func makeWebView<Delegate: WKNavigationDelegate & WKUIDelegate>(
        configuration: WKWebViewConfiguration? = nil,
        delegate: Delegate
    ) -> WKWebView {
        let webView = WKWebView(
            frame: .zero,
            configuration: configuration ?? nativeConfiguration
        )
        webView.navigationDelegate = delegate
        webView.uiDelegate = delegate
        webView.translatesAutoresizingMaskIntoConstraints = false
        #if DEBUG
        webView.isInspectable = true
        #endif
        outerScrollLockControllers[ObjectIdentifier(webView)] =
            OuterScrollLockController(webView: webView)
        FormAccessoryBar.hide(in: webView)
        // A configuration is given for a window a page opens, and only then.
        DirectWebViewRegistry.shared.register(webView, as: configuration == nil ? .runtime : .child)
        if configuration != nil {
            // Another document of the instance: nothing reads ahead of the
            // yes beside one that has given no word.
            directPreference?.writesHeld?(instanceOrigin, false)
        }
        return webView
    }

    /// Pins `webView` between the container's safe-area sides, from the top
    /// `extent` names to its bottom, which also ends at a docked keyboard's
    /// top.
    @discardableResult
    func install(
        _ webView: WKWebView,
        in containerView: UIView,
        extent: WebViewExtent
    ) -> [NSLayoutConstraint] {
        precondition(isManaging(webView))
        containerView.addSubview(webView)
        let keyboardViewportLayoutController =
            KeyboardViewportLayoutController(
                contentView: webView,
                containerView: containerView,
                bottomEdge: extent.bottomEdge
            )
        keyboardViewportLayoutControllers[ObjectIdentifier(webView)] =
            keyboardViewportLayoutController
        let topAnchor: NSLayoutYAxisAnchor
        switch extent {
        case .container:
            topAnchor = containerView.topAnchor
        case .safeArea:
            topAnchor = containerView.safeAreaLayoutGuide.topAnchor
        }
        let constraints = [
            webView.topAnchor.constraint(equalTo: topAnchor),
            webView.leadingAnchor.constraint(
                equalTo: containerView.safeAreaLayoutGuide.leadingAnchor
            ),
            webView.trailingAnchor.constraint(
                equalTo: containerView.safeAreaLayoutGuide.trailingAnchor
            ),
            keyboardViewportLayoutController.bottomConstraint,
        ]
        NSLayoutConstraint.activate(constraints)
        keyboardViewportLayoutController.refreshForContainerGeometryChange()
        return constraints
    }

    @discardableResult
    func setOuterScrollLocked(_ locked: Bool, in webView: WKWebView) -> Bool {
        outerScrollLockControllers[ObjectIdentifier(webView)]?.setLocked(locked)
            ?? false
    }

    func resetForNavigationCommit(in webView: WKWebView) {
        showShare.cancel(in: webView)
        selectionTouchForwarder.reset(for: webView)
        outerScrollLockControllers[
            ObjectIdentifier(webView)
        ]?.resetForNavigationCommit()
    }

    func resetLockedContentOffsetsForKeyboardChange() {
        for controller in outerScrollLockControllers.values {
            controller.resetContentOffsetForKeyboardChange()
        }
    }

    func refreshKeyboardViewportLayouts() {
        for controller in keyboardViewportLayoutControllers.values {
            controller.refreshForContainerGeometryChange()
        }
    }

    func refreshKeyboardViewportLayout(for webView: WKWebView) {
        keyboardViewportLayoutControllers[
            ObjectIdentifier(webView)
        ]?.refreshForContainerGeometryChange()
    }

    func unregister(_ webView: WKWebView) {
        showShare.cancel(in: webView)
        selectionTouchForwarder.reset(for: webView)
        outerScrollLockControllers.removeValue(forKey: ObjectIdentifier(webView))
        keyboardViewportLayoutControllers.removeValue(
            forKey: ObjectIdentifier(webView)
        )
    }

    func isManaging(_ webView: WKWebView) -> Bool {
        outerScrollLockControllers[ObjectIdentifier(webView)] != nil
    }
}

final class WebViewController: UIViewController {
    private struct PopupRecord {
        let webView: WKWebView
        let controller: PopupWebViewController
        let navigationController: UINavigationController
        let parentIdentifier: ObjectIdentifier
    }

    private struct DownloadContext {
        let sourceOrigin: WebOrigin?
        let trustedMainFrame: Bool
        var attachment: AttachmentAttempt?
    }

    private struct AttachmentAttempt {
        let id: String
        let url: URL
        let document: UInt64

        static func id(in url: URL) -> String? {
            guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
                  parts.user == nil, parts.password == nil,
                  parts.percentEncodedPath.range(of: #"^/api/media/[A-Za-z0-9_-]+$"#, options: .regularExpression) != nil,
                  let query = parts.queryItems,
                  query.contains(where: { $0.name == "download" && $0.value == "1" })
            else { return nil }
            let markers = query.filter { $0.name == "avibe_attempt" }
            guard markers.count == 1, let id = markers.first?.value,
                  id.utf8.count == 32,
                  id.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) })
            else { return nil }
            return id
        }
    }

    private final class PendingJavaScriptDialog {
        let webViewIdentifier: ObjectIdentifier
        weak var alert: UIAlertController?
        let cancel: () -> Void

        init(
            webViewIdentifier: ObjectIdentifier,
            alert: UIAlertController,
            cancel: @escaping () -> Void
        ) {
            self.webViewIdentifier = webViewIdentifier
            self.alert = alert
            self.cancel = cancel
        }
    }

    private let instanceOrigin: WebOrigin
    private let navigationPolicy: NavigationPolicy
    private let didStartLoading: () -> Void
    private let didFinishLoading: () -> Void
    private let didFailLoading: () -> Void
    private let runtimeNavigationChanged: (RuntimeNavigationEvent) -> Void
    /// The instance's last page (`RuntimePageCache`): shown at once on the
    /// first load, and refreshed after each live load.
    private let pageCache: RuntimePageCacheAccess?
    /// A same-origin URL the first load goes to instead of the root (a
    /// reopen where the page was); asked once, at that load.
    private let startURL: () -> URL?
    /// A page shown from the cache reached its instance.
    private let cachedPageConnected: () -> Void
    private let cachedPageKeepsShell: () -> Void
    private let composerBottomInsetChanged: (CGFloat) -> Void
    private var observesComposerBottomInset = false
    private var lastComposerMeasurement: ComposerBottomInset.Measurement?
    private var lastPublishedComposerBottomPadding: CGFloat = ComposerBottomInset.fallbackBottomPadding
    private var pendingComposerBottomPadding: CGFloat?
    private var composerBottomPaddingDeliveryScheduled = false
    /// The page shown from the cache is uncovered (it keeps its shell while
    /// the instance cannot be reached): a live navigation from it leaves it
    /// only once a document replaces it.
    private var cachedPageUncovered = false
    /// The cached navigation in flight or shown, until a live one starts.
    private var cachedNavigation: WKNavigation? {
        didSet { cachedPageMatchEpoch = nil }
    }
    /// The navigation generation whose committed primary document is
    /// positively the instance's live Workbench page: a main-frame 200 for
    /// a Workbench URL of the instance's origin, reached only through the
    /// instance and avibe.bot's sign-in (`isTrustedNavigationPath`), and no
    /// service worker controlling the document. A document restored
    /// from WebKit's back-forward cache gets no response, so never counts.
    private var primaryDocumentVerifiedEpoch: Int?
    /// The primary navigation in progress: its main-frame response was a
    /// Workbench 200 of the instance (`decidePolicyFor navigationResponse`),
    /// the URLs it passed through (where it started, then each main-frame
    /// request WebKit asked about, redirects included; nil once not known)
    /// and how many server redirects it took.
    private var primaryResponseVerified = false
    private var primaryNavigationHops: [URL]?
    private var primaryNavigationRedirects = 0
    /// The navigation generation in which the page shown from the cache was
    /// found to be exactly what the instance serves now at its URL
    /// (`checkCachedPageIsCurrent`): a fresh 200, no redirect, the same
    /// bytes and security headers. Any later navigation voids it.
    private var cachedPageMatchEpoch: Int?
    /// The primary WebView shows a live document of the instance, or the
    /// cached one its instance positively confirmed in this navigation
    /// generation. Neither the cached page connecting nor the absence of a
    /// reported mismatch counts (#4510, the device link's admission).
    var hasLivePrimaryDocument: Bool {
        primaryDocumentVerifiedEpoch == systemScheduleNavigationEpoch
            || (cachedNavigation != nil && cachedPageMatchEpoch == systemScheduleNavigationEpoch)
    }

    /// The response header only the instance's Workbench document carries
    /// (set by the instance on its Workbench HTML, never by page content).
    static let workbenchHeader = "X-Avibe-Workbench"

    /// The instance's own Workbench document: a 200 HTML answer carrying the
    /// instance's Workbench mark, for a Workbench URL of the instance.
    static func isWorkbenchResponse(status: Int?, url: URL?, headers: [String: String], of origin: WebOrigin) -> Bool {
        let lowered = Dictionary(headers.map { ($0.key.lowercased(), $0.value) }, uniquingKeysWith: { first, _ in first })
        guard status == 200, let url, isWorkbenchURL(url, of: origin),
              lowered[workbenchHeader.lowercased()] == "1",
              lowered["content-type"]?.lowercased().hasPrefix("text/html") == true
        else {
            return false
        }
        return true
    }

    /// A navigation's way to its document counts toward a live one only when
    /// every URL on it (the start and each redirect's target) is the
    /// instance's own origin or avibe.bot's sign-in: the instance's sign-in
    /// handshake. Any other hop, or a way not fully seen (one hop per
    /// redirect plus the start), does not.
    static func isTrustedNavigationPath(
        _ hops: [URL]?, redirects: Int, of origin: WebOrigin, policy: NavigationPolicy
    ) -> Bool {
        guard let hops, hops.count == redirects + 1 else { return false }
        return hops.allSatisfy { url in
            WebOrigin(url: url, requiresHTTPS: false) == origin || policy.destination(for: url) == .authentication
        }
    }

    /// A Workbench page of the instance: its origin, and not a Show page,
    /// a published page or an API answer.
    static func isWorkbenchURL(_ url: URL, of origin: WebOrigin) -> Bool {
        guard WebOrigin(url: url, requiresHTTPS: false) == origin else { return false }
        let path = url.path
        for prefix in ["/show", "/p", "/api"] where path == prefix || path.hasPrefix(prefix + "/") {
            return false
        }
        return true
    }

    /// Whether a service worker controls the primary document, asked in the
    /// App's own content world so the page cannot answer for itself.
    private static let controlledScript = "return Boolean(navigator.serviceWorker && navigator.serviceWorker.controller);"

    /// The instance's own version answer, fresh and uncached, read from the
    /// primary document in the App's content world.
    private static let versionScript = """
        if (navigator.serviceWorker && navigator.serviceWorker.controller) return null;
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 5000);
        try {
          const response = await fetch('/api/version', {
            cache: 'no-store', credentials: 'same-origin', redirect: 'manual', signal: controller.signal
          });
          if (response.status !== 200 || response.redirected || response.type !== 'basic') return null;
          const body = await response.json();
          if (!body || typeof body !== 'object' || Array.isArray(body) || typeof body.current !== 'string') return null;
          return Object.prototype.hasOwnProperty.call(body, 'device_channel') ? 'v1' : 'legacy';
        } catch (error) {
          return null;
        } finally {
          clearTimeout(timer);
        }
        """

    /// The navigation generation the primary document is in, while it is a
    /// verified live document of the instance; nil otherwise.
    var verifiedDocumentEpoch: Int? {
        hasLivePrimaryDocument && !isInvalidatedForAccountTransition ? systemScheduleNavigationEpoch : nil
    }

    /// Positive evidence that the instance behind the verified primary
    /// document speaks no device channel (#4510 D1): its own fresh version
    /// answer, a 200 JSON object naming its version and no `device_channel`.
    /// True for that evidence, false for a v1 answer, nil when there is no
    /// answer to trust (silence, a timeout, a redirect, an error, a cached
    /// or unverified document, a worker, or a change of document meanwhile).
    func legacyVersionEvidence() async -> Bool? {
        guard let epoch = verifiedDocumentEpoch, let webView = retainedWebView else { return nil }
        let answer = try? await webView.callAsyncJavaScript(
            Self.versionScript, contentWorld: Self.pageCacheWorld
        ) as? String
        guard retainedWebView === webView, verifiedDocumentEpoch == epoch else { return nil }
        switch answer {
        case "legacy": return true
        case "v1": return false
        default: return nil
        }
    }
    /// Whether the primary WebView has had a live document of the instance.
    private var hasLoadedLive = false
    /// The cache serves only a runtime's first load (not a reload after the
    /// web content process ended).
    private var hasUsedCache = false
    private var hasAskedStartURL = false
    /// The page shown from the cache, to compare with the instance's own
    /// once it answers.
    private var shownCachedPage: RuntimeCachedPage?
    /// The live navigation response's headers, for the capture after it.
    private var liveDocumentHeaders: [String: String]?
    /// The cached page turned out to be another build than the instance's:
    /// the live page replaces it once the load gate is open (held meanwhile,
    /// as `hasPendingAutoLoad` holds a load).
    private var hasPendingStaleReplacement = false
    /// Until when a held replacement may still be made: `staleReplacementWindow`
    /// from the instance's answer. Past it, it is given up for this launch.
    private var staleReplacementDeadline: ContinuousClock.Instant?
    /// How long after the instance answered a held replacement may still be
    /// made (Product, 11-29). A replacement made later would come in the
    /// middle of use.
    static let staleReplacementWindow: Duration = .seconds(15)
    /// The live navigation replacing a stale cached page. Until it commits,
    /// the cached page stays on screen; a failure leaves it as it was.
    private var staleReplacementNavigation: WKNavigation?
    /// The primary main-frame navigation currently in flight, remembered at
    /// `didStartProvisionalNavigation` so `decidePolicyFor navigationResponse`
    /// (which carries no `WKNavigation`) can test identity against
    /// `staleReplacementNavigation`.
    private weak var activePrimaryNavigation: WKNavigation?
    /// Instance builds (origin and the page's digest) whose stale cached page
    /// this process has replaced once: never twice for the same build in a
    /// launch, whatever happens to the replacement.
    private static var replacedStaleBuilds: Set<String> = []
    private var cachedPageProbe: Task<Void, Never>?
    private static let pageCacheWorld = WKContentWorld.world(name: "avibe-page-cache")
    private let accountFallbackVisibilityChanged: (Bool) -> Void
    private let pageColorSchemeChanged: (PageColorScheme?) -> Void
    private var reportedPageColorScheme: PageColorScheme?
    private var primaryLoadFailed = false
    private var primaryNavigationDestination: NavigationDestination?
    /// The scheme of the primary page on screen, or nil while it is unknown
    /// or the load-failure view covers it. It drives the status bar, the
    /// primary WebView's tint color, and the native chrome only; the WebViews
    /// keep the system appearance, so a page that follows the system never
    /// sees its own report come back.
    private(set) var pageColorScheme: PageColorScheme?
    private var websiteDataStore: WKWebsiteDataStore?
    private let showAccount: () -> Void
    private let showAccountRoot: () -> Void
    private let showInstances: () -> Void
    /// The App's own sign-in screen, for a Google, GitHub or Apple sign-in tapped inside the page.
    private let showSignIn: () -> Void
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
    private let directPageDiagnostics: DirectPageDiagnosticsProvider?
    private let initialLoadReason: () -> DirectPathUse.PageLoadReason
    private let isForeground: () -> Bool
    private let onInstancePageLoad: ((DirectPathUse.PageLoadReason, Bool) -> Void)?
    /// Whether this runtime's WebView may be loaded now; `nil` without a
    /// direct transport, which loads as before.
    private let directLoadGate: DirectLoadGateProvider?
    /// Told synchronously at each load of the instance this controller
    /// starts, after the gate let it through (`DirectOnlyControlling`).
    private let directInstanceLoad: DirectInstanceLoadNote?
    /// An automatic load of the instance (the first load, or the reload
    /// after the web content process ended) that met a held gate. One bit,
    /// not a queue: repeated requests coalesce, and it is consumed before
    /// the one load it stands for.
    private var hasPendingAutoLoad = false
    private var pendingAutoLoadReason: DirectPathUse.PageLoadReason?
    private var nextLoadReason: DirectPathUse.PageLoadReason?
    private var navigationLoadReasons: [ObjectIdentifier: DirectPathUse.PageLoadReason] = [:]
    /// The WebView holds an automatic load for the gate: it has nothing of
    /// the instance on screen until the gate opens.
    var isHoldingAutomaticLoad: Bool { hasPendingAutoLoad }
    private let pushCoordinator: NativePushCoordinator?
    private let pushOpenedAck: (String, WebOrigin) -> Bool
    private let setBadgeCount: (Int, WebOrigin) -> Bool
    private let reconcileNotifications: (NotificationReconcile, WebOrigin) -> Bool
    private let systemScheduleAdmission: (WebOrigin) -> SystemScheduleAdmission?
    private let systemScheduleCapabilities: (WebOrigin) -> [String: Any]?
    private let systemScheduleRequest: (
        SystemScheduleRequest,
        SystemScheduleAdmission
    ) async -> [String: Any]?
    private let systemScheduleCancel: (
        SystemScheduleCancelRequest,
        SystemScheduleAdmission
    ) async -> [String: Any]?
    private let deviceLinkAdmission: (WebOrigin) -> DeviceLinkAdmission?
    /// Whether this App announces the device channel: the App's own switch
    /// (`AppModel.deviceChannelEnabled`), so the bridge never differs from it.
    let deviceLinkEnabled: Bool
    private var popupRecords: [ObjectIdentifier: PopupRecord] = [:]
    private var activeDownloads: [ObjectIdentifier: WKDownload] = [:]
    private var downloadContexts: [ObjectIdentifier: DownloadContext] = [:]
    private var attachmentDocument: UInt64 = 0
    private var attachmentObservers: [ObjectIdentifier: Task<Void, Never>] = [:]
    private var downloadDestinations: [ObjectIdentifier: URL] = [:]
    private var cancelledDownloads: Set<ObjectIdentifier> = []
    private var pendingDownloadedFiles: [URL] = []
    private var isPresentingDownloadedFile = false
    private var pendingDialogs: [UUID: PendingJavaScriptDialog] = [:]
    private var dialogIdentifiersByWebView: [ObjectIdentifier: Set<UUID>] = [:]
    private var isInvalidatedForAccountTransition = false
    private var accountActionAvailable = false
    private var primaryNavigationInProgress = false
    private let systemScheduleWebViewIdentity = UUID()
    private var systemScheduleNavigationEpoch = 0
    /// One Runtime settlement is owed for the current primary main-frame
    /// navigation or policy action. Every terminal delegate exit claims this
    /// bit before notifying AppModel, so policy cancellation and its later
    /// `NSURLErrorCancelled` callback cannot both settle the same attempt.
    private var primaryNavigationNeedsSettlement = false
    /// WebKit can report the same dead WebContent process more than once
    /// before the replacement navigation starts. Only the first report owns
    /// the restart settlement.
    private var primaryWebContentTerminationHandled = false
    private var accountFallbackWorkItem: DispatchWorkItem?
    private var primaryURLObservation: NSKeyValueObservation?
    private var primaryBackItemObservation: NSKeyValueObservation?
    private var primaryCurrentItemObservation: NSKeyValueObservation?
    private var blockedBackForwardNavigation = false
    private var downloadedFilePresentationWorkItem: DispatchWorkItem?
    private var retainedWebViewFactory: WebViewFactory?
    private var retainedWebView: WKWebView?
    private func makeWebViewFactory() -> WebViewFactory {
        if let retainedWebViewFactory {
            return retainedWebViewFactory
        }
        guard let websiteDataStore else {
            preconditionFailure("The runtime WebView has been released.")
        }
        let factory = WebViewFactory(
            instanceOrigin: instanceOrigin,
            websiteDataStore: websiteDataStore,
            openShowInSafari: { [weak self] webView, url in
                guard let self, !self.isInvalidatedForAccountTransition,
                      self.mainFrameIsTrusted(in: webView),
                      self.popupPresentationContext(for: webView) != nil else { return false }
                return self.presentExternalURL(url)
            },
            setAccountActionAvailable: { [weak self] sourceWebView, available in
                self?.setAccountActionAvailable(
                    available,
                    from: sourceWebView
                ) ?? false
            },
            historyDidChange: { [weak self] sourceWebView in
                self?.historyDidChange(in: sourceWebView) ?? false
            },
            colorSchemeDidChange: { [weak self] sourceWebView, scheme in
                self?.colorSchemeDidChange(scheme, in: sourceWebView) ?? false
            },
            showAccount: { [weak self] in
                self?.showAccountIfActive()
            },
            showAccountRoot: { [weak self] in
                self?.showAccountRootIfActive()
            },
            showInstances: { [weak self] in
                self?.showInstancesIfActive()
            },
            instanceName: { [weak self] in
                guard let self, !self.isInvalidatedForAccountTransition else { return nil }
                return self.instanceName()
            },
            instanceID: { [weak self] in
                guard let self, !self.isInvalidatedForAccountTransition else { return nil }
                return self.instanceID()
            },
            deviceID: { [weak self] in
                guard let self, !self.isInvalidatedForAccountTransition else { return nil }
                return self.deviceID()
            },
            deviceDescription: { [weak self] in
                guard let self, !self.isInvalidatedForAccountTransition else { return nil }
                return self.deviceDescription()
            },
            healthBindingTicket: { [weak self] in
                guard let self, !self.isInvalidatedForAccountTransition else { return nil }
                return await self.healthBindingTicket()
            },
            directStatus: directStatus,
            networkStatus: networkStatus.map { provider in
                { [weak self] origin in
                    guard let self, !self.isInvalidatedForAccountTransition else { return nil }
                    let status = await provider(origin)
                    guard !self.isInvalidatedForAccountTransition else { return nil }
                    return status
                }
            },
            directHandover: directHandover,
            directPreference: directPreference,
            directPageDiagnostics: directPageDiagnostics,
            liveActivity: { [weak self] request, origin in
                guard let self, !self.isInvalidatedForAccountTransition else { throw NativeBridgeError.forbidden }
                return try await self.liveActivity(request, origin)
            },
            healthConnect: { [weak self] requestID, pairingCode, origin, options in
                guard let self, !self.isInvalidatedForAccountTransition else { return "failed" }
                return await self.healthConnect(requestID, pairingCode, origin, options)
            },
            pushOpenedAck: { [weak self] id, origin in
                self?.pushOpenedAck(id, origin) ?? false
            },
            setBadgeCount: { [weak self] count, origin in
                self?.setBadgeCount(count, origin) ?? false
            },
            reconcileNotifications: { [weak self] reconcile, origin in
                self?.reconcileNotifications(reconcile, origin) ?? false
            },
            systemScheduleAdmission: { [weak self] sourceWebView, origin in
                guard let self, self.isTrustedPrimaryScheduleSource(sourceWebView, origin: origin) else {
                    return nil
                }
                return self.systemScheduleAdmission(origin)
            },
            systemScheduleCapabilities: { [weak self] sourceWebView, origin in
                guard let self,
                      self.isTrustedPrimaryScheduleSource(
                          sourceWebView,
                          origin: origin
                      )
                else {
                    return nil
                }
                return self.systemScheduleCapabilities(origin)
            },
            systemScheduleRequest: { [weak self] _, request, admission in
                await self?.systemScheduleRequest(request, admission)
            },
            systemScheduleCancel: { [weak self] _, request, admission in
                await self?.systemScheduleCancel(request, admission)
            },
            deviceLinkAdmission: { [weak self] sourceWebView, origin in
                // The live primary document only: not a page shown from
                // the cache before its instance confirmed those bytes.
                guard let self, self.hasLivePrimaryDocument,
                      self.isTrustedPrimaryScheduleSource(sourceWebView, origin: origin)
                else {
                    return nil
                }
                return self.deviceLinkAdmission(origin)
            },
            deviceLinkEnabled: deviceLinkEnabled,
            pushCoordinator: pushCoordinator,
            onComposerBottomInset: { [weak self] sourceWebView, update in
                self?.handleComposerBottomInset(update, from: sourceWebView)
            }
        )
        retainedWebViewFactory = factory
        return factory
    }

    private func makePrimaryWebView() -> WKWebView {
        if let retainedWebView {
            return retainedWebView
        }
        let created = makeWebViewFactory().makeWebView(delegate: self)
        retainedWebView = created
        created.tintColor = Self.resolvedWebViewTintColor(for: pageColorScheme)
        observePrimaryNavigationState(created)
        let selectionForwarder = makeWebViewFactory().selectionTouchForwarder
        created.addGestureRecognizer(
            NativeHoldTouchObserver { [weak selectionForwarder] webView, phase, point in
                selectionForwarder?.handle(phase, at: point, in: webView)
            }
        )
        NativeHoldCapture.shared.watch(created)
        return created
    }

    var primaryScheduleWebViewIdentity: UUID? {
        retainedWebView == nil ? nil : systemScheduleWebViewIdentity
    }

    func trustedPrimaryScheduleNavigationEpoch(origin: WebOrigin) -> Int? {
        guard hasTrustedPrimaryScheduleSource(origin: origin) else {
            return nil
        }
        return systemScheduleNavigationEpoch
    }

    /// A document is asked for Health's approval once at a time: a call whose
    /// promise never settles is not asked again in the same navigation.
    private var healthApprovalOutstanding: Int?

    /// The page's own half of Health's signed approval (#4510 D7, part b):
    /// `window.avibeDevice.healthApproval({id, metrics, display_id})`, asked of
    /// the live verified primary document of this instance, in its own world,
    /// and answered within `timeout` or not at all. The document, its
    /// navigation generation and the WebView must be the ones the caller
    /// captured, at the moment the call is handed to WebKit (the same actor
    /// turn as the check) and again when it returns; anything else is no
    /// answer. Only a small, bounded answer leaves the page (the wrapper
    /// returns one bounded string: the approval as JSON,
    /// `source_changed`, or null); the caller validates it again. It is
    /// untrusted and never logged.
    func askPageForHealthApproval(
        origin: WebOrigin, navigationEpoch: Int, webViewIdentity: UUID,
        id: String, metrics: [String], displayID: String, timeout: TimeInterval
    ) async -> Any? {
        func stillTheDocument() -> Bool {
            hasLivePrimaryDocument && primaryScheduleWebViewIdentity == webViewIdentity
                && trustedPrimaryScheduleNavigationEpoch(origin: origin) == navigationEpoch
        }
        guard stillTheDocument(), let webView = retainedWebView, timeout > 0,
              healthApprovalOutstanding != navigationEpoch
        else {
            return nil
        }
        healthApprovalOutstanding = navigationEpoch
        let answer: Any? = await withCheckedContinuation { continuation in
            let once = HealthApprovalOnce(continuation)
            // Handed to WebKit now, in the turn that checked the document.
            webView.callAsyncJavaScript(
                """
                const api = window.avibeDevice;
                if (!api || typeof api.healthApproval !== 'function') { return null; }
                const answer = await api.healthApproval({ id: id, metrics: metrics, display_id: displayID });
                if (answer === null || typeof answer !== 'object') { return null; }
                // Each property is read once, and only a bounded string leaves.
                const keys = Object.keys(answer);
                if (keys.length === 1 && keys[0] === 'error') {
                    return answer.error === 'source_changed' ? 'source_changed' : null;
                }
                if (keys.length !== 2 || !keys.includes('approval') || !keys.includes('expires_at')) { return null; }
                const approval = answer.approval;
                const expiresAt = answer.expires_at;
                if (typeof approval !== 'string' || typeof expiresAt !== 'string'
                    || approval.length > 512 || expiresAt.length > 64) { return null; }
                return JSON.stringify({ approval: approval, expires_at: expiresAt });
                """,
                arguments: ["id": id, "metrics": metrics, "displayID": displayID],
                in: nil, in: .page
            ) { [weak self] result in
                let value = try? result.get()
                Task { @MainActor in
                    if self?.healthApprovalOutstanding == navigationEpoch { self?.healthApprovalOutstanding = nil }
                    once.finish(value)
                }
            }
            // A page that never answers does not hold the caller's lease.
            Task { @MainActor in
                try? await Task.sleep(for: .seconds(timeout))
                once.finish(nil)
            }
        }
        guard stillTheDocument(), retainedWebView === webView else { return nil }
        return answer
    }

    func hasTrustedPrimaryScheduleSource(origin: WebOrigin) -> Bool {
        guard
            !isInvalidatedForAccountTransition,
            !primaryNavigationInProgress,
            let retainedWebView,
            let currentURL = retainedWebView.url,
            WebOrigin(url: currentURL, requiresHTTPS: false) == origin,
            origin == instanceOrigin
        else {
            return false
        }
        return true
    }

    private func isTrustedPrimaryScheduleSource(
        _ webView: WKWebView,
        origin: WebOrigin
    ) -> Bool {
        retainedWebView === webView
            && hasTrustedPrimaryScheduleSource(origin: origin)
    }

    init(
        instanceOrigin: WebOrigin,
        websiteDataStore: WKWebsiteDataStore,
        pushCoordinator: NativePushCoordinator? = nil,
        navigationPolicy: NavigationPolicy? = nil,
        showAccount: @escaping () -> Void = {},
        showAccountRoot: @escaping () -> Void = {},
        showInstances: @escaping () -> Void = {},
        showSignIn: @escaping () -> Void = {},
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
        initialLoadReason: @escaping () -> DirectPathUse.PageLoadReason = { .first },
        isForeground: @escaping () -> Bool = { UIApplication.shared.applicationState != .background },
        onInstancePageLoad: ((DirectPathUse.PageLoadReason, Bool) -> Void)? = nil,
        liveActivity: @escaping LiveActivityAction = { _, _ in throw NativeBridgeError.unsupported },
        healthConnect: @escaping HealthConnectAction = { _, _, _, _ in "failed" },
        directLoadGate: DirectLoadGateProvider? = nil,
        directInstanceLoad: DirectInstanceLoadNote? = nil,
        pushOpenedAck: @escaping (String, WebOrigin) -> Bool = { _, _ in false },
        setBadgeCount: @escaping (Int, WebOrigin) -> Bool = { _, _ in false },
        reconcileNotifications: @escaping (NotificationReconcile, WebOrigin) -> Bool = { _, _ in false },
        systemScheduleAdmission: @escaping (WebOrigin) -> SystemScheduleAdmission? = { _ in nil },
        systemScheduleCapabilities: @escaping (
            WebOrigin
        ) -> [String: Any]? = { _ in nil },
        systemScheduleRequest: @escaping (
            SystemScheduleRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]? = { _, _ in nil },
        systemScheduleCancel: @escaping (
            SystemScheduleCancelRequest,
            SystemScheduleAdmission
        ) async -> [String: Any]? = { _, _ in nil },
        deviceLinkAdmission: @escaping (WebOrigin) -> DeviceLinkAdmission? = { _ in nil },
        deviceLinkEnabled: Bool = DeviceChannelRelease.shipsV1,
        accountFallbackVisibilityChanged: @escaping (Bool) -> Void = { _ in },
        pageColorSchemeChanged: @escaping (PageColorScheme?) -> Void = { _ in },
        runtimeNavigationChanged: @escaping (RuntimeNavigationEvent) -> Void = { _ in },
        pageCache: RuntimePageCacheAccess? = nil,
        startURL: @escaping () -> URL? = { nil },
        cachedPageConnected: @escaping () -> Void = {},
        cachedPageKeepsShell: @escaping () -> Void = {},
        composerBottomInsetChanged: @escaping (CGFloat) -> Void = { _ in },
        didStartLoading: @escaping () -> Void,
        didFinishLoading: @escaping () -> Void,
        didFailLoading: @escaping () -> Void
    ) {
        self.instanceOrigin = instanceOrigin
        self.websiteDataStore = websiteDataStore
        self.pushCoordinator = pushCoordinator
        self.showAccount = showAccount
        self.showAccountRoot = showAccountRoot
        self.showInstances = showInstances
        self.showSignIn = showSignIn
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
        self.initialLoadReason = initialLoadReason
        self.isForeground = isForeground
        self.onInstancePageLoad = onInstancePageLoad
        self.liveActivity = liveActivity
        self.healthConnect = healthConnect
        self.directLoadGate = directLoadGate
        self.directInstanceLoad = directInstanceLoad
        self.navigationPolicy = navigationPolicy
            ?? NavigationPolicy(instanceOrigins: [instanceOrigin])
        self.accountFallbackVisibilityChanged =
            accountFallbackVisibilityChanged
        self.pageColorSchemeChanged = pageColorSchemeChanged
        self.pushOpenedAck = pushOpenedAck
        self.setBadgeCount = setBadgeCount
        self.reconcileNotifications = reconcileNotifications
        self.systemScheduleAdmission = systemScheduleAdmission
        self.systemScheduleCapabilities = systemScheduleCapabilities
        self.systemScheduleRequest = systemScheduleRequest
        self.systemScheduleCancel = systemScheduleCancel
        self.deviceLinkAdmission = deviceLinkAdmission
        self.deviceLinkEnabled = deviceLinkEnabled
        self.didStartLoading = didStartLoading
        self.didFinishLoading = didFinishLoading
        self.didFailLoading = didFailLoading
        self.runtimeNavigationChanged = runtimeNavigationChanged
        self.pageCache = pageCache
        self.startURL = startURL
        self.cachedPageConnected = cachedPageConnected
        self.cachedPageKeepsShell = cachedPageKeepsShell
        self.composerBottomInsetChanged = composerBottomInsetChanged
        super.init(nibName: nil, bundle: nil)
    }

    convenience init(
        instanceOrigin: WebOrigin,
        pushCoordinator: NativePushCoordinator? = nil,
        didStartLoading: @escaping () -> Void,
        didFinishLoading: @escaping () -> Void,
        didFailLoading: @escaping () -> Void
    ) {
        self.init(
            instanceOrigin: instanceOrigin,
            websiteDataStore: .default(),
            pushCoordinator: pushCoordinator,
            didStartLoading: didStartLoading,
            didFinishLoading: didFinishLoading,
            didFailLoading: didFailLoading
        )
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        accountFallbackVisibilityChanged(false)
        guard !isInvalidatedForAccountTransition else {
            return
        }
        let factory = makeWebViewFactory()
        // The instance page spans the status bar and the Home indicator
        // strip; its AppShell reserves them through `env(safe-area-inset-*)`.
        factory.install(
            makePrimaryWebView(),
            in: view,
            extent: .container
        )

        NotificationCenter.default.addObserver(
            self,
            selector: #selector(resetOuterScrollPosition),
            name: UIResponder.keyboardWillChangeFrameNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(askCachedPageInstanceAgain),
            name: UIApplication.willEnterForegroundNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(resetOuterScrollPosition),
            name: UIResponder.keyboardWillHideNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(resetOuterScrollPosition),
            name: UIResponder.keyboardDidChangeFrameNotification,
            object: nil
        )
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(resetOuterScrollPosition),
            name: UIResponder.keyboardDidHideNotification,
            object: nil
        )

        loadConfiguredInstance(reason: initialLoadReason())
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        retainedWebViewFactory?.refreshKeyboardViewportLayouts()
        refreshComposerBottomInset(triggerJS: true)
    }

    override func viewSafeAreaInsetsDidChange() {
        super.viewSafeAreaInsetsDidChange()
        retainedWebViewFactory?.refreshKeyboardViewportLayouts()
        refreshComposerBottomInset(triggerJS: true)
    }

    override func willMove(toParent parent: UIViewController?) {
        if parent == nil {
            cancelAllPendingDialogs()
            discardAllPopups(animated: false)
            cancelAllDownloads()
            discardPendingDownloadedFiles()
        }
        super.willMove(toParent: parent)
    }

    deinit {
        NotificationCenter.default.removeObserver(self)
        accountFallbackWorkItem?.cancel()
        downloadedFilePresentationWorkItem?.cancel()
        retainedWebView?.stopLoading()
        primaryURLObservation?.invalidate()
        primaryBackItemObservation?.invalidate()
        primaryCurrentItemObservation?.invalidate()
        retainedWebView?.navigationDelegate = nil
        retainedWebView?.uiDelegate = nil
        cancelAllPendingDialogs(dismissAlerts: false)
        for record in popupRecords.values {
            record.webView.stopLoading()
            record.webView.navigationDelegate = nil
            record.webView.uiDelegate = nil
        }
        cancelAllDownloads()
        for url in pendingDownloadedFiles {
            removeDownloadedFile(at: url)
        }
    }

    @objc
    private func resetOuterScrollPosition() {
        retainedWebViewFactory?.resetLockedContentOffsetsForKeyboardChange()
        refreshComposerBottomInset(triggerJS: true)
    }

    func setObservesComposerBottomInset(_ observes: Bool) {
        guard observes != observesComposerBottomInset else { return }
        observesComposerBottomInset = observes
        guard !isInvalidatedForAccountTransition else { return }
        if observes {
            if let webView = retainedWebView {
                startComposerBottomInsetObserver(in: webView)
            }
        } else {
            if let webView = retainedWebView {
                webView.evaluateJavaScript(
                    ComposerBottomInset.stopScript,
                    in: nil,
                    in: ComposerBottomInset.contentWorld
                ) { _ in }
            }
            resetComposerBottomInset()
        }
    }

    private func startComposerBottomInsetObserver(in webView: WKWebView) {
        guard observesComposerBottomInset, !isInvalidatedForAccountTransition else { return }
        webView.evaluateJavaScript(
            ComposerBottomInset.startScript,
            in: nil,
            in: ComposerBottomInset.contentWorld
        ) { _ in }
    }

    private func handleComposerBottomInset(
        _ update: ComposerBottomInset.Update,
        from webView: WKWebView
    ) {
        guard
            observesComposerBottomInset,
            acceptsRuntimeCallback(from: webView),
            isPrimaryWebView(webView)
        else {
            return
        }
        switch update {
        case .composer(let measurement):
            lastComposerMeasurement = measurement
        case .absent:
            lastComposerMeasurement = nil
        }
        publishResolvedComposerBottomInset(for: webView)
    }

    private func refreshComposerBottomInset(triggerJS: Bool) {
        guard observesComposerBottomInset, !isInvalidatedForAccountTransition, let webView = retainedWebView else {
            return
        }
        publishResolvedComposerBottomInset(for: webView)
        if triggerJS {
            webView.evaluateJavaScript(
                ComposerBottomInset.measureScript,
                in: nil,
                in: ComposerBottomInset.contentWorld
            ) { _ in }
        }
    }

    private func publishResolvedComposerBottomInset(for webView: WKWebView) {
        let currentPadding = pendingComposerBottomPadding ?? lastPublishedComposerBottomPadding
        let next = ComposerBottomInset.resolvedBottomPadding(
            measurement: lastComposerMeasurement,
            webViewBoundsHeight: webView.bounds.height,
            webViewSafeAreaBottom: webView.safeAreaInsets.bottom,
            previousPadding: currentPadding
        )
        publishComposerBottomPadding(next)
    }

    private func resetComposerBottomInset() {
        lastComposerMeasurement = nil
        publishComposerBottomPadding(ComposerBottomInset.fallbackBottomPadding)
    }

    private func publishComposerBottomPadding(_ padding: CGFloat) {
        let currentPadding = pendingComposerBottomPadding ?? lastPublishedComposerBottomPadding
        guard abs(padding - currentPadding) > 0.5 else { return }
        pendingComposerBottomPadding = padding
        guard !composerBottomPaddingDeliveryScheduled else { return }
        composerBottomPaddingDeliveryScheduled = true
        // Defer out of SwiftUI's `updateUIViewController` / UIKit's
        // `viewDidLayoutSubviews` pass so `@State` is never mutated
        // synchronously during a view update.
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.composerBottomPaddingDeliveryScheduled = false
            guard
                !self.isInvalidatedForAccountTransition,
                let next = self.pendingComposerBottomPadding
            else {
                self.pendingComposerBottomPadding = nil
                return
            }
            self.pendingComposerBottomPadding = nil
            guard abs(next - self.lastPublishedComposerBottomPadding) > 0.5 else { return }
            self.lastPublishedComposerBottomPadding = next
            self.composerBottomInsetChanged(next)
        }
    }

    @discardableResult
    private func startTaggedLoad(
        _ reason: DirectPathUse.PageLoadReason,
        perform: () -> WKNavigation?
    ) -> WKNavigation? {
        nextLoadReason = reason
        let navigation = perform()
        if let navigation, let remaining = nextLoadReason {
            if navigationLoadReasons.count >= 16 {
                navigationLoadReasons.removeAll()
            }
            navigationLoadReasons[ObjectIdentifier(navigation)] = remaining
        }
        nextLoadReason = nil
        return navigation
    }

    /// Every load of the instance the shell itself starts: the first load,
    /// and the reload after the web content process ended. With a direct
    /// transport it passes the load gate here, in this same turn. Held (the
    /// host has a route and the listener is closed or being bound again):
    /// nothing is loaded against that port; one pending bit is kept, and
    /// `directAvailabilityDidChange()` loads once when the gate opens.
    /// Fault (something else may hold that port): the same, for as long as
    /// that lasts.
    private func loadConfiguredInstance(reason: DirectPathUse.PageLoadReason? = nil) {
        guard !isInvalidatedForAccountTransition else {
            hasPendingAutoLoad = false
            pendingAutoLoadReason = nil
            return
        }
        let effectiveReason = reason ?? pendingAutoLoadReason ?? .other
        switch directLoadGate?() ?? .open {
        case .open:
            hasPendingAutoLoad = false
            pendingAutoLoadReason = nil
            // The load is decided: the path controller hears of it now, before
            // the WebView's first connection (a cached page's subresources
            // reach the instance too).
            directInstanceLoad?()
            let start = takeStartURL()
            if start == nil, !hasLoadedLive, !hasUsedCache, loadCachedPage(reason: effectiveReason) {
                return
            }
            startTaggedLoad(effectiveReason) {
                retainedWebView?.load(URLRequest(url: start ?? instanceOrigin.url))
            }
        case .held, .fault:
            hasPendingAutoLoad = true
            pendingAutoLoadReason = effectiveReason
        }
    }

    /// The instance's page in the WebView now, if it is the instance's.
    var instancePageURL: URL? {
        guard
            let url = retainedWebView?.url,
            WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
        else {
            return nil
        }
        return url
    }

    /// Whether the view is loading the instance's document now: a
    /// main-frame navigation of the primary view has started and not
    /// finished or failed, and the view is on the instance's origin.
    var isLoadingInstanceDocument: Bool {
        !isInvalidatedForAccountTransition && primaryNavigationInProgress && instancePageURL != nil
    }

    /// Loads the instance's page again where it is, through the load gate
    /// as every load the shell starts: a change of connection choice closed
    /// its connections while its document was still loading
    /// (`AppModel.reloadPageCutWhileLoading`).
    /// Only while the view shows the instance's own document: a sign-in page
    /// (or anything else the primary view may show) is never replaced; the
    /// return to the instance is a fresh load anyway.
    func reloadInstancePage(reason: DirectPathUse.PageLoadReason = .cutWhileLoading) {
        guard
            !isInvalidatedForAccountTransition,
            let webView = retainedWebView,
            let url = instancePageURL,
            (directLoadGate?() ?? .open) == .open
        else {
            return
        }
        directInstanceLoad?()
        startTaggedLoad(reason) {
            webView.load(URLRequest(url: url))
        }
    }

    /// The first load's own URL, once: a reopen where the page was (this
    /// instance's origin only). Later loads (a restart) go to the root.
    private func takeStartURL() -> URL? {
        guard !hasAskedStartURL else { return nil }
        hasAskedStartURL = true
        guard
            let url = startURL(),
            WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
        else {
            return nil
        }
        // The first load is this one: the cache serves no later load.
        hasUsedCache = true
        return url
    }

    /// Shows the instance's last page from the cache, as the instance served
    /// it (its status, headers and bytes), at the instance's own URL. The
    /// page is live to touch; `probeCachedPage` then waits for the instance
    /// to answer. False when there is no usable page.
    private func loadCachedPage(reason: DirectPathUse.PageLoadReason) -> Bool {
        guard
            let webView = retainedWebView,
            let page = pageCache?.load(),
            WebOrigin(url: page.url, requiresHTTPS: false) == instanceOrigin,
            let response = page.response()
        else {
            return false
        }
        hasUsedCache = true
        shownCachedPage = page
        var request = URLRequest(url: instanceOrigin.url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        cachedNavigation = startTaggedLoad(reason) {
            webView.loadSimulatedRequest(
                request,
                response: HTTPURLResponse(
                    url: instanceOrigin.url,
                    statusCode: 200,
                    httpVersion: "HTTP/1.1",
                    headerFields: page.headers
                ) ?? response,
                responseData: page.body
            )
        }
        return cachedNavigation != nil
    }

    /// Asks the instance once, from the cached page's own origin and
    /// cookies, for its session. A signed-in answer uncovers the page. Any
    /// other outcome (sign-in needed, or no answer) loads the instance live,
    /// which signs in natively as any first load does, or waits for the
    /// instance as before. The page stays covered throughout.
    /// `uncovered`: the page is already shown uncovered (asking again).
    private func probeCachedPage(uncovered: Bool = false, fromReturn: Bool = false) {
        cachedPageProbe?.cancel()
        guard retainedWebView != nil else { return }
        // A page whose bytes declare that they keep their shell while the
        // instance cannot be reached, and whose Web UI says it does now (it
        // is behind a replayable outcome), is uncovered: its instance is
        // asked until it answers, and the page itself waits out an outage.
        // Any other cached page stays covered and is asked once.
        let marked = shownCachedPage?.keepsShell == true
        cachedPageProbe = Task { @MainActor [weak self] in
            var keepsShell = uncovered
            if !uncovered, marked, await self?.cachedPageDeclaresReplayedShell() == true {
                guard !Task.isCancelled, let self, self.cachedNavigation != nil else { return }
                keepsShell = true
                self.cachedPageUncovered = true
                self.cachedPageKeepsShell()
            }
            // Every 3 s while the open's budget runs (a minute), then
            // doubling up to 30 s; a return to the foreground asks at once
            // (`askCachedPageInstanceAgain`).
            var interval: Duration = .seconds(3)
            var waited: Duration = .zero
            while !Task.isCancelled {
                let answer = await self?.askCachedPageInstance(keepsShell: keepsShell)
                guard let answer, !Task.isCancelled else { return }
                if answer == 0, keepsShell {
                    // Not reachable yet: the page stays; ask again. Nothing
                    // is held across the wait.
                    do { try await Task.sleep(for: interval) } catch { return }
                    waited += interval
                    if waited >= .seconds(60) {
                        interval = min(interval * 2, .seconds(30))
                    }
                    continue
                }
                guard let self, self.cachedNavigation != nil else { return }
                switch answer {
                case 1:
                    // Connected: from here, navigations are the ordinary
                    // live ones.
                    self.cachedPageUncovered = false
                    if let webView = self.retainedWebView {
                        self.cachedPageConnected()
                        self.checkCachedPageIsCurrent(in: webView)
                    }
                    return
                default:
                    // Sign-in needed, the Web UI's own setup fallback, or
                    // (covered) no answer: a live load, through the
                    // direct-path load gate as every load the shell starts.
                    // A covered Web UI cannot wait out an unreachable
                    // instance (its own session read would send it to
                    // setup), so it is used only when its instance answers
                    // at once; otherwise the open goes on as before this
                    // cache existed.
                    self.cachedNavigation = nil
                    self.cachedPageUncovered = false
                    self.hasLoadedLive = true
                    // From an uncovered page this replaces it as a restart
                    // does: covered at once, with a fresh budget, and its
                    // failure shown.
                    self.runtimeNavigationChanged(
                        RuntimeNavigationEvent(
                            stage: keepsShell ? .restarting : .started,
                            destination: .instance
                        )
                    )
                    self.loadConfiguredInstance(reason: fromReturn ? .return : .other)
                    return
                }
            }
        }
    }

    /// Back in the foreground with an uncovered cached page still waiting
    /// for its instance: ask now, then on the usual schedule.
    @objc private func askCachedPageInstanceAgain() {
        guard cachedPageUncovered, cachedNavigation != nil, !isInvalidatedForAccountTransition else {
            return
        }
        probeCachedPage(uncovered: true, fromReturn: true)
    }

    private func leaveCachedPage() {
        cachedNavigation = nil
        cachedPageUncovered = false
        cachedPageProbe?.cancel()
        cachedPageProbe = nil
    }

    /// Whether the cached page's Web UI keeps its shell while the instance
    /// cannot be reached: `data-avibe-replayed-shell` on its root element,
    /// set before its first render when it replays a confirmed outcome
    /// (ui/src/lib/bootSession.ts), and not at its setup fallback.
    private func cachedPageDeclaresReplayedShell() async -> Bool {
        guard cachedNavigation != nil, let webView = retainedWebView else { return false }
        let declared = try? await webView.callAsyncJavaScript(
            """
            return document.documentElement.dataset.avibeReplayedShell === '1'
              && location.pathname !== '/setup';
            """,
            contentWorld: Self.pageCacheWorld
        ) as? Bool
        return declared == true
    }

    /// One question to the instance from the cached page. 1: it answered
    /// for a signed-in reader. 2: it answered that sign-in is needed. 3: the
    /// page went to its setup fallback (it had no session to keep). 0: no
    /// answer. nil: the page is gone.
    private func askCachedPageInstance(keepsShell: Bool) async -> Int? {
        guard cachedNavigation != nil, let webView = retainedWebView else { return nil }
        let answer = try? await webView.callAsyncJavaScript(
            """
            // Under the cover nothing the user does can move the page: a
            // moved path is the Web UI's own redirect (for example to setup
            // after its session read failed). An uncovered page is the
            // user's to move, except to the setup fallback, which a page
            // without a session to keep falls to and never leaves.
            if (keepsShell) {
              if (location.pathname === '/setup') return 3;
            } else if (location.pathname !== '/') {
              return 0;
            }
            try {
              const response = await fetch('/api/session', {
                cache: 'no-store', credentials: 'same-origin'
              });
              if (response.status === 401 || response.status === 403) return 2;
              if (!response.ok) return 0;
              const session = await response.json().catch(() => null);
              if (session && session.authenticated === false) return 2;
              return 1;
            } catch (error) {
              return 0;
            }
            """,
            arguments: ["keepsShell": keepsShell],
            contentWorld: Self.pageCacheWorld
        ) as? Int
        return answer ?? 0
    }

    /// After a live load of the instance's root document: the page fetches
    /// its own URL once more, and that response is kept only if its status
    /// is 200 and every security header equals the live navigation
    /// response's (`RuntimePageCapture`). Off the critical path.
    private func capturePage(in webView: WKWebView) {
        guard
            let pageCache,
            let live = liveDocumentHeaders,
            let url = webView.url,
            WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin,
            url.path.isEmpty || url.path == "/"
        else {
            return
        }
        liveDocumentHeaders = nil
        let epoch = pageCache.epoch()
        Task { @MainActor [weak self, weak webView] in
            guard let webView, let self else { return }
            let result = try? await self.fetchOwnResponse(in: webView)
            guard
                !self.isInvalidatedForAccountTransition,
                // The stored pages were removed while this capture was
                // under way: what it fetched is of before, and is not kept.
                pageCache.epoch() == epoch,
                let result,
                let page = RuntimePageCapture.capture(
                    url: self.instanceOrigin.url,
                    live: live,
                    status: result.status,
                    fetched: result.headers,
                    body: result.body
                )
            else {
                return
            }
            pageCache.store(page)
        }
    }

    /// Once the instance answered for a cached page: its response to the same
    /// URL now. Anything different from what was shown (bytes, status or a
    /// security header) is another build of the instance's page: the entry
    /// is dropped, so the next launch loads live and captures the current
    /// page, and the live page replaces the cached one now, once
    /// (`replaceStaleCachedPage`).
    private func checkCachedPageIsCurrent(in webView: WKWebView) {
        guard let shown = shownCachedPage, let pageCache else { return }
        let epoch = systemScheduleNavigationEpoch
        Task { @MainActor [weak self, weak webView] in
            guard let webView, let self else { return }
            guard let fresh = try? await self.fetchOwnResponse(in: webView) else { return }
            guard !self.isInvalidatedForAccountTransition else { return }
            if RuntimePageCapture.matches(
                shown, status: fresh.status, fetched: fresh.headers, body: fresh.body
            ) {
                // The instance serves the page shown from the cache as is,
                // at its own URL: a positive match for this document only.
                let answered = URL(string: fresh.url)
                // The mark on both: the captured document and the fresh answer.
                if !fresh.redirected, !fresh.controlled, let answered,
                   Self.isWorkbenchResponse(status: fresh.status, url: answered, headers: fresh.headers, of: self.instanceOrigin),
                   Self.isWorkbenchResponse(status: 200, url: shown.url, headers: shown.headers, of: self.instanceOrigin),
                   WebOrigin(url: answered, requiresHTTPS: false) == self.instanceOrigin,
                   answered.path.isEmpty || answered.path == "/",
                   answered.query == nil, answered.fragment == nil,
                   self.cachedNavigation != nil, self.retainedWebView === webView,
                   self.systemScheduleNavigationEpoch == epoch
                {
                    self.cachedPageMatchEpoch = epoch
                }
            } else {
                pageCache.remove()
                let build = self.instanceOrigin.serialized + " "
                    + SHA256.hash(data: fresh.body).map { String(format: "%02x", $0) }.joined()
                guard !Self.replacedStaleBuilds.contains(build) else { return }
                Self.replacedStaleBuilds.insert(build)
                self.hasPendingStaleReplacement = true
                self.staleReplacementDeadline = ContinuousClock.now.advanced(by: Self.staleReplacementWindow)
                self.replaceStaleCachedPage()
            }
        }
    }

    /// The cached page is another build than the instance's: the live page
    /// at the same URL replaces it, through the load gate as every load the
    /// shell starts (held until the gate opens, then made once). No cover
    /// goes up: the cached page stays on screen until the live document
    /// commits, and a load that fails leaves it as it was. Not while the
    /// view shows anything but the instance's own document, nor once a live
    /// document has replaced the cached one anyway.
    private func replaceStaleCachedPage() {
        guard hasPendingStaleReplacement else { return }
        guard
            !isInvalidatedForAccountTransition,
            cachedNavigation != nil,
            let webView = retainedWebView,
            let url = instancePageURL
        else {
            hasPendingStaleReplacement = false
            return
        }
        guard staleReplacementDeadline.map({ ContinuousClock.now < $0 }) ?? true else {
            // Held past its window: given up for this launch. The cache entry
            // is already dropped, so the next launch loads live.
            hasPendingStaleReplacement = false
            return
        }
        guard (directLoadGate?() ?? .open) == .open else {
            // Held: decided again when the gate changes, within the window.
            return
        }
        hasPendingStaleReplacement = false
        directInstanceLoad?()
        staleReplacementNavigation = startTaggedLoad(.staleReplacement) {
            webView.load(URLRequest(url: url))
        }
    }

    /// The instance's response to its root URL, fetched from the page's own
    /// origin and cookies in an isolated world: status, headers and bytes.
    private func fetchOwnResponse(
        in webView: WKWebView
    ) async throws -> (status: Int, headers: [String: String], body: Data, redirected: Bool, url: String, controlled: Bool)? {
        let result = try await webView.callAsyncJavaScript(
            """
            const response = await fetch(url, {
              cache: 'no-store', credentials: 'same-origin'
            });
            const bytes = new Uint8Array(await response.arrayBuffer());
            let binary = '';
            for (let i = 0; i < bytes.length; i += 0x8000) {
              binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
            }
            return {
              status: response.status,
              headers: Object.fromEntries(response.headers.entries()),
              body: btoa(binary),
              redirected: response.redirected,
              url: response.url,
              controlled: Boolean(navigator.serviceWorker && navigator.serviceWorker.controller)
            };
            """,
            arguments: ["url": instanceOrigin.url.absoluteString],
            contentWorld: Self.pageCacheWorld
        ) as? [String: Any]
        guard
            let result,
            let status = result["status"] as? Int,
            let headers = result["headers"] as? [String: String],
            let encoded = result["body"] as? String,
            let body = Data(base64Encoded: encoded)
        else {
            return nil
        }
        return (
            status, headers, body, result["redirected"] as? Bool ?? true, result["url"] as? String ?? "",
            result["controlled"] as? Bool ?? true
        )
    }

    /// The load gate may have changed. A held automatic load is decided
    /// again from the gate as it is now: loaded once when it is open (the
    /// bit is consumed first), dropped under the fault, kept while held.
    func directAvailabilityDidChange() {
        replaceStaleCachedPage()
        guard hasPendingAutoLoad else {
            return
        }
        guard !isInvalidatedForAccountTransition else {
            hasPendingAutoLoad = false
            pendingAutoLoadReason = nil
            return
        }
        loadConfiguredInstance()
    }

    func deliverPushOpened(id: String, path: String) {
        guard
            let webView = retainedWebView,
            isPrimaryWebView(webView),
            webView.url.flatMap({
                WebOrigin(url: $0, requiresHTTPS: false)
            }) == instanceOrigin,
            let data = try? JSONSerialization.data(
                withJSONObject: [
                    "id": id,
                    "url": path,
                ],
                options: [.sortedKeys]
            ),
            let encoded = String(data: data, encoding: .utf8)
        else {
            return
        }
        webView.evaluateJavaScript(
            """
            window.dispatchEvent(new CustomEvent("avibe:native:push.opened", {
              detail: \(encoded)
            }));
            """
        )
    }

    /// `network.changed` to this instance's documents: `expensive` or
    /// `constrained` changed while the App is in front or on returning to the
    /// front.
    func deliverNetworkChanged(_ status: NetworkStatus) {
        guard
            !isInvalidatedForAccountTransition,
            let script = status.eventScript(for: instanceOrigin)
        else {
            return
        }
        let webViews = [retainedWebView].compactMap { $0 }
            + popupRecords.values.map(\.webView)
        for webView in webViews
        where webView.url.flatMap({
            WebOrigin(url: $0, requiresHTTPS: false)
        }) == instanceOrigin {
            webView.evaluateJavaScript(script)
        }
    }

    /// `direct.preferenceChanged` to this instance's documents: the App
    /// changed this device's path choice itself.
    func deliverDirectPreferenceChanged(_ preference: DirectPathPreference) {
        guard
            !isInvalidatedForAccountTransition,
            let script = preference.eventScript(for: instanceOrigin)
        else {
            return
        }
        let webViews = [retainedWebView].compactMap { $0 }
            + popupRecords.values.map(\.webView)
        for webView in webViews
        where webView.url.flatMap({
            WebOrigin(url: $0, requiresHTTPS: false)
        }) == instanceOrigin {
            webView.evaluateJavaScript(script)
        }
    }


    /// Tells every instance-origin document this runtime shows, the primary
    /// and instance-origin child windows, the current `direct` state for this
    /// runtime's instance origin: what new connections prefer, and how many
    /// times connections were closed because their path was lost.
    func deliverDirectTransportChanged(
        statusFor status: (WebOrigin) -> DirectPathStatus
    ) {
        guard
            !isInvalidatedForAccountTransition,
            let script = status(instanceOrigin).eventScript(for: instanceOrigin)
        else {
            return
        }
        let webViews = [retainedWebView].compactMap { $0 }
            + popupRecords.values.map(\.webView)
        for webView in webViews
        where webView.url.flatMap({
            WebOrigin(url: $0, requiresHTTPS: false)
        }) == instanceOrigin {
            webView.evaluateJavaScript(script)
        }
    }

    private func showAccountIfActive() {
        guard !isInvalidatedForAccountTransition else {
            return
        }
        showAccount()
    }

    private func showAccountRootIfActive() {
        guard !isInvalidatedForAccountTransition else {
            return
        }
        showAccountRoot()
    }

    private func showInstancesIfActive() {
        guard !isInvalidatedForAccountTransition else {
            return
        }
        showInstances()
    }

    /// The primary WebView while this runtime is live: `nil` before the
    /// view is made and once the runtime is released for an account
    /// transition. What the direct transport's rendezvous request runs in.
    var livePrimaryWebView: WKWebView? {
        isInvalidatedForAccountTransition ? nil : retainedWebView
    }

    private func isPrimaryWebView(_ webView: WKWebView) -> Bool {
        !isInvalidatedForAccountTransition && webView === retainedWebView
    }

    private func isActiveWebView(_ webView: WKWebView) -> Bool {
        guard !isInvalidatedForAccountTransition else {
            return false
        }
        return isPrimaryWebView(webView)
            || popupRecords[ObjectIdentifier(webView)] != nil
    }

    private func acceptsRuntimeCallback(from webView: WKWebView) -> Bool {
        isActiveWebView(webView)
    }

    private func acceptsRuntimeCallback(from download: WKDownload) -> Bool {
        guard !isInvalidatedForAccountTransition else {
            return false
        }
        let identifier = ObjectIdentifier(download)
        return activeDownloads[identifier] === download
            && downloadContexts[identifier] != nil
    }

    private func observePrimaryNavigationState(_ webView: WKWebView) {
        setBackNavigationGestureEnabled(false, in: webView)
        primaryURLObservation = webView.observe(
            \.url,
            options: [.initial, .new]
        ) { [weak self, weak webView] _, _ in
            guard let self, let webView else {
                return
            }
            self.updateBackNavigationGesture(in: webView)
        }
        primaryBackItemObservation = webView.backForwardList.observe(
            \.backItem,
            options: [.initial, .new]
        ) { [weak self, weak webView] _, _ in
            guard let self, let webView else {
                return
            }
            self.updateBackNavigationGesture(in: webView)
        }
        primaryCurrentItemObservation = webView.backForwardList.observe(
            \.currentItem,
            options: [.initial, .new]
        ) { [weak self, weak webView] _, _ in
            guard let self, let webView else {
                return
            }
            self.updateBackNavigationGesture(in: webView)
        }
    }

    /// Sets WebKit's back/forward navigation gesture property on `webView` and
    /// disables every right-edge `UIScreenEdgePanGestureRecognizer` attached to
    /// `webView`, leaving only the left-edge Back gesture active.
    ///
    /// WebKit may recreate its navigation gesture recognizers each time
    /// `allowsBackForwardNavigationGestures` transitions from `false` to `true`,
    /// so every assignment goes through this helper. If WebKit no longer attaches
    /// a right-edge recognizer directly on `webView`, Back continues to work
    /// without crashing.
    private func setBackNavigationGestureEnabled(
        _ enabled: Bool,
        in webView: WKWebView
    ) {
        webView.allowsBackForwardNavigationGestures = enabled
        for recognizer in webView.gestureRecognizers ?? [] {
            guard
                let edgePan = recognizer as? UIScreenEdgePanGestureRecognizer,
                edgePan.edges == .right
            else {
                continue
            }
            edgePan.isEnabled = false
        }
    }

    private func updateBackNavigationGesture(in webView: WKWebView) {
        guard isPrimaryWebView(webView) else {
            return
        }
        let currentOrigin = webView.url.flatMap {
            WebOrigin(url: $0, requiresHTTPS: false)
        }
        let backOrigin = webView.backForwardList.backItem.flatMap {
            WebOrigin(url: $0.url, requiresHTTPS: false)
        }
        if blockedBackForwardNavigation {
            let currentItem = webView.backForwardList.currentItem
            let currentItemOrigin = currentItem.flatMap {
                WebOrigin(url: $0.url, requiresHTTPS: false)
            }
            guard
                !webView.isLoading,
                currentOrigin == instanceOrigin,
                currentItemOrigin == instanceOrigin,
                backOrigin == instanceOrigin
            else {
                setBackNavigationGestureEnabled(false, in: webView)
                return
            }
            self.blockedBackForwardNavigation = false
        }
        setBackNavigationGestureEnabled(
            backOrigin == instanceOrigin,
            in: webView
        )
    }

    private func historyDidChange(in webView: WKWebView) -> Bool {
        guard isPrimaryWebView(webView) else {
            return false
        }
        updateBackNavigationGesture(in: webView)
        return true
    }

    private func colorSchemeDidChange(
        _ scheme: PageColorScheme?,
        in webView: WKWebView
    ) -> Bool {
        guard isPrimaryWebView(webView) else {
            return false
        }
        setPageColorScheme(scheme)
        return true
    }

    private func setPageColorScheme(_ scheme: PageColorScheme?) {
        reportedPageColorScheme = scheme
        updatePageColorScheme()
    }

    /// Resolves the app's `AccentColor` for the reported page scheme so text
    /// selection handles follow the page rather than the system appearance
    /// while the WebView's `overrideUserInterfaceStyle` stays `.unspecified`.
    private static func resolvedWebViewTintColor(
        for scheme: PageColorScheme?
    ) -> UIColor? {
        let style: UIUserInterfaceStyle
        switch scheme {
        case .light:
            style = .light
        case .dark:
            style = .dark
        case nil:
            return nil
        }
        return UIColor(named: "AccentColor")?
            .resolvedColor(with: UITraitCollection(userInterfaceStyle: style))
    }

    private func updatePageColorScheme() {
        let scheme = primaryLoadFailed ? nil : reportedPageColorScheme
        guard pageColorScheme != scheme else {
            return
        }
        pageColorScheme = scheme
        retainedWebView?.tintColor = Self.resolvedWebViewTintColor(for: scheme)
        setNeedsStatusBarAppearanceUpdate()
        pageColorSchemeChanged(scheme)
    }

    /// SwiftUI's hosting controller forwards the status bar to this
    /// controller, so the text follows the page rather than the system.
    override var preferredStatusBarStyle: UIStatusBarStyle {
        switch pageColorScheme {
        case .light:
            return .darkContent
        case .dark:
            return .lightContent
        case nil:
            return .default
        }
    }

    private func resetAccountActionForNavigationCommit() {
        accountActionAvailable = false
        accountFallbackWorkItem?.cancel()
        accountFallbackWorkItem = nil
        accountFallbackVisibilityChanged(false)
    }

    private func setAccountActionAvailable(
        _ available: Bool,
        from sourceWebView: WKWebView
    ) -> Bool {
        guard isPrimaryWebView(sourceWebView) else {
            return false
        }
        accountActionAvailable = available
        accountFallbackWorkItem?.cancel()
        accountFallbackWorkItem = nil
        accountFallbackVisibilityChanged(false)
        if !available {
            scheduleAccountFallbackIfNeeded()
        }
        return true
    }

    private func scheduleAccountFallbackIfNeeded() {
        guard
            !accountActionAvailable,
            !primaryNavigationInProgress,
            let currentURL = retainedWebView?.url,
            WebOrigin(url: currentURL, requiresHTTPS: false) == instanceOrigin
        else {
            return
        }

        accountFallbackWorkItem?.cancel()
        let workItem = DispatchWorkItem { [weak self] in
            guard
                let self,
                !self.isInvalidatedForAccountTransition,
                !self.accountActionAvailable,
                !self.primaryNavigationInProgress,
                let currentURL = self.retainedWebView?.url,
                WebOrigin(url: currentURL, requiresHTTPS: false)
                    == self.instanceOrigin
            else {
                return
            }
            self.accountFallbackVisibilityChanged(true)
            self.accountFallbackWorkItem = nil
        }
        accountFallbackWorkItem = workItem
        DispatchQueue.main.asyncAfter(
            deadline: .now() + .milliseconds(350),
            execute: workItem
        )
    }

    /// Account is about to cover this runtime inside the root view. Child
    /// windows are sheets above the root, so they close as `window.close()`
    /// would, and the keyboard leaves with the covered editor. The primary
    /// document stays as it is.
    func prepareForAccountCover() {
        guard !isInvalidatedForAccountTransition else {
            return
        }
        discardAllPopups(animated: false)
        viewIfLoaded?.endEditing(true)
    }

    func invalidateForAccountTransition() -> WebsiteDataStoreReleaseBarrier {
        guard !isInvalidatedForAccountTransition else {
            return WebsiteDataStoreReleaseBarrier(webViews: [])
        }
        let releaseBarrier = WebsiteDataStoreReleaseBarrier(
            webViews: [retainedWebView].compactMap { $0 }
                + popupRecords.values.map(\.webView)
        )
        isInvalidatedForAccountTransition = true
        // An in-App hold's take ends with the account's page.
        if let retainedWebView { NativeHoldCapture.shared.stop(webView: retainedWebView) }
        hasPendingAutoLoad = false
        cachedPageProbe?.cancel()
        cachedPageProbe = nil
        cachedNavigation = nil
        cachedPageUncovered = false
        activePrimaryNavigation = nil
        primaryNavigationInProgress = false
        blockedBackForwardNavigation = false
        accountFallbackWorkItem?.cancel()
        accountFallbackWorkItem = nil
        downloadedFilePresentationWorkItem?.cancel()
        downloadedFilePresentationWorkItem = nil
        accountFallbackVisibilityChanged(false)
        NotificationCenter.default.removeObserver(self)
        cancelAllPendingDialogs()
        discardAllPopups(animated: false)
        cancelAllDownloads()
        discardPendingDownloadedFiles()
        if let retainedWebView {
            primaryURLObservation?.invalidate()
            primaryURLObservation = nil
            primaryBackItemObservation?.invalidate()
            primaryBackItemObservation = nil
            primaryCurrentItemObservation?.invalidate()
            primaryCurrentItemObservation = nil
            retainedWebView.stopLoading()
            retainedWebView.navigationDelegate = nil
            retainedWebView.uiDelegate = nil
            retainedWebViewFactory?.unregister(retainedWebView)
            retainedWebView.removeFromSuperview()
        }
        retainedWebView = nil
        retainedWebViewFactory = nil
        websiteDataStore = nil
        return releaseBarrier
    }

    @discardableResult
    private func presentExternalURL(_ url: URL) -> Bool {
        let host = topViewController(from: self)
        return InAppSafariPresenter.present(url, from: host)
    }

    private func openExternalApplication(_ url: URL) {
        UIApplication.shared.open(url)
    }

    private func openInSafari(_ url: URL) {
        UIApplication.shared.open(url)
    }

    private func presentThirdPartySignInMessage(_ provider: ThirdPartySignIn) {
        let title: String
        let message: String
        switch provider {
        case .google:
            title = String(localized: "google.title")
            message = String(localized: "google.body")
        case .github:
            title = String(localized: "github.title")
            message = String(localized: "github.body")
        case .apple:
            title = String(localized: "apple.title")
            message = String(localized: "apple.body")
        }
        let alert = UIAlertController(
            title: title,
            message: message,
            preferredStyle: .alert
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.cancel"), style: .cancel) { [weak self] _ in
                self?.presentNextDownloadedFileAfterDismissal()
            }
        )
        // The App's own sign-in screen offers this provider natively.
        let signIn = UIAlertAction(title: String(localized: "signin.go"), style: .default) { [weak self] _ in
            self?.showSignIn()
        }
        alert.addAction(signIn)
        alert.preferredAction = signIn
        let host = topViewController(from: self)
        guard
            host.viewIfLoaded?.window != nil,
            host.presentedViewController == nil
        else {
            return
        }
        host.present(alert, animated: true)
    }

    private func navigationContext(for webView: WKWebView) -> NavigationContext {
        return isPrimaryWebView(webView)
            ? .primaryMainFrame
            : .popupMainFrame
    }

    private func runtimeDestination(in webView: WKWebView) -> NavigationDestination? {
        guard isPrimaryWebView(webView) else {
            return nil
        }
        if let url = webView.url {
            return navigationPolicy.destination(for: url)
        }
        return primaryNavigationDestination
    }

    private func preparePrimaryNavigationSettlement(
        for webView: WKWebView,
        isMainFrame: Bool
    ) {
        guard isMainFrame, isPrimaryWebView(webView) else {
            return
        }
        primaryNavigationNeedsSettlement = true
    }

    private func claimPrimaryNavigationSettlement(
        in webView: WKWebView,
        evenWithoutPending: Bool = false
    ) -> Bool {
        guard isPrimaryWebView(webView) else {
            return false
        }
        guard primaryNavigationNeedsSettlement || evenWithoutPending else {
            return false
        }
        primaryNavigationNeedsSettlement = false
        return true
    }

    @discardableResult
    private func reportPrimaryNavigationSettlement(
        _ event: RuntimeNavigationEvent,
        in webView: WKWebView,
        evenWithoutPending: Bool = false
    ) -> Bool {
        guard claimPrimaryNavigationSettlement(
            in: webView,
            evenWithoutPending: evenWithoutPending
        ) else {
            return false
        }
        runtimeNavigationChanged(event)
        return true
    }

    private func mainFrameNavigationDecision(
        for url: URL,
        in webView: WKWebView
    ) -> WKNavigationActionPolicy {
        let context = navigationContext(for: webView)
        switch navigationPolicy.disposition(for: url, context: context) {
        case .allow:
            return .allow
        case .thirdPartySignIn(let provider):
            finishPrimaryLoadingIfNeeded(
                webView,
                event: RuntimeNavigationEvent(
                    stage: .finished,
                    destination: .thirdPartySignIn(provider)
                )
            )
            presentThirdPartySignInMessage(provider)
            return .cancel
        case .external:
            finishPrimaryLoadingIfNeeded(
                webView,
                event: RuntimeNavigationEvent(
                    stage: .handedOff,
                    destination: .external
                )
            )
            presentExternalURL(url)
            return .cancel
        case .externalApplication:
            finishPrimaryLoadingIfNeeded(
                webView,
                event: RuntimeNavigationEvent(
                    stage: .handedOff,
                    destination: .external
                )
            )
            openExternalApplication(url)
            return .cancel
        }
    }

    private func finishPrimaryLoadingIfNeeded(
        _ webView: WKWebView,
        event: RuntimeNavigationEvent
    ) {
        guard reportPrimaryNavigationSettlement(event, in: webView) else {
            return
        }
        didFinishLoading()
    }

    private func reportLoadFailure(_ error: Error, in webView: WKWebView, navigation: WKNavigation?) {
        let error = error as NSError
        guard error.domain != NSURLErrorDomain || error.code != NSURLErrorCancelled else {
            return
        }
        if let navigation {
            navigationLoadReasons.removeValue(forKey: ObjectIdentifier(navigation))
        }
        finishPrimaryLoadFailure(
            in: webView,
            destination: runtimeDestination(in: webView),
            isStaleReplacement: navigation != nil && navigation === staleReplacementNavigation
        )
    }

    private func finishPrimaryLoadFailure(
        in webView: WKWebView,
        destination: NavigationDestination?,
        isStaleReplacement: Bool,
        receivedHTTPResponse: Bool = false
    ) {
        if isPrimaryWebView(webView) {
            primaryNavigationInProgress = false
        }
        guard claimPrimaryNavigationSettlement(in: webView) else {
            return
        }
        accountFallbackWorkItem?.cancel()
        accountFallbackWorkItem = nil
        accountFallbackVisibilityChanged(false)
        // The load that was to replace a stale cached page failed before
        // replacing it: that page stays as it was, with no failure shown (it
        // works; it is only an older build). Not tried again in this launch.
        if isStaleReplacement {
            staleReplacementNavigation = nil
            // The cached page stays: its account fallback comes back as
            // after any load of it.
            scheduleAccountFallbackIfNeeded()
            return
        }
        // A live navigation from an uncovered cached page that failed before
        // replacing it leaves that page as it was.
        if !cachedPageUncovered {
            primaryLoadFailed = true
            updatePageColorScheme()
        }
        didFailLoading()
        runtimeNavigationChanged(
            RuntimeNavigationEvent(
                stage: .failed,
                destination: destination,
                receivedHTTPResponse: receivedHTTPResponse
            )
        )
    }

    private func webOrigin(for origin: WKSecurityOrigin) -> WebOrigin? {
        WebOrigin(
            scheme: origin.protocol,
            host: origin.host,
            port: origin.port == 0 ? nil : origin.port
        )
    }

    private func mainFrameIsTrusted(in webView: WKWebView) -> Bool {
        guard let url = webView.url else {
            return false
        }
        return WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
    }

    private func popupPresentationContext(
        for sourceWebView: WKWebView
    ) -> (presenter: UIViewController, parentIdentifier: ObjectIdentifier)? {
        var parentIdentifier = ObjectIdentifier(sourceWebView)
        var presenter: UIViewController

        if isPrimaryWebView(sourceWebView) {
            presenter = self
        } else if let record = popupRecords[parentIdentifier],
                  let visibleController = record.navigationController.visibleViewController {
            presenter = visibleController
        } else {
            return nil
        }

        while let presentedController = presenter.presentedViewController {
            guard
                let record = popupRecords.values.first(where: {
                    $0.navigationController === presentedController
                }),
                let visibleController = record.navigationController.visibleViewController
            else {
                return nil
            }
            parentIdentifier = ObjectIdentifier(record.webView)
            presenter = visibleController
        }

        guard presenter.viewIfLoaded?.window != nil else {
            return nil
        }
        return (presenter, parentIdentifier)
    }

    private func presentChildWebView(
        using configuration: WKWebViewConfiguration,
        from sourceWebView: WKWebView
    ) -> WKWebView? {
        guard
            !isInvalidatedForAccountTransition,
            isActiveWebView(sourceWebView),
            let presentation = popupPresentationContext(for: sourceWebView),
            let webViewFactory = retainedWebViewFactory
        else {
            return nil
        }

        let childWebView = webViewFactory.makeWebView(
            configuration: configuration,
            delegate: self
        )

        let popupController = PopupWebViewController(
            webView: childWebView,
            webViewFactory: webViewFactory,
            onClose: { [weak self, weak childWebView] in
                guard let self, let childWebView else {
                    return
                }
                self.closePopup(childWebView)
            },
            onOpenInSafari: { [weak self] url in
                self?.openInSafari(url)
            }
        )
        let navigationController = UINavigationController(rootViewController: popupController)
        navigationController.modalPresentationStyle = .formSheet
        navigationController.isModalInPresentation = true

        let identifier = ObjectIdentifier(childWebView)
        popupRecords[identifier] = PopupRecord(
            webView: childWebView,
            controller: popupController,
            navigationController: navigationController,
            parentIdentifier: presentation.parentIdentifier
        )
        presentation.presenter.present(navigationController, animated: true)
        return childWebView
    }

    private func popupSubtree(startingAt rootIdentifier: ObjectIdentifier) -> [ObjectIdentifier] {
        var result = [rootIdentifier]
        var index = 0
        while index < result.count {
            let parentIdentifier = result[index]
            result.append(
                contentsOf: popupRecords.compactMap { identifier, record in
                    record.parentIdentifier == parentIdentifier ? identifier : nil
                }
            )
            index += 1
        }
        return result
    }

    private func closePopup(_ popupWebView: WKWebView) {
        let identifier = ObjectIdentifier(popupWebView)
        guard let rootRecord = popupRecords[identifier] else {
            return
        }

        for descendantIdentifier in popupSubtree(startingAt: identifier).reversed() {
            guard let record = popupRecords.removeValue(forKey: descendantIdentifier) else {
                continue
            }
            cancelPendingDialogs(for: descendantIdentifier)
            record.controller.invalidateForAccountTransition()
        }
        if !rootRecord.navigationController.isBeingDismissed {
            rootRecord.navigationController.presentingViewController?.dismiss(animated: true)
        }
    }

    private func discardAllPopups(animated: Bool) {
        let rootControllers: [UINavigationController]
        if let mainIdentifier = retainedWebView.map(ObjectIdentifier.init) {
            rootControllers = popupRecords.values.compactMap { record in
                record.parentIdentifier == mainIdentifier
                    ? record.navigationController
                    : nil
            }
        } else {
            rootControllers = []
        }
        // Cancel dialogs first and ask each popup's presenter to dismiss so
        // the popup and anything stacked above it go away together.
        for (identifier, record) in popupRecords {
            cancelPendingDialogs(for: identifier)
            record.controller.invalidateForAccountTransition()
        }
        popupRecords.removeAll()
        for controller in rootControllers {
            controller.presentingViewController?.dismiss(animated: animated)
        }
    }

    private func downloadContext(
        for webView: WKWebView,
        sourceOrigin: WebOrigin?
    ) -> DownloadContext {
        DownloadContext(
            sourceOrigin: sourceOrigin,
            trustedMainFrame: mainFrameIsTrusted(in: webView)
        )
    }

    private func registerDownload(_ download: WKDownload, context: DownloadContext) {
        guard !isInvalidatedForAccountTransition else {
            cancelDownload(download)
            return
        }
        let identifier = ObjectIdentifier(download)
        activeDownloads[identifier] = download
        downloadContexts[identifier] = context
        download.delegate = self
        reportAttachment(for: download, kind: "started")
    }

    @discardableResult
    private func reportAttachment(
        for download: WKDownload, kind: String, fields: [String: Any] = [:]
    ) -> Bool {
        guard let attempt = downloadContexts[ObjectIdentifier(download)]?.attachment else { return false }
        guard acceptsRuntimeCallback(from: download), attempt.document == attachmentDocument,
              let webView = retainedWebView, mainFrameIsTrusted(in: webView),
              let bytes = try? JSONSerialization.data(withJSONObject: fields.merging([
                "id": attempt.id, "kind": kind,
              ], uniquingKeysWith: { _, new in new })),
              let detail = String(data: bytes, encoding: .utf8),
              let originJSON = try? JSONEncoder().encode(instanceOrigin.serialized),
              let origin = String(data: originJSON, encoding: .utf8)
        else { return true }
        webView.evaluateJavaScript("""
          ((d) => {
            if (location.origin === \(origin) && window.__avibeOwnsAttachmentAttempt?.(d.id) === true)
              window.dispatchEvent(new CustomEvent('avibe:attachment-progress', {detail: d}));
          })(\(detail));
          """)
        return true
    }

    private func observeAttachment(_ download: WKDownload, response: URLResponse) {
        let identifier = ObjectIdentifier(download)
        guard downloadContexts[identifier]?.attachment != nil else { return }
        // Foundation's download progress count is in bytes; response length is
        // the total only when it is positive and describes the unencoded body.
        let total = (response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Encoding") == nil
            ? response.expectedContentLength : -1
        attachmentObservers[identifier] = Task { @MainActor [weak self, weak download] in
            var last: Int64 = 0
            while !Task.isCancelled {
                guard let self, let download, self.acceptsRuntimeCallback(from: download),
                      self.downloadContexts[identifier]?.attachment?.document == self.attachmentDocument
                else { return }
                let received = download.progress.completedUnitCount
                if received > last {
                    last = received
                    self.reportAttachment(for: download, kind: "progress", fields: ["received": received, "total": total])
                }
                do { try await Task.sleep(for: .milliseconds(120)) } catch { return }
            }
        }
    }

    private func cancelDownload(_ download: WKDownload) {
        let identifier = ObjectIdentifier(download)
        attachmentObservers.removeValue(forKey: identifier)?.cancel()
        activeDownloads.removeValue(forKey: identifier)
        downloadContexts.removeValue(forKey: identifier)
        cancelledDownloads.remove(identifier)
        let destination = downloadDestinations.removeValue(forKey: identifier)
        download.delegate = nil
        if let destination {
            removeDownloadedFile(at: destination)
        }
        download.cancel { _ in
            guard let destination else {
                return
            }
            try? FileManager.default.removeItem(
                at: destination.deletingLastPathComponent()
            )
        }
    }

    private func cancelAllDownloads() {
        for download in Array(activeDownloads.values) {
            cancelDownload(download)
        }
        for destination in downloadDestinations.values {
            removeDownloadedFile(at: destination)
        }
        activeDownloads.removeAll()
        downloadContexts.removeAll()
        downloadDestinations.removeAll()
        cancelledDownloads.removeAll()
    }

    @discardableResult
    private func discardDownloadState(for download: WKDownload) -> URL? {
        let identifier = ObjectIdentifier(download)
        attachmentObservers.removeValue(forKey: identifier)?.cancel()
        activeDownloads.removeValue(forKey: identifier)
        downloadContexts.removeValue(forKey: identifier)
        cancelledDownloads.remove(identifier)
        download.delegate = nil
        return downloadDestinations.removeValue(forKey: identifier)
    }

    private func beginDownload(
        _ request: URLRequest,
        in webView: WKWebView,
        sourceOrigin: WebOrigin?
    ) {
        let context = downloadContext(for: webView, sourceOrigin: sourceOrigin)
        webView.startDownload(using: request) { [weak self] download in
            self?.registerDownload(download, context: context)
        }
    }

    private func isAttachment(_ response: URLResponse) -> Bool {
        guard let response = response as? HTTPURLResponse else {
            return false
        }
        return response.value(forHTTPHeaderField: "Content-Disposition")?
            .lowercased()
            .contains("attachment") == true
    }

    private func downloadDestination(for suggestedFilename: String) throws -> URL {
        let illegalCharacters = CharacterSet(charactersIn: "/\\:")
            .union(.controlCharacters)
        let sanitizedFilename = suggestedFilename
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .unicodeScalars
            .map { illegalCharacters.contains($0) ? "-" : String($0) }
            .joined()
            .trimmingCharacters(in: CharacterSet(charactersIn: ". "))
        let filename = sanitizedFilename.isEmpty
            ? "Download"
            : String(sanitizedFilename.prefix(180))
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("Avibe-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true
        )
        return directory.appendingPathComponent(filename, isDirectory: false)
    }

    private func removeDownloadedFile(at url: URL) {
        try? FileManager.default.removeItem(at: url.deletingLastPathComponent())
    }

    private func topViewController(from controller: UIViewController) -> UIViewController {
        if let presented = controller.presentedViewController {
            return topViewController(from: presented)
        }
        if let navigationController = controller as? UINavigationController,
           let visible = navigationController.visibleViewController {
            return topViewController(from: visible)
        }
        return controller
    }

    private func enqueueDownloadedFile(at url: URL) {
        guard !isInvalidatedForAccountTransition else {
            removeDownloadedFile(at: url)
            return
        }
        pendingDownloadedFiles.append(url)
        presentNextDownloadedFile()
    }

    private func presentNextDownloadedFile() {
        guard
            !isInvalidatedForAccountTransition,
            !isPresentingDownloadedFile,
            let url = pendingDownloadedFiles.first
        else {
            return
        }

        let host = topViewController(from: self)
        guard
            host.viewIfLoaded?.window != nil,
            !(host is UIAlertController),
            !(host is UIActivityViewController)
        else {
            return
        }

        let activityController = UIActivityViewController(
            activityItems: [url],
            applicationActivities: nil
        )
        activityController.completionWithItemsHandler = { [weak self] _, _, _, _ in
            guard let self else {
                return
            }
            self.removeDownloadedFile(at: url)
            if self.pendingDownloadedFiles.first == url {
                self.pendingDownloadedFiles.removeFirst()
            } else {
                self.pendingDownloadedFiles.removeAll { $0 == url }
            }
            self.isPresentingDownloadedFile = false
            self.presentNextDownloadedFile()
        }

        if let popover = activityController.popoverPresentationController {
            popover.sourceView = host.view
            popover.sourceRect = CGRect(
                x: host.view.bounds.midX,
                y: host.view.bounds.midY,
                width: 1,
                height: 1
            )
        }
        isPresentingDownloadedFile = true
        host.present(activityController, animated: true)
    }

    private func presentNextDownloadedFileAfterDismissal() {
        guard !isInvalidatedForAccountTransition else {
            return
        }
        downloadedFilePresentationWorkItem?.cancel()
        let workItem = DispatchWorkItem { [weak self] in
            guard
                let self,
                !self.isInvalidatedForAccountTransition
            else {
                return
            }
            self.downloadedFilePresentationWorkItem = nil
            self.presentNextDownloadedFile()
        }
        downloadedFilePresentationWorkItem = workItem
        DispatchQueue.main.asyncAfter(
            deadline: .now() + 0.35,
            execute: workItem
        )
    }

    private func discardPendingDownloadedFiles() {
        for url in pendingDownloadedFiles {
            removeDownloadedFile(at: url)
        }
        pendingDownloadedFiles.removeAll()
        isPresentingDownloadedFile = false
    }

    private func presentDownloadFailure() {
        let host = topViewController(from: self)
        guard
            host.viewIfLoaded?.window != nil,
            host.presentedViewController == nil,
            !(host is UIAlertController),
            !(host is UIActivityViewController)
        else {
            return
        }
        let alert = UIAlertController(
            title: String(localized: "download.failed.title"),
            message: String(localized: "download.failed.body"),
            preferredStyle: .alert
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.ok"), style: .default) { [weak self] _ in
                self?.presentNextDownloadedFileAfterDismissal()
            }
        )
        host.present(alert, animated: true)
    }

    private func dialogTitle(key: String.LocalizationValue, frame: WKFrameInfo) -> String {
        let hostName = frame.request.url?.host ?? instanceOrigin.host
        return String(
            format: String(localized: key),
            locale: .current,
            hostName
        )
    }

    private func dialogPresenter(for webView: WKWebView) -> UIViewController? {
        let presenter: UIViewController
        if isPrimaryWebView(webView) {
            presenter = self
        } else if let record = popupRecords[ObjectIdentifier(webView)],
                  let visibleController = record.navigationController.visibleViewController {
            presenter = visibleController
        } else {
            return nil
        }

        guard
            presenter.viewIfLoaded?.window != nil,
            presenter.presentedViewController == nil
        else {
            return nil
        }
        return presenter
    }

    private func registerDialog(
        for webView: WKWebView,
        alert: UIAlertController,
        cancel: @escaping () -> Void
    ) -> UUID {
        let identifier = UUID()
        let webViewIdentifier = ObjectIdentifier(webView)
        pendingDialogs[identifier] = PendingJavaScriptDialog(
            webViewIdentifier: webViewIdentifier,
            alert: alert,
            cancel: cancel
        )
        dialogIdentifiersByWebView[webViewIdentifier, default: []].insert(identifier)
        return identifier
    }

    private func takeDialog(_ identifier: UUID) -> PendingJavaScriptDialog? {
        guard let dialog = pendingDialogs.removeValue(forKey: identifier) else {
            return nil
        }
        dialogIdentifiersByWebView[dialog.webViewIdentifier]?.remove(identifier)
        if dialogIdentifiersByWebView[dialog.webViewIdentifier]?.isEmpty == true {
            dialogIdentifiersByWebView.removeValue(forKey: dialog.webViewIdentifier)
        }
        return dialog
    }

    private func resolveDialog(_ identifier: UUID, completion: () -> Void) {
        guard takeDialog(identifier) != nil else {
            return
        }
        completion()
        presentNextDownloadedFileAfterDismissal()
    }

    private func cancelPendingDialogs(
        for webViewIdentifier: ObjectIdentifier,
        dismissAlerts: Bool = true
    ) {
        let identifiers = dialogIdentifiersByWebView[webViewIdentifier] ?? []
        for identifier in identifiers {
            guard let dialog = takeDialog(identifier) else {
                continue
            }
            if dismissAlerts {
                dialog.alert?.dismiss(animated: false)
            }
            dialog.cancel()
        }
        presentNextDownloadedFileAfterDismissal()
    }

    private func cancelPendingDialogs(
        for webView: WKWebView,
        dismissAlerts: Bool = true
    ) {
        cancelPendingDialogs(
            for: ObjectIdentifier(webView),
            dismissAlerts: dismissAlerts
        )
    }

    private func cancelAllPendingDialogs(dismissAlerts: Bool = true) {
        for webViewIdentifier in Array(dialogIdentifiersByWebView.keys) {
            cancelPendingDialogs(
                for: webViewIdentifier,
                dismissAlerts: dismissAlerts
            )
        }
    }
}

extension WebViewController: WKNavigationDelegate {
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            decisionHandler(.cancel)
            return
        }
        let isPrimaryMainFrame = isPrimaryWebView(webView)
            && navigationAction.targetFrame?.isMainFrame == true
        preparePrimaryNavigationSettlement(
            for: webView,
            isMainFrame: isPrimaryMainFrame
        )
        guard let url = navigationAction.request.url else {
            if isPrimaryMainFrame {
                reportPrimaryNavigationSettlement(
                    RuntimeNavigationEvent(
                        stage: .cancelled,
                        destination: nil
                    ),
                    in: webView
                )
            }
            decisionHandler(.cancel)
            return
        }

        if navigationAction.shouldPerformDownload {
            let sourceOrigin = webOrigin(for: navigationAction.sourceFrame.securityOrigin)
            let context = downloadContext(for: webView, sourceOrigin: sourceOrigin)
            switch navigationPolicy.downloadDisposition(
                for: url,
                sourceOrigin: sourceOrigin,
                trustedMainFrame: context.trustedMainFrame
            ) {
            case .download:
                if isPrimaryMainFrame {
                    reportPrimaryNavigationSettlement(
                        RuntimeNavigationEvent(
                            stage: .handedOff,
                            destination: navigationPolicy.destination(for: url)
                        ),
                        in: webView
                    )
                }
                decisionHandler(.download)
            case .externalBrowser:
                if isPrimaryMainFrame {
                    reportPrimaryNavigationSettlement(
                        RuntimeNavigationEvent(
                            stage: .handedOff,
                            destination: .external
                        ),
                        in: webView
                    )
                }
                decisionHandler(.cancel)
                presentExternalURL(url)
            case .blocked:
                if isPrimaryMainFrame {
                    reportPrimaryNavigationSettlement(
                        RuntimeNavigationEvent(
                            stage: .cancelled,
                            destination: navigationPolicy.destination(for: url)
                        ),
                        in: webView
                    )
                }
                decisionHandler(.cancel)
            }
            return
        }

        if navigationAction.targetFrame == nil {
            decisionHandler(.allow)
            return
        }

        if navigationAction.targetFrame?.isMainFrame == false {
            let disposition = navigationPolicy.subframeDisposition(for: url)
            decisionHandler(disposition == .allow ? .allow : .cancel)
            return
        }

        if
            isPrimaryWebView(webView),
            navigationAction.navigationType == .backForward,
            !navigationPolicy.allowsBackForwardNavigation(
                to: url,
                context: .primaryMainFrame
            )
        {
            blockedBackForwardNavigation = true
            setBackNavigationGestureEnabled(false, in: webView)
            reportPrimaryNavigationSettlement(
                RuntimeNavigationEvent(
                    stage: .cancelled,
                    destination: navigationPolicy.destination(for: url)
                ),
                in: webView
            )
            decisionHandler(.cancel)
            return
        }

        if isPrimaryWebView(webView) {
            // A redirect's target, or the start of a navigation that resets
            // this at its start; anything else makes the count disagree.
            primaryNavigationHops?.append(url)
        }
        let decision = mainFrameNavigationDecision(for: url, in: webView)
        if isPrimaryWebView(webView), decision == .allow {
            primaryNavigationDestination = navigationPolicy.destination(for: url)
        }
        decisionHandler(decision)
    }

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            decisionHandler(.cancel)
            return
        }
        let isPrimaryMainFrame = isPrimaryWebView(webView)
            && navigationResponse.isForMainFrame
        if isPrimaryMainFrame {
            let http = navigationResponse.response as? HTTPURLResponse
            primaryResponseVerified = Self.isWorkbenchResponse(
                status: http?.statusCode, url: http?.url,
                headers: (http?.allHeaderFields ?? [:]).reduce(into: [String: String]()) { $0["\($1.key)"] = "\($1.value)" },
                of: instanceOrigin
            )
        }
        preparePrimaryNavigationSettlement(
            for: webView,
            isMainFrame: isPrimaryMainFrame
        )
        // An uncovered cached page has finished loading, so a response now
        // is a live navigation's.
        if isPrimaryMainFrame, cachedNavigation == nil || cachedPageUncovered {
            // A live document of the instance: its headers, for the capture
            // after it loads.
            if
                let http = navigationResponse.response as? HTTPURLResponse,
                http.statusCode == 200,
                let url = http.url,
                WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin
            {
                liveDocumentHeaders = Dictionary(
                    http.allHeaderFields.map { ("\($0.key)", "\($0.value)") },
                    uniquingKeysWith: { first, _ in first }
                )
            } else {
                liveDocumentHeaders = nil
            }
        }
        let httpResponse = navigationResponse.response as? HTTPURLResponse
        switch NavigationPolicy.responseDisposition(
            httpStatusCode: httpResponse?.statusCode,
            isAttachment: isAttachment(navigationResponse.response),
            canShowMIMEType: navigationResponse.canShowMIMEType
        ) {
        case .allow:
            decisionHandler(.allow)
            return
        case .fail:
            if navigationResponse.isForMainFrame {
                if isPrimaryMainFrame {
                    let destination = navigationResponse.response.url.map {
                        navigationPolicy.destination(for: $0)
                    } ?? runtimeDestination(in: webView)
                    let isStale = staleReplacementNavigation != nil
                        && activePrimaryNavigation === staleReplacementNavigation
                    activePrimaryNavigation = nil
                    finishPrimaryLoadFailure(
                        in: webView,
                        destination: destination,
                        isStaleReplacement: isStale,
                        receivedHTTPResponse: true
                    )
                } else if let record = popupRecords[ObjectIdentifier(webView)] {
                    let failedURL = navigationResponse.response.url ?? webView.url
                    if record.controller.hasCommittedDocument {
                        presentPopupLoadFailureAlert(for: failedURL, in: webView)
                    } else {
                        record.controller.showLoadFailure(for: failedURL)
                    }
                }
            }
            decisionHandler(.cancel)
            return
        case .download:
            break
        }
        guard let url = navigationResponse.response.url else {
            if isPrimaryMainFrame {
                reportPrimaryNavigationSettlement(
                    RuntimeNavigationEvent(
                        stage: .cancelled,
                        destination: nil
                    ),
                    in: webView
                )
            }
            decisionHandler(.cancel)
            return
        }

        switch navigationPolicy.downloadDisposition(
            for: url,
            sourceOrigin: nil,
            trustedMainFrame: mainFrameIsTrusted(in: webView)
        ) {
        case .download:
            if isPrimaryMainFrame {
                reportPrimaryNavigationSettlement(
                    RuntimeNavigationEvent(
                        stage: .handedOff,
                        destination: navigationPolicy.destination(for: url)
                    ),
                    in: webView
                )
            }
            decisionHandler(.download)
        case .externalBrowser:
            if isPrimaryMainFrame {
                reportPrimaryNavigationSettlement(
                    RuntimeNavigationEvent(
                        stage: .handedOff,
                        destination: .external
                    ),
                    in: webView
                )
            }
            decisionHandler(.cancel)
            presentExternalURL(url)
        case .blocked:
            if isPrimaryMainFrame {
                reportPrimaryNavigationSettlement(
                    RuntimeNavigationEvent(
                        stage: .cancelled,
                        destination: navigationPolicy.destination(for: url)
                    ),
                    in: webView
                )
            }
            decisionHandler(.cancel)
        }
    }

    func webView(
        _ webView: WKWebView,
        navigationAction: WKNavigationAction,
        didBecome download: WKDownload
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            cancelDownload(download)
            return
        }
        let sourceOrigin = webOrigin(for: navigationAction.sourceFrame.securityOrigin)
        var context = downloadContext(
            for: webView, sourceOrigin: sourceOrigin
        )
        if isPrimaryWebView(webView), context.trustedMainFrame, navigationAction.sourceFrame.isMainFrame,
           sourceOrigin == instanceOrigin, let url = navigationAction.request.url,
           WebOrigin(url: url, requiresHTTPS: false) == instanceOrigin,
           let id = AttachmentAttempt.id(in: url) {
            context.attachment = AttachmentAttempt(id: id, url: url, document: attachmentDocument)
        }
        registerDownload(download, context: context)
    }

    func webView(
        _ webView: WKWebView,
        navigationResponse: WKNavigationResponse,
        didBecome download: WKDownload
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            cancelDownload(download)
            return
        }
        registerDownload(
            download,
            context: downloadContext(for: webView, sourceOrigin: nil)
        )
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation?) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        cancelPendingDialogs(for: webView)
        if isPrimaryWebView(webView) {
            let loadReason = navigation.flatMap {
                navigationLoadReasons.removeValue(forKey: ObjectIdentifier($0))
            } ?? nextLoadReason
            nextLoadReason = nil
            let destination = primaryNavigationDestination
                ?? runtimeDestination(in: webView)
            if destination == .instance {
                onInstancePageLoad?(loadReason ?? .other, isForeground())
            }
            if navigation !== cachedNavigation, !cachedPageUncovered {
                // A live navigation: the covered cached page is leaving. An
                // uncovered one stays until a document replaces it.
                leaveCachedPage()
            }
            systemScheduleNavigationEpoch += 1
            primaryResponseVerified = false
            primaryNavigationHops = webView.url.map { [$0] }
            primaryNavigationRedirects = 0
            preparePrimaryNavigationSettlement(for: webView, isMainFrame: true)
            activePrimaryNavigation = navigation
            primaryWebContentTerminationHandled = false
            primaryNavigationInProgress = true
            accountFallbackWorkItem?.cancel()
            accountFallbackWorkItem = nil
            accountFallbackVisibilityChanged(false)
            primaryLoadFailed = false
            updatePageColorScheme()
            runtimeNavigationChanged(
                RuntimeNavigationEvent(
                    stage: .started,
                    destination: destination,
                    fromCache: navigation != nil && navigation === cachedNavigation
                )
            )
            didStartLoading()
        } else {
            // A window the page opened begins a load: wherever it leads, it
            // may come to show the instance, and it has given no word.
            // Nothing reads ahead of the yes beside it.
            directPreference?.writesHeld?(instanceOrigin, false)
        }
    }

    func webView(
        _ webView: WKWebView,
        didReceiveServerRedirectForProvisionalNavigation navigation: WKNavigation!
    ) {
        guard acceptsRuntimeCallback(from: webView), isPrimaryWebView(webView) else { return }
        primaryNavigationRedirects += 1
    }

    /// A committed primary document counts as live only once it is known
    /// that no service worker answered for it; anything else voids it.
    private func verifyCommittedDocument(in webView: WKWebView, live: Bool) {
        primaryDocumentVerifiedEpoch = nil
        guard live else { return }
        let epoch = systemScheduleNavigationEpoch
        Task { @MainActor [weak self, weak webView] in
            guard let webView else { return }
            let controlled = try? await webView.callAsyncJavaScript(
                Self.controlledScript, contentWorld: Self.pageCacheWorld
            ) as? Bool
            guard let self, controlled == false, self.retainedWebView === webView,
                  self.systemScheduleNavigationEpoch == epoch, !self.isInvalidatedForAccountTransition
            else {
                return
            }
            self.primaryDocumentVerifiedEpoch = epoch
        }
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation?) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        // A new document: the one that held a take is gone.
        NativeHoldCapture.shared.stop(webView: webView)
        retainedWebViewFactory?.resetForNavigationCommit(in: webView)
        if isPrimaryWebView(webView) {
            resetComposerBottomInset()
            attachmentDocument &+= 1
            for task in attachmentObservers.values { task.cancel() }
            attachmentObservers.removeAll()
            verifyCommittedDocument(
                in: webView,
                live: (navigation == nil || navigation !== cachedNavigation)
                    && primaryResponseVerified
                    && Self.isTrustedNavigationPath(
                        primaryNavigationHops, redirects: primaryNavigationRedirects,
                        of: instanceOrigin, policy: navigationPolicy
                    )
            )
            // Used once: a later commit needs a response of its own.
            primaryResponseVerified = false
            primaryNavigationHops = nil
            primaryNavigationRedirects = 0
            if navigation !== cachedNavigation, cachedNavigation != nil {
                // A live document replaced the cached page.
                leaveCachedPage()
            }
            if navigation == nil || navigation === activePrimaryNavigation {
                activePrimaryNavigation = nil
            }
            if navigation !== staleReplacementNavigation {
                // Another document committed first (the user's own
                // navigation): nothing is left to replace.
                hasPendingStaleReplacement = false
            }
            staleReplacementNavigation = nil
            if let url = webView.url {
                primaryNavigationDestination = navigationPolicy.destination(
                    for: url
                )
            }
            runtimeNavigationChanged(
                RuntimeNavigationEvent(
                    stage: .committed,
                    destination: runtimeDestination(in: webView),
                    fromCache: navigation != nil && navigation === cachedNavigation
                )
            )
            blockedBackForwardNavigation = false
            resetAccountActionForNavigationCommit()
            updateBackNavigationGesture(in: webView)
            // Another origin has no shell script to report its scheme. An
            // instance document reports its own, so until then the status
            // bar keeps matching the page still on screen.
            if webView.url.flatMap({ WebOrigin(url: $0, requiresHTTPS: false) })
                != instanceOrigin {
                setPageColorScheme(nil)
            }
        } else {
            popupRecords[ObjectIdentifier(webView)]?.controller.didCommitNavigation(
                to: webView.url
            )
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation?) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        guard isPrimaryWebView(webView) else {
            return
        }
        if let navigation {
            navigationLoadReasons.removeValue(forKey: ObjectIdentifier(navigation))
        }
        guard claimPrimaryNavigationSettlement(in: webView) else {
            return
        }
        primaryNavigationInProgress = false
        updateBackNavigationGesture(in: webView)
        scheduleAccountFallbackIfNeeded()
        let fromCache = navigation != nil && navigation === cachedNavigation
        if !fromCache,
           webView.url.flatMap({ WebOrigin(url: $0, requiresHTTPS: false) }) == instanceOrigin {
            hasLoadedLive = true
            capturePage(in: webView)
        }
        runtimeNavigationChanged(
            RuntimeNavigationEvent(
                stage: .finished,
                destination: runtimeDestination(in: webView),
                fromCache: fromCache
            )
        )
        if fromCache {
            probeCachedPage()
        }
        if observesComposerBottomInset {
            startComposerBottomInsetObserver(in: webView)
        }
        didFinishLoading()
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation?,
        withError error: Error
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        if isPrimaryWebView(webView) {
            if let navigation {
                navigationLoadReasons.removeValue(forKey: ObjectIdentifier(navigation))
            }
            if navigation == nil || navigation === activePrimaryNavigation {
                activePrimaryNavigation = nil
            }
            primaryNavigationInProgress = false
        } else {
            let nsError = error as NSError
            let isCancelled = nsError.domain == NSURLErrorDomain
                && nsError.code == NSURLErrorCancelled
            let isFrameLoadInterrupted = nsError.domain == "WebKitErrorDomain"
                && nsError.code == 102
            if !isCancelled, !isFrameLoadInterrupted {
                popupRecords[ObjectIdentifier(webView)]?.controller.handleRetryFailureIfNeeded()
            }
        }
        reportLoadFailure(error, in: webView, navigation: navigation)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation?, withError error: Error) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        if isPrimaryWebView(webView) {
            if let navigation {
                navigationLoadReasons.removeValue(forKey: ObjectIdentifier(navigation))
            }
            if navigation == nil || navigation === activePrimaryNavigation {
                activePrimaryNavigation = nil
            }
            primaryNavigationInProgress = false
        }
        reportLoadFailure(error, in: webView, navigation: navigation)
    }

    func webView(
        _ webView: WKWebView,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (
            URLSession.AuthChallengeDisposition,
            URLCredential?
        ) -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.performDefaultHandling, nil)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        // The page that held the take is gone: nothing can stop it but us.
        NativeHoldCapture.shared.stop(webView: webView)
        retainedWebViewFactory?.selectionTouchForwarder.reset(for: webView)
        cancelPendingDialogs(for: webView)
        if isPrimaryWebView(webView) {
            resetComposerBottomInset()
            primaryDocumentVerifiedEpoch = nil
            cachedPageMatchEpoch = nil
            guard !primaryWebContentTerminationHandled else {
                return
            }
            primaryWebContentTerminationHandled = true
            primaryNavigationInProgress = false
            // The cached page went with its process. One shown uncovered
            // (its shell waits out an unreachable instance) is shown again,
            // so a process ended in the background brings back the same
            // page, not a live load of an instance that may be offline.
            let showsCachedPageAgain = cachedPageUncovered
            leaveCachedPage()
            // A replacement of a stale cached page went with it too: the
            // restart below loads live anyway, and a late failure of the
            // dead load must not take the restart's settlement.
            hasPendingStaleReplacement = false
            staleReplacementNavigation = nil
            activePrimaryNavigation = nil
            if showsCachedPageAgain {
                hasUsedCache = false
            }
            discardAllPopups(animated: false)
            reportPrimaryNavigationSettlement(
                RuntimeNavigationEvent(
                    stage: .restarting,
                    destination: runtimeDestination(in: webView)
                ),
                in: webView,
                evenWithoutPending: true
            )
            navigationLoadReasons.removeAll()
            nextLoadReason = nil
            updateBackNavigationGesture(in: webView)
            loadConfiguredInstance(reason: .processEnded)
        } else {
            closePopup(webView)
        }
    }
}

extension WebViewController: WKUIDelegate {
    func webView(
        _ webView: WKWebView,
        requestMediaCapturePermissionFor origin: WKSecurityOrigin,
        initiatedByFrame frame: WKFrameInfo,
        type: WKMediaCaptureType,
        decisionHandler: @escaping (WKPermissionDecision) -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            decisionHandler(.deny)
            return
        }
        let allowed = frame.isMainFrame
            && type == .microphone
            && webOrigin(for: origin) == instanceOrigin
        guard allowed else {
            decisionHandler(.deny)
            return
        }
        // Voice input sends speech to a third-party AI service. A page that asks
        // each account first carries the consent marker; an older one gets no
        // microphone and is told to update (VoiceConsentMarker).
        webView.evaluateJavaScript(VoiceConsentMarker.script) { [weak self, weak webView] result, error in
            guard let self, let webView, self.acceptsRuntimeCallback(from: webView) else {
                decisionHandler(.deny)
                return
            }
            switch error == nil ? VoiceConsentMarker(result: result) : .other {
            case .marked:
                decisionHandler(.grant)
            case .unmarkedWorkbench:
                decisionHandler(.deny)
                self.presentVoiceUpdateRequired(for: webView)
            case .other:
                decisionHandler(.deny)
            }
        }
    }

    private func presentPopupLoadFailureAlert(for url: URL?, in webView: WKWebView) {
        var dialogID: UUID?
        let alert = PopupLoadFailureAlert.make(for: url) { [weak self] in
            guard let dialogID else {
                return
            }
            self?.resolveDialog(dialogID, completion: {})
        }
        let identifier = registerDialog(for: webView, alert: alert, cancel: {})
        dialogID = identifier
        guard let presenter = dialogPresenter(for: webView) else {
            resolveDialog(identifier, completion: {})
            return
        }
        presenter.present(alert, animated: true)
    }

    private func presentVoiceUpdateRequired(for webView: WKWebView) {
        let alert = UIAlertController(
            title: String(localized: "voice.update_required.title"),
            message: String(localized: "voice.update_required.message"),
            preferredStyle: .alert
        )
        // Tracked like the page's own alerts, so it goes with its WebView and a
        // download that finished meanwhile is presented after it.
        let identifier = registerDialog(for: webView, alert: alert, cancel: {})
        alert.addAction(
            UIAlertAction(title: String(localized: "common.ok"), style: .default) { [weak self] _ in
                self?.resolveDialog(identifier, completion: {})
            }
        )
        guard let presenter = dialogPresenter(for: webView) else {
            resolveDialog(identifier, completion: {})
            return
        }
        presenter.present(alert, animated: true)
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            completionHandler()
            return
        }
        let alert = UIAlertController(
            title: dialogTitle(key: "browser.alert.title", frame: frame),
            message: message,
            preferredStyle: .alert
        )
        let identifier = registerDialog(
            for: webView,
            alert: alert,
            cancel: completionHandler
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.ok"), style: .default) { [weak self] _ in
                self?.resolveDialog(identifier, completion: completionHandler)
            }
        )

        guard let presenter = dialogPresenter(for: webView) else {
            resolveDialog(identifier, completion: completionHandler)
            return
        }
        presenter.present(alert, animated: true)
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            completionHandler(false)
            return
        }
        let alert = UIAlertController(
            title: dialogTitle(key: "browser.confirm.title", frame: frame),
            message: message,
            preferredStyle: .alert
        )
        let identifier = registerDialog(
            for: webView,
            alert: alert,
            cancel: { completionHandler(false) }
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.cancel"), style: .cancel) { [weak self] _ in
                self?.resolveDialog(identifier) {
                    completionHandler(false)
                }
            }
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.ok"), style: .default) { [weak self] _ in
                self?.resolveDialog(identifier) {
                    completionHandler(true)
                }
            }
        )

        guard let presenter = dialogPresenter(for: webView) else {
            resolveDialog(identifier) {
                completionHandler(false)
            }
            return
        }
        presenter.present(alert, animated: true)
    }

    func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        guard acceptsRuntimeCallback(from: webView) else {
            completionHandler(nil)
            return
        }
        let alert = UIAlertController(
            title: dialogTitle(key: "browser.prompt.title", frame: frame),
            message: prompt,
            preferredStyle: .alert
        )
        alert.addTextField { textField in
            textField.text = defaultText
        }
        let identifier = registerDialog(
            for: webView,
            alert: alert,
            cancel: { completionHandler(nil) }
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.cancel"), style: .cancel) { [weak self] _ in
                self?.resolveDialog(identifier) {
                    completionHandler(nil)
                }
            }
        )
        alert.addAction(
            UIAlertAction(title: String(localized: "common.ok"), style: .default) { [weak self, weak alert] _ in
                let text = alert?.textFields?.first?.text ?? ""
                self?.resolveDialog(identifier) {
                    completionHandler(text)
                }
            }
        )

        guard let presenter = dialogPresenter(for: webView) else {
            resolveDialog(identifier) {
                completionHandler(nil)
            }
            return
        }
        presenter.present(alert, animated: true)
    }

    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        guard acceptsRuntimeCallback(from: webView) else {
            return nil
        }
        guard let url = navigationAction.request.url else {
            return nil
        }

        let sourceOrigin = webOrigin(for: navigationAction.sourceFrame.securityOrigin)
        let trustedMainFrame = mainFrameIsTrusted(in: webView)
        if navigationAction.shouldPerformDownload {
            switch navigationPolicy.downloadDisposition(
                for: url,
                sourceOrigin: sourceOrigin,
                trustedMainFrame: trustedMainFrame
            ) {
            case .download:
                beginDownload(
                    navigationAction.request,
                    in: webView,
                    sourceOrigin: sourceOrigin
                )
            case .externalBrowser:
                presentExternalURL(url)
            case .blocked:
                break
            }
            return nil
        }

        switch navigationPolicy.newWindowDisposition(for: url) {
        case .childWebView:
            return presentChildWebView(using: configuration, from: webView)
        case .externalApplication:
            openExternalApplication(url)
        case .thirdPartySignIn(let provider):
            presentThirdPartySignInMessage(provider)
        }
        return nil
    }

    func webViewDidClose(_ webView: WKWebView) {
        guard acceptsRuntimeCallback(from: webView) else {
            return
        }
        closePopup(webView)
    }
}

extension WebViewController: WKDownloadDelegate {
    func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        guard acceptsRuntimeCallback(from: download) else {
            completionHandler(nil)
            return
        }
        if let attempt = downloadContexts[ObjectIdentifier(download)]?.attachment,
           !((response as? HTTPURLResponse)?.statusCode == 200
             && response.url == attempt.url && isAttachment(response)) {
            reportAttachment(for: download, kind: "failed", fields: ["reason": "unavailable"])
            _ = discardDownloadState(for: download)
            completionHandler(nil)
            return
        }
        do {
            let destination = try downloadDestination(for: suggestedFilename)
            downloadDestinations[ObjectIdentifier(download)] = destination
            completionHandler(destination)
            observeAttachment(download, response: response)
        } catch {
            let tracked = reportAttachment(for: download, kind: "failed", fields: ["reason": "save"])
            _ = discardDownloadState(for: download)
            completionHandler(nil)
            if !tracked { presentDownloadFailure() }
        }
    }

    func download(
        _ download: WKDownload,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        decisionHandler: @escaping (WKDownload.RedirectPolicy) -> Void
    ) {
        guard acceptsRuntimeCallback(from: download) else {
            decisionHandler(.cancel)
            return
        }
        let identifier = ObjectIdentifier(download)
        guard
            let context = downloadContexts[identifier],
            let url = request.url
        else {
            cancelledDownloads.insert(identifier)
            decisionHandler(.cancel)
            return
        }

        switch navigationPolicy.downloadDisposition(
            for: url,
            sourceOrigin: context.sourceOrigin,
            trustedMainFrame: context.trustedMainFrame
        ) {
        case .download:
            decisionHandler(.allow)
        case .externalBrowser:
            cancelledDownloads.insert(identifier)
            decisionHandler(.cancel)
            presentExternalURL(url)
        case .blocked:
            cancelledDownloads.insert(identifier)
            decisionHandler(.cancel)
        }
    }

    func download(
        _ download: WKDownload,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (
            URLSession.AuthChallengeDisposition,
            URLCredential?
        ) -> Void
    ) {
        guard acceptsRuntimeCallback(from: download) else {
            completionHandler(.cancelAuthenticationChallenge, nil)
            return
        }
        completionHandler(.performDefaultHandling, nil)
    }

    func downloadDidFinish(_ download: WKDownload) {
        guard acceptsRuntimeCallback(from: download) else {
            if let destination = discardDownloadState(for: download) {
                removeDownloadedFile(at: destination)
            }
            return
        }
        if downloadDestinations[ObjectIdentifier(download)] != nil {
            reportAttachment(for: download, kind: "exportReady")
        } else {
            reportAttachment(for: download, kind: "failed", fields: ["reason": "save"])
        }
        guard let destination = discardDownloadState(for: download) else {
            return
        }
        enqueueDownloadedFile(at: destination)
    }

    func download(
        _ download: WKDownload,
        didFailWithError error: Error,
        resumeData: Data?
    ) {
        guard acceptsRuntimeCallback(from: download) else {
            if let destination = discardDownloadState(for: download) {
                removeDownloadedFile(at: destination)
            }
            return
        }
        let identifier = ObjectIdentifier(download)
        let wasCancelled = cancelledDownloads.contains(identifier)
        let nsError = error as NSError
        let userCancelled = nsError.domain == NSURLErrorDomain && nsError.code == NSURLErrorCancelled
        let tracked = wasCancelled
            ? reportAttachment(for: download, kind: "failed", fields: ["reason": "unavailable"])
            : reportAttachment(for: download, kind: userCancelled ? "cancelled" : "failed",
                               fields: ["reason": nsError.domain == NSURLErrorDomain ? "connection" : "save"])
        if let destination = discardDownloadState(for: download) {
            removeDownloadedFile(at: destination)
        }
        if wasCancelled || userCancelled || tracked {
            return
        }
        presentDownloadFailure()
    }
}

struct PopupLoadFailureView: View {
    let targetName: String
    let canRetry: Bool
    let retry: () -> Void
    @Environment(\.locale) private var locale

    var body: some View {
        let title = String(
            format: String(
                localized: LocalizedStringResource(
                    "runtime.open.phase.failed.named",
                    locale: locale
                )
            ),
            locale: locale,
            targetName
        )
        GeometryReader { proxy in
            ScrollView {
                ContentUnavailableView {
                    Label(title, systemImage: "exclamationmark.triangle")
                } actions: {
                    if canRetry {
                        Button("browser.error.retry", action: retry)
                            .buttonStyle(.borderedProminent)
                            .tint(AvibeStyle.accent)
                            .foregroundStyle(AvibeStyle.onAccent)
                            .padding(.top, 16)
                            .accessibilityIdentifier("popup-load-failure-retry")
                    }
                }
                .frame(maxWidth: .infinity, minHeight: proxy.size.height)
            }
            .scrollBounceBehavior(.basedOnSize)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(uiColor: .systemBackground))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("popup-load-failure")
    }
}

enum PopupLoadFailureAlert {
    static func displayTarget(for url: URL?) -> String {
        if let host = url?.host, !host.isEmpty {
            return host
        }
        return url?.absoluteString ?? ""
    }

    @MainActor
    static func make(
        for url: URL?,
        locale: Locale = .current,
        onDismiss: @escaping () -> Void
    ) -> UIAlertController {
        let targetName = displayTarget(for: url)
        let title = String(
            format: String(
                localized: LocalizedStringResource(
                    "runtime.open.phase.failed.named",
                    locale: locale
                )
            ),
            locale: locale,
            targetName
        )
        let dismissTitle = String(
            localized: LocalizedStringResource(
                "runtime.open.timeout.dismiss",
                locale: locale
            )
        )
        let alert = UIAlertController(
            title: title,
            message: nil,
            preferredStyle: .alert
        )
        alert.addAction(
            UIAlertAction(title: dismissTitle, style: .cancel) { _ in
                onDismiss()
            }
        )
        return alert
    }
}

private final class PopupWebViewController: UIViewController {
    private var webView: WKWebView?
    private var webViewFactory: WebViewFactory?
    private let onClose: () -> Void
    private let onOpenInSafari: (URL) -> Void
    private var didRequestClose = false
    private var urlObservation: NSKeyValueObservation?
    private(set) var hasCommittedDocument = false
    private var failedURL: URL?
    private var showsLoadFailure = false
    private var isRetryingFailedURL = false
    private var failureHostingController: UIHostingController<PopupLoadFailureView>?
    private lazy var openInSafariButton = UIBarButtonItem(
        title: String(localized: "browser.open_in_safari"),
        style: .plain,
        target: self,
        action: #selector(openInSafari)
    )

    private var displayURL: URL? {
        failedURL ?? webView?.url
    }

    init(
        webView: WKWebView,
        webViewFactory: WebViewFactory,
        onClose: @escaping () -> Void,
        onOpenInSafari: @escaping (URL) -> Void
    ) {
        self.webView = webView
        self.webViewFactory = webViewFactory
        self.onClose = onClose
        self.onOpenInSafari = onOpenInSafari
        super.init(nibName: nil, bundle: nil)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func viewDidDisappear(_ animated: Bool) {
        super.viewDidDisappear(animated)
        if isBeingDismissed || navigationController?.isBeingDismissed == true {
            requestClose()
        }
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        guard let webView, let webViewFactory else {
            return
        }
        // A child shows arbitrary origins under native chrome, so it keeps
        // the safe areas outside its page.
        webViewFactory.install(webView, in: view, extent: .safeArea)
        navigationItem.leftBarButtonItem = UIBarButtonItem(
            title: String(localized: "common.done"),
            style: .done,
            target: self,
            action: #selector(close)
        )
        navigationItem.rightBarButtonItem = openInSafariButton
        urlObservation = webView.observe(\.url, options: [.initial, .new]) { [weak self] _, _ in
            guard let self else { return }
            self.updateNavigationItem(for: self.displayURL)
        }
        applyLoadFailureViewIfNeeded()
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        guard let webView else {
            return
        }
        webViewFactory?.refreshKeyboardViewportLayout(for: webView)
    }

    override func viewSafeAreaInsetsDidChange() {
        super.viewSafeAreaInsetsDidChange()
        guard let webView else {
            return
        }
        webViewFactory?.refreshKeyboardViewportLayout(for: webView)
    }

    func didCommitNavigation(to url: URL?) {
        if let url,
           !url.absoluteString.isEmpty,
           url.scheme?.lowercased() != "about" {
            hasCommittedDocument = true
        }
        clearLoadFailure()
    }

    func showLoadFailure(for url: URL?) {
        guard webView != nil, !didRequestClose else {
            return
        }
        failedURL = url
        showsLoadFailure = true
        isRetryingFailedURL = false
        updateNavigationItem(for: displayURL)
        applyLoadFailureViewIfNeeded()
    }

    func clearLoadFailure() {
        failedURL = nil
        showsLoadFailure = false
        isRetryingFailedURL = false
        failureHostingController?.view.isHidden = true
        webView?.accessibilityElementsHidden = false
        updateNavigationItem(for: displayURL)
    }

    func handleRetryFailureIfNeeded() {
        guard isRetryingFailedURL else {
            return
        }
        showLoadFailure(for: failedURL)
    }

    private func retryFailedLoad() {
        guard let webView, let url = failedURL else {
            return
        }
        isRetryingFailedURL = true
        showsLoadFailure = false
        failureHostingController?.view.isHidden = true
        webView.accessibilityElementsHidden = false
        var request = URLRequest(url: url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        webView.load(request)
    }

    private func applyLoadFailureViewIfNeeded() {
        guard isViewLoaded, showsLoadFailure else {
            return
        }
        let targetName = Self.displayTarget(for: failedURL)
        let failureView = PopupLoadFailureView(
            targetName: targetName,
            canRetry: failedURL != nil,
            retry: { [weak self] in
                self?.retryFailedLoad()
            }
        )
        webView?.accessibilityElementsHidden = true
        if let hostingController = failureHostingController {
            hostingController.rootView = failureView
            hostingController.view.isHidden = false
            view.bringSubviewToFront(hostingController.view)
            UIAccessibility.post(
                notification: .screenChanged,
                argument: hostingController.view
            )
            return
        }
        let hostingController = UIHostingController(rootView: failureView)
        hostingController.view.translatesAutoresizingMaskIntoConstraints = false
        hostingController.view.backgroundColor = .systemBackground
        addChild(hostingController)
        view.addSubview(hostingController.view)
        NSLayoutConstraint.activate([
            hostingController.view.topAnchor.constraint(
                equalTo: view.safeAreaLayoutGuide.topAnchor
            ),
            hostingController.view.leadingAnchor.constraint(
                equalTo: view.leadingAnchor
            ),
            hostingController.view.trailingAnchor.constraint(
                equalTo: view.trailingAnchor
            ),
            hostingController.view.bottomAnchor.constraint(
                equalTo: view.bottomAnchor
            ),
        ])
        hostingController.didMove(toParent: self)
        failureHostingController = hostingController
        UIAccessibility.post(
            notification: .screenChanged,
            argument: hostingController.view
        )
    }

    private static func displayTarget(for url: URL?) -> String {
        PopupLoadFailureAlert.displayTarget(for: url)
    }

    @objc
    private func close() {
        requestClose()
    }

    @objc
    private func openInSafari() {
        guard
            let url = displayURL,
            let scheme = url.scheme?.lowercased(),
            scheme == "http" || scheme == "https"
        else {
            return
        }
        onOpenInSafari(url)
    }

    private func updateNavigationItem(for url: URL?) {
        let displayTitle = url?.host?.isEmpty == false
            ? url?.host
            : url?.absoluteString
        navigationItem.title = displayTitle

        let scheme = url?.scheme?.lowercased()
        openInSafariButton.isEnabled = scheme == "http" || scheme == "https"
    }

    func invalidateForAccountTransition() {
        urlObservation?.invalidate()
        urlObservation = nil
        hasCommittedDocument = false
        failedURL = nil
        showsLoadFailure = false
        isRetryingFailedURL = false
        if let hostingController = failureHostingController {
            hostingController.willMove(toParent: nil)
            hostingController.view.removeFromSuperview()
            hostingController.removeFromParent()
            failureHostingController = nil
        }
        if let webView {
            webView.accessibilityElementsHidden = false
            webView.stopLoading()
            webView.navigationDelegate = nil
            webView.uiDelegate = nil
            webViewFactory?.unregister(webView)
            webView.removeFromSuperview()
        }
        webView = nil
        webViewFactory = nil
    }

    private func requestClose() {
        guard !didRequestClose else {
            return
        }
        didRequestClose = true
        onClose()
    }
}

/// One result for a continuation, from whichever of an answer or a deadline
/// comes first.
@MainActor
private final class HealthApprovalOnce {
    private var continuation: CheckedContinuation<Any?, Never>?
    init(_ continuation: CheckedContinuation<Any?, Never>) { self.continuation = continuation }
    func finish(_ value: Any?) {
        continuation?.resume(returning: value)
        continuation = nil
    }
}
