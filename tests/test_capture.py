"""The other side's audio: a capture helper that ends is started again at once,
the log says why it ended, and one that keeps breaking off is said out loud."""
import os
import threading
import time
import unittest
from unittest import mock

from _app import A, SR, AppCase

# Stands in for coreaudio_tap: START seconds to begin, then LIVES seconds of
# audio in real time per run (the last number for all later runs), then EXIT.
HELPER = '''#!/bin/sh
exec "{python}" -S -E -c '
import os, sys, time
n = len(os.listdir("{runs}")); open("{runs}/%d" % n, "w").close()
lives = {lives}
life = lives[min(n, len(lives) - 1)]
if life is None: sys.stderr.write("ERROR:no tap\\n"); sys.exit(1)
sys.stderr.write("NOTE:clock=x\\nREADY\\n"); sys.stderr.flush()
began, sent = time.time(), 0
while time.time() - began < life:
    while sent < (time.time() - began) * 10:    # sleep() alone runs late on a busy Mac
        os.write(1, bytes([0, 0, 0, 62]) * 1600); sent += 1
    time.sleep(0.05)
sys.stderr.write("ERROR:output device changed (5 a -> 7 b)\\n"); sys.exit(2)
'
'''


class Capture(AppCase):
    def run_helper(self, seconds, *lives, **patch):
        runs = os.path.join(self.tmp, "runs")
        os.makedirs(runs)
        path = os.path.join(self.tmp, "tap")
        with open(path, "w") as f:
            f.write(HELPER.format(python=os.path.realpath(os.sys.executable), runs=runs, lives=list(lives)))
        os.chmod(path, 0o755)
        lost = []
        with mock.patch.multiple(A, BINARY=path, _recording=True, _paused=False, _swift_proc=None,
                                 _sys_buf=[], _mic_buf=[], _sys_unstable=False,
                                 _note_system_audio_lost=lambda: lost.append(1), **patch), \
                self.assertLogs("mt", "INFO") as logs:
            A.log.info("begin")
            t = threading.Thread(target=A._sys_capture_supervisor, daemon=True)
            t.start()
            time.sleep(seconds)
            A._recording = False
            if A._swift_proc:
                A._terminate_process(A._swift_proc, "tap")
            t.join(5)
            self.assertFalse(t.is_alive())
            heard = sum(map(len, A._sys_buf)) / SR
        return len(os.listdir(runs)), heard, "\n".join(logs.output), lost

    def said(self):
        return [(d["ok"], d.get("why")) for d in self.sent("sys_audio")]

    def test_one_break_is_not_worth_a_word(self):
        runs, heard, log, _ = self.run_helper(4, 1.2, 60)
        self.assertEqual(runs, 2)
        self.assertGreater(heard, 2.5)      # a whole second used to be lost on top of the restart
        self.assertEqual(self.said(), [(True, None), (True, None)])
        self.assertRegex(log, r"capture ended after 1\.\d s, started=True exit=\S+ "
                              r"ERROR:output device changed \(5 a -> 7 b\)")
        self.assertEqual(log.count("system audio: clock=x"), 2)     # its notes, each on a line of its own

    def test_breaking_off_again_and_again_is_said_once_and_so_is_the_end_of_it(self):
        self.run_helper(8, 1.1, 1.1, 1.1, 1.1, 60, SYS_STEADY=1.8)
        self.assertEqual(self.said(), [(True, None)] * 3 + [(False, "unstable"), (True, None)])

    def test_it_is_said_again_while_it_goes_on(self):
        self.run_helper(7, 1.1, SYS_REMIND=2.0)
        self.assertGreaterEqual(self.said().count((False, "unstable")), 2)
        self.assertEqual(self.said()[3:].count((True, None)), 0)

    def test_one_that_never_starts_is_given_up(self):
        runs, _, log, lost = self.run_helper(6, None, MAX_SYS_RECONNECT=1)
        self.assertEqual((runs, lost, self.said()), (2, [1], [(False, None)]))
        self.assertIn("started=False", log)
        self.assertIn("ERROR:no tap", log)


if __name__ == "__main__":
    unittest.main()
