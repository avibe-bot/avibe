import ActivityKit
import UIKit
import AppIntents
import SwiftUI
import WidgetKit

/// The background voice take in the Dynamic Island and on the Lock Screen.
/// Prototype layout; the reviewed frames replace it.
struct VoiceCaptureLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: VoiceCaptureAttributes.self) { raw in
            let context = VoiceCaptureShown(raw)
            VoiceCaptureLockScreenView(state: context.state)
                .padding(16)
                .activityBackgroundTint(nil)
        } dynamicIsland: { raw in
            let context = VoiceCaptureShown(raw)
            return DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    VoiceCaptureGlyph(state: context.state)
                        .font(.title2)
                        .padding(.leading, 4)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    // The region is wider than the clock: it sits at its trailing end.
                    VoiceCaptureClock(state: context.state)
                        .font(.title3.monospacedDigit())
                        .frame(maxWidth: .infinity, alignment: .trailing)
                        .padding(.trailing, 4)
                }
                DynamicIslandExpandedRegion(.center) {
                    Text(VoiceCaptureCopy.title(context.state))
                        .font(.headline)
                        .lineLimit(1)
                }
                DynamicIslandExpandedRegion(.bottom) {
                    VoiceCaptureDetail(state: context.state)
                        .padding(.horizontal, VoiceCaptureDetail.islandInset)
                        .padding(.bottom, 4)
                }
            } compactLeading: {
                VoiceCaptureMark()
            } compactTrailing: {
                VoiceCaptureCompactTrailing(state: context.state)
            } minimal: {
                VoiceCaptureGlyph(state: context.state)
            }
            .keylineTint(VoiceCaptureStyle.accent)
        }
    }
}

/// The Live Activity's words, from the `VoiceCapture` table, which both
/// the App and the extension carry (the App renders the review frames).
/// What the island shows: the state, except that a listening or sending
/// take past its stale date (its process is gone) shows as interrupted.
struct VoiceCaptureShown {
    /// The longest take (`VoiceCaptureController.maximumDuration`).
    static let timerCap: TimeInterval = 5 * 60

    let state: VoiceCaptureAttributes.ContentState

    init(_ context: ActivityViewContext<VoiceCaptureAttributes>) {
        self.init(state: context.state, isStale: context.isStale)
    }

    init(state: VoiceCaptureAttributes.ContentState, isStale: Bool) {
        if isStale, state.phase == .listening || state.phase == .sending {
            var interrupted = state
            // A stale send may have arrived; a stale recording was not sent.
            interrupted.phase = state.phase == .sending ? .needsApp : .failed
            interrupted.reason = state.phase == .sending ? .sendUnknown : .interrupted
            interrupted.endedAt = interrupted.endedAt ?? state.startedAt.addingTimeInterval(Self.timerCap)
            self.state = interrupted
        } else {
            self.state = state
        }
    }
}

enum VoiceCaptureCopy {
    static func text(_ key: String) -> LocalizedStringResource {
        LocalizedStringResource(String.LocalizationValue(key), table: "VoiceCapture")
    }

    static func title(_ state: VoiceCaptureAttributes.ContentState) -> LocalizedStringResource {
        if state.phase == .failed, state.reason == .updateAvibe {
            return text("voiceCapture.phase.updateRequired")
        }
        switch state.phase {
        case .listening: return text("voiceCapture.phase.listening")
        case .sending: return text("voiceCapture.phase.sending")
        case .sent: return text("voiceCapture.phase.sent")
        case .failed: return text("voiceCapture.phase.failed")
        case .needsApp: return text("voiceCapture.phase.needsApp")
        }
    }

    /// The reason, with where it stopped and the system's error code where
    /// they are known: 录音没能开始（激活音频会话，错误 561145187）。
    static func reasonLine(
        _ reason: VoiceCaptureAttributes.Reason,
        errorCode: Int?,
        step: VoiceCaptureAttributes.Step? = nil,
        errorText: String? = nil
    ) -> LocalizedStringResource {
        if reason == .recordingFailed, let step {
            let stepName = String(localized: text("voiceCapture.step.\(step.rawValue)"))
            if let shown = errorText ?? errorCode.map(String.init) {
                return LocalizedStringResource(
                    String.LocalizationValue("voiceCapture.reason.recordingFailedAt \(stepName) \(shown)"),
                    table: "VoiceCapture"
                )
            }
            return LocalizedStringResource(
                String.LocalizationValue("voiceCapture.reason.recordingFailedAt \(stepName)"),
                table: "VoiceCapture"
            )
        }
        if reason == .recordingFailed, let errorCode {
            return LocalizedStringResource(
                String.LocalizationValue("voiceCapture.reason.recordingFailedCode \(errorCode)"),
                table: "VoiceCapture"
            )
        }
        return self.reason(reason)
    }

    /// The line for a state: every refused try of one press in order when
    /// there were several (方案1 激活音频会话 错误 560557684；方案2 …), else
    /// the step and code, else the reason.
    static func failureLine(_ state: VoiceCaptureAttributes.ContentState) -> LocalizedStringResource {
        let reason = state.reason ?? .recordingFailed
        if reason == .recordingFailed, let attempts = state.attempts, attempts.count > 1 {
            let separator = String(localized: text("voiceCapture.attempt.separator"))
            let tries = attempts.map { attempt -> String in
                let step = String(localized: text("voiceCapture.step.\(attempt.step.rawValue)"))
                if let error = attempt.error {
                    return String(localized: LocalizedStringResource(
                        String.LocalizationValue("voiceCapture.attempt \(attempt.candidate) \(step) \(error)"),
                        table: "VoiceCapture"
                    ))
                }
                return String(localized: LocalizedStringResource(
                    String.LocalizationValue("voiceCapture.attempt \(attempt.candidate) \(step)"),
                    table: "VoiceCapture"
                ))
            }.joined(separator: separator)
            return LocalizedStringResource(
                String.LocalizationValue("voiceCapture.reason.recordingFailedAt \(tries)"),
                table: "VoiceCapture"
            )
        }
        return reasonLine(reason, errorCode: state.errorCode, step: state.failedStep, errorText: state.errorText)
    }

    /// Whether a state has a reason line under its phase line: not for
    /// `confirmPending`, which the phase line (打开 Avibe 继续) says in full.
    static func showsReasonLine(_ state: VoiceCaptureAttributes.ContentState) -> Bool {
        state.reason.map(showsLine(for:)) ?? false
    }

    static func showsLine(for reason: VoiceCaptureAttributes.Reason) -> Bool {
        reason != .confirmPending
    }

    static func reason(_ reason: VoiceCaptureAttributes.Reason) -> LocalizedStringResource {
        switch reason {
        case .offline: return text("voiceCapture.reason.offline")
        case .willSend: return text("voiceCapture.reason.willSend")
        case .nothingHeard: return text("voiceCapture.reason.nothingHeard")
        case .transcriptionFailed: return text("voiceCapture.reason.transcriptionFailed")
        case .sendFailed: return text("voiceCapture.reason.sendFailed")
        case .sendUnknown: return text("voiceCapture.reason.sendUnknown")
        case .signIn: return text("voiceCapture.reason.signIn")
        case .aiConsent: return text("voiceCapture.reason.aiConsent")
        // Never shown as a line of its own (`showsReasonLine`); the phase
        // line already says it.
        case .confirmPending: return text("voiceCapture.phase.needsApp")
        case .microphone: return text("voiceCapture.reason.microphone")
        case .consent: return text("voiceCapture.reason.consent")
        case .updateAvibe: return text("voiceCapture.reason.updateAvibe")
        case .voiceUnavailable: return text("voiceCapture.reason.voiceUnavailable")
        case .liveActivities: return text("voiceCapture.reason.liveActivities")
        case .activityFailed: return text("voiceCapture.reason.activityFailed")
        case .recordingFailed: return text("voiceCapture.reason.recordingFailed")
        case .interrupted: return text("voiceCapture.reason.interrupted")
        }
    }
}

/// Avibe's colours: the mint accent (the Web UI's `--primary`, darker in
/// light mode) and red for errors only.
enum VoiceCaptureStyle {
    static let accent = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 0x5B / 255, green: 0xFF / 255, blue: 0xA0 / 255, alpha: 1)
            : UIColor(red: 0x10 / 255, green: 0xB9 / 255, blue: 0x81 / 255, alpha: 1)
    })
    /// Text on an accent-filled button.
    static let onAccent = Color(uiColor: UIColor { traits in
        traits.userInterfaceStyle == .dark
            ? UIColor(red: 0x08 / 255, green: 0x08 / 255, blue: 0x12 / 255, alpha: 1)
            : .white
    })
}

/// The Avibe mark, in the compact island's leading slot.
struct VoiceCaptureMark: View {
    var body: some View {
        Image("AvibeMark")
            .resizable()
            .scaledToFit()
            .frame(width: 22, height: 22)
            .clipShape(Circle())
    }
}

/// The compact island's trailing slot: the timer while it records or sends,
/// otherwise the outcome.
struct VoiceCaptureCompactTrailing: View {
    let state: VoiceCaptureAttributes.ContentState

    var body: some View {
        switch state.phase {
        case .listening, .sending:
            VoiceCaptureClock(state: state)
                .monospacedDigit()
                .foregroundStyle(VoiceCaptureStyle.accent)
                .frame(maxWidth: 44)
        default:
            VoiceCaptureGlyph(state: state)
        }
    }
}

struct VoiceCaptureGlyph: View {
    let state: VoiceCaptureAttributes.ContentState

    var body: some View {
        switch state.phase {
        case .listening:
            Image(systemName: "waveform")
                .symbolEffect(.variableColor.iterative)
                .foregroundStyle(VoiceCaptureStyle.accent)
        case .sending:
            Image(systemName: "arrow.up.circle")
                .foregroundStyle(VoiceCaptureStyle.accent)
        case .sent:
            Image(systemName: "checkmark.circle.fill")
                .foregroundStyle(VoiceCaptureStyle.accent)
        case .failed where state.reason == .updateAvibe:
            Image(systemName: "arrow.up.forward.app")
                .foregroundStyle(VoiceCaptureStyle.accent)
        case .failed:
            Image(systemName: "exclamationmark.circle.fill")
                .foregroundStyle(.red)
        case .needsApp:
            Image(systemName: "arrow.up.forward.app")
                .foregroundStyle(VoiceCaptureStyle.accent)
        }
    }
}

/// The take's time, drawn trailing in a slot as wide as its widest value
/// (`0:00`, in the same font: the timer stops at `timerCap`, five minutes).
/// A timer's text has no bounded width of its own: unbounded, it filled the
/// expanded island's trailing region and stood off-centre above the title
/// (11-26); fixed at its ideal size it lays a card out infinitely wide (the
/// Turn card's black block, 11-26).
struct VoiceCaptureClock: View {
    let state: VoiceCaptureAttributes.ContentState

    var body: some View {
        if state.phase == .listening {
            slot {
                // Stops at the cap: a timer never runs on for a take no one holds.
                Text(
                    timerInterval: state.startedAt...state.startedAt.addingTimeInterval(VoiceCaptureShown.timerCap),
                    countsDown: false
                )
            }
        } else if let endedAt = state.endedAt, state.phase == .sending {
            slot {
                Text(Duration.seconds(endedAt.timeIntervalSince(state.startedAt)),
                     format: .time(pattern: .minuteSecond))
            }
        } else {
            EmptyView()
        }
    }

    private func slot(_ time: () -> Text) -> some View {
        Text(verbatim: "0:00").hidden()
            .overlay(alignment: .trailing) {
                time().multilineTextAlignment(.trailing).lineLimit(1)
            }
            .monospacedDigit()
    }
}

struct VoiceCaptureDetail: View {
    let state: VoiceCaptureAttributes.ContentState

    /// Keeps text and buttons clear of the expanded island's rounded ends.
    static let islandInset: CGFloat = 14

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            if let heard = state.heard, state.phase == .sent {
                Text(heard)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .truncationMode(.tail)
                    .frame(maxWidth: .infinity, alignment: .leading)
            } else if VoiceCaptureCopy.showsReasonLine(state) {
                Text(VoiceCaptureCopy.failureLine(state))
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            switch state.phase {
            case .listening:
                HStack(spacing: 10) {
                    Button(intent: VoiceCaptureCancelIntent()) {
                        Text(VoiceCaptureCopy.text("voiceCapture.action.cancel")).font(.subheadline.weight(.semibold)).frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                    .tint(.gray)
                    .foregroundStyle(.primary)
                    Button(intent: VoiceCaptureSendIntent()) {
                        Text(VoiceCaptureCopy.text("voiceCapture.action.send")).font(.subheadline.weight(.semibold)).frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(VoiceCaptureStyle.accent)
                    .foregroundStyle(VoiceCaptureStyle.onAccent)
                }
            case .failed where state.reason.map(VoiceCaptureDetail.retryable) == true:
                HStack(spacing: 10) {
                    Button(intent: VoiceCaptureCancelIntent()) {
                        Text(VoiceCaptureCopy.text("voiceCapture.action.discard")).font(.subheadline.weight(.semibold)).frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.bordered)
                    .tint(.gray)
                    .foregroundStyle(.primary)
                    Button(intent: VoiceCaptureRetryIntent()) {
                        Text(VoiceCaptureCopy.text("voiceCapture.action.retry")).font(.subheadline.weight(.semibold)).frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(VoiceCaptureStyle.accent)
                    .foregroundStyle(VoiceCaptureStyle.onAccent)
                }
            default:
                EmptyView()
            }
        }
    }

    static func retryable(_ reason: VoiceCaptureAttributes.Reason) -> Bool {
        switch reason {
        // A message that may have arrived is never sent again.
        case .offline, .willSend, .transcriptionFailed: return true
        default: return false
        }
    }
}

struct VoiceCaptureLockScreenView: View {
    let state: VoiceCaptureAttributes.ContentState

    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 10) {
                VoiceCaptureGlyph(state: state)
                    .font(.title3)
                Text(VoiceCaptureCopy.title(state))
                    .font(.headline)
                Spacer()
                VoiceCaptureClock(state: state)
                    .font(.headline.monospacedDigit())
            }
            VoiceCaptureDetail(state: state)
        }
    }
}
