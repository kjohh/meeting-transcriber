"""The parts of the capture helper that need no audio device: down to 16 kHz
mono. Compiled and run on their own (fixtures/tap_check.swift); real capture
needs real hardware."""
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
                            os.path.join(parts, "Convert.swift")],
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


if __name__ == "__main__":
    unittest.main()
