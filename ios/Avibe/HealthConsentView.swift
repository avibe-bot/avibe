import SwiftUI

struct HealthConsentView: View {
    let request: HealthConsentRequest
    let answer: (Bool) -> Void
    var pageColorScheme: PageColorScheme? = nil
    /// Non-nil when opened from the Account page for an already-synced Avibe:
    /// replaces the Allow button with the synced status sentence and keeps `(i)`.
    var connectedStatusText: String? = nil
    /// True while creating the self-initiated `health.connect` request from Account:
    /// keeps the sheet visible with a working indicator on the Allow button.
    var isConnecting: Bool = false
    /// The history wording (#4510): only when the instance invites it, that
    /// is for a claim over the device link (`HealthConsentRequest.offersHistory`).
    var history: Bool { request.offersHistory }
    @State private var showsPrivacyDetails = false

    /// The system sheet asks "how much data" from iOS 27 on.
    static var asksHowMuchData: Bool { ProcessInfo.processInfo.operatingSystemVersion.majorVersion >= 27 }

    /// With history on iOS 27+, the "earlier records" clause gives way to the
    /// line about the system sheet's choice; before iOS 27 it stays.
    static func explanation(history: Bool, asksHowMuchData: Bool = Self.asksHowMuchData) -> String {
        history && !asksHowMuchData
            ? String(localized: "health.explanation.history") : String(localized: "health.explanation")
    }

    /// The line shown right before the system sheet opens, on iOS 27+ only.
    static func dataAmountHint(history: Bool, asksHowMuchData: Bool = Self.asksHowMuchData) -> String? {
        history && asksHowMuchData ? String(localized: "health.data_amount_hint") : nil
    }

    static func formattedMetricList(_ metrics: [String]) -> String {
        let labels = metrics.map { metric in
            switch metric {
            case "steps": String(localized: "health.metric.steps")
            case "activity": String(localized: "health.metric.activity")
            case "workouts": String(localized: "health.metric.workouts")
            case "sleep": String(localized: "health.metric.sleep")
            case "heart_rate": String(localized: "health.metric.heart_rate")
            case "resting_heart_rate": String(localized: "health.metric.resting_heart_rate")
            default: String(localized: "health.metric.hrv")
            }
        }
        let joined = ListFormatter.localizedString(byJoining: labels)
        return joined.prefix(1).uppercased() + joined.dropFirst()
    }

    private var metricList: String {
        Self.formattedMetricList(request.metrics)
    }

    /// What the page says before Allow, each its own section, in order: who can read the
    /// data, and where it may go next (Product, 11-30; Guideline 5.1.2(i): on the page
    /// itself, not only behind the details button).
    static let disclosures = ["health.access_summary", "health.ai_services"]

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    LabeledContent(String(localized: "health.sync_to"), value: request.target.name)
                    Text(request.target.origin)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .textSelection(.enabled)
                    Label {
                        Text(metricList)
                    } icon: {
                        Image(systemName: "heart")
                            .foregroundStyle(AvibeStyle.accent)
                    }
                }
                Section {
                    Text(String.localizedStringWithFormat(String(localized: "health.summary"), request.target.name))
                    // The phone this one replaces as the Health source, only
                    // when the instance named one; its name is plain text.
                    if let replaces = request.replacesName {
                        // Isolated, so a right-to-left name cannot reorder the sentence.
                        Text(String.localizedStringWithFormat(String(localized: "health.replaces"), "\u{2068}" + replaces + "\u{2069}"))
                            .accessibilityIdentifier("health.replaces")
                    }
                }
                ForEach(Self.disclosures, id: \.self) { key in
                    Section {
                        Text(String(localized: String.LocalizationValue(key)))
                            .accessibilityIdentifier(key)
                    }
                }
                if let hint = Self.dataAmountHint(history: history) {
                    Section {
                        Text(hint)
                            .accessibilityIdentifier("health.data_amount_hint")
                    }
                }
            }
            .safeAreaInset(edge: .bottom, spacing: 0) {
                VStack(spacing: 8) {
                    if let connectedStatusText {
                        Text(connectedStatusText)
                            .font(.body)
                            .foregroundStyle(.primary)
                            .multilineTextAlignment(.center)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, minHeight: 44)
                            .accessibilityIdentifier("health.synced_status")
                        Button(String(localized: "health.ok")) { answer(false) }
                            .font(.body.weight(.medium))
                            .frame(maxWidth: .infinity, minHeight: 44)
                            .buttonStyle(.plain)
                            .foregroundStyle(AvibeStyle.accent)
                            .accessibilityIdentifier("health.ok")
                    } else {
                        Button { answer(true) } label: {
                            Group {
                                if isConnecting {
                                    ProgressView()
                                        .tint(AvibeStyle.onAccent)
                                } else {
                                    Text(String(localized: "health.allow"))
                                        .font(.body.weight(.semibold))
                                        .foregroundStyle(AvibeStyle.onAccent)
                                }
                            }
                            .frame(maxWidth: .infinity, minHeight: 48)
                            .background(AvibeStyle.accent, in: RoundedRectangle(cornerRadius: 12))
                        }
                        .buttonStyle(.plain)
                        .disabled(isConnecting)
                        .accessibilityIdentifier("health.allow")
                        Button(String(localized: "health.not_now"), role: .cancel) { answer(false) }
                            .frame(maxWidth: .infinity, minHeight: 44)
                            .buttonStyle(.plain)
                            .foregroundStyle(.secondary)
                            .disabled(isConnecting)
                            .accessibilityIdentifier("health.not_now")
                    }
                }
                .padding(.horizontal, 20)
                .padding(.top, 12)
                .background(.bar)
            }
            .navigationTitle(String(localized: "health.title"))
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    Button { showsPrivacyDetails = true } label: {
                        Image(systemName: "info.circle")
                    }
                    .accessibilityLabel(String(localized: "health.privacy_details"))
                    .accessibilityIdentifier("health.privacy_details")
                }
            }
            .sheet(isPresented: $showsPrivacyDetails) {
                NavigationStack {
                    Form {
                        Section {
                            LabeledContent(String(localized: "health.sync_to"), value: request.target.name)
                            Text(request.target.origin)
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                                .textSelection(.enabled)
                        }
                        Section {
                            Text(Self.explanation(history: history))
                            Text(String(localized: "health.ai_disclosure"))
                        }
                        Section {
                            Text(String(localized: "health.stop"))
                            Text(String(localized: "health.single_instance"))
                        }
                    }
                    .navigationTitle(String(localized: "health.privacy_details"))
                    .navigationBarTitleDisplayMode(.inline)
                    .toolbar {
                        ToolbarItem(placement: .confirmationAction) {
                            Button(String(localized: "health.ok")) { showsPrivacyDetails = false }
                        }
                    }
                }
                .preferredColorScheme(pageColorScheme?.colorScheme)
            }
        }
        .preferredColorScheme(pageColorScheme?.colorScheme)
        .interactiveDismissDisabled(connectedStatusText == nil)
    }
}

/// Presents the Apple Health sheet opened from the Account page's Apple Health row
/// in one of its three forms: owner not connected, owner already synced, or member.
struct HealthAccountSheetView: View {
    let form: HealthAccountSheetForm
    var pageColorScheme: PageColorScheme? = nil
    var isConnecting: Bool = false
    let onConnect: () -> Void
    let onDismiss: () -> Void

    var body: some View {
        switch form {
        case .ownerNotConnected(let target, let metrics):
            HealthConsentView(
                request: HealthConsentRequest(
                    target: target,
                    metrics: metrics,
                    offersHistory: true
                ),
                answer: { accepted in
                    if accepted {
                        onConnect()
                    } else {
                        onDismiss()
                    }
                },
                pageColorScheme: pageColorScheme,
                isConnecting: isConnecting
            )
        case .ownerConnected(let target, let metrics):
            HealthConsentView(
                request: HealthConsentRequest(
                    target: target,
                    metrics: metrics,
                    offersHistory: true
                ),
                answer: { _ in onDismiss() },
                pageColorScheme: pageColorScheme,
                connectedStatusText: String(
                    format: NSLocalizedString("health.synced_status", comment: ""),
                    "\u{2068}\(target.name)\u{2069}"
                )
            )
        case .member(let target, let metrics):
            HealthMemberSheetView(
                instanceName: target.name,
                metrics: metrics,
                pageColorScheme: pageColorScheme,
                onDismiss: onDismiss
            )
        }
    }
}

/// Compact Apple Health sheet for a member of an Avibe (`ui/design: mobile-app/disclosures/health-member`):
/// Sync to + Avibe name (no address), heart + data kinds, one centered sentence, and OK in accent color.
/// No paragraphs and no (i) details button.
private struct HealthMemberSheetView: View {
    let instanceName: String
    let metrics: [String]
    var pageColorScheme: PageColorScheme? = nil
    let onDismiss: () -> Void

    @State private var measuredHeight: CGFloat = 0
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 0) {
                    VStack(spacing: 0) {
                        HStack(spacing: 12) {
                            Text(String(localized: "health.sync_to"))
                                .font(.body)
                                .foregroundStyle(.primary)
                            Spacer(minLength: 8)
                            Text(instanceName)
                                .font(.body)
                                .foregroundStyle(.secondary)
                                .lineLimit(2)
                                .multilineTextAlignment(.trailing)
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 11)
                        .frame(minHeight: 44)

                        Divider()
                            .padding(.leading, 16)

                        HStack(alignment: .center, spacing: 12) {
                            Image(systemName: "heart")
                                .foregroundStyle(AvibeStyle.accent)
                            Text(HealthConsentView.formattedMetricList(metrics))
                                .font(.body)
                                .foregroundStyle(.primary)
                                .fixedSize(horizontal: false, vertical: true)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 11)
                        .frame(minHeight: 44)
                    }
                    .background(
                        Color(uiColor: .secondarySystemGroupedBackground),
                        in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                    )
                    .padding(.top, 8)

                    Text(String(localized: "health.member_only"))
                        .font(.body)
                        .foregroundStyle(.primary)
                        .multilineTextAlignment(.center)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 16)
                        .padding(.top, 28)
                        .padding(.bottom, 12)
                        .accessibilityIdentifier("health.member_only")
                }
                .padding(.horizontal, 16)
                .background(
                    GeometryReader { proxy in
                        Color.clear.preference(
                            key: HealthMemberSheetHeightKey.self,
                            value: proxy.size.height
                        )
                    }
                )
            }
            .background(Color(uiColor: .systemGroupedBackground))
            .safeAreaInset(edge: .bottom, spacing: 0) {
                Button(String(localized: "health.ok")) { onDismiss() }
                    .font(.body.weight(.medium))
                    .frame(maxWidth: .infinity, minHeight: 44)
                    .buttonStyle(.plain)
                    .foregroundStyle(AvibeStyle.accent)
                    .padding(.horizontal, 20)
                    .padding(.top, 12)
                    .padding(.bottom, 8)
                    .background(.bar)
                    .accessibilityIdentifier("health.ok")
            }
            .navigationTitle(String(localized: "health.title"))
            .navigationBarTitleDisplayMode(.inline)
        }
        .preferredColorScheme(pageColorScheme?.colorScheme)
        .onPreferenceChange(HealthMemberSheetHeightKey.self) { height in
            if height > 0 {
                measuredHeight = height
            }
        }
        .presentationDetents(detents)
        .presentationDragIndicator(.hidden)
    }

    private var detents: Set<PresentationDetent> {
        guard horizontalSizeClass == .compact, measuredHeight > 0 else {
            return [.large]
        }
        let desired = measuredHeight + 132
        let screenHeight = UIScreen.main.bounds.height
        let capped = min(desired, screenHeight * 0.88)
        if capped >= screenHeight * 0.85 {
            return [.large]
        }
        return [.height(capped), .large]
    }
}

private struct HealthMemberSheetHeightKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

struct HealthConsentHost: ViewModifier {
    @ObservedObject var health: HealthSyncCoordinator
    var pageColorScheme: @MainActor (String) -> PageColorScheme? = { _ in nil }
    @State private var presentedConsentID: UUID?

    func body(content: Content) -> some View {
        content
            .sheet(item: Binding(get: { health.consent }, set: {
                if $0 == nil, health.consent != nil { health.answerConsent(false) }
            }), onDismiss: {
                if let id = presentedConsentID { health.consentDismissed(id: id) }
                presentedConsentID = nil
            }) { request in
                HealthConsentView(
                    request: request,
                    answer: { health.answerConsent($0, afterDismissal: true) },
                    pageColorScheme: pageColorScheme(request.target.instanceID)
                )
                    .onAppear {
                        presentedConsentID = request.id
                        health.consentAppeared(id: request.id)
                    }
            }
            .alert(String(localized: "health.title"), isPresented: Binding(
                get: { health.notice != nil }, set: { if !$0 { health.dismissNotice() } }
            )) {
                Button(String(localized: "health.ok")) { health.dismissNotice() }
            } message: {
                Text(LocalizedStringKey(health.notice ?? "health.connection_failed"))
            }
    }
}
