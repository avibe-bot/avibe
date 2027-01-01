import ActivityKit
import SwiftUI
import UIKit
import WidgetKit

struct TurnLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: TurnActivityAttributes.self) { context in
            TurnActivityCard(attributes: context.attributes, state: context.state, isStale: context.isStale)
                .padding(16)
                .activityBackgroundTint(nil)
                .widgetURL(URL(string: "avibe-app://live-activity/\(context.activityID)"))
        } dynamicIsland: { context in
            let shown = TurnActivityShown(
                state: context.state,
                isStale: context.isStale,
                isPartner: context.attributes.isPartner
            )
            return DynamicIsland {
                DynamicIslandExpandedRegion(.bottom) {
                    TurnActivityCard(attributes: context.attributes, state: context.state, isStale: context.isStale)
                        .padding(.horizontal, 8).padding(.bottom, 4)
                }
            } compactLeading: {
                TurnActivityFace(
                    attributes: context.attributes,
                    size: 22,
                    accessibilityName: context.attributes.agentName
                )
            } compactTrailing: {
                if shown.runsTimer && context.state.phase == .working {
                    TurnActivityClock(state: context.state)
                        .foregroundStyle(VoiceCaptureStyle.accent)
                } else {
                    TurnActivityGlyph(shown: shown)
                }
            } minimal: {
                TurnActivityGlyph(shown: shown)
            }
            .keylineTint(VoiceCaptureStyle.accent)
            .widgetURL(URL(string: "avibe-app://live-activity/\(context.activityID)"))
        }
    }
}

struct TurnActivityShown {
    let state: TurnActivityAttributes.ContentState
    let isStale: Bool
    let isPartner: Bool
    init(state: TurnActivityAttributes.ContentState, isStale: Bool, isPartner: Bool = false) {
        self.state = state
        self.isPartner = isPartner
        self.isStale = isStale && state.phase.isRunning
    }
    var runsTimer: Bool { !isPartner && state.phase.isRunning && !isStale }
    var statusKey: String {
        if isStale { return "turn.stale" }
        if isPartner {
            switch state.phase {
            case .working, .done: return "partner.working"
            case .needsYou: return "turn.needsYou"
            case .failed: return "partner.failed"
            case .stopped: return "turn.stopped"
            }
        }
        return "turn.\(state.phase.rawValue)"
    }
    var symbol: String {
        if isStale { return "clock" }
        switch state.phase {
        case .working: return "circle.fill"
        case .done: return isPartner ? "circle.fill" : "checkmark"
        case .needsYou: return "hand.raised"
        case .failed: return "xmark"
        case .stopped: return "stop.fill"
        }
    }
    var tint: Color {
        if isStale { return .secondary }
        switch state.phase {
        case .working, .done: return VoiceCaptureStyle.accent
        case .needsYou: return TurnActivityStyle.gold
        case .failed: return TurnActivityStyle.destructive
        case .stopped: return .secondary
        }
    }
    private func localized(_ key: String, locale: Locale) -> String {
        String(localized: LocalizedStringResource(String.LocalizationValue(key), table: "TurnActivity", locale: locale))
    }
    /// Secondary copy after ` · `, or `nil` when the state stands alone (partner 「正在忙」).
    func detail(locale: Locale) -> String? {
        if isStale {
            let time = Date(timeIntervalSince1970: Double(state.confirmedAt)).formatted(Date.FormatStyle(date: .omitted, time: .shortened).locale(locale))
            return String(format: localized("turn.stale.detail", locale: locale), time)
        }
        if isPartner {
            switch state.phase {
            case .working, .done:
                return nil
            case .needsYou:
                return localized("turn.needsYou.detail", locale: locale)
            case .failed:
                return localized("turn.failed.detail", locale: locale)
            case .stopped:
                return localized("partner.stopped.detail", locale: locale)
            }
        }
        let duration = Duration.seconds(state.elapsed(at: Date())).formatted(.units(allowed: [.hours, .minutes, .seconds], width: .abbreviated, maximumUnitCount: 2).locale(locale))
        return String(format: localized("turn.\(state.phase.rawValue).detail", locale: locale), duration)
    }
}

/// The partner's own face (mascot, emoji, initial, or compressed photo) when
/// present; falls back to the Avibe mark for temporary Agents or missing faces.
struct TurnActivityFace: View {
    let attributes: TurnActivityAttributes
    let size: CGFloat
    var accessibilityName: String? = nil

    var body: some View {
        face
            .modifier(CompactFaceAccessibility(name: accessibilityName, identifier: faceAccessibilityIdentifier))
    }

    private var faceAccessibilityIdentifier: String {
        guard attributes.isPartner, let avatar = attributes.partnerAvatar else {
            return "TurnActivityFace.mark"
        }
        switch avatar {
        case .mascot: return "TurnActivityFace.mascot"
        case .emoji: return "TurnActivityFace.emoji"
        case .initial: return "TurnActivityFace.initial"
        case .image(let data):
            return UIImage(data: data, scale: 3) != nil ? "TurnActivityFace.image" : "TurnActivityFace.mark"
        }
    }

    @ViewBuilder
    private var face: some View {
        if attributes.isPartner, let avatar = attributes.partnerAvatar {
            switch avatar {
            case .mascot:
                Image("VibeyMascot")
                    .resizable()
                    .scaledToFit()
                    .scaleEffect(1.12)
                    .frame(width: size, height: size)
                    .clipShape(Circle())
            case .emoji(let emoji, let hue):
                ZStack {
                    Circle().fill(TurnActivityStyle.emojiFill(hue: hue))
                    Text(emoji)
                        .font(.system(size: (size * 0.5).rounded()))
                        .lineLimit(1)
                        .minimumScaleFactor(0.5)
                }
                .frame(width: size, height: size)
            case .initial(let hue):
                ZStack {
                    Circle().fill(TurnActivityStyle.initialFill(hue: hue))
                    Text(TurnActivityAttributes.nameInitial(attributes.agentName))
                        .font(.system(size: (size * 0.44).rounded(), weight: .semibold))
                        .foregroundStyle(Color.white)
                        .lineLimit(1)
                        .minimumScaleFactor(0.5)
                }
                .frame(width: size, height: size)
            case .image(let data):
                // Decode at 3x scale so an 84 px (or 64 px) thumbnail measures
                // 28 pt (or 21.3 pt), staying within the island's presentation slot.
                if let uiImage = UIImage(data: data, scale: 3) {
                    Image(uiImage: uiImage)
                        .resizable()
                        .scaledToFill()
                        .frame(width: size, height: size)
                        .clipShape(Circle())
                } else {
                    mark
                }
            }
        } else {
            mark
        }
    }

    private var mark: some View {
        Image("AvibeMark")
            .resizable()
            .scaledToFit()
            .frame(width: size, height: size)
            .clipShape(Circle())
    }
}

private struct CompactFaceAccessibility: ViewModifier {
    let name: String?
    let identifier: String
    func body(content: Content) -> some View {
        if let name {
            content
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(Text(name))
                .accessibilityIdentifier(identifier)
        } else {
            content
        }
    }
}

struct TurnActivityGlyph: View {
    let shown: TurnActivityShown
    var body: some View {
        let dot = (shown.state.phase == .working || (shown.isPartner && shown.state.phase == .done)) && !shown.isStale
        Image(systemName: shown.symbol)
            .font(.system(size: dot ? 9 : 13, weight: .semibold))
            .foregroundStyle(shown.tint)
            .accessibilityHidden(true)
    }
}

/// The running time, trailing in a slot as wide as its longest value
/// (`0:00:00`, in the same font). A timer's text has no bounded width of its
/// own: fixed at its ideal size it laid the whole card out infinitely wide and
/// the system drew a black card and island (11-26). Checked on the simulator
/// by TurnLiveActivityLayoutUITests.
struct TurnActivityClock: View {
    let state: TurnActivityAttributes.ContentState
    var body: some View {
        let start = Date(timeIntervalSince1970: Double(state.startedAt))
        Text(verbatim: "0:00:00").hidden()
            .overlay(alignment: .trailing) {
                Text(timerInterval: start...start.addingTimeInterval(28800), countsDown: false)
                    .multilineTextAlignment(.trailing).lineLimit(1)
            }
            .monospacedDigit()
    }
}

/// Shared card layout for Lock Screen and expanded island, following ios/live-activity frames.
struct TurnActivityCard: View {
    @Environment(\.locale) private var locale
    let attributes: TurnActivityAttributes
    let state: TurnActivityAttributes.ContentState
    let isStale: Bool
    var body: some View {
        let shown = TurnActivityShown(state: state, isStale: isStale, isPartner: attributes.isPartner)
        let detail = shown.detail(locale: locale)
        HStack(alignment: .top, spacing: 12) {
            TurnActivityFace(attributes: attributes, size: 36)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 4) {
                Text(attributes.agentName)
                    .font(.system(size: 15, weight: .semibold)).lineLimit(1).truncationMode(.tail)
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    // One width for every state's symbol, so the words start
                    // at the same place after a dot, a tick or a hand.
                    TurnActivityGlyph(shown: shown).frame(width: 16)
                    statusLine(shown: shown, detail: detail)
                        // One line in every state (Product, 11-27); a width
                        // no one measured truncates rather than wraps.
                        .font(.system(size: 13)).lineLimit(1)
                }
            }.frame(maxWidth: .infinity, alignment: .leading)
            if shown.runsTimer {
                TurnActivityClock(state: state).font(.system(size: 20, weight: .semibold))
            }
        }
        .accessibilityElement(children: .combine)
    }

    private func statusLine(shown: TurnActivityShown, detail: String?) -> Text {
        let lead = Text(LocalizedStringKey(shown.statusKey), tableName: "TurnActivity")
            .fontWeight(.semibold).foregroundColor(shown.tint)
        guard let detail else { return lead }
        return lead + Text(" · " + detail).foregroundColor(.secondary)
    }
}


/// Native equivalents of the reviewed gold-ink, destructive-ink, and bot-avatar hue tokens.
private enum TurnActivityStyle {
    static let gold = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 1, green: 200.0 / 255, blue: 87.0 / 255, alpha: 1)
            : UIColor(red: 217.0 / 255, green: 119.0 / 255, blue: 6.0 / 255, alpha: 1)
    })
    static let destructive = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 1, green: 107.0 / 255, blue: 107.0 / 255, alpha: 1)
            : UIColor(red: 225.0 / 255, green: 29.0 / 255, blue: 72.0 / 255, alpha: 1)
    })

    /// Matches `ui/src/index.css` `.bot-avatar-emoji` (--bot-emoji-well-*):
    /// Light hsl(h, 85%, 92%), Dark hsl(h, 35%, 20%).
    static func emojiFill(hue: Int) -> Color {
        Color(uiColor: UIColor { traits in
            traits.userInterfaceStyle == .dark
                ? hslColor(hue: hue, saturation: 0.35, lightness: 0.20)
                : hslColor(hue: hue, saturation: 0.85, lightness: 0.92)
        })
    }

    /// Matches `ui/src/index.css` `.bot-avatar-initial` (--bot-initial-*):
    /// Light hsl(h, 70%, 45%), Dark hsl(h, 45%, 38%), white ink.
    static func initialFill(hue: Int) -> Color {
        Color(uiColor: UIColor { traits in
            traits.userInterfaceStyle == .dark
                ? hslColor(hue: hue, saturation: 0.45, lightness: 0.38)
                : hslColor(hue: hue, saturation: 0.70, lightness: 0.45)
        })
    }

    private static func hslColor(hue: Int, saturation: CGFloat, lightness: CGFloat) -> UIColor {
        let h = CGFloat(((hue % 360) + 360) % 360) / 360.0
        let b = lightness + saturation * min(lightness, 1 - lightness)
        let s = b == 0 ? 0 : 2 * (1 - lightness / b)
        return UIColor(hue: h, saturation: s, brightness: b, alpha: 1)
    }
}
