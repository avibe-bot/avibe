import AVFAudio

/// Installs an input's tap without letting AVFAudio end the App. AVFAudio
/// raises an Objective-C exception, which Swift cannot catch, for a tap whose
/// format the hardware input does not have (its rate changed under a take:
/// 11-29, TestFlight 61.1, two crashes in a restart after a configuration
/// change) or for a bus that already has one. Here that is a thrown error, and
/// the take ends as it would for any input that will not start.
///
/// A refusal unwinds through Swift frames that have no cleanups, so what they
/// held (the format, the tap block) leaks once per refusal: fine for a take's
/// start, not for a hot path.
enum AudioTapInstall {
    struct Refused: Error, Equatable {
        let reason: String
    }

    static func install(
        on node: AVAudioNode,
        bufferSize: AVAudioFrameCount = 1024,
        format: AVAudioFormat?,
        block: @escaping AVAudioNodeTapBlock
    ) throws {
        if let exception = AvibeObjCTry({
            node.installTap(onBus: 0, bufferSize: bufferSize, format: format, block: block)
        }) {
            throw Refused(reason: exception.reason ?? exception.name.rawValue)
        }
    }

    /// The format to tap the input on after a configuration change, its
    /// engine stopped: the output side's layout (with voice processing on,
    /// the processed mono, not the raw microphones of the hardware side) at
    /// the rate the hardware has now (the output side can still have the old
    /// one, and a tap on that is refused). Nil while the hardware has no rate
    /// or the output no channels (a route still settling).
    static func tapFormat(of input: AVAudioInputNode) -> AVAudioFormat? {
        tapFormat(hardware: input.inputFormat(forBus: 0), output: input.outputFormat(forBus: 0))
    }

    /// The same, from the input node's two sides.
    static func tapFormat(hardware: AVAudioFormat, output: AVAudioFormat) -> AVAudioFormat? {
        guard hardware.sampleRate > 0, output.channelCount > 0 else { return nil }
        if output.sampleRate == hardware.sampleRate { return output }
        return AVAudioFormat(standardFormatWithSampleRate: hardware.sampleRate, channels: output.channelCount)
    }
}
