// System-audio capture helper for Meeting Transcriber.
//
// Uses a Core Audio process tap (macOS 14.4+) instead of ScreenCaptureKit.
// The permission macOS asks for is "System Audio Recording Only"
// (kTCCServiceAudioCapture / NSAudioCaptureUsageDescription) rather than
// "Screen Recording", so the user is never asked to let the app see the screen.
//
// Modes:
//   coreaudio_tap              capture: float32 PCM, 16 kHz mono, on stdout.
//                              stderr protocol: "READY" once audio flows,
//                              "ERROR:<msg>" on failure (process then exits),
//                              "NOTE:<msg>" for the app's log.
//   coreaudio_tap --preflight  print "authorized" | "denied" | "unknown", exit 0.
//                              Never shows a prompt.
//   coreaudio_tap --request    show the system prompt (if not decided yet),
//                              print "authorized" | "denied", exit 0.
//
// TCC attributes the helper to its responsible process (the .app that spawned
// it), so the prompt shows the app's name and its Info.plist usage string.

import AVFoundation
import AudioToolbox
import CoreAudio
import Foundation

// MARK: - Permission (TCC SPI, same approach as insidegui/AudioCap)

private let tccService = "kTCCServiceAudioCapture" as CFString

private func tccHandle() -> UnsafeMutableRawPointer? {
    dlopen("/System/Library/PrivateFrameworks/TCC.framework/Versions/A/TCC", RTLD_NOW)
}

/// 0 = authorized, 1 = denied, anything else = not determined.
func permissionPreflight() -> String {
    typealias Preflight = @convention(c) (CFString, CFDictionary?) -> Int
    guard let h = tccHandle(), let sym = dlsym(h, "TCCAccessPreflight") else { return "unknown" }
    let fn = unsafeBitCast(sym, to: Preflight.self)
    switch fn(tccService, nil) {
    case 0: return "authorized"
    case 1: return "denied"
    default: return "unknown"
    }
}

func permissionRequest() -> String {
    typealias Request = @convention(c) (CFString, CFDictionary?, @escaping (Bool) -> Void) -> Void
    guard let h = tccHandle(), let sym = dlsym(h, "TCCAccessRequest") else { return "unknown" }
    let fn = unsafeBitCast(sym, to: Request.self)
    let sem = DispatchSemaphore(value: 0)
    var granted = false
    fn(tccService, nil) { ok in
        granted = ok
        sem.signal()
    }
    // The prompt waits on the user; give them plenty of time.
    _ = sem.wait(timeout: .now() + 120)
    return granted ? "authorized" : "denied"
}

// MARK: - Core Audio helpers

struct CAError: Error, CustomStringConvertible {
    let what: String
    let status: OSStatus
    var description: String { "\(what) failed (OSStatus \(status))" }
}

@inline(__always)
func check(_ status: OSStatus, _ what: String) throws {
    if status != noErr { throw CAError(what: what, status: status) }
}

func address(_ selector: AudioObjectPropertySelector,
             scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

let systemObject = AudioObjectID(kAudioObjectSystemObject)
let unknownObject = AudioObjectID(kAudioObjectUnknown)

/// A fixed-size property, or nil when it can't be read.
func read<T>(_ id: AudioObjectID, _ selector: AudioObjectPropertySelector, _ initial: T) -> T? {
    var addr = address(selector), value = initial, size = UInt32(MemoryLayout<T>.size)
    let status = withUnsafeMutablePointer(to: &value) {
        AudioObjectGetPropertyData(id, &addr, 0, nil, &size, $0)
    }
    return status == noErr ? value : nil
}

func readIDs(_ id: AudioObjectID, _ selector: AudioObjectPropertySelector,
             scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> [AudioObjectID] {
    var addr = address(selector, scope: scope), size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: unknownObject, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, &ids) == noErr else { return [] }
    return Array(ids.prefix(Int(size) / MemoryLayout<AudioObjectID>.size))
}

func defaultOutput() -> AudioDeviceID? {
    let id = read(systemObject, kAudioHardwarePropertyDefaultSystemOutputDevice, unknownObject)
    return id == unknownObject ? nil : id
}

func deviceUID(_ id: AudioDeviceID) -> String? {
    guard let uid = read(id, kAudioDevicePropertyDeviceUID, nil as Unmanaged<CFString>?) else { return nil }
    return uid?.takeRetainedValue() as String?
}

/// The Mac's own speaker: always there, and never renegotiates its sample rate.
func builtInOutput() -> AudioDeviceID? {
    let own = readIDs(systemObject, kAudioHardwarePropertyDevices).filter {
        read($0, kAudioDevicePropertyTransportType, UInt32(0)) == kAudioDeviceTransportTypeBuiltIn
            && !readIDs($0, kAudioDevicePropertyStreams, scope: kAudioObjectPropertyScopeOutput).isEmpty
    }
    return own.first { deviceUID($0) == "BuiltInSpeakerDevice" } ?? own.first
}

/// "blue#83 48000Hz". For the log: no name and no UID, which carry the owner's
/// name and the headset's hardware address.
func describe(_ id: AudioDeviceID?) -> String {
    guard let id, id != unknownObject else { return "none" }
    let t = read(id, kAudioDevicePropertyTransportType, UInt32(0)) ?? 0
    let code = String(decoding: [24, 16, 8, 0].map { UInt8(truncatingIfNeeded: t >> $0) }, as: UTF8.self)
    return "\(code)#\(id) \(Int(read(id, kAudioDevicePropertyNominalSampleRate, Float64(0)) ?? 0))Hz"
}

/// Whether any other process has audio output running (it may still be silent).
func othersArePlaying() -> Bool {
    readIDs(systemObject, kAudioHardwarePropertyProcessObjectList).contains {
        read($0, kAudioProcessPropertyIsRunningOutput, UInt32(0)) == 1
            && read($0, kAudioProcessPropertyPID, pid_t(0)) != getpid()
    }
}

/// A line for the app's log.
func note(_ text: String) { fputs("NOTE:\(text)\n", stderr) }

// MARK: - Capture

/// What clocks the aggregate device that carries the tap to us.
///
/// Not the headset in use, if it can be helped. On AirPods that also served as
/// the microphone, a capture bound to them ended within two seconds, over and
/// over, and half of a whole meeting was lost. The only way out of a running
/// capture was then "output device changed", so most likely each start made
/// macOS publish the headset anew; that was not seen happening. The tap takes
/// every process's output, whatever the clock is.
enum Clock: String, CaseIterable {
    case builtIn = "built-in", none = "tap-only", output = "output"

    var next: Clock {
        let all = Clock.allCases
        return all[(all.firstIndex(of: self)! + 1) % all.count]
    }
}

final class SystemAudioTap {
    private var tapID = unknownObject
    private var aggregateID = unknownObject
    private var procID: AudioDeviceIOProcID?
    private var converter: AVAudioConverter?
    private var sourceFormat: AVAudioFormat?
    private let ioQueue = DispatchQueue(label: "coreaudio_tap.io", qos: .userInitiated)
    // Everything that starts or stops the devices runs here, never on ioQueue:
    // tearing down waits for the IOProc.
    private let control = DispatchQueue(label: "coreaudio_tap.control")
    private var timer: DispatchSourceTimer?
    private var stopped = false

    private var clock = Clock.builtIn
    private var clockUID: String?
    private var rate = 0.0
    private var stalls = 0
    private var began = 0.0
    private var devices = ""

    // Written on ioQueue; `control` reads them through ioQueue.sync.
    private struct Heard {
        var announced = false
        var first = 0.0, last = 0.0     // uptime of the first and the latest buffer of this build
        var sound = 0.0                 // uptime of the latest non-zero sample (or of the build)
        var frames = 0, loud = 0        // of this build: all, and in buffers with any sound
        var peak: Float = 0
        var end = 0.0                   // uptime up to which stdout is filled, 0 = nothing yet
    }
    private var heard = Heard()

    // Exact zeros while something plays: a tap that has gone deaf, or a call
    // where nobody speaks; they look the same. Until a clock has carried any
    // sound, move on to the next one soon. One that has is never given up,
    // only built afresh, and rarely: each time could cost half a word.
    private var proven = false
    private var patience = 5.0
    static let stallAfter = 3.0, maxStalls = 3

    private let targetFormat = AVAudioFormat(
        commonFormat: .pcmFormatFloat32, sampleRate: 16000, channels: 1, interleaved: false
    )!

    private var now: Double { ProcessInfo.processInfo.systemUptime }

    func start() throws {
        try control.sync {
            try buildAny()
            watchDevices()
            let t = DispatchSource.makeTimerSource(queue: control)
            t.schedule(deadline: .now() + 0.5, repeating: 0.5)
            t.setEventHandler { [weak self] in self?.look() }
            t.resume()
            timer = t
        }
    }

    // MARK: Building and tearing down (on `control`)

    private func build() throws {
        // Tap every process's output. Our own app plays no audio, so nothing
        // needs excluding.
        let description = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        description.uuid = UUID()
        description.name = "Meeting Transcriber system audio"
        description.isPrivate = true
        description.muteBehavior = .unmuted
        try check(AudioHardwareCreateProcessTap(description, &tapID), "create process tap")

        var aggregate: [String: Any] = [
            kAudioAggregateDeviceNameKey: "Meeting Transcriber Tap",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            // Off: silence comes through as silence. On, nothing at all comes
            // until a process plays, which can't be told from a dead tap.
            kAudioAggregateDeviceTapAutoStartKey: false,
            kAudioAggregateDeviceTapListKey: [[
                kAudioSubTapDriftCompensationKey: true,
                kAudioSubTapUIDKey: description.uuid.uuidString,
            ]],
        ]
        clockUID = nil
        if clock != .none {
            guard let id = clock == .builtIn ? builtInOutput() : defaultOutput(), let uid = deviceUID(id) else {
                throw CAError(what: "find the \(clock.rawValue) device", status: -1)
            }
            clockUID = uid
            aggregate[kAudioAggregateDeviceMainSubDeviceKey] = uid
            aggregate[kAudioAggregateDeviceSubDeviceListKey] = [[kAudioSubDeviceUIDKey: uid]]
        }
        try check(AudioHardwareCreateAggregateDevice(aggregate as CFDictionary, &aggregateID),
                  "create aggregate device")

        guard var asbd = read(tapID, kAudioTapPropertyFormat, AudioStreamBasicDescription()) else {
            throw CAError(what: "read tap format", status: -1)
        }
        // The audio arrives at the aggregate's rate. The tap's own format keeps
        // saying 48 kHz when a Bluetooth clock runs at another one.
        if let r = read(aggregateID, kAudioDevicePropertyNominalSampleRate, Float64(0)), r > 0 { asbd.mSampleRate = r }
        guard let fmt = AVAudioFormat(streamDescription: &asbd) else {
            throw CAError(what: "build tap format", status: -1)
        }
        rate = asbd.mSampleRate
        sourceFormat = fmt
        converter = AVAudioConverter(from: fmt, to: targetFormat)
        began = now
        heard = Heard(announced: heard.announced, sound: began, end: heard.end)

        try check(AudioDeviceCreateIOProcIDWithBlock(&procID, aggregateID, ioQueue) {
            [weak self] _, inInputData, _, _, _ in
            self?.handle(inInputData)
        }, "create IOProc")
        try check(AudioDeviceStart(aggregateID, procID), "start aggregate device")
        note("capturing, clock=\(clock.rawValue) \(Int(rate))Hz/\(fmt.channelCount)ch")
    }

    private func tearDown() {
        if aggregateID != unknownObject {
            if let p = procID {
                AudioDeviceStop(aggregateID, p)
                AudioDeviceDestroyIOProcID(aggregateID, p)
            }
            AudioHardwareDestroyAggregateDevice(aggregateID)
        }
        if tapID != unknownObject { AudioHardwareDestroyProcessTap(tapID) }
        (aggregateID, tapID, procID) = (unknownObject, unknownObject, nil)
        ioQueue.sync {}     // a last buffer may still be on its way out
    }

    /// Builds with the current clock, or the first after it that works.
    private func buildAny() throws {
        for left in (0..<Clock.allCases.count).reversed() {
            do { return try build() } catch {
                tearDown()
                if left == 0 { throw error }
                note("clock=\(clock.rawValue): \(error)")
                clock = clock.next
            }
        }
    }

    private func rebuild(_ why: String, next: Bool = false) {
        note("rebuilding: \(why); \(summary())")
        tearDown()
        if next { clock = clock.next }
        do { try buildAny() } catch { fail("\(error)") }
    }

    /// The app starts a new one, and logs what this one said.
    private func fail(_ why: String) -> Never {
        note(summary())
        fputs("ERROR:\(why)\n", stderr)     // last: the app stops listening here
        tearDown()
        exit(2)
    }

    func stop() {
        control.sync {
            if stopped { return }
            stopped = true
            timer?.cancel()
            note(summary())
            tearDown()
        }
    }

    /// How this build went. `ran` next to `rate` shows a wrong sample rate.
    private func summary() -> String {
        let h = ioQueue.sync { heard }
        let ran = h.last > h.first ? Int(Double(h.frames) / (h.last - h.first)) : 0
        let sound = h.frames > 0 ? 100 * h.loud / h.frames : 0
        return String(format: "%.1f s on clock=%@, ran at %d of %d Hz, sound in %d%%, peak %.3f",
                      now - began, clock.rawValue, ran, Int(rate), sound, h.peak)
    }

    // MARK: Watching (on `control`)

    private func look() {
        let h = ioQueue.sync { heard }
        let t = now
        if t - max(h.last, began) > Self.stallAfter {
            stalls += 1
            if stalls > Self.maxStalls { fail("no audio from the tap") }
            rebuild("no audio for \(Int(Self.stallAfter)) s")
            return
        }
        if h.last > 0 { stalls = 0 }
        if h.sound > began { (proven, patience) = (true, 60) }
        if t - h.sound > patience, othersArePlaying() {
            patience = min(patience * 2, proven ? 300 : 20)
            rebuild("only zeros while something plays", next: !proven)
            return
        }
        if let r = read(aggregateID, kAudioDevicePropertyNominalSampleRate, Float64(0)), r > 0, r != rate {
            rebuild("sample rate \(Int(rate)) -> \(Int(r))")
        }
    }

    /// Changes of the default devices go to the log. Only a capture clocked by
    /// the output device has to follow it: its clock may have gone.
    private func watchDevices() {
        let look: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            // Creating our own aggregate fires these too, and a headset
            // changes several at once: look when it has settled.
            self?.control.asyncAfter(deadline: .now() + 0.3) { self?.devicesChanged() }
        }
        for selector in [kAudioHardwarePropertyDefaultOutputDevice, kAudioHardwarePropertyDefaultSystemOutputDevice,
                         kAudioHardwarePropertyDefaultInputDevice] {
            var addr = address(selector)
            AudioObjectAddPropertyListenerBlock(systemObject, &addr, control, look)
        }
        devicesChanged()
    }

    private func devicesChanged() {
        if stopped { return }
        let line = "out=\(describe(read(systemObject, kAudioHardwarePropertyDefaultOutputDevice, unknownObject))) "
            + "alerts=\(describe(defaultOutput())) "
            + "in=\(describe(read(systemObject, kAudioHardwarePropertyDefaultInputDevice, unknownObject)))"
        if line == devices { return }
        devices = line
        note("devices: \(line)")
        if clock == .output, let id = defaultOutput(), let uid = deviceUID(id), uid != clockUID {
            fail("output device changed")
        }
    }

    // MARK: Audio (on ioQueue)

    private func handle(_ input: UnsafePointer<AudioBufferList>) {
        guard let src = sourceFormat, let conv = converter else { return }
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: src, bufferListNoCopy: input, deallocator: nil),
              inBuf.frameLength > 0 else { return }

        let outCapacity = AVAudioFrameCount(
            Double(inBuf.frameLength) * targetFormat.sampleRate / src.sampleRate + 1
        )
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outCapacity) else { return }

        var consumed = false
        conv.convert(to: outBuf, error: nil) { _, status in
            if consumed { status.pointee = .noDataNow; return nil }
            consumed = true
            status.pointee = .haveData
            return inBuf
        }
        guard outBuf.frameLength > 0, let ch = outBuf.floatChannelData else { return }

        let t = now, count = Int(outBuf.frameLength)
        var peak: Float = 0
        for i in 0..<count { peak = max(peak, abs(ch[0][i])) }
        if heard.last == 0 {
            heard.first = t
            // After a rebuild: silence for what was missed, so this stays in
            // step with the microphone.
            let gap = heard.end > 0 ? Int((t - heard.end) * targetFormat.sampleRate) - count : 0
            if gap > 0 { write([Float](repeating: 0, count: gap), gap) }
        } else {
            heard.frames += Int(inBuf.frameLength)
        }
        heard.last = t
        heard.end = t
        heard.peak = max(heard.peak, peak)
        if peak > 0 {
            heard.sound = t
            heard.loud += Int(inBuf.frameLength)
        }
        if !heard.announced {
            heard.announced = true
            fputs("READY\n", stderr)
        }
        write(ch[0], count)
    }

    private func write(_ samples: UnsafePointer<Float>, _ count: Int) {
        let bytes = count * MemoryLayout<Float>.size
        var offset = 0
        while offset < bytes {
            let n = Darwin.write(STDOUT_FILENO, UnsafeRawPointer(samples).advanced(by: offset), bytes - offset)
            if n <= 0 {
                if n < 0 && errno == EINTR { continue }
                // Reader is gone (EPIPE). Tear down off the IO queue.
                DispatchQueue.global().async { [weak self] in
                    self?.stop()
                    exit(0)
                }
                return
            }
            offset += n
        }
    }
}

// MARK: - Entry

let args = CommandLine.arguments.dropFirst()
if args.contains("--preflight") {
    print(permissionPreflight())
    exit(0)
}
if args.contains("--request") {
    print(permissionRequest())
    exit(0)
}

let tap = SystemAudioTap()

// Tear the tap + aggregate device down on every exit path we control, so no
// private aggregate device outlives the process. Signals are routed through
// DispatchSource so cleanup runs on a normal queue, not in signal context.
var signalSources: [DispatchSourceSignal] = []
for sig in [SIGTERM, SIGINT, SIGPIPE, SIGHUP] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler {
        tap.stop()
        exit(0)
    }
    src.resume()
    signalSources.append(src)
}

do {
    try tap.start()
} catch {
    fputs("ERROR:\(error)\n", stderr)
    tap.stop()
    exit(1)
}

// Parent went away (stdin closed / reparented to launchd) → stop.
DispatchQueue.global(qos: .utility).async {
    while getppid() != 1 { sleep(1) }
    tap.stop()
    exit(0)
}

RunLoop.main.run()
