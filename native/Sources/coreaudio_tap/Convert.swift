import AVFoundation

/// What the tap delivers → 16 kHz mono float.
final class Converter {
    static let format = AVAudioFormat(
        commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false
    )!
    private let converter: AVAudioConverter
    private let ratio: Double

    init?(from source: AVAudioFormat) {
        guard let c = AVAudioConverter(from: source, to: Self.format) else { return nil }
        // Off by default, and then mono is the left channel alone: whoever sits
        // on the right (spatial audio, a video) is not heard at all.
        c.downmix = true
        converter = c
        ratio = Self.format.sampleRate / source.sampleRate
    }

    /// nil when *input* was too short to give anything yet.
    func convert(_ input: AVAudioPCMBuffer) -> AVAudioPCMBuffer? {
        // With room to spare. A buffer that fills up makes the converter keep the
        // rest of *input* for the next call, and that memory is not ours: it has
        // been written over by then, which crackles.
        let capacity = AVAudioFrameCount(Double(input.frameLength) * ratio) + 64
        guard let out = AVAudioPCMBuffer(pcmFormat: Self.format, frameCapacity: capacity) else { return nil }
        var consumed = false
        converter.convert(to: out, error: nil) { _, status in
            if consumed { status.pointee = .noDataNow; return nil }
            consumed = true
            status.pointee = .haveData
            return input
        }
        return out.frameLength > 0 ? out : nil
    }
}
