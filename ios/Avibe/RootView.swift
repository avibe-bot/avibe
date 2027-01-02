import SwiftUI
import UIKit

@MainActor
struct SystemScheduleAccessibilityAnnouncer {
    static let live = SystemScheduleAccessibilityAnnouncer {
        UIAccessibility.post(notification: $0, argument: nil)
    }

    let post: (UIAccessibility.Notification) -> Void

    func didPresent(focusTitle: () -> Void) {
        focusTitle()
        post(.screenChanged)
    }

    func didDismiss() {
        post(.screenChanged)
    }
}

private enum RootDisclosureSheet: Identifiable {
    case aiConsent(AIConsentPrompt)
    case accountHealth(HealthAccountSheetForm)

    var id: String {
        switch self {
        case .aiConsent(let prompt): return "ai:\(prompt.id.uuidString)"
        case .accountHealth(let form): return "health:\(form.id)"
        }
    }
}

struct RootView: View {
    @EnvironmentObject private var appModel: AppModel

    private var activeDisclosureSheet: RootDisclosureSheet? {
        if let prompt = appModel.aiConsentPrompt {
            return .aiConsent(prompt)
        }
        if let form = appModel.accountHealthSheet {
            return .accountHealth(form)
        }
        return nil
    }

    @ViewBuilder
    private func disclosureSheetContent(
        _ sheet: RootDisclosureSheet,
        pageColorScheme: PageColorScheme?
    ) -> some View {
        switch sheet {
        case .aiConsent(let prompt):
            AIConsentSheet(
                prompt: prompt,
                controlPlaneURL: appModel.privacyPolicyControlPlaneURL,
                answer: { appModel.answerAIConsent($0) }
            )
        case .accountHealth(let form):
            HealthAccountSheetView(
                form: form,
                pageColorScheme: pageColorScheme,
                isConnecting: appModel.isAccountHealthConnecting,
                onConnect: { appModel.confirmAccountHealthConnect() },
                onDismiss: { appModel.dismissAccountHealthSheet() }
            )
        }
    }

    private func handleDisclosureDismiss(_ dismissed: RootDisclosureSheet) {
        switch dismissed {
        case .aiConsent:
            if appModel.aiConsentPrompt != nil {
                appModel.answerAIConsent(false)
            }
        case .accountHealth:
            if appModel.accountHealthSheet != nil {
                appModel.dismissAccountHealthSheet()
            }
        }
    }

    // Each layer keeps its own position, so Account can cover a runtime and
    // leave it untouched, and an account transition can release that runtime
    // without reloading the account page above it.
    var body: some View {
        ZStack(alignment: .top) {
            if let runtime = appModel.route.runtime {
                BrowserScreen(
                    runtime: runtime,
                    runtimeIdentity: appModel.runtimeIdentity
                )
                    .id(appModel.runtimeIdentity)
                    .allowsHitTesting(
                        !appModel.route.coversRuntime
                            && appModel.systemScheduleConfirmation == nil
                    )
                    .accessibilityHidden(
                        appModel.route.coversRuntime
                            || appModel.systemScheduleConfirmation != nil
                    )
            }
            if let startScreen = appModel.route.onboardingStartScreen {
                MobileOnboardingContainer(
                    coordinator: appModel.mobileSessionCoordinator,
                    startScreen: startScreen,
                    returnToRuntime: appModel.returnToRuntime,
                    healthStatus: appModel.healthAccountStatus,
                    openHealth: appModel.openHealthFromAccount,
                    waitForOpenSettlement: appModel.waitForAIConsentDiscovery
                )
                .ignoresSafeArea(.container, edges: .all)
            }
            if appModel.route == .loading {
                // Never a blocking spinner: the page's skeleton, and while an
                // open is under way the thin progress line over it.
                if appModel.runtimeOpenAttempt != nil
                    || appModel.mobileSessionCoordinator.hasStoredSelection
                {
                    RuntimeSkeleton()
                }
                if let attempt = appModel.runtimeOpenAttempt {
                    RuntimeOpenProgress(attempt: attempt) {
                        appModel.cancelRuntimeOpen(attemptID: attempt.id)
                    }
                } else {
                    // The session is being restored: the line, with no stage.
                    RuntimeProgressLine(label: Text("runtime.loading"))
                }
            }
            if appModel.route == .onboarding(.instances),
               let notice = appModel.runtimeOpenNotice
            {
                // The page's current block is the one way to open the
                // instance again; the notice only explains. At the bottom it
                // leaves the page's title, account button and current block
                // uncovered.
                RuntimeOpenNoticeBanner(
                    notice: notice,
                    dismiss: appModel.dismissRuntimeOpenNotice
                )
                .padding(.horizontal, 16)
                .padding(.bottom, 12)
                .frame(
                    maxWidth: .infinity,
                    maxHeight: .infinity,
                    alignment: .bottom
                )
            }
            if let confirmation = appModel.systemScheduleConfirmation {
                SystemScheduleConfirmationOverlay(
                    confirmation: confirmation,
                    now: appModel.currentSystemScheduleDate,
                    pageColorScheme: appModel.effectivePageColorScheme(
                        forInstanceID: confirmation.request.instanceID
                    ),
                    confirm: {
                        appModel.confirmSystemSchedule(id: confirmation.id)
                    },
                    cancel: {
                        appModel.denySystemSchedule(id: confirmation.id)
                    },
                    deferConfirmation: {
                        appModel.deferSystemSchedule(id: confirmation.id)
                    }
                )
            }
        }
        .sheet(
            isPresented: Binding(
                get: {
                    if case .accountOverBrowser = appModel.route {
                        return true
                    }
                    return false
                },
                set: { presented in
                    guard !presented else { return }
                    _ = appModel.returnToRuntime()
                }
            ),
            onDismiss: {
                _ = appModel.returnToRuntime()
            }
        ) {
            MobileOnboardingContainer(
                coordinator: appModel.mobileSessionCoordinator,
                startScreen: appModel.accountSheetStartScreen,
                returnToRuntime: appModel.returnToRuntime,
                healthStatus: appModel.healthAccountStatus,
                openHealth: appModel.openHealthFromAccount,
                waitForOpenSettlement: appModel.waitForAIConsentDiscovery,
                // The sheet takes the instance page's appearance (falling back
                // to the last remembered scheme for this instance, or the
                // system's on a first launch), so it does not flash or turn
                // light over a dark page.
                pageColorScheme: appModel.effectiveRuntimePageColorScheme
            )
            .ignoresSafeArea(.container, edges: .all)
            .presentationDetents([.large])
            .presentationDragIndicator(.visible)
            .sheet(
                item: Binding(
                    get: {
                        appModel.route.coversRuntime ? activeDisclosureSheet : nil
                    },
                    set: { sheet in
                        if sheet == nil, let current = activeDisclosureSheet {
                            handleDisclosureDismiss(current)
                        }
                    }
                )
            ) { sheet in
                disclosureSheetContent(sheet, pageColorScheme: appModel.effectiveRuntimePageColorScheme)
            }
        }
        .sheet(
            item: Binding(
                get: {
                    appModel.route.coversRuntime ? nil : activeDisclosureSheet
                },
                set: { sheet in
                    if sheet == nil, let current = activeDisclosureSheet {
                        handleDisclosureDismiss(current)
                    }
                }
            )
        ) { sheet in
            disclosureSheetContent(sheet, pageColorScheme: nil)
        }
        .background(Color(uiColor: .systemBackground))
    }
}

struct SystemScheduleHeroDisplay: Equatable {
    let timeText: String
    let dateText: String
    let crossTimeZoneBadge: String?

    static func make(
        fireAt: Date,
        timeZoneIdentifier: String,
        now: Date = Date(),
        deviceTimeZone: TimeZone = .current,
        locale: Locale = .current
    ) -> SystemScheduleHeroDisplay {
        let targetZone = TimeZone(identifier: timeZoneIdentifier) ?? deviceTimeZone

        let timeFormatter = DateFormatter()
        timeFormatter.locale = locale
        timeFormatter.timeZone = targetZone
        timeFormatter.dateFormat = "HH:mm"
        let timeText = timeFormatter.string(from: fireAt)

        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = targetZone
        let dayFormatter = DateFormatter()
        dayFormatter.locale = locale
        dayFormatter.timeZone = targetZone
        dayFormatter.setLocalizedDateFormatFromTemplate("MMMMdEEE")
        let formattedDay = dayFormatter.string(from: fireAt)

        let dateText: String
        let isToday = calendar.isDate(fireAt, inSameDayAs: now)
        let isTomorrow = calendar.date(byAdding: .day, value: 1, to: now)
            .map { calendar.isDate(fireAt, inSameDayAs: $0) } ?? false
        if isToday || isTomorrow {
            let relativeFormatter = RelativeDateTimeFormatter()
            relativeFormatter.locale = locale
            relativeFormatter.dateTimeStyle = .named
            relativeFormatter.unitsStyle = .full
            let rawRelative = relativeFormatter.localizedString(from: DateComponents(day: isToday ? 0 : 1))
            let relativeDay = rawRelative.prefix(1).uppercased(with: locale) + rawRelative.dropFirst()
            dateText = "\(relativeDay) · \(formattedDay)"
        } else {
            dateText = formattedDay
        }

        let crossTimeZoneBadge: String?
        if targetZone.secondsFromGMT(for: fireAt) != deviceTimeZone.secondsFromGMT(for: fireAt) {
            let shortZone = targetZone.localizedName(for: .shortGeneric, locale: locale)
                ?? targetZone.abbreviation(for: fireAt)
                ?? timeZoneIdentifier
            let offsetSeconds = targetZone.secondsFromGMT(for: fireAt)
            let sign = offsetSeconds >= 0 ? "+" : "-"
            let absSeconds = abs(offsetSeconds)
            let hours = absSeconds / 3600
            let minutes = (absSeconds % 3600) / 60
            let utcLabel = minutes == 0
                ? "UTC\(sign)\(hours)"
                : String(format: "UTC%@%d:%02d", sign, hours, minutes)
            crossTimeZoneBadge = "\(shortZone) · \(utcLabel)"
        } else {
            crossTimeZoneBadge = nil
        }

        return SystemScheduleHeroDisplay(
            timeText: timeText,
            dateText: dateText,
            crossTimeZoneBadge: crossTimeZoneBadge
        )
    }
}

extension PageColorScheme {
    var colorScheme: ColorScheme {
        switch self {
        case .light:
            return .light
        case .dark:
            return .dark
        }
    }
}

struct SystemScheduleConfirmationOverlay: View {
    let confirmation: SystemScheduleConfirmation
    let now: Date
    var pageColorScheme: PageColorScheme? = nil
    let confirm: () -> Void
    let cancel: () -> Void
    let deferConfirmation: () -> Void

    @Environment(\.colorScheme) private var systemColorScheme
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @AccessibilityFocusState private var titleIsFocused: Bool
    @State private var dragOffset: CGFloat = 0
    private let accessibilityAnnouncer =
        SystemScheduleAccessibilityAnnouncer.live

    private var resolvedColorScheme: ColorScheme {
        pageColorScheme?.colorScheme ?? systemColorScheme
    }

    private var isAlarm: Bool { confirmation.request.kind == .alarm }

    private var canDefer: Bool { confirmation.canDefer && !confirmation.isSubmitting }

    private var headerTitleKey: String {
        isAlarm
            ? "system_schedule.confirm.alarm.action"
            : "system_schedule.confirm.reminder.action"
    }

    private var disclosureKey: String {
        isAlarm
            ? "system_schedule.confirm.alarm.disclosure"
            : "system_schedule.confirm.reminder.disclosure"
    }

    private var actionKey: String {
        isAlarm
            ? "system_schedule.confirm.alarm.action"
            : "system_schedule.confirm.reminder.action"
    }

    private var iconTint: Color {
        isAlarm ? .orange : .cyan
    }

    private var sheetDragGesture: some Gesture {
        DragGesture(minimumDistance: 12)
            .onChanged { value in
                guard canDefer else { return }
                dragOffset = max(0, value.translation.height)
            }
            .onEnded { value in
                guard canDefer else {
                    dragOffset = 0
                    return
                }
                if value.translation.height > 72 || value.predictedEndTranslation.height > 140 {
                    dragOffset = 0
                    deferConfirmation()
                } else {
                    withAnimation(.spring(response: 0.28, dampingFraction: 0.85)) {
                        dragOffset = 0
                    }
                }
            }
    }

    @ViewBuilder
    private func declineButton(fullWidth: Bool) -> some View {
        Button(action: cancel) {
            Text("system_schedule.confirm.decline")
                .font(.body.weight(.medium))
                .foregroundStyle(.primary)
                .multilineTextAlignment(.center)
                .lineLimit(2)
                .minimumScaleFactor(0.85)
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
                .frame(
                    minWidth: fullWidth ? nil : 96,
                    maxWidth: fullWidth ? .infinity : nil,
                    minHeight: 48,
                    maxHeight: .infinity
                )
                .background(
                    Color(uiColor: .secondarySystemBackground),
                    in: RoundedRectangle(cornerRadius: 14, style: .continuous)
                )
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("system-schedule-cancel")
    }

    @ViewBuilder
    private var confirmButton: some View {
        Button(action: confirm) {
            Text(LocalizedStringKey(actionKey))
                .font(.body.weight(.semibold))
                .foregroundStyle(AvibeStyle.onAccent)
                .multilineTextAlignment(.center)
                .lineLimit(2)
                .minimumScaleFactor(0.85)
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
                .frame(maxWidth: .infinity, minHeight: 48, maxHeight: .infinity)
                .background(
                    AvibeStyle.accent,
                    in: RoundedRectangle(cornerRadius: 14, style: .continuous)
                )
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier("system-schedule-confirm")
    }

    @ViewBuilder
    private func sheetBody(hero: SystemScheduleHeroDisplay) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                ZStack {
                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                        .fill(iconTint.opacity(0.14))
                        .frame(width: 32, height: 32)
                    Image(systemName: isAlarm ? "alarm.fill" : "checklist")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(iconTint)
                }
                Text(LocalizedStringKey(headerTitleKey))
                    .font(.subheadline.weight(.semibold))
                    .accessibilityFocused($titleIsFocused)
                Spacer(minLength: 8)
                if canDefer {
                    Button(action: deferConfirmation) {
                        Text("system_schedule.confirm.later")
                            .font(.footnote.weight(.medium))
                            .foregroundStyle(.secondary)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 5)
                            .background(
                                Color(uiColor: .secondarySystemBackground),
                                in: Capsule()
                            )
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("system-schedule-defer")
                }
            }

            HStack(alignment: .lastTextBaseline, spacing: 12) {
                VStack(alignment: .leading, spacing: 6) {
                    Text(hero.timeText)
                        .font(.system(size: 44, weight: .bold, design: .rounded).monospacedDigit())
                        .foregroundStyle(.primary)
                    Text(hero.dateText)
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 8)
                if let badge = hero.crossTimeZoneBadge {
                    HStack(spacing: 4) {
                        Image(systemName: "clock")
                            .font(.caption2.weight(.semibold))
                        Text(badge)
                            .font(.caption.weight(.medium))
                    }
                    .foregroundStyle(.orange)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 5)
                    .background(.orange.opacity(0.12), in: Capsule())
                    .overlay(
                        Capsule().stroke(.orange.opacity(0.35), lineWidth: 1)
                    )
                }
            }
            .padding(.top, 18)

            VStack(alignment: .leading, spacing: 6) {
                Text(confirmation.request.title)
                    .font(.body.weight(.semibold))
                    .foregroundStyle(.primary)
                    .lineLimit(3)
                HStack(spacing: 6) {
                    Circle()
                        .fill(AvibeStyle.accent)
                        .frame(width: 6, height: 6)
                    Text(
                        String.localizedStringWithFormat(
                            String(localized: "system_schedule.confirm.from_instance"),
                            confirmation.instanceName
                        )
                    )
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(14)
            .background(
                Color(uiColor: .secondarySystemBackground),
                in: RoundedRectangle(cornerRadius: 14, style: .continuous)
            )
            .padding(.top, 18)

            Text(LocalizedStringKey(disclosureKey))
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.top, 12)

            Group {
                if confirmation.isSubmitting {
                    HStack(spacing: 10) {
                        ProgressView()
                            .tint(AvibeStyle.onAccent)
                        Text("system_schedule.confirm.submitting")
                            .font(.body.weight(.semibold))
                            .foregroundStyle(AvibeStyle.onAccent)
                    }
                    .frame(maxWidth: .infinity, minHeight: 48)
                    .background(
                        AvibeStyle.accent.opacity(0.85),
                        in: RoundedRectangle(cornerRadius: 14, style: .continuous)
                    )
                    .accessibilityIdentifier("system-schedule-submitting")
                } else if dynamicTypeSize.isAccessibilitySize {
                    VStack(spacing: 10) {
                        confirmButton
                        declineButton(fullWidth: true)
                    }
                } else {
                    HStack(spacing: 10) {
                        declineButton(fullWidth: false)
                        confirmButton
                    }
                    .fixedSize(horizontal: false, vertical: true)
                }
            }
            .padding(.top, 16)
        }
    }

    var body: some View {
        let hero = SystemScheduleHeroDisplay.make(
            fireAt: confirmation.request.fireAt,
            timeZoneIdentifier: confirmation.request.timeZoneIdentifier,
            now: now
        )

        ZStack(alignment: .bottom) {
            Color.black.opacity(0.28)
                .ignoresSafeArea()
                .onTapGesture {
                    if canDefer {
                        deferConfirmation()
                    }
                }

            VStack(alignment: .leading, spacing: 0) {
                if confirmation.canDefer {
                    Capsule()
                        .fill(Color.secondary.opacity(confirmation.isSubmitting ? 0.18 : 0.35))
                        .frame(width: 40, height: 5)
                        .frame(maxWidth: .infinity)
                        .padding(.top, 10)
                        .padding(.bottom, 14)
                        .contentShape(Rectangle())
                        .gesture(sheetDragGesture)
                } else {
                    Spacer().frame(height: 29)
                }

                ViewThatFits(in: .vertical) {
                    sheetBody(hero: hero)
                        .fixedSize(horizontal: false, vertical: true)
                        .gesture(sheetDragGesture)
                    ScrollView {
                        sheetBody(hero: hero)
                    }
                    .scrollBounceBehavior(.basedOnSize)
                }
            }
            .padding(.horizontal, 20)
            .padding(.bottom, 16)
            .frame(maxWidth: 500)
            .background {
                UnevenRoundedRectangle(
                    topLeadingRadius: 28,
                    bottomLeadingRadius: 0,
                    bottomTrailingRadius: 0,
                    topTrailingRadius: 28,
                    style: .continuous
                )
                .fill(Color(uiColor: .systemBackground))
                .ignoresSafeArea(edges: .bottom)
                .shadow(color: .black.opacity(0.22), radius: 28, y: -8)
            }
            .offset(y: max(0, dragOffset))
            .padding(.top, 20)
        }
        .environment(\.colorScheme, resolvedColorScheme)
        .accessibilityIdentifier("system-schedule-confirmation")
        .accessibilityAddTraits(.isModal)
        .onAppear {
            DispatchQueue.main.async {
                accessibilityAnnouncer.didPresent {
                    titleIsFocused = true
                }
            }
        }
        .onDisappear {
            accessibilityAnnouncer.didDismiss()
        }
    }
}

private struct BrowserScreen: View {
    @EnvironmentObject private var appModel: AppModel
    @Environment(\.colorScheme) private var colorScheme
    let runtime: MobileRuntimeContext
    let runtimeIdentity: Int

    @State private var showsAccountFallback = false
    @State private var pageColorScheme: PageColorScheme?
    @State private var bottomCardPadding: CGFloat = ComposerBottomInset.fallbackBottomPadding

    /// The scheme of what the status bar sits over: the page's own once it
    /// is known, otherwise the system's. The WebView itself always keeps
    /// the system appearance.
    private var chromeColorScheme: ColorScheme {
        switch pageColorScheme {
        case .light:
            return .light
        case .dark:
            return .dark
        case nil:
            return colorScheme
        }
    }

    var body: some View {
        let instance = runtime.instance
        let attempt = appModel.runtimeOpenAttempt.flatMap {
            $0.runtime == runtime ? $0 : nil
        }
        let attemptID = attempt?.id ?? appModel.runtimeIdentity
        let failed = attempt?.phase == .failed
        let overlay = BrowserOverlay(attemptPhase: attempt?.phase)
        // The direct listener is being bound again and this runtime's loads
        // wait for it. Shown over a page whose open is done; an open under
        // way has its own line, rows and failure screen.
        let recovery: AppModel.ListenerRecoveryPresentation = overlay == .none
            ? appModel.listenerRecoveryPresentation(for: runtime)
            : .none
        let showsBottomOverlayCard =
            (overlay == .showingCachedLive && attempt != nil)
            || (overlay == .cachedUnreachable && attempt != nil)
            || (overlay == .cachedOffline && attempt != nil)
            || (recovery == .unreachable && !appModel.runtimeHoldsItsAutomaticLoad)
        if let instanceOrigin = WebOrigin(url: instance.url) {
            VStack(spacing: 0) {
                if showsAccountFallback && !failed {
                    LegacyRuntimeToolbar(
                        instanceName: instance.name,
                        accountEmail: runtime.account.email,
                        showAccount: appModel.showAccount,
                        showInstancePicker: appModel.showInstancePicker
                    )
                    .environment(\.colorScheme, chromeColorScheme)
                }
                if overlay == .awaitingUser, let attempt {
                    RuntimeOpenAwaitingUserBanner(
                        instanceName: instance.name,
                        cancel: {
                            appModel.cancelRuntimeOpen(
                                attemptID: attempt.id
                            )
                        }
                    )
                    .padding(.horizontal, 16)
                    .padding(.vertical, 10)
                    .background(Color(uiColor: .systemBackground))
                }

                ZStack(alignment: .top) {
                    WebViewContainer(
                        instanceOrigin: instanceOrigin,
                        websiteDataStore: appModel.runtimeWebsiteDataStore,
                        pushCoordinator: appModel.pushCoordinator,
                        showAccount: appModel.showAccount,
                        showAccountRoot: appModel.showAccountRoot,
                        showInstances: appModel.showInstances,
                        showSignIn: appModel.showSignIn,
                        instanceName: appModel.selectedInstanceName,
                        instanceID: { instance.id },
                        deviceID: { appModel.systemScheduleDeviceID },
                        deviceDescription: { appModel.describeDevice(instanceID: instance.id) },
                        healthBindingTicket: { await appModel.healthBindingTicket(instanceID: instance.id) },
                        directStatus: appModel.directStatusProvider,
                        networkStatus: appModel.networkStatusProvider,
                        directHandover: appModel.directHandoverProvider,
                        directPreference: appModel.directPreferenceProvider,
                        directPageDiagnostics: appModel.directPageDiagnosticsProvider,
                        initialLoadReason: { appModel.takeRuntimeInitialLoadReason(for: runtime) },
                        onInstancePageLoad: appModel.directPageLoadRecorder(for: runtime),
                        liveActivity: appModel.handleLiveActivity,
                        healthConnect: appModel.connectHealth,
                        directLoadGate: appModel.directLoadGateProvider(for: runtime),
                        directInstanceLoad: appModel.directInstanceLoadNote(for: runtime),
                        pushOpenedAck: appModel.acknowledgePushOpened,
                        setBadgeCount: appModel.setBadgeCount,
                        reconcileNotifications: appModel.reconcileNotifications,
                        systemScheduleAdmission: appModel.captureSystemScheduleAdmission,
                        systemScheduleCapabilities: appModel.systemScheduleCapabilities,
                        systemScheduleRequest: appModel.requestPageSystemSchedule,
                        systemScheduleCancel: appModel.cancelPageSystemSchedule,
                        deviceLinkAdmission: appModel.captureDeviceLinkAdmission,
                        deviceLinkEnabled: appModel.deviceChannelEnabled,
                        accountFallbackVisibilityChanged: {
                            showsAccountFallback = $0
                        },
                        pageColorSchemeChanged: {
                            pageColorScheme = $0
                            appModel.recordRuntimePageColorScheme(
                                $0,
                                for: runtime,
                                runtimeIdentity: runtimeIdentity
                            )
                        },
                        runtimeNavigationChanged: { event in
                            appModel.handleRuntimeNavigation(
                                event,
                                attemptID: attemptID,
                                runtime: runtime
                            )
                        },
                        pageCache: appModel.runtimePageCacheAccess(for: runtime),
                        startURL: { appModel.takeRuntimeStartURL(for: runtime) },
                        cachedPageConnected: {
                            appModel.runtimeCachedPageConnected(
                                attemptID: attemptID,
                                runtime: runtime
                            )
                        },
                        cachedPageKeepsShell: {
                            appModel.runtimeCachedPageKeepsShell(
                                attemptID: attemptID,
                                runtime: runtime
                            )
                        },
                        observesComposerBottomInset: showsBottomOverlayCard,
                        composerBottomInsetChanged: { next in
                            if abs(bottomCardPadding - next) > 0.5 {
                                withAnimation(.easeOut(duration: 0.16)) {
                                    bottomCardPadding = next
                                }
                            }
                        },
                        didCreateController: {
                            appModel.registerRuntimeController(
                                $0,
                                for: runtime,
                                attemptID: attemptID
                            )
                        },
                        didReleaseWebViews: {
                            appModel.recordRuntimeReleaseBarrier($0)
                        },
                        didStartLoading: {},
                        didFinishLoading: {},
                        didFailLoading: {}
                    )
                    .ignoresSafeArea(.keyboard)
                    // The controller decides where the page ends; the Web
                    // UI reserves the status bar and the Home indicator
                    // strip itself. Below the legacy toolbar the top edge
                    // is not the screen's, so the page starts there.
                    .ignoresSafeArea(.container, edges: [.top, .bottom])

                    if overlay == .loading, let attempt {
                        // Until the page's document commits the WebView is
                        // blank: its skeleton stands in. The progress line
                        // stays until the document finishes and blocks
                        // nothing.
                        if attempt.phase != .loadingPage {
                            RuntimeSkeleton()
                        }
                        RuntimeOpenProgress(attempt: attempt) {
                            appModel.cancelRuntimeOpen(attemptID: attempt.id)
                        }
                    }

                    if overlay == .showingCachedLive, let attempt {
                        // The last page is on screen and live to touch: only
                        // the line, and past the long-wait mark one row
                        // saying it is the last content.
                        CachedRuntimeOpenProgress(
                            attempt: attempt,
                            bottomPadding: bottomCardPadding
                        )
                    }

                    if overlay == .cachedUnreachable, let attempt {
                        RuntimeCachedPageTimeoutBanner(
                            instanceName: attempt.runtime.instance.name,
                            bottomPadding: bottomCardPadding,
                            retry: { appModel.retryRuntimeCachedPage() }
                        )
                        .id(attempt.id)
                    }

                    if overlay == .cachedOffline, let attempt {
                        // avibe.bot lists the instance offline; its last
                        // page stays, and connects by itself when it is back.
                        RuntimeCachedPageOfflineBanner(
                            bottomPadding: bottomCardPadding,
                            retry: { appModel.retryOfflineCachedPage() },
                            switchInstance: { appModel.showInstances() }
                        )
                        .id(attempt.id)
                    }

                    if overlay == .loadFailure {
                        ContentUnavailableView {
                            Label(
                                String(
                                    format: NSLocalizedString(
                                        "browser.error.title.named",
                                        comment: ""
                                    ),
                                    instance.name
                                ),
                                systemImage: "wifi.exclamationmark"
                            )
                        } description: {
                            Text("browser.error.body")
                        } actions: {
                            // Retry is offered while the shell may
                            // reload (WebKit's normal path, a serving
                            // listener, or its port closed), and while
                            // something else may hold the listener's port,
                            // where the tap binds the port again. During
                            // a return's first attempt it is not shown;
                            // it returns when that settles.
                            if appModel.offersRetry(for: runtime) {
                                Button("browser.error.retry") {
                                    showsAccountFallback = false
                                    guard let attempt else {
                                        return
                                    }
                                    _ = appModel.retryRuntimeOpen(
                                        attemptID: attempt.id
                                    )
                                }
                                .buttonStyle(.borderedProminent)
                                .foregroundStyle(AvibeStyle.onAccent)
                            }

                            Button("browser.other_instances") {
                                appModel.showInstancePicker()
                            }
                        }
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(
                            Color(uiColor: .systemBackground)
                                .ignoresSafeArea(.container, edges: .top)
                        )
                    }

                    if recovery == .connecting {
                        // The page stays, live to touch. A WebView whose
                        // content process ended meanwhile has nothing to
                        // show until the listener serves: its skeleton.
                        if appModel.runtimeHoldsItsAutomaticLoad {
                            RuntimeSkeleton()
                        }
                        RuntimeProgressLine(label: Text("runtime.loading"))
                            .accessibilityIdentifier("listener-recovery-progress")
                    }

                    if appModel.holdsRetry(forAttempt: attemptID) {
                        // Retry was pressed while something else may hold
                        // the listener's port: it is made by itself once
                        // the port is the App's. The line says it is
                        // under way.
                        RuntimeProgressLine(label: Text("runtime.loading"))
                            .accessibilityIdentifier("held-retry-progress")
                    }

                    if recovery == .unreachable {
                        if appModel.runtimeHoldsItsAutomaticLoad {
                            // Nothing of the page is left to keep: the
                            // failure screen, with Retry in place.
                            ListenerRecoveryFailure(
                                instanceName: instance.name,
                                retry: { appModel.retryListenerRecovery() },
                                showInstances: { appModel.showInstancePicker() }
                            )
                        } else {
                            RuntimeCachedPageTimeoutBanner(
                                instanceName: instance.name,
                                bottomPadding: bottomCardPadding,
                                retry: { appModel.retryListenerRecovery() }
                            )
                        }
                    }
                }
            }
            .background(
                runtimeHeaderBackground(for: chromeColorScheme)
                    .ignoresSafeArea(.container, edges: .top)
            )
        } else {
            ContentUnavailableView {
                Label(
                    String(
                        format: NSLocalizedString(
                            "browser.error.title.named",
                            comment: ""
                        ),
                        instance.name
                    ),
                    systemImage: "exclamationmark.triangle"
                )
            } description: {
                Text("browser.error.body")
            } actions: {
                Button("browser.other_instances") {
                    appModel.showInstancePicker()
                }
            }
        }
    }
}

/// Avibe's colours in native chrome: the mint accent is the Web UI's
/// `--primary` (#10b981 light, #5bffa0 dark), as the Live Activity uses;
/// text on an accent fill is `--primary-foreground` (white light, #080812
/// dark). White on #10b981 is the owner's accepted brand pair (2.54:1,
/// ui/src/index.css); #080812 on #5bffa0 is 15:1.
enum AvibeStyle {
    static let accent = Color("AccentColor")
    static let onAccent = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 0x08 / 255, green: 0x08 / 255, blue: 0x12 / 255, alpha: 1)
            : .white
    })
    /// The Workbench's top bar (instance name, account), below the status
    /// bar: native chrome over a page stays below it.
    static let topBarHeight: CGFloat = 44
    /// The Workbench's bottom tab bar, above the Home indicator.
    static let tabBarHeight: CGFloat = 56
    /// What a page keeps at its bottom edge: the tab bar, or a chat's
    /// composer, whichever is taller. Native banners sit above it.
    static let bottomChromeHeight: CGFloat = 64
    /// The open's progress line, at the top edge below the status bar.
    static let progressLineHeight: CGFloat = 2.5
}

/// How an open that is under way shows itself at first: a thin line at the
/// top edge, below the status bar. No text and no button, and it takes no
/// touches; VoiceOver hears the stage once.
struct RuntimeOpenProgressLine: View {
    let attempt: RuntimeOpenAttempt

    var body: some View {
        let label = runtimeOpenPhaseText(
            attempt.phase,
            instanceName: attempt.runtime.instance.name
        )
        RuntimeProgressLine(label: Text(label))
            .onAppear {
                // Once per attempt, however many screens show its line.
                if RuntimeOpenAnnouncements.lastAnnounced != attempt.id {
                    RuntimeOpenAnnouncements.lastAnnounced = attempt.id
                    AccessibilityNotification.Announcement(label).post()
                }
            }
            .accessibilityIdentifier("runtime-open-progress")
    }
}

@MainActor
enum RuntimeOpenAnnouncements {
    static var lastAnnounced: Int?
}

/// The thin progress line itself: Avibe green at the top edge, below the
/// status bar. It takes no touches.
struct RuntimeProgressLine: View {
    let label: Text
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var sweeping = false

    var body: some View {
        GeometryReader { geometry in
            let segment = geometry.size.width * 0.3
            ZStack(alignment: .leading) {
                Rectangle().fill(AvibeStyle.accent.opacity(0.18))
                if reduceMotion {
                    Rectangle().fill(AvibeStyle.accent.opacity(0.6))
                } else {
                    Capsule()
                        .fill(AvibeStyle.accent)
                        .frame(width: segment)
                        .offset(x: sweeping ? geometry.size.width : -segment)
                }
            }
        }
        .frame(height: AvibeStyle.progressLineHeight)
        .clipped()
        .frame(maxHeight: .infinity, alignment: .top)
        .allowsHitTesting(false)
        .onAppear {
            withAnimation(.linear(duration: 1.4).repeatForever(autoreverses: false)) {
                sweeping = true
            }
        }
        .accessibilityElement()
        .accessibilityLabel(label)
    }
}

/// An open showing the instance's last page from the cache, uncovered: the
/// line, and past the long-wait mark one row over the content (dismissable).
struct CachedRuntimeOpenProgress: View {
    let attempt: RuntimeOpenAttempt
    var bottomPadding: CGFloat = ComposerBottomInset.fallbackBottomPadding
    @State private var dismissedAttempt: Int?

    var body: some View {
        ZStack {
            RuntimeOpenProgressLine(attempt: attempt)
            if attempt.isTakingLong, dismissedAttempt != attempt.id {
                RuntimeOpenSlowBanner(
                    showsLastContent: true,
                    isDatabaseMigrating: attempt.isDatabaseMigrating,
                    bottomPadding: bottomPadding,
                    dismiss: { dismissedAttempt = attempt.id }
                )
                .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.2), value: attempt.isTakingLong)
        .animation(.easeOut(duration: 0.2), value: attempt.isDatabaseMigrating)
        .onChange(of: attempt.isDatabaseMigrating) { _, migrating in
            if migrating {
                // Re-surface the row if the user dismissed the plain slow-open
                // notice before the instance reported a database migration.
                dismissedAttempt = nil
                AccessibilityNotification.Announcement(
                    String(localized: "runtime.open.migrating")
                ).post()
            }
        }
    }
}

/// avibe.bot lists the instance offline while its last page is shown: one
/// row where the long-wait row sits, in its style, with Retry and Switch
/// instance. It stays until the instance answers (the open is then done).
struct RuntimeCachedPageOfflineBanner: View {
    var bottomPadding: CGFloat = ComposerBottomInset.fallbackBottomPadding
    let retry: () -> Void
    let switchInstance: () -> Void

    var body: some View {
        // One line when the copy and both buttons fit; otherwise the copy
        // in full, and the buttons below it on the right (stacked when even
        // they do not fit side by side, at accessibility sizes).
        ViewThatFits(in: .horizontal) {
            HStack(alignment: .center, spacing: 10) {
                message
                    .frame(maxWidth: .infinity, alignment: .leading)
                buttons
            }
            VStack(alignment: .leading, spacing: 10) {
                message
                    .frame(maxWidth: .infinity, alignment: .leading)
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 10) {
                        Spacer(minLength: 0)
                        buttons
                    }
                    VStack(alignment: .trailing, spacing: 8) {
                        buttons
                    }
                    .frame(maxWidth: .infinity, alignment: .trailing)
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(
            .regularMaterial,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
        .shadow(color: .black.opacity(0.12), radius: 14, y: 6)
        .padding(.horizontal, 16)
        .padding(.bottom, bottomPadding)
        .frame(maxHeight: .infinity, alignment: .bottom)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("runtime-cached-offline")
        .onAppear {
            AccessibilityNotification.Announcement(
                NSLocalizedString("runtime.open.offline.body", comment: "")
            ).post()
        }
    }

    private var message: some View {
        Text("runtime.open.offline.body")
            .font(.subheadline.weight(.semibold))
            .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder private var buttons: some View {
        Button("runtime.open.offline.retry", action: retry)
            .buttonStyle(.bordered)
            .controlSize(.small)
            .tint(AvibeStyle.accent)
        Button("runtime.open.offline.switch", action: switchInstance)
            .buttonStyle(.bordered)
            .controlSize(.small)
            .tint(AvibeStyle.accent)
    }
}

/// The open of a cached page ran out of time: the content stays, and one
/// row says the instance is not reachable now, with Retry.
struct RuntimeCachedPageTimeoutBanner: View {
    let instanceName: String
    var bottomPadding: CGFloat = ComposerBottomInset.fallbackBottomPadding
    let retry: () -> Void
    @State private var dismissed = false
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        if !dismissed {
            content
        }
    }

    private var content: some View {
        HStack(alignment: .center, spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(
                    String(
                        format: NSLocalizedString("runtime.open.cached_timeout.title.named", comment: ""),
                        instanceName
                    )
                )
                .font(.subheadline.weight(.semibold))
                Text("runtime.open.cached_timeout.body")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .lineLimit(dynamicTypeSize.isAccessibilitySize ? 3 : 1)
            .frame(maxWidth: .infinity, alignment: .leading)
            Button("runtime.open.cached_timeout.retry", action: retry)
                .buttonStyle(.bordered)
                .controlSize(.small)
                .tint(AvibeStyle.accent)
            Button(action: { dismissed = true }) {
                Image(systemName: "xmark")
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)
            .accessibilityLabel(Text("runtime.open.timeout.dismiss"))
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(
            .regularMaterial,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
        .shadow(color: .black.opacity(0.12), radius: 14, y: 6)
        .padding(.horizontal, 16)
        .padding(.bottom, bottomPadding)
        .frame(maxHeight: .infinity, alignment: .bottom)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("runtime-cached-timeout")
        .onAppear {
            AccessibilityNotification.Announcement(
                String(
                    format: NSLocalizedString("runtime.open.cached_timeout.title.named", comment: ""),
                    instanceName
                )
            ).post()
        }
    }
}

/// The open's progress while no page content shows: the line, and past the
/// long-wait mark the banner with Cancel.
struct RuntimeOpenProgress: View {
    let attempt: RuntimeOpenAttempt
    let cancel: () -> Void

    var body: some View {
        ZStack {
            RuntimeOpenProgressLine(attempt: attempt)
            if attempt.offersCancel {
                RuntimeOpenSlowBanner(
                    showsLastContent: false,
                    isDatabaseMigrating: attempt.isDatabaseMigrating,
                    cancel: cancel
                )
                .transition(.opacity)
            }
        }
        .animation(.easeOut(duration: 0.2), value: attempt.offersCancel)
        .animation(.easeOut(duration: 0.2), value: attempt.isDatabaseMigrating)
        .onChange(of: attempt.offersCancel) { _, offers in
            // Cancel is the way out now: say so.
            if offers {
                let text = attempt.isDatabaseMigrating
                    ? String(localized: "runtime.open.migrating")
                    : String(localized: "runtime.open.slow")
                AccessibilityNotification.Announcement(text).post()
            }
        }
        .onChange(of: attempt.isDatabaseMigrating) { _, migrating in
            if migrating, attempt.offersCancel {
                AccessibilityNotification.Announcement(
                    String(localized: "runtime.open.migrating")
                ).post()
            }
        }
    }
}

/// An open that has run past the long-wait mark says so in one row above
/// the page's tab bar or composer. Over the last page's content it only
/// says that content is shown; with nothing to show it offers Cancel, back
/// to the instances. While the instance reports `database_migrating`, it
/// shows the shared database-update sentence in full without truncation,
/// keeping the Cancel or dismiss control.
struct RuntimeOpenSlowBanner: View {
    let showsLastContent: Bool
    var isDatabaseMigrating: Bool = false
    var bottomPadding: CGFloat = ComposerBottomInset.fallbackBottomPadding
    var cancel: (() -> Void)?
    var dismiss: (() -> Void)?
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    private var messageKey: LocalizedStringKey {
        if isDatabaseMigrating {
            return "runtime.open.migrating"
        }
        return showsLastContent
            ? "runtime.open.slow.last_content"
            : "runtime.open.slow"
    }

    var body: some View {
        // No spinner: the progress line at the top already shows the open is
        // under way, and the instance's name is on the page.
        Group {
            if isDatabaseMigrating, dynamicTypeSize.isAccessibilitySize {
                VStack(alignment: .leading, spacing: 10) {
                    message
                    HStack(spacing: 10) {
                        Spacer(minLength: 0)
                        trailingControls
                    }
                }
            } else {
                HStack(alignment: .center, spacing: 10) {
                    message
                    trailingControls
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
        .background(
            .regularMaterial,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
        .shadow(color: .black.opacity(0.12), radius: 14, y: 6)
        .padding(.horizontal, 16)
        .padding(.bottom, bottomPadding)
        .frame(maxHeight: .infinity, alignment: .bottom)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("runtime-open-slow")
    }

    @ViewBuilder private var message: some View {
        if isDatabaseMigrating {
            Text(messageKey)
                .font(.subheadline.weight(.semibold))
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        } else {
            Text(messageKey)
                .font(.subheadline.weight(.semibold))
                .lineLimit(dynamicTypeSize.isAccessibilitySize ? 3 : 1)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    @ViewBuilder private var trailingControls: some View {
        if let cancel {
            Button("common.cancel", action: cancel)
                .buttonStyle(.bordered)
                .controlSize(.small)
                .tint(AvibeStyle.accent)
        }
        if let dismiss {
            Button(action: dismiss) {
                Image(systemName: "xmark")
            }
            .buttonStyle(.plain)
            .foregroundStyle(.secondary)
            .accessibilityLabel(Text("runtime.open.timeout.dismiss"))
        }
    }
}

/// The page's shape before its first paint, with no data: a header, a few
/// list rows, and the tab bar. Touches stop at it.
struct RuntimeSkeleton: View {
    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Circle().frame(width: 32, height: 32)
                RoundedRectangle(cornerRadius: 6).frame(width: 44, height: 14)
                Spacer()
                Circle().frame(width: 28, height: 28)
            }
            .padding(.horizontal, 20)
            .frame(height: AvibeStyle.topBarHeight)
            .padding(.bottom, 16)
            ForEach(0..<7, id: \.self) { index in
                HStack(alignment: .top, spacing: 12) {
                    Circle().frame(width: 40, height: 40)
                    VStack(alignment: .leading, spacing: 8) {
                        RoundedRectangle(cornerRadius: 5)
                            .frame(width: index.isMultiple(of: 2) ? 150 : 110, height: 12)
                        RoundedRectangle(cornerRadius: 5)
                            .frame(maxWidth: index.isMultiple(of: 3) ? 220 : 260)
                            .frame(height: 10)
                    }
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 20)
                .padding(.vertical, 12)
            }
            Spacer(minLength: 0)
            HStack {
                ForEach(0..<4, id: \.self) { _ in
                    Spacer()
                    RoundedRectangle(cornerRadius: 6).frame(width: 28, height: 28)
                    Spacer()
                }
            }
            .padding(.vertical, 14)
            .padding(.bottom, 20)
        }
        .foregroundStyle(Color(uiColor: .tertiarySystemFill))
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(Color(uiColor: .systemBackground).ignoresSafeArea())
        // It covers a page that may already be painting underneath (a
        // sign-in redirect, a reload): taps stop here, as the old overlay's.
        .contentShape(Rectangle())
        .onTapGesture {}
        .accessibilityHidden(true)
        .accessibilityIdentifier("runtime-skeleton")
    }
}

private struct RuntimeOpenAwaitingUserBanner: View {
    let instanceName: String
    let cancel: () -> Void

    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: "person.crop.circle.badge.clock")
                .font(.title2)
                .foregroundStyle(.tint)
            VStack(alignment: .leading, spacing: 2) {
                Text(
                    String(
                        format: NSLocalizedString(
                            "runtime.open.awaiting_user.title.named",
                            comment: ""
                        ),
                        instanceName
                    )
                )
                .font(.subheadline.weight(.semibold))
                Text("runtime.open.awaiting_user.body")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Button("common.cancel", action: cancel)
                .buttonStyle(.bordered)
                .controlSize(.small)
        }
        .padding(14)
        .background(
            .regularMaterial,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
        .shadow(color: .black.opacity(0.12), radius: 14, y: 6)
        .accessibilityIdentifier("runtime-open-awaiting-user")
    }
}

private struct RuntimeOpenNoticeBanner: View {
    let notice: RuntimeOpenNotice
    let dismiss: () -> Void

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: "clock.badge.exclamationmark")
                .font(.title2)
                .foregroundStyle(.orange)
            VStack(alignment: .leading, spacing: 3) {
                Text(
                    String(
                        format: NSLocalizedString(
                            "runtime.open.timeout.title.named",
                            comment: ""
                        ),
                        notice.instanceName
                    )
                )
                .font(.subheadline.weight(.semibold))
                Text(
                    String(
                        format: NSLocalizedString(
                            "runtime.open.timeout.last_stage",
                            comment: ""
                        ),
                        runtimeOpenPhaseLabel(notice.lastPhase)
                    )
                )
                .font(.caption)
                .foregroundStyle(.secondary)
                // The page's current block, above the notice, reopens it.
                Text(
                    String(
                        format: NSLocalizedString(
                            "runtime.open.timeout.reopen_hint.named",
                            comment: ""
                        ),
                        notice.instanceName
                    )
                )
                .font(.caption)
                .foregroundStyle(.secondary)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Button(action: dismiss) {
                Image(systemName: "xmark")
            }
            .buttonStyle(.plain)
            .accessibilityLabel(Text("runtime.open.timeout.dismiss"))
        }
        .padding(14)
        .background(
            .regularMaterial,
            in: RoundedRectangle(cornerRadius: 14, style: .continuous)
        )
        .shadow(color: .black.opacity(0.12), radius: 14, y: 6)
        .accessibilityIdentifier("runtime-open-timeout-notice")
    }
}

private func runtimeOpenPhaseText(
    _ phase: RuntimeOpenPhase,
    instanceName: String
) -> String {
    let key: String
    switch phase {
    case .preparingRoute:
        key = "runtime.open.phase.preparing_route.named"
    case .connecting:
        key = "runtime.open.phase.connecting.named"
    case .authenticating:
        key = "runtime.open.phase.authenticating.named"
    case .loadingPage:
        key = "runtime.open.phase.loading_page.named"
    case .showingCached, .showingCachedLive, .cachedUnreachable, .cachedOffline:
        key = "runtime.open.phase.connecting.named"
    case .awaitingUser:
        key = "runtime.open.awaiting_user.title.named"
    case .documentLoaded:
        key = "runtime.open.phase.document_loaded.named"
    case .failed:
        key = "runtime.open.phase.failed.named"
    }
    return String(
        format: NSLocalizedString(key, comment: ""),
        instanceName
    )
}

private func runtimeOpenPhaseLabel(_ phase: RuntimeOpenPhase) -> String {
    let key: String
    switch phase {
    case .preparingRoute:
        key = "runtime.open.stage.preparing_route"
    case .connecting:
        key = "runtime.open.stage.connecting"
    case .authenticating:
        key = "runtime.open.stage.authenticating"
    case .loadingPage:
        key = "runtime.open.stage.loading_page"
    case .showingCached, .showingCachedLive, .cachedUnreachable, .cachedOffline:
        key = "runtime.open.stage.connecting"
    case .awaitingUser:
        key = "runtime.open.stage.awaiting_user"
    case .documentLoaded:
        key = "runtime.open.stage.document_loaded"
    case .failed:
        key = "runtime.open.stage.failed"
    }
    return NSLocalizedString(key, comment: "")
}

/// The listener could not be bound again in time and the runtime's WebView
/// has nothing to show: the instance cannot be reached now, with Retry in
/// place (the attempts go on underneath) and the way to the other instances.
private struct ListenerRecoveryFailure: View {
    let instanceName: String
    let retry: () -> Void
    let showInstances: () -> Void

    var body: some View {
        ContentUnavailableView {
            Label(
                String(
                    format: NSLocalizedString(
                        "browser.error.title.named",
                        comment: ""
                    ),
                    instanceName
                ),
                systemImage: "wifi.exclamationmark"
            )
        } description: {
            Text("browser.error.body")
        } actions: {
            Button("browser.error.retry", action: retry)
                .buttonStyle(.borderedProminent)
                .foregroundStyle(AvibeStyle.onAccent)
            Button("browser.other_instances", action: showInstances)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(
            Color(uiColor: .systemBackground)
                .ignoresSafeArea(.container, edges: .top)
        )
        .accessibilityIdentifier("listener-recovery-failure")
    }
}

/// What covers the runtime's WebView while its open is under way or has
/// ended without a page. (The listener's recovery is shown apart from it,
/// over a page whose open is done.)
enum BrowserOverlay: Equatable {
    case none
    case loading
    case showingCachedLive
    case cachedUnreachable
    case cachedOffline
    case awaitingUser
    case loadFailure

    init(attemptPhase: RuntimeOpenPhase?) {
        switch attemptPhase {
        case .preparingRoute, .connecting, .authenticating, .loadingPage,
             .showingCached:
            // A cached page stays covered until its instance answers,
            // unless its shell waits out an unreachable instance.
            self = .loading
        case .showingCachedLive:
            self = .showingCachedLive
        case .cachedUnreachable:
            self = .cachedUnreachable
        case .cachedOffline:
            self = .cachedOffline
        case .awaitingUser:
            self = .awaitingUser
        case .failed:
            self = .loadFailure
        case .documentLoaded, nil:
            self = .none
        }
    }

    init(isLoading: Bool, failed: Bool) {
        if failed {
            self = .loadFailure
        } else if isLoading {
            self = .loading
        } else {
            self = .none
        }
    }
}

struct LegacyRuntimeToolbar: View {
    @Environment(\.colorScheme) private var colorScheme

    let instanceName: String
    let accountEmail: String?
    let showAccount: () -> Void
    let showInstancePicker: () -> Void

    var body: some View {
        HStack(spacing: 12) {
            Text(instanceName)
                .font(.subheadline.weight(.semibold))
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)

            Menu {
                Button(
                    "browser.account",
                    systemImage: "person.crop.circle",
                    action: showAccount
                )
                Button(
                    "browser.change_instance",
                    systemImage: "arrow.triangle.2.circlepath",
                    action: showInstancePicker
                )
            } label: {
                Text(runtimeAccountInitial(for: accountEmail))
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(runtimeAccountAccent(for: colorScheme))
                    .frame(width: 32, height: 32)
                    .background(
                        runtimeAccountAccent(for: colorScheme).opacity(0.08),
                        in: Circle()
                    )
                    .overlay {
                        Circle()
                            .stroke(
                                runtimeAccountAccent(for: colorScheme)
                                    .opacity(0.35),
                                lineWidth: 1
                            )
                    }
            }
            .accessibilityLabel(Text("browser.menu.accessibility"))
        }
        .padding(.horizontal, 16)
        .frame(height: 56)
        .background(runtimeHeaderBackground(for: colorScheme))
        .overlay(alignment: .bottom) {
            Rectangle()
                .fill(runtimeHeaderBorder(for: colorScheme))
                .frame(height: 1)
        }
        .accessibilityIdentifier("legacy-runtime-toolbar")
    }
}

func runtimeAccountInitial(for email: String?) -> String {
    guard let email else {
        return "A"
    }
    let localPart = email.split(separator: "@", maxSplits: 1).first
    let trimmed = localPart?.trimmingCharacters(
        in: .whitespacesAndNewlines
    )
    return trimmed?.first.map { String($0).uppercased() } ?? "A"
}

private func runtimeHeaderBackground(
    for colorScheme: ColorScheme
) -> Color {
    colorScheme == .dark
        ? Color(red: 8 / 255, green: 8 / 255, blue: 18 / 255)
        : Color(red: 244 / 255, green: 246 / 255, blue: 251 / 255)
}

private func runtimeHeaderBorder(
    for colorScheme: ColorScheme
) -> Color {
    colorScheme == .dark
        ? Color.white.opacity(0.08)
        : Color(red: 8 / 255, green: 8 / 255, blue: 18 / 255)
            .opacity(0.08)
}

private func runtimeAccountAccent(
    for colorScheme: ColorScheme
) -> Color {
    colorScheme == .dark
        ? Color(red: 63 / 255, green: 224 / 255, blue: 229 / 255)
        : Color(red: 8 / 255, green: 145 / 255, blue: 178 / 255)
}
