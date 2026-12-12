import SwiftUI

struct HealthConsentView: View {
    let request: HealthConsentRequest
    let answer: (Bool) -> Void
    var pageColorScheme: PageColorScheme? = nil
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

    private var metricList: String {
        let labels = request.metrics.map { metric in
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
        return ListFormatter.localizedString(byJoining: labels)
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
                        Text(metricList.prefix(1).uppercased() + metricList.dropFirst())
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
                    Button { answer(true) } label: {
                        Text(String(localized: "health.allow"))
                            .font(.body.weight(.semibold))
                            .frame(maxWidth: .infinity, minHeight: 48)
                            .foregroundStyle(AvibeStyle.onAccent)
                            .background(AvibeStyle.accent, in: RoundedRectangle(cornerRadius: 12))
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("health.allow")
                    Button(String(localized: "health.not_now"), role: .cancel) { answer(false) }
                        .frame(maxWidth: .infinity, minHeight: 44)
                        .buttonStyle(.plain)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("health.not_now")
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
        .interactiveDismissDisabled()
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
