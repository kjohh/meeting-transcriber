"""The other side's audio: a capture helper that ends is started again at once,
the log says why it ended, and one that keeps breaking off is said out loud. One
that hangs is replaced, and none is ever left behind."""
import os
import threading
import time
import unittest
from unittest import mock

import numpy as np

from _app import A, SR, AppCase
from test_live import FakeDevices

supervisor = A._sys_capture_supervisor      # FakeDevices puts a stand-in in its place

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
    def run_helper(self, seconds, *lives, permission="authorized", **patch):
        runs = os.path.join(self.tmp, "runs")
        os.makedirs(runs)
        path = os.path.join(self.tmp, "tap")
        with open(path, "w") as f:
            f.write(HELPER.format(python=os.path.realpath(os.sys.executable), runs=runs, lives=list(lives)))
        os.chmod(path, 0o755)
        gone = []
        watch = A.SysAudio(threading.Event(), permission)
        with mock.patch.multiple(A, BINARY=path, _recording=True, _paused=False, _swift_proc=None,
                                 _sys_buf=[], _mic_buf=[], _sys_audio=watch,
                                 _note_system_audio=lambda lost: gone.append(lost), **patch), \
                self.assertLogs("mt", "INFO") as logs:
            A.log.info("begin")
            t = threading.Thread(target=A._sys_capture_supervisor, args=(watch,), daemon=True)
            t.start()
            time.sleep(seconds)
            watch.stop.set()
            t.join(5)
            self.assertFalse(t.is_alive())
            heard = sum(map(len, A._sys_buf)) / SR
        return len(os.listdir(runs)), heard, "\n".join(logs.output), gone

    def said(self):
        return [(d["ok"], d.get("why")) for d in self.sent("sys_audio")]

    def test_one_break_is_not_worth_a_word(self):
        runs, heard, log, _ = self.run_helper(5, 1.2, 60)
        self.assertEqual(runs, 2)
        self.assertGreater(heard, 2.8)      # a whole second used to be lost on top of the restart
        self.assertEqual(self.said(), [(True, None), (True, None)])
        self.assertRegex(log, r"capture ended after [12]\.\d s, started=True exit=\S+ "
                              r"ERROR:output device changed \(5 a -> 7 b\)")
        self.assertEqual(log.count("system audio: clock=x"), 2)     # its notes, each on a line of its own

    def test_breaking_off_again_and_again_is_said_once_and_so_is_the_end_of_it(self):
        self.run_helper(8, 1.1, 1.1, 1.1, 1.1, 60, SYS_STEADY=1.8)
        self.assertEqual(self.said(), [(True, None)] * 3 + [(False, "unstable"), (True, None)])

    def test_it_is_said_again_while_it_goes_on(self):
        self.run_helper(10, 1.1, SYS_REMIND=2.0)
        self.assertGreaterEqual(self.said().count((False, "unstable")), 2)
        self.assertEqual(self.said()[3:].count((True, None)), 0)

    def test_one_that_never_starts_is_given_up(self):
        runs, _, log, lost = self.run_helper(6, None, MAX_SYS_RECONNECT=1)
        self.assertEqual((runs, lost, self.said()), (2, [True], [(False, None)]))
        self.assertIn("started=False", log)
        self.assertIn("ERROR:no tap", log)


# Does what PLAN says, one list of steps per run (the last one for all later
# runs): text goes to stderr, a pair is (seconds, level) of audio in real time,
# a number is a time to hang. "deaf" ignores SIGTERM; "tail" answers it with
# 0.2 s of audio at 0.75.
PLAN = '''#!/bin/sh
exec "{python}" -S -E -c '
import array, os, signal, sys, time
n = len(os.listdir("{runs}")); open("{runs}/%d" % n, "w").write(str(os.getpid()))
plan = {plan}
def end(*_):
    os.write(1, array.array("f", [0.75] * 3200).tobytes()); os._exit(0)
for step in plan[min(n, len(plan) - 1)]:
    if step == "deaf": signal.signal(signal.SIGTERM, signal.SIG_IGN)
    elif step == "tail": signal.signal(signal.SIGTERM, end)
    elif isinstance(step, str): sys.stderr.write(step + chr(10)); sys.stderr.flush()
    elif isinstance(step, tuple):
        began, sent, block = time.time(), 0, array.array("f", [step[1]] * 1600).tobytes()
        while sent < step[0] * 10:
            while sent < (time.time() - began) * 10: os.write(1, block); sent += 1
            time.sleep(0.02)
    else: time.sleep(step)
'
'''


class Sessions(FakeDevices):
    """Through /start, /pause and /stop, with helpers that misbehave."""

    def setUp(self):
        super().setUp()
        self.gate.set()
        p = mock.patch.multiple(A, _sys_capture_supervisor=supervisor, _swift_proc=None,
                                _system_audio_permission=lambda: self.permission)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._stop_devices)
        self.permission, self.sets = "authorized", 0

    def helper(self, *plan):
        """From now on *plan* is what a new helper does."""
        self.sets += 1
        self.runs = os.path.join(self.tmp, f"runs{self.sets}")
        os.makedirs(self.runs)
        A.BINARY = os.path.join(self.tmp, f"tap{self.sets}")    # FakeDevices restores it
        with open(A.BINARY, "w") as f:
            f.write(PLAN.format(python=os.path.realpath(os.sys.executable), runs=self.runs,
                                plan=repr(list(plan)).replace("'", '"')))
        os.chmod(A.BINARY, 0o755)

    def started(self):
        return len(os.listdir(self.runs))

    def alive(self):
        """Helpers of the current plan that still run."""
        out = []
        for name in os.listdir(self.runs):
            with open(os.path.join(self.runs, name)) as f:
                pid = f.read()
            try:
                os.kill(int(pid or 0) or 2 ** 22, 0)
                out.append(pid)
            except OSError:
                pass
        return out

    def stop(self):
        began = time.monotonic()
        self.post("/stop")
        self.assertFalse(A._sys_capture_thread.is_alive() or A._mic_thread.is_alive())
        return time.monotonic() - began

    def said(self):
        return [(d["ok"], d.get("why")) for d in self.sent("sys_audio")]

    def silent(self):
        return [d["on"] for d in self.sent("notice") if d["key"] == "sys_silent"]

    # ── Ending ──

    def test_stop_while_waiting_to_reconnect_then_start(self):
        """The old supervisor slept through the stop, woke up in the next
        recording and wrote a second copy of the other side into it."""
        self.helper(["ERROR:no tap"])
        self.start()
        self.wait(lambda: self.started() == 3)      # now it waits 8 s
        self.assertLess(self.stop(), 1.5)
        first = self.alive()
        self.helper(["READY", (60, 0.1)])
        mid = self.start()
        self.wait(lambda: self.started())
        time.sleep(4)
        self.assertEqual((self.started(), len(self.alive())), (1, 1))
        self.assertLess(self.stop(), 3)
        self.assertEqual((first, self.alive()), ([], []))
        self.assertAlmostEqual(self.on_disk(mid)["duration"], 4, delta=1)

    def test_stop_while_the_helper_is_being_started(self):
        self.helper(["READY", (60, 0.1)])
        real, on_the_way = A.subprocess.Popen, threading.Event()

        def slow(*a, **kw):
            proc = real(*a, **kw)
            on_the_way.set()
            time.sleep(1)
            return proc
        with mock.patch.object(A.subprocess, "Popen", slow):
            self.start()
            on_the_way.wait(5)
            self.assertIsNone(A._swift_proc)
            self.stop()
        self.assertEqual((self.started(), self.alive()), (1, []))

    def test_helper_that_will_not_end_does_not_hold_up_stop(self):
        self.helper(["deaf", "READY", (60, 0.1)])
        self.start()
        self.wait(lambda: self.said())
        self.assertLess(self.stop(), 5)
        self.assertEqual(self.alive(), [])

    def test_the_end_is_not_cut_off(self):
        """What the devices still hold when /stop comes belongs to the recording."""
        self.helper(["tail", "READY", (60, 0.25)])
        A.sd.InputStream.return_value.stop.side_effect = lambda: A._mic_cb(
            np.full((1600, 1), 0.5, np.float32), 1600, None, None)
        got = []

        def keep(audio, reason, label, started, info):
            got.append((info.mic, info.sys))
        with mock.patch.object(A, "_queue_chunk", keep):
            self.start()
            self.wait(lambda: self.said())
            time.sleep(1)
            self.stop()
        mic, sys = (np.concatenate(x) for x in zip(*got))
        self.assertEqual(int((mic == 0.5).sum()), 1600)
        self.assertEqual(int((sys == 0.75).sum()), 3200)

    # ── Hanging ──

    def test_one_that_hangs_from_the_start_is_replaced(self):
        self.helper([60], [60], ["READY", (60, 0.1)])
        with mock.patch.object(A, "SYS_HANG", 1.0):
            self.start()
            self.wait(lambda: len(self.said()) == 2, 20)
            self.assertEqual((self.said(), self.started()), ([(False, None), (True, None)], 3))
            self.assertEqual(len(self.alive()), 1)
            self.stop()

    def test_one_that_hangs_later_is_replaced_at_once(self):
        self.helper(["READY", (2, 0.1), 60], ["READY", (60, 0.1)])
        with mock.patch.multiple(A, SYS_HANG=1.0, SYS_STEADY=0.5):
            mid = self.start()
            self.wait(lambda: self.started() == 2)
            time.sleep(1)
            self.stop()
        self.assertEqual(self.said(), [(True, None)] * 2)
        self.assertIsNone(self.on_disk(mid)["sys_lost_at"])

    def test_waiting_for_the_user_is_not_hanging(self):
        """macOS asks about the permission; or the helper is busy with its
        clocks, and says so."""
        self.permission = "unknown"
        self.helper([2.5, "READY", (60, 0.1)])
        with mock.patch.object(A, "SYS_HANG", 1.0):
            self.start()
            self.wait(lambda: self.said())
            self.assertEqual(self.started(), 1)
            self.stop()
        self.permission = "authorized"
        self.helper([0.7, "NOTE:one", 0.7, "NOTE:two", 0.7, "READY", (60, 0.1)])
        with mock.patch.object(A, "SYS_HANG", 1.8):     # less than all three together
            self.start()
            self.wait(lambda: len(self.said()) == 2)
            self.assertEqual(self.started(), 1)
            self.stop()

    # ── Giving up, and not quite ──

    def test_it_comes_back_after_being_given_up(self):
        self.helper(["ERROR:no tap"], ["ERROR:no tap"], ["READY", (60, 0.1)])
        with mock.patch.multiple(A, MAX_SYS_RECONNECT=0, SYS_RETRY=1.0):
            self.start()
            self.wait(lambda: self.said())
            self.talk(2)
            self.wait(lambda: len(self.said()) == 2)
            self.assertEqual((self.said(), self.started()), ([(False, None), (True, None)], 3))
            m = A._session.meeting
            self.assertIsNone(m["sys_lost_at"])
            (a, b), = m["sys_gaps"]
            self.assertEqual([A._without_system_audio(m, t) for t in (b - 0.01, b, b + 9)], [True, False, False])
            self.assertGreater(b, a)
            self.stop()

    def test_a_pause_is_a_new_chance(self):
        self.helper(["ERROR:no tap"], ["READY", (60, 0.1)])
        with mock.patch.multiple(A, MAX_SYS_RECONNECT=0, SYS_RETRY=60.0):
            self.start()
            self.wait(lambda: self.said() == [(False, None)])
            self.post("/pause")
            time.sleep(0.5)
            self.assertEqual(self.started(), 1)
            self.post("/pause")
            self.wait(lambda: self.said()[1:] == [(True, None)], 5)
            self.stop()

    def test_a_helper_that_cannot_be_run_is_tried_again(self):
        self.helper(["READY", (60, 0.1)])
        good, A.BINARY = A.BINARY, os.path.join(self.tmp, "runs1")      # a folder
        with mock.patch.object(A, "SYS_RETRY", 0.5):
            self.start()
            self.wait(lambda: self.said() == [(False, None)])
            A.BINARY = good
            self.wait(lambda: self.said()[1:] == [(True, None)])
            self.stop()

    # ── What the user is told ──

    def test_denied_stays_said_until_there_is_sound(self):
        self.permission = "denied"
        self.helper(["READY", (1, 0.0), "SILENT 90", (1, 0.0), (60, 0.1)])
        self.start()
        self.wait(self.started)
        time.sleep(1.5)
        self.assertEqual((self.said(), self.silent()), ([(False, None)], []))
        self.wait(lambda: len(self.said()) == 2)
        time.sleep(0.5)
        self.assertEqual(self.said(), [(False, None), (True, None)])
        self.stop()

    def test_only_zeros_while_something_plays(self):
        self.helper(["READY", (0.3, 0.0), "SILENT 60", (0.5, 0.0), "SILENT 90", (0.5, 0.0), (0.5, 0.1),
                     "SILENT 90", (0.5, 0.0), "SILENT 180", (60, 0.0)])
        self.start()
        self.wait(lambda: len(self.silent()) == 3)
        self.assertEqual(self.silent(), [True, False, True])    # after sound, 90 s is just a quiet call
        self.stop()
        self.assertEqual(self.silent()[3:], [False])
        self.assertEqual(self.said(), [(True, None)])

    def test_breaks_mended_by_the_helper_itself_count_too(self):
        self.helper(["READY", (0.3, 0.1), "DROP:no audio for 3 s", (0.3, 0.1), "DROP:no audio for 3 s", (0.3, 0.1),
                     "DROP:sample rate 48000 -> 24000", (60, 0.1)])
        with mock.patch.object(A, "SYS_STEADY", 1.5):
            self.start()
            self.wait(lambda: len(self.said()) == 3)
            self.assertEqual(self.said(), [(True, None), (False, "unstable"), (True, None)])
            self.assertEqual(self.started(), 1)
            self.stop()


if __name__ == "__main__":
    unittest.main()
