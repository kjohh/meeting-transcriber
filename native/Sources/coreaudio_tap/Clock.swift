// Which device clocks the capture, and how long zeros are put up with. Only the
// decisions: no Core Audio in here, so tests/test_tap.py can run them.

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
}

struct ClockChoice {
    private(set) var clock = Clock.builtIn
    // Exact zeros while something plays: a tap that has gone deaf, or a call
    // where nobody speaks; they look the same. Until a clock has carried any
    // sound, move on to the next one soon. One that has is never given up for
    // zeros, only built afresh, and rarely: each time could cost half a word.
    private(set) var patience = 5.0
    private var carried: Set<Clock> = []    // have delivered sound
    private var broken: Set<Clock> = []     // could not be built, or delivered nothing at all

    var proven: Bool { carried.contains(clock) }

    mutating func delivers() { broken.remove(clock) }

    mutating func heardSound() {
        carried.insert(clock)
        patience = 60
    }

    /// It can't be built, or not one buffer came out of it.
    mutating func failed(headset: Bool) {
        broken.insert(clock)
        move(headset: headset)
    }

    /// No buffers for a while. *any*: this build did deliver some before.
    mutating func stalled(any: Bool, headset: Bool) {
        if !any && !proven { failed(headset: headset) }
    }

    /// Nothing but zeros for `patience`, while something plays.
    mutating func onlyZeros(headset: Bool) {
        patience = min(patience * 2, proven ? 300 : 20)
        if !proven { move(headset: headset) }
    }

    /// *headset*: the output device is a Bluetooth one. Then it is the clock
    /// only when the others don't work at all, never because of zeros.
    private mutating func move(headset: Bool) {
        let was = proven, all = Clock.allCases, at = all.firstIndex(of: clock)!
        let after = (all[(at + 1)...] + all[...at]).filter {
            $0 != .output || !headset || broken.isSuperset(of: [.builtIn, .none])
        }
        clock = after.first { !broken.contains($0) } ?? after[0]
        if proven { patience = 60 } else if was { patience = 5 }
    }
}

/// Seconds of nothing but zeros while other programs were playing.
struct ZerosCount {
    static let step = 30.0
    private var seconds = 0.0

    mutating func sound() { seconds = 0 }

    /// The total, each time it has grown by another `step`.
    mutating func add(_ s: Double) -> Int? {
        let before = (seconds / Self.step).rounded(.down)
        seconds += s
        let now = (seconds / Self.step).rounded(.down)
        return now > before ? Int(now * Self.step) : nil
    }
}
