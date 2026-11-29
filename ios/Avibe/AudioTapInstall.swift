import AVFAudio

/// Installs an input's tap without letting AVFAudio end the App. AVFAudio
/// raises an Objective-C exception, which Swift cannot catch, for a tap whose
/// format the hardware input does not have (its rate changed under a take:
/// 11-29, TestFlight 61.1, two crashes in a restart after a configuration
/// change) or for a bus that already has one. Here that is a thrown error, and
/// the take ends as it would for any input that will not start.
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

    /// The format the hardware input has now: after a configuration change
    /// the input node's output format can still be the old one, and a tap
    /// installed on that is refused. Nil while the input has no rate or no
    /// channels (a route still settling).
    static func hardwareFormat(of input: AVAudioInputNode) -> AVAudioFormat? {
        let format = input.inputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else { return nil }
        return format
    }
}
