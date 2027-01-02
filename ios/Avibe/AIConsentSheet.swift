import SwiftUI
import UIKit
import WebKit

/// Native "Before you start" sheet presented before an Avibe opens whenever it uses
/// an AI or speech service that the signed-in account has not yet agreed to on this phone.
///
/// Visual spec: `ui/design/frames/mobile-app/disclosures.design.tsx` (`ai-named`, `ai-unnamed`)
/// and Product copy rulings (85986, 85995).
/// - Scrollable body so long source lists (10+ sources) and accessibility Dynamic Type
///   never clip or push the buttons off screen on iPhone or iPad.
/// - Adaptive compact height on iPhone when content is short; standard system sheet on iPad.
/// - No lock, shield, or warning icons.
struct AIConsentSheet: View {
    let prompt: AIConsentPrompt
    let controlPlaneURL: URL
    let answer: (Bool) -> Void

    @State private var showsPrivacyPolicy = false
    @State private var measuredHeight: CGFloat = 0
    @Environment(\.horizontalSizeClass) private var horizontalSizeClass

    private var introText: String {
        let key = prompt.includesSpeech
            ? "ai_consent.intro.with_speech"
            : "ai_consent.intro.without_speech"
        return String(
            format: NSLocalizedString(key, comment: ""),
            // Isolate instance name so RTL characters cannot reorder the sentence.
            "\u{2068}\(prompt.instanceName)\u{2069}"
        )
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 0) {
                    Text(introText)
                        .font(.body)
                        .foregroundStyle(.primary)
                        .fixedSize(horizontal: false, vertical: true)
                        .padding(.horizontal, 16)
                        .padding(.top, 4)

                    VStack(spacing: 0) {
                        ForEach(Array(prompt.services.enumerated()), id: \.element.id) { index, service in
                            AIServiceRow(service: service)
                            if index < prompt.services.count - 1 {
                                Divider()
                                    .padding(.leading, 52)
                            }
                        }
                    }
                    .background(
                        Color(uiColor: .secondarySystemGroupedBackground),
                        in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                    )
                    .padding(.top, 14)
                    .accessibilityIdentifier("ai-consent-services")

                    Button {
                        showsPrivacyPolicy = true
                    } label: {
                        Text(String(localized: "ai_consent.privacy_policy"))
                            .font(.subheadline)
                            .foregroundStyle(AvibeStyle.accent)
                            .padding(.vertical, 10)
                            .padding(.horizontal, 16)
                    }
                    .buttonStyle(.plain)
                    .padding(.top, 6)
                    .accessibilityIdentifier("ai-consent-privacy-policy")
                }
                .padding(.horizontal, 16)
                .padding(.bottom, 16)
                .background(
                    GeometryReader { proxy in
                        Color.clear.preference(
                            key: AIConsentContentHeightKey.self,
                            value: proxy.size.height
                        )
                    }
                )
            }
            .background(Color(uiColor: .systemGroupedBackground))
            .safeAreaInset(edge: .bottom, spacing: 0) {
                VStack(spacing: 8) {
                    Button { answer(true) } label: {
                        Text(String(localized: "ai_consent.agree"))
                            .font(.body.weight(.semibold))
                            .frame(maxWidth: .infinity, minHeight: 48)
                            .foregroundStyle(AvibeStyle.onAccent)
                            .background(
                                AvibeStyle.accent,
                                in: RoundedRectangle(cornerRadius: 12, style: .continuous)
                            )
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("ai-consent-agree")

                    Button(String(localized: "ai_consent.not_now"), role: .cancel) {
                        answer(false)
                    }
                    .font(.body)
                    .frame(maxWidth: .infinity, minHeight: 44)
                    .buttonStyle(.plain)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier("ai-consent-not-now")
                }
                .padding(.horizontal, 20)
                .padding(.top, 12)
                .padding(.bottom, 8)
                .background(.bar)
            }
            .navigationTitle(String(localized: "ai_consent.title"))
            .navigationBarTitleDisplayMode(.inline)
            .sheet(isPresented: $showsPrivacyPolicy) {
                AvibePrivacyPolicySheet(controlPlaneURL: controlPlaneURL)
            }
        }
        .onPreferenceChange(AIConsentContentHeightKey.self) { height in
            if height > 0 {
                measuredHeight = height
            }
        }
        .presentationDetents(detents)
        .presentationDragIndicator(.hidden)
        .interactiveDismissDisabled()
    }

    private var detents: Set<PresentationDetent> {
        // On iPad use the system sheet presentation directly; on iPhone fit the
        // sheet to its measured content when short and allow full expansion when
        // long or under large Dynamic Type.
        guard horizontalSizeClass == .compact, measuredHeight > 0 else {
            return [.large]
        }
        // Nav bar (~56pt) + sticky button bar (~126pt) + measured scroll content.
        let desired = measuredHeight + 182
        let screenHeight = UIScreen.main.bounds.height
        let capped = min(desired, screenHeight * 0.88)
        if capped >= screenHeight * 0.85 {
            return [.large]
        }
        return [.height(capped), .large]
    }
}

private struct AIConsentContentHeightKey: PreferenceKey {
    static var defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) {
        value = max(value, nextValue())
    }
}

private struct AIServiceRow: View {
    let service: AIServiceEntry
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    private var labelText: String {
        if service.isFallbackOther {
            return String(localized: "ai_consent.other_services")
        }
        if service.role == .speech {
            return service.isOrganizationSpeech
                ? String(localized: "ai_consent.speech.organization")
                : String(localized: "ai_consent.speech.personal")
        }
        return service.displayName
    }

    private var roleText: String? {
        switch service.role {
        case .model:
            return String(localized: "ai_consent.role.answers_you")
        case .speech:
            return String(localized: "ai_consent.role.speech")
        case .other:
            return nil
        }
    }

    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            ZStack {
                if service.role == .speech {
                    Image(systemName: "mic")
                        .font(.system(size: 17, weight: .medium))
                        .foregroundStyle(.primary)
                } else if let vendorID = service.vendorID, let mark = VendorBrandMark.mark(for: vendorID) {
                    VendorMarkView(mark: mark)
                }
            }
            .frame(width: 24, height: 24)
            .accessibilityHidden(true)

            if let roleText {
                if dynamicTypeSize.isAccessibilitySize {
                    // At accessibility text sizes never clip the service name: show
                    // both whole with no line limit and the small word below the name.
                    VStack(alignment: .leading, spacing: 2) {
                        Text(labelText)
                            .font(.body)
                            .foregroundStyle(.primary)
                            .fixedSize(horizontal: false, vertical: true)
                        Text(roleText)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    // Keep name (leading) and small role word (trailing) side by side,
                    // each allowed up to two lines on narrow widths.
                    HStack(alignment: .center, spacing: 10) {
                        Text(labelText)
                            .font(.body)
                            .foregroundStyle(.primary)
                            .lineLimit(2)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Text(roleText)
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.trailing)
                            .lineLimit(2)
                            .fixedSize(horizontal: false, vertical: true)
                            .layoutPriority(1)
                    }
                }
            } else {
                Text(labelText)
                    .font(.body)
                    .foregroundStyle(.primary)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 11)
        .frame(minHeight: 44, alignment: .leading)
    }
}

/// Presents `AvibePage.privacyPolicy` in the App's standard `AvibePageViewController` sheet.
private struct AvibePrivacyPolicySheet: UIViewControllerRepresentable {
    let controlPlaneURL: URL
    @Environment(\.dismiss) private var dismiss

    func makeUIViewController(context: Context) -> UINavigationController {
        let controller = AvibePageViewController(
            page: .privacyPolicy,
            controlPlane: controlPlaneURL,
            websiteDataStore: .nonPersistent(),
            onFinish: { _ in
                dismiss()
            }
        )
        return UINavigationController(rootViewController: controller)
    }

    func updateUIViewController(_ uiViewController: UINavigationController, context: Context) {}
}

// MARK: - Optical vendor brand marks (mirrored from ui/src/components/settings/models/vendorMarks.ts)

struct VendorBrandMark {
    let path: String
    let ink: CGRect

    static func mark(for vendorID: String) -> VendorBrandMark? {
        switch vendorID.lowercased() {
        case "anthropic":
            return VendorBrandMark(
                path: "M17.3041 3.541h-3.6718l6.696 16.918H24Zm-10.6082 0L0 20.459h3.7442l1.3693-3.5527h7.0052l1.3693 3.5528h3.7442L10.5363 3.5409Zm-.3712 10.2232 2.2914-5.9456 2.2914 5.9456Z",
                ink: CGRect(x: 0, y: 3.54, width: 24, height: 16.92)
            )
        case "openai":
            return VendorBrandMark(
                path: "M22.2819 9.8211a5.9847 5.9847 0 0 0-.5157-4.9108 6.0462 6.0462 0 0 0-6.5098-2.9A6.0651 6.0651 0 0 0 4.9807 4.1818a5.9847 5.9847 0 0 0-3.9977 2.9 6.0462 6.0462 0 0 0 .7427 7.0966 5.98 5.98 0 0 0 .511 4.9107 6.051 6.051 0 0 0 6.5146 2.9001A5.9847 5.9847 0 0 0 13.2599 24a6.0557 6.0557 0 0 0 5.7718-4.2058 5.9894 5.9894 0 0 0 3.9977-2.9001 6.0557 6.0557 0 0 0-.7475-7.0729zm-9.022 12.6081a4.4755 4.4755 0 0 1-2.8764-1.0408l.1419-.0804 4.7783-2.7582a.7948.7948 0 0 0 .3927-.6813v-6.7369l2.02 1.1686a.071.071 0 0 1 .038.052v5.5826a4.504 4.504 0 0 1-4.4945 4.4944zm-9.6607-4.1254a4.4708 4.4708 0 0 1-.5346-3.0137l.142.0852 4.783 2.7582a.7712.7712 0 0 0 .7806 0l5.8428-3.3685v2.3324a.0804.0804 0 0 1-.0332.0615L9.74 19.9502a4.4992 4.4992 0 0 1-6.1408-1.6464zM2.3408 7.8956a4.485 4.485 0 0 1 2.3655-1.9728V11.6a.7664.7664 0 0 0 .3879.6765l5.8144 3.3543-2.0201 1.1685a.0757.0757 0 0 1-.071 0l-4.8303-2.7865A4.504 4.504 0 0 1 2.3408 7.872zm16.5963 3.8558L13.1038 8.364 15.1192 7.2a.0757.0757 0 0 1 .071 0l4.8303 2.7913a4.4944 4.4944 0 0 1-.6765 8.1042v-5.6772a.79.79 0 0 0-.407-.667zm2.0107-3.0231l-.142-.0852-4.7735-2.7818a.7759.7759 0 0 0-.7854 0L9.409 9.2297V6.8974a.0662.0662 0 0 1 .0284-.0615l4.8303-2.7866a4.4992 4.4992 0 0 1 6.6802 4.66zM8.3065 12.863l-2.02-1.1638a.0804.0804 0 0 1-.038-.0567V6.0742a4.4992 4.4992 0 0 1 7.3757-3.4537l-.142.0805L8.704 5.459a.7948.7948 0 0 0-.3927.6813zm1.0976-2.3654l2.602-1.4998 2.6069 1.4998v2.9994l-2.5974 1.4997-2.6067-1.4997Z",
                ink: CGRect(x: 0.16, y: 0, width: 23.67, height: 24)
            )
        case "google", "gemini":
            return VendorBrandMark(
                path: "M11.04 19.32Q12 21.51 12 24q0-2.49.93-4.68.96-2.19 2.58-3.81t3.81-2.55Q21.51 12 24 12q-2.49 0-4.68-.93a12.3 12.3 0 0 1-3.81-2.58 12.3 12.3 0 0 1-2.58-3.81Q12 2.49 12 0q0 2.49-.96 4.68-.93 2.19-2.55 3.81a12.3 12.3 0 0 1-3.81 2.58Q2.49 12 0 12q2.49 0 4.68.96 2.19.93 3.81 2.55t2.55 3.81",
                ink: CGRect(x: 0, y: 0, width: 24, height: 24)
            )
        case "deepseek":
            return VendorBrandMark(
                path: "M23.748 4.651c-.254-.124-.364.113-.512.233-.051.04-.094.09-.137.137-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.155-.708-.311-.955-.65-.172-.24-.219-.509-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.094.172.187.129.323-.082.28-.18.553-.266.833-.055.179-.137.218-.328.14a5.5 5.5 0 0 1-1.737-1.179c-.857-.828-1.631-1.743-2.597-2.46a12 12 0 0 0-.689-.47c-.985-.957.13-1.743.387-1.836.27-.098.094-.433-.778-.428-.872.003-1.67.295-2.687.685a3 3 0 0 1-.465.136 9.6 9.6 0 0 0-2.883-.101c-1.885.21-3.39 1.1-4.497 2.622C.082 8.776-.231 10.854.152 13.02c.403 2.284 1.568 4.175 3.36 5.653 1.857 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.132-.284 4.994-1.86.47.234.962.328 1.78.398.629.058 1.235-.031 1.705-.129.735-.155.684-.836.418-.961-2.155-1.004-1.682-.595-2.112-.926 1.095-1.295 2.768-3.598 3.284-6.733.05-.346.115-.834.108-1.114-.004-.171.035-.238.23-.257a4.2 4.2 0 0 0 1.545-.475c1.397-.763 1.96-2.016 2.093-3.517.02-.23-.004-.467-.247-.588M11.58 18.168c-2.088-1.642-3.101-2.183-3.52-2.16-.39.024-.32.472-.234.763.09.288.207.487.371.74.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.168-1.361-.801-2.5-1.86-3.301-3.306-.775-1.393-1.225-2.888-1.299-4.482-.02-.385.094-.522.477-.592a4.7 4.7 0 0 1 1.53-.038c2.131.311 3.946 1.264 5.467 2.774.868.86 1.525 1.887 2.202 2.89.72 1.066 1.494 2.082 2.48 2.915.348.291.626.513.892.677-.802.09-2.14.109-3.055-.615zm1.001-6.44a.306.306 0 0 1 .415-.287.3.3 0 0 1 .113.074.3.3 0 0 1 .086.214c0 .17-.136.307-.308.307a.303.303 0 0 1-.306-.307m3.11 1.596c-.2.081-.4.151-.591.16a1.25 1.25 0 0 1-.798-.254c-.274-.23-.47-.358-.551-.758a1.7 1.7 0 0 1 .015-.588c.07-.327-.007-.537-.238-.727-.188-.156-.426-.199-.689-.199a.6.6 0 0 1-.254-.078.253.253 0 0 1-.114-.358 1 1 0 0 1 .192-.21c.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.392.451.462.576.685.915.176.264.336.536.446.848.066.194-.02.353-.25.45",
                ink: CGRect(x: 0, y: 3.17, width: 24, height: 17.66)
            )
        case "qwen":
            return VendorBrandMark(
                path: "M23.919 14.545 20.817 9.17l1.47-2.544a.56.56 0 0 0 0-.566l-1.633-2.83a.57.57 0 0 0-.49-.283h-6.207L12.487.402a.57.57 0 0 0-.49-.284H8.732a.56.56 0 0 0-.49.284L5.139 5.775h-2.94a.56.56 0 0 0-.49.284L.077 8.887a.56.56 0 0 0 0 .567L3.18 14.83l-1.47 2.545a.56.56 0 0 0 0 .566l1.634 2.83a.57.57 0 0 0 .49.283h6.205l1.47 2.545a.57.57 0 0 0 .49.284h3.266a.57.57 0 0 0 .49-.284l3.104-5.375h2.94a.57.57 0 0 0 .49-.283l1.634-2.828a.55.55 0 0 0-.004-.568M8.733.686l1.634 2.828-1.634 2.828H21.8L20.164 9.17H7.425L5.63 6.06Zm1.306 19.801-6.205-.002 1.634-2.83h3.265L2.201 6.344h3.267q3.182 5.517 6.367 11.032zm10.124-5.66L18.53 12l-6.532 11.315-1.634-2.83c2.129-3.673 4.25-7.351 6.373-11.028h3.592l3.102 5.374z",
                ink: CGRect(x: 0, y: 0.12, width: 24, height: 23.77)
            )
        case "kimi":
            return VendorBrandMark(
                path: "M21.765.351C22.998.351 24 1.353 24 2.586S22.998 4.82 21.765 4.82h-1.974c-.15 0-.26-.12-.26-.26V2.586A2.237 2.237 0 0 1 21.765.35M9.41 13.388l8.447-8.377c.16-.16.07-.471-.14-.471h-4.55s-.1.02-.14.06l-9.099 9.029c-.14.14-.35.02-.35-.21V4.81c0-.15-.1-.27-.221-.27H.22c-.12 0-.22.12-.22.27v18.57c0 .15.1.27.22.27h3.137c.12 0 .22-.12.22-.27v-3.79c0-.08.03-.16.08-.21l2.826-2.796c.07-.07.16-.08.241-.03l7.546 5.551a8.9 8.9 0 0 0 4.018 1.493c.12.01.23-.11.23-.27V19.76c0-.14-.08-.25-.19-.26a5.8 5.8 0 0 1-2.355-.942l-6.533-4.73c-.14-.09-.15-.32-.03-.441",
                ink: CGRect(x: 0, y: 0.35, width: 24, height: 23.3)
            )
        case "openrouter":
            return VendorBrandMark(
                path: "M16.778 1.844v1.919q-.569-.026-1.138-.032-.708-.008-1.415.037c-1.93.126-4.023.728-6.149 2.237-2.911 2.066-2.731 1.95-4.14 2.75-.396.223-1.342.574-2.185.798-.841.225-1.753.333-1.751.333v4.229s.768.108 1.61.333c.842.224 1.789.575 2.185.799 1.41.798 1.228.683 4.14 2.75 2.126 1.509 4.22 2.11 6.148 2.236.88.058 1.716.041 2.555.005v1.918l7.222-4.168-7.222-4.17v2.176c-.86.038-1.611.065-2.278.021-1.364-.09-2.417-.357-3.979-1.465-2.244-1.593-2.866-2.027-3.68-2.508.889-.518 1.449-.906 3.822-2.59 1.56-1.109 2.614-1.377 3.978-1.466.667-.044 1.418-.017 2.278.02v2.176L24 6.014Z",
                ink: CGRect(x: 0, y: 1.84, width: 24, height: 20.31)
            )
        case "mistral":
            return VendorBrandMark(
                path: "M17.143 3.429v3.428h-3.429v3.429h-3.428V6.857H6.857V3.43H3.43v13.714H0v3.428h10.286v-3.428H6.857v-3.429h3.429v3.429h3.429v-3.429h3.428v3.429h-3.428v3.428H24v-3.428h-3.43V3.429z",
                ink: CGRect(x: 0, y: 3.43, width: 24, height: 17.14)
            )
        case "xai":
            return VendorBrandMark(
                path: "M6.469 8.776L16.512 23h-4.464L2.005 8.776H6.47zm-.004 7.9l2.233 3.164L6.467 23H2l4.465-6.324zM22 2.582V23h-3.659V7.764L22 2.582zM22 1l-9.952 14.095-2.233-3.163L17.533 1H22z",
                ink: CGRect(x: 2, y: 1, width: 20, height: 22)
            )
        default:
            return nil
        }
    }
}

private struct VendorMarkView: View {
    let mark: VendorBrandMark

    var body: some View {
        VendorMarkShape(mark: mark)
            .fill(.primary, style: FillStyle(eoFill: false))
            .frame(width: 20, height: 20)
    }
}

private struct VendorMarkShape: Shape {
    let mark: VendorBrandMark

    func path(in rect: CGRect) -> Path {
        let raw = SVGPathParser.parse(mark.path)
        let ink = mark.ink
        guard ink.width > 0, ink.height > 0 else { return raw }
        let targetHeight = rect.height * (19.0 / 24.0)
        let scale = min(rect.width / ink.width, targetHeight / ink.height)
        let dx = rect.midX - (ink.minX + ink.width / 2) * scale
        let dy = rect.midY - (ink.minY + ink.height / 2) * scale
        let transform = CGAffineTransform(translationX: dx, y: dy).scaledBy(x: scale, y: scale)
        return raw.applying(transform)
    }
}

/// Minimal SVG path-data parser supporting all commands used by Simple Icons (`M/m`, `L/l`,
/// `H/h`, `V/v`, `C/c`, `S/s`, `Q/q`, `T/t`, `A/a`, `Z/z`).
enum SVGPathParser {
    static func parse(_ data: String) -> Path {
        var path = Path()
        var scanner = Scanner(data)
        var current = CGPoint.zero
        var subpathStart = CGPoint.zero
        var lastCubicControl: CGPoint?
        var lastQuadControl: CGPoint?
        var command: Character?

        while let nextCommand = scanner.nextCommand(defaultingTo: command) {
            command = nextCommand
            switch nextCommand {
            case "M", "m":
                guard let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let pt = nextCommand == "m" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                path.move(to: pt)
                current = pt
                subpathStart = pt
                lastCubicControl = nil
                lastQuadControl = nil
                // Subsequent coordinate pairs after M/m are implicit L/l.
                command = nextCommand == "m" ? "l" : "L"
            case "L", "l":
                guard let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let pt = nextCommand == "l" ? CGPoint(x: current.x + x, y: current.y + y) : CGPoint(x: x, y: y)
                path.addLine(to: pt)
                current = pt
                lastCubicControl = nil
                lastQuadControl = nil
            case "H", "h":
                guard let x = scanner.nextNumber() else { return path }
                let pt = CGPoint(x: nextCommand == "h" ? current.x + x : x, y: current.y)
                path.addLine(to: pt)
                current = pt
                lastCubicControl = nil
                lastQuadControl = nil
            case "V", "v":
                guard let y = scanner.nextNumber() else { return path }
                let pt = CGPoint(x: current.x, y: nextCommand == "v" ? current.y + y : y)
                path.addLine(to: pt)
                current = pt
                lastCubicControl = nil
                lastQuadControl = nil
            case "C", "c":
                guard let x1 = scanner.nextNumber(), let y1 = scanner.nextNumber(),
                      let x2 = scanner.nextNumber(), let y2 = scanner.nextNumber(),
                      let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let rel = nextCommand == "c"
                let c1 = CGPoint(x: rel ? current.x + x1 : x1, y: rel ? current.y + y1 : y1)
                let c2 = CGPoint(x: rel ? current.x + x2 : x2, y: rel ? current.y + y2 : y2)
                let pt = CGPoint(x: rel ? current.x + x : x, y: rel ? current.y + y : y)
                path.addCurve(to: pt, control1: c1, control2: c2)
                current = pt
                lastCubicControl = c2
                lastQuadControl = nil
            case "S", "s":
                guard let x2 = scanner.nextNumber(), let y2 = scanner.nextNumber(),
                      let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let rel = nextCommand == "s"
                let c1 = lastCubicControl.map {
                    CGPoint(x: 2 * current.x - $0.x, y: 2 * current.y - $0.y)
                } ?? current
                let c2 = CGPoint(x: rel ? current.x + x2 : x2, y: rel ? current.y + y2 : y2)
                let pt = CGPoint(x: rel ? current.x + x : x, y: rel ? current.y + y : y)
                path.addCurve(to: pt, control1: c1, control2: c2)
                current = pt
                lastCubicControl = c2
                lastQuadControl = nil
            case "Q", "q":
                guard let x1 = scanner.nextNumber(), let y1 = scanner.nextNumber(),
                      let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let rel = nextCommand == "q"
                let c = CGPoint(x: rel ? current.x + x1 : x1, y: rel ? current.y + y1 : y1)
                let pt = CGPoint(x: rel ? current.x + x : x, y: rel ? current.y + y : y)
                path.addQuadCurve(to: pt, control: c)
                current = pt
                lastQuadControl = c
                lastCubicControl = nil
            case "T", "t":
                guard let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let rel = nextCommand == "t"
                let c = lastQuadControl.map {
                    CGPoint(x: 2 * current.x - $0.x, y: 2 * current.y - $0.y)
                } ?? current
                let pt = CGPoint(x: rel ? current.x + x : x, y: rel ? current.y + y : y)
                path.addQuadCurve(to: pt, control: c)
                current = pt
                lastQuadControl = c
                lastCubicControl = nil
            case "A", "a":
                guard let rx = scanner.nextNumber(), let ry = scanner.nextNumber(),
                      let rot = scanner.nextNumber(),
                      let largeArc = scanner.nextFlag(), let sweep = scanner.nextFlag(),
                      let x = scanner.nextNumber(), let y = scanner.nextNumber() else { return path }
                let rel = nextCommand == "a"
                let pt = CGPoint(x: rel ? current.x + x : x, y: rel ? current.y + y : y)
                addSVGArc(
                    to: &path,
                    from: current,
                    to: pt,
                    rx: rx,
                    ry: ry,
                    xAxisRotationDegrees: rot,
                    largeArc: largeArc,
                    sweep: sweep
                )
                current = pt
                lastCubicControl = nil
                lastQuadControl = nil
            case "Z", "z":
                path.closeSubpath()
                current = subpathStart
                lastCubicControl = nil
                lastQuadControl = nil
                command = nil
            default:
                return path
            }
        }
        return path
    }

    /// Converts an SVG elliptical arc (W3C F.6.5/F.6.6) into cubic Bezier segments.
    private static func addSVGArc(
        to path: inout Path,
        from p1: CGPoint,
        to p2: CGPoint,
        rx rawRx: CGFloat,
        ry rawRy: CGFloat,
        xAxisRotationDegrees: CGFloat,
        largeArc: Bool,
        sweep: Bool
    ) {
        if p1 == p2 { return }
        var rx = abs(rawRx)
        var ry = abs(rawRy)
        guard rx > 1e-6, ry > 1e-6 else {
            path.addLine(to: p2)
            return
        }
        let phi = xAxisRotationDegrees * .pi / 180
        let cosPhi = cos(phi)
        let sinPhi = sin(phi)
        let dx2 = (p1.x - p2.x) / 2
        let dy2 = (p1.y - p2.y) / 2
        let x1p = cosPhi * dx2 + sinPhi * dy2
        let y1p = -sinPhi * dx2 + cosPhi * dy2

        let lambda = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
        if lambda > 1 {
            let s = sqrt(lambda)
            rx *= s
            ry *= s
        }

        let rx2 = rx * rx
        let ry2 = ry * ry
        let x1p2 = x1p * x1p
        let y1p2 = y1p * y1p
        let num = max(0, rx2 * ry2 - rx2 * y1p2 - ry2 * x1p2)
        let den = rx2 * y1p2 + ry2 * x1p2
        let factor = (largeArc == sweep ? -1.0 : 1.0) * sqrt(den > 1e-12 ? num / den : 0)
        let cxp = factor * (rx * y1p / ry)
        let cyp = factor * (-ry * x1p / rx)
        let cx = cosPhi * cxp - sinPhi * cyp + (p1.x + p2.x) / 2
        let cy = sinPhi * cxp + cosPhi * cyp + (p1.y + p2.y) / 2

        func angle(_ ux: CGFloat, _ uy: CGFloat, _ vx: CGFloat, _ vy: CGFloat) -> CGFloat {
            let dot = ux * vx + uy * vy
            let len = sqrt((ux * ux + uy * uy) * (vx * vx + vy * vy))
            let ratio = max(-1, min(1, len > 1e-12 ? dot / len : 1))
            let sign: CGFloat = (ux * vy - uy * vx) < 0 ? -1 : 1
            return sign * acos(ratio)
        }

        let ux = (x1p - cxp) / rx
        let uy = (y1p - cyp) / ry
        let vx = (-x1p - cxp) / rx
        let vy = (-y1p - cyp) / ry
        let theta1 = angle(1, 0, ux, uy)
        var dTheta = angle(ux, uy, vx, vy)
        if !sweep, dTheta > 0 { dTheta -= 2 * .pi }
        if sweep, dTheta < 0 { dTheta += 2 * .pi }

        let segments = max(1, Int(ceil(abs(dTheta) / (.pi / 2))))
        let delta = dTheta / CGFloat(segments)
        let alpha = (4.0 / 3.0) * tan(delta / 4.0)

        for i in 0..<segments {
            let t1 = theta1 + CGFloat(i) * delta
            let t2 = t1 + delta
            let cos1 = cos(t1), sin1 = sin(t1)
            let cos2 = cos(t2), sin2 = sin(t2)

            let e1x = cos1 - alpha * sin1
            let e1y = sin1 + alpha * cos1
            let e2x = cos2 + alpha * sin2
            let e2y = sin2 - alpha * cos2

            func map(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
                CGPoint(
                    x: cosPhi * (rx * x) - sinPhi * (ry * y) + cx,
                    y: sinPhi * (rx * x) + cosPhi * (ry * y) + cy
                )
            }

            path.addCurve(
                to: map(cos2, sin2),
                control1: map(e1x, e1y),
                control2: map(e2x, e2y)
            )
        }
    }

    private struct Scanner {
        private let bytes: [UInt8]
        private var index = 0

        init(_ string: String) {
            self.bytes = Array(string.utf8)
        }

        private mutating func skipSeparators() {
            while index < bytes.count {
                let b = bytes[index]
                if b == 0x20 || b == 0x09 || b == 0x0A || b == 0x0D || b == 0x2C {
                    index += 1
                } else {
                    break
                }
            }
        }

        mutating func nextCommand(defaultingTo previous: Character?) -> Character? {
            skipSeparators()
            guard index < bytes.count else { return nil }
            let b = bytes[index]
            if (b >= 0x41 && b <= 0x5A) || (b >= 0x61 && b <= 0x7A) {
                index += 1
                return Character(UnicodeScalar(b))
            }
            return previous
        }

        mutating func nextFlag() -> Bool? {
            skipSeparators()
            guard index < bytes.count else { return nil }
            let b = bytes[index]
            if b == 0x30 { index += 1; return false }
            if b == 0x31 { index += 1; return true }
            return nil
        }

        mutating func nextNumber() -> CGFloat? {
            skipSeparators()
            guard index < bytes.count else { return nil }
            let start = index
            if bytes[index] == 0x2B || bytes[index] == 0x2D {
                index += 1
            }
            var hasDigits = false
            while index < bytes.count, bytes[index] >= 0x30, bytes[index] <= 0x39 {
                hasDigits = true
                index += 1
            }
            if index < bytes.count, bytes[index] == 0x2E {
                index += 1
                while index < bytes.count, bytes[index] >= 0x30, bytes[index] <= 0x39 {
                    hasDigits = true
                    index += 1
                }
            }
            guard hasDigits else {
                index = start
                return nil
            }
            if index < bytes.count, bytes[index] == 0x65 || bytes[index] == 0x45 {
                let expStart = index
                index += 1
                if index < bytes.count, bytes[index] == 0x2B || bytes[index] == 0x2D {
                    index += 1
                }
                var expDigits = false
                while index < bytes.count, bytes[index] >= 0x30, bytes[index] <= 0x39 {
                    expDigits = true
                    index += 1
                }
                if !expDigits { index = expStart }
            }
            let slice = String(decoding: bytes[start..<index], as: UTF8.self)
            return Double(slice).map { CGFloat($0) }
        }
    }
}
