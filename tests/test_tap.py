"""The parts of the capture helper that need no audio device: down to 16 kHz
mono, and which device it lets clock the capture. Compiled and run on their own
(fixtures/tap_check.swift); real capture needs real hardware."""
import os
import shutil
import subprocess
import tempfile
import unittest

import _env

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which("swiftc"), "no Swift compiler")
class Tap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        out = os.path.join(tempfile.mkdtemp(prefix="tap-", dir=_env.RUN_DIR), "check")
        parts = os.path.join(ROOT, "native", "Sources", "coreaudio_tap")
        r = subprocess.run(["swiftc", "-O", "-parse-as-library", "-o", out,
                            os.path.join(ROOT, "tests", "fixtures", "tap_check.swift"),
                            os.path.join(parts, "Convert.swift"), os.path.join(parts, "Clock.swift")],
                           capture_output=True, text=True)
        if r.returncode:
            raise AssertionError(r.stderr)
        said = subprocess.run([out], capture_output=True, text=True, check=True).stdout
        cls.got = dict(line.split(" ", 1) for line in said.splitlines())

    def test_both_sides_are_heard(self):
        """A voice on one side only, and the same one on both."""
        for side, level in (("left", 0.354), ("right", 0.354), ("both", 0.707)):
            self.assertAlmostEqual(float(self.got[side]), level, delta=0.005, msg=side)

    def test_clean_at_every_rate_and_buffer_size(self):
        tones = {k: v for k, v in self.got.items() if k.startswith("tone/")}
        self.assertEqual(len(tones), 48)
        for name, v in tones.items():
            dirt, length = map(float, v.split())
            self.assertLess(dirt, -80, name)
            self.assertAlmostEqual(length, 1, delta=0.02, msg=name)

    def test_zeros_never_lead_to_the_headset(self):
        """In the call early, nobody speaking yet: the clocks take turns, and
        the first word would settle on whichever is up."""
        self.assertEqual(self.got["clock/early-in-the-call/true"],
                         "tap-only:10 built-in:20 tap-only:20 built-in:20 tap-only:20")
        self.assertEqual(self.got["clock/early-in-the-call/false"],
                         "tap-only:10 output:20 built-in:20 tap-only:20 output:20")
        self.assertEqual(self.got["clock/silent-then-tap-only-breaks/true"], "tap-only built-in")

    def test_a_clock_that_delivers_nothing_gives_way(self):
        """All of them within the stalls allowed, the headset as a last resort."""
        for headset in ("true", "false"):
            self.assertEqual(self.got[f"clock/nothing-delivers/{headset}"], "tap-only output built-in")

    def test_a_working_clock_is_kept(self):
        self.assertEqual(self.got["clock/a-proven-one-stays"],
                         "built-in:120 built-in:240 built-in:300 built-in:300 built-in")
        self.assertEqual(self.got["clock/a-hiccup-is-no-reason"], "built-in")

    def test_another_clock_has_to_prove_itself(self):
        self.assertEqual(self.got["clock/proof-belongs-to-the-clock"], "tap-only:false:5 tap-only:10.0")

    def test_zeros_are_counted_until_there_is_sound(self):
        self.assertEqual(self.got["zeros"], "30 60 30")


if __name__ == "__main__":
    unittest.main()
