// Runs the parts of the capture helper that need no audio device, and prints
// what came out as "name value" lines for tests/test_tap.py. Built from there
// together with Convert.swift and Clock.swift.
import AVFoundation

@main struct Check {
    static func main() {
        // ── Converter: a 440 Hz tone, 5 s, in buffers whose memory is reused
        // for something else right after each call, as Core Audio does.
        func run(_ rate: Double, _ frames: Int, _ left: Float, _ right: Float) -> [Float] {
            var asbd = AudioStreamBasicDescription(
                mSampleRate: rate, mFormatID: kAudioFormatLinearPCM,
                mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked, mBytesPerPacket: 8,
                mFramesPerPacket: 1, mBytesPerFrame: 8, mChannelsPerFrame: 2, mBitsPerChannel: 32, mReserved: 0)
            let source = AVAudioFormat(streamDescription: &asbd)!, converter = Converter(from: source)!
            let data = UnsafeMutablePointer<Float>.allocate(capacity: frames * 2)
            var n = 0, out: [Float] = []
            for _ in 0..<Int(5 * rate) / frames {
                for i in 0..<frames {
                    let v = Float(sin(2 * .pi * 440 * Double(n) / rate))
                    (data[i * 2], data[i * 2 + 1]) = (v * left, v * right)
                    n += 1
                }
                var list = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(
                    mNumberChannels: 2, mDataByteSize: UInt32(frames * 8), mData: data))
                let input = AVAudioPCMBuffer(pcmFormat: source, bufferListNoCopy: &list, deallocator: nil)!
                if let b = converter.convert(input) {
                    out += UnsafeBufferPointer(start: b.floatChannelData![0], count: Int(b.frameLength))
                }
                for i in 0..<frames * 2 { data[i] = 9 }
            }
            return out
        }
        func rms(_ x: some Collection<Float>) -> Float { (x.reduce(0) { $0 + $1 * $1 } / Float(x.count)).squareRoot() }

        /// What is left of *x* without its 440 Hz, in dB below it.
        func dirt(_ x: [Float]) -> Float {
            let x = Array(x[1600..<(1600 + 64000)])     // whole periods
            var (s, c) = (0.0, 0.0)
            for (i, v) in x.enumerated() {
                let p: Double = 2 * .pi * 440 * Double(i) / 16000
                let d = Double(v) / 32000
                s += d * sin(p)
                c += d * cos(p)
            }
            let rest = x.enumerated().map { i, v -> Float in
                let p: Double = 2 * .pi * 440 * Double(i) / 16000
                let tone: Double = s * sin(p) + c * cos(p)
                return v - Float(tone)
            }
            return 20 * log10(rms(rest) / rms(x))
        }
        print("left", rms(run(48000, 512, 1, 0)))
        print("right", rms(run(48000, 512, 0, 1)))
        print("both", rms(run(48000, 512, 1, 1)))
        for rate in [8000.0, 16000, 24000, 44100, 48000, 88200, 96000, 192000] {
            for frames in [160, 471, 480, 512, 940, 1024] {
                let out = run(rate, frames, 0.5, 0.5)
                print("tone/\(Int(rate))/\(frames)", dirt(out), Double(out.count) / 80000)
            }
        }

        // ── Clocks: what each step settles on.
        func walk(_ name: String, _ steps: (inout ClockChoice, (String) -> Void) -> Void) {
            var choice = ClockChoice(), seen: [String] = []
            steps(&choice) { seen.append($0) }
            print("clock/\(name)", seen.joined(separator: " "))
        }
        for headset in [true, false] {
            walk("early-in-the-call/\(headset)") { c, say in
                for _ in 0..<5 { c.onlyZeros(headset: headset); say("\(c.clock.rawValue):\(Int(c.patience))") }
            }
            walk("nothing-delivers/\(headset)") { c, say in
                for _ in 0..<3 { c.stalled(any: false, headset: headset); say(c.clock.rawValue) }
            }
            walk("silent-then-tap-only-breaks/\(headset)") { c, say in
                c.delivers(); c.onlyZeros(headset: headset); say(c.clock.rawValue)
                c.failed(headset: headset); say(c.clock.rawValue)
            }
        }
        walk("a-proven-one-stays") { c, say in
            c.heardSound()
            for _ in 0..<4 { c.onlyZeros(headset: false); say("\(c.clock.rawValue):\(Int(c.patience))") }
            c.stalled(any: false, headset: false); say(c.clock.rawValue)
        }
        walk("a-hiccup-is-no-reason") { c, say in
            c.delivers(); c.stalled(any: true, headset: false); say(c.clock.rawValue)
        }
        walk("proof-belongs-to-the-clock") { c, say in
            c.heardSound(); c.failed(headset: true)
            say("\(c.clock.rawValue):\(c.proven):\(Int(c.patience))")
            c.onlyZeros(headset: true); say("\(c.clock.rawValue):\(c.patience)")
        }

        var zeros = ZerosCount(), said: [Int] = []
        for _ in 0..<150 { if let n = zeros.add(0.5) { said.append(n) } }
        zeros.sound()
        for _ in 0..<70 { if let n = zeros.add(0.5) { said.append(n) } }
        print("zeros", said.map(String.init).joined(separator: " "))
    }
}
