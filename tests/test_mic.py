"""The microphone's device can go away in the middle of a recording, and change
while the app is open. PortAudio is a stand-in that calls back in real time."""
import threading
import time
import unittest
from unittest import mock

import numpy as np

from _app import A, SR
from test_live import FakeDevices

BLOCK = SR // 10


class PortAudio:
    """Knows the devices only as they were when it was started, like the real
    one, and must not be stopped under an open stream."""

    def __init__(self):
        self.default = "headset"        # the system's default input
        self.gone: set = set()
        self.streams: list = []         # all ever opened
        self.wrong: list = []
        self.clicks: list = []          # when there is a sound to hear, (from, to)
        self.close_hangs = 0.0
        self.starts = 0
        self.start()

    def start(self):
        self.starts += 1
        self.known = self.default

    def stop(self):
        if self.open:
            self.wrong.append(f"stopped under {self.open}")

    def hear(self, until):
        """The 0.1 s before *until*, on a microphone or on the other side."""
        t = until - 0.1 + np.arange(BLOCK) / SR
        return sum(((t >= a) & (t < b) for a, b in self.clicks), np.zeros(BLOCK, bool)).astype(np.float32) / 2

    @property
    def open(self):
        return [s.device for s in self.streams if not s.closed]

    def stream(self, callback, samplerate, channels, blocksize, dtype):
        return Stream(self, callback)


class Stream:
    def __init__(self, pa, callback):
        self.pa, self.callback, self.device, self.closed, self.mute = pa, callback, pa.known, False, False
        if self.device is None or self.device in pa.gone:
            raise RuntimeError("Invalid device")
        pa.streams.append(self)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        began, sent = time.monotonic(), 0
        while not self.closed and self.device not in self.pa.gone:
            sent += 1
            time.sleep(max(0, began + sent * 0.1 - time.monotonic()))
            if not self.closed and not self.mute:
                self.callback(self.pa.hear(began + sent * 0.1).reshape(-1, 1), BLOCK, None, None)

    def stop(self):
        pass

    def close(self):
        if self.device in self.pa.gone:
            time.sleep(self.pa.close_hangs)
        self.closed = True


class Mic(FakeDevices):
    def setUp(self):
        super().setUp()
        self.gate.set()
        self.pa = PortAudio()
        for target, values in (
                (A.sd, {"InputStream": self.pa.stream, "_initialize": self.pa.start,
                        "_terminate": self._terminate, "_initialized": 1}),
                (A, {"MIC_QUIET": 0.8, "MIC_TICK": 0.1, "MIC_RETRY": 1.5, "_mic_test_stream": None,
                     "_sys_capture_supervisor": self.other_side, "_device_lock": threading.Lock()})):
            p = mock.patch.multiple(target, **values)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._stop_devices)
        self.got, self.sys_on, self.sys_away = [], False, False

    def _terminate(self):
        self.pa.stop()
        A.sd._initialized = 0

    def tearDown(self):
        self.assertEqual(self.pa.wrong, [])

    def other_side(self, watch):
        """The capture, in real time."""
        sent, began = 0, time.monotonic()
        while self.sys_on and not watch.stop.wait(0.02):
            if self.sys_away:
                continue
            missed = int((time.monotonic() - began) * 10) - sent
            if missed > 5:      # as the helper does when it has mended itself
                A._add_sys(watch, bytes(missed * BLOCK * 4))
                sent += missed
            while sent < (time.monotonic() - began) * 10:
                sent += 1
                A._add_sys(watch, self.pa.hear(began + sent * 0.1).tobytes())

    def notices(self):
        return [d["on"] for d in self.sent("notice") if d["key"] == "mic_lost"]

    def click(self):
        """The same short sound on both sides. Returns when it was."""
        at = time.monotonic() + 0.1
        self.pa.clicks.append((at, at + 0.2))
        time.sleep(0.4)
        return at

    def lose(self, then="built-in"):
        self.pa.default = then
        self.pa.gone = {"headset"}

    def record(self):
        """The recording from /start on, kept as it is cut: (mic, sys, when)."""
        def keep(mixed, reason, label, started, info):
            self.got.append((info.offset, info.mic, info.sys))
        p = mock.patch.object(A, "_queue_chunk", keep)
        p.start()
        self.addCleanup(p.stop)
        self.start()

    def tracks(self):
        """Both sides on the recording's timeline."""
        out = np.zeros((2, 60 * SR), np.float32)
        for offset, *streams in self.got:
            for ch, x in enumerate(streams):
                a = int(round(offset * SR))
                out[ch, a: a + len(x)] = x
        return out

    def clicks(self, track):
        """Where each click begins, in seconds."""
        on = np.flatnonzero(track > 0.1)
        return [on[0] / SR] + [on[i + 1] / SR for i in np.flatnonzero(np.diff(on) > SR // 2)]

    def out_of_step(self, chunks_of, sys_on=True):
        """Lose the device between two clicks, while the chunk worker goes on
        cutting every *chunks_of* seconds. Returns how far the second click is
        off on the mic's side, against the clock and against the other side. A
        stand-in that calls back late on a busy Mac makes up to 0.2 s of it."""
        self.sys_on = sys_on
        with mock.patch.multiple(A, CHUNK_DURATION=chunks_of, OVERLAP=0.1, _best_cut_index=lambda a: None):
            self.record()
            time.sleep(0.5)
            first = self.click()
            time.sleep(0.5)
            self.lose()
            self.wait(lambda: self.pa.open == ["built-in"], 5)
            time.sleep(0.5)
            second = self.click()
            time.sleep(1)
            self.post("/stop")
        mic, sys = self.tracks()
        a, b = self.clicks(mic)
        return b - a - (second - first), (b - self.clicks(sys)[1] if sys_on else 0)

    def test_the_next_device_takes_over(self):
        self.record()
        time.sleep(0.5)
        self.lose()
        self.wait(lambda: self.pa.open == ["built-in"], 5)
        beat = A._mic_beat
        self.wait(lambda: A._mic_beat > beat + 3)
        self.assertEqual(self.notices(), [])        # nothing the user has to do
        self.post("/stop")
        self.assertEqual(self.pa.open, [])

    def test_both_sides_stay_in_step(self):
        for chunks_of in (0.7, 30.0):
            with self.subTest(chunks_of=chunks_of):
                self.got.clear()
                self.pa.__init__()
                by_clock, by_other = self.out_of_step(chunks_of)
                self.assertAlmostEqual(by_clock, 0, delta=0.3)
                self.assertAlmostEqual(by_other, 0, delta=0.3)

    def test_timeline_goes_on_when_there_is_only_the_microphone(self):
        by_clock, _ = self.out_of_step(30.0, sys_on=False)
        self.assertAlmostEqual(by_clock, 0, delta=0.3)

    def test_other_side_reconnecting_meanwhile_is_not_early(self):
        """Headphones that go take both sides with them."""
        with mock.patch.object(A, "_mic_end", (5 * SR + A._buf_cut, time.monotonic() - 1.5)):
            A._mic_buf.append(np.zeros(5 * SR, np.float32))
            A._sys_buf.append(np.zeros(5 * SR, np.float32))
            A._align_sys_buf(BLOCK)
        self.assertAlmostEqual(sum(map(len, A._sys_buf)) / SR, 6.4, delta=0.05)

    def test_a_capture_that_mends_itself_stays_in_step(self):
        """It sends silence for the time it was away, part of which the chunks
        cut meanwhile have counted already."""
        for mic_too in (False, True):
            with self.subTest(mic_too=mic_too):
                self.got.clear()
                self.pa.__init__()
                self.sys_on, self.sys_away = True, False
                with mock.patch.multiple(A, CHUNK_DURATION=0.7, OVERLAP=0.1, _best_cut_index=lambda a: None):
                    self.record()
                    time.sleep(0.5)
                    first = self.click()
                    for _ in range(2):
                        self.sys_away = True
                        if mic_too:
                            self.lose()
                        time.sleep(1.8)
                        self.sys_away = False
                        time.sleep(0.5)
                    second = self.click()
                    time.sleep(1)
                    self.post("/stop")
                for side in self.tracks():
                    a, b = self.clicks(side)
                    self.assertAlmostEqual(b - a, second - first, delta=0.3)

    def test_a_capture_whose_clock_is_slower_loses_nothing(self):
        """No two devices keep the same time. Far more of it here than in life."""
        sent = [0]

        def slower(watch):
            began = time.monotonic()
            while not watch.stop.wait(0.02):
                while sent[0] < (time.monotonic() - began) * 9:
                    sent[0] += 1
                    A._add_sys(watch, np.full(BLOCK, sent[0] / 1000, np.float32).tobytes())
        with mock.patch.multiple(A, _sys_capture_supervisor=slower, CHUNK_DURATION=1.5, OVERLAP=0.1,
                                 _best_cut_index=lambda a: None):
            self.record()
            time.sleep(12)
            self.post("/stop")
        got = np.bincount(np.round(self.tracks()[1] * 1000).astype(int), minlength=sent[0] + 1)
        self.assertGreater(sent[0], 90)
        # The last half second is not always worth a chunk (_flush_pending_audio).
        self.assertEqual([n for n in range(1, sent[0] - 6) if got[n] < BLOCK], [])

    def test_a_chunk_cut_right_after_the_capture_broke_off(self):
        """Only its next data tells whether it is away or its clock is slow."""
        def cut(sa, ma):
            A._recording = False
            return ma
        for away in (True, False):
            with self.subTest(away=away):
                watch = A.SysAudio(threading.Event())
                watch.connected = True
                A._mic_buf[:], A._sys_buf[:] = [np.zeros(2 * SR, np.float32)], [np.zeros(16 * BLOCK, np.float32)]
                with mock.patch.multiple(A, CHUNK_DURATION=2.0, OVERLAP=0.0, _mix_buffers=cut, _best_cut_index=lambda a: None,
                                         _recording=True, _sys_audio=watch, _sys_owed=0, _sys_short=0,
                                         _sys_last=time.monotonic() - 0.1):
                    A._cut_chunks(None, A.RecordingTrack())
                    self.assertEqual((sum(map(len, A._mic_buf)), sum(map(len, A._sys_buf))), (0, 0))
                    if away:
                        A._sys_last -= 1.4
                    # 1.4 s later, all that was missed; or simply the next 0.1 s
                    A._add_sys(watch, bytes((18 if away else 1) * BLOCK * 4))
                self.assertEqual(sum(map(len, A._sys_buf)), (14 if away else 1) * BLOCK)

    def test_stopped_while_the_next_device_is_slow_to_open(self):
        """It opens when the next recording has begun, which has its own."""
        real, opened = Stream.start, []

        def slow(stream):
            opened.append(stream)
            if len(opened) == 2:
                time.sleep(2.2)
            real(stream)
        with mock.patch.object(Stream, "start", slow), mock.patch.object(A, "STOP_WAIT", 1.5):
            self.record()
            time.sleep(0.5)
            self.lose()
            self.wait(lambda: len(opened) == 2, 5)
            old = A._mic_thread
            self.post("/stop")
            self.assertTrue(old.is_alive())
            self.start()
            old.join(5)
            time.sleep(0.3)
            self.assertEqual(self.pa.open, ["built-in"])
            self.assertFalse(opened[2].closed)
            beat = A._mic_beat
            time.sleep(1)
            self.assertAlmostEqual(A._mic_beat - beat, 10, delta=3)
            self.post("/stop")
        self.assertEqual(self.pa.open, [])

    def test_filled_up_while_a_chunk_is_being_cut(self):
        """Between the chunk worker's look at the buffers and its cut."""
        A._mic_buf.append(np.zeros(SR, np.float32))
        A._sys_buf.append(np.zeros(3 * SR, np.float32))
        A._mic_end = A._buf_cut + SR, time.monotonic() - 2
        A._recording = True

        def meanwhile(sa, ma):
            A._mic_away()
            A._recording = False
            return sa
        with mock.patch.multiple(A, CHUNK_DURATION=2.0, _mix_buffers=meanwhile, _best_cut_index=lambda a: None,
                                 _mic_gate_deadline=0.0):
            A._cut_chunks(None, A.RecordingTrack())
        self.assertAlmostEqual(sum(map(len, A._mic_buf)) / SR, sum(map(len, A._sys_buf)) / SR, delta=0.1)

    def test_a_pause_is_not_a_lost_device(self):
        self.record()
        time.sleep(0.9)         # less than half a second is not worth a chunk
        self.post("/pause")
        time.sleep(2)
        self.post("/pause")
        time.sleep(0.9)
        self.post("/stop")
        self.assertEqual((len(self.pa.streams), self.notices()), (1, []))
        self.assertAlmostEqual(max(o + len(m) / SR for o, m, _ in self.got), 1.8, delta=0.7)    # 3.8 with the pause

    def test_lost_in_a_pause(self):
        """Ready again when it goes on, and the pause isn't filled up."""
        self.record()
        time.sleep(0.5)
        self.post("/pause")
        self.lose()
        self.wait(lambda: self.pa.open == ["built-in"], 5)
        time.sleep(1)
        self.post("/pause")
        self.click()
        time.sleep(0.5)
        self.post("/stop")
        self.assertAlmostEqual(self.clicks(self.tracks()[0])[0], 0.7, delta=0.7)     # 3 with it

    def test_no_other_device(self):
        """Said once, tried again, taken back."""
        self.record()
        time.sleep(0.3)
        self.lose(then=None)
        self.wait(lambda: self.notices() == [True], 5)
        starts = self.pa.starts
        self.wait(lambda: self.pa.starts > starts + 1, 6)
        self.assertEqual(self.notices(), [True])
        self.pa.default = "usb"
        self.wait(lambda: self.notices() == [True, False], 6)
        self.assertEqual(self.pa.open, ["usb"])
        self.post("/stop")
        self.assertEqual(self.notices(), [True, False])

    def test_devices_that_do_not_answer_are_said_too(self):
        with mock.patch.object(A, "STOP_WAIT", 0.3):
            self.record()
            time.sleep(0.3)
            with A._device_lock:
                self.lose()
                self.wait(lambda: self.notices() == [True], 5)
            self.wait(lambda: self.notices() == [True, False], 6)
            self.assertEqual(self.pa.open, ["built-in"])
            self.post("/stop")

    def test_one_that_opens_but_stays_quiet_is_said_too(self):
        self.record()
        time.sleep(0.3)
        real = self.pa.stream

        def mute(**kw):
            s = real(**kw)
            s.mute = True
            return s
        with mock.patch.object(A.sd, "InputStream", mute):
            self.lose()
            self.wait(lambda: self.notices() == [True], 6)
            self.post("/stop")
        self.assertEqual(self.notices(), [True, False])     # nothing stays up afterwards
        self.assertEqual(self.pa.open, [])

    def test_device_connected_after_launch_is_used(self):
        self.pa.default = "built-in"        # PortAudio still lists the headset
        self.pa.gone = {"headset"}
        self.start()
        self.assertEqual(self.pa.open, ["built-in"])
        self.post("/stop")

    def test_preview_of_the_settings(self):
        """PortAudio is never restarted under it, whoever wants that."""
        self.assertTrue(A._start_mic_test()["ok"])
        self.assertTrue(A._start_mic_test()["already_running"])
        self.start()                            # the recording goes first
        self.assertEqual(self.pa.open, ["headset"])
        self.assertTrue(A._start_mic_test()["ok"])
        self.assertEqual(len(self.pa.open), 2)
        self.lose()
        self.wait(lambda: self.pa.open == ["built-in"], 5)
        self.post("/stop")
        self.assertEqual(self.pa.open, [])

    def test_stop_does_not_wait_for_a_device_that_hangs(self):
        self.pa.close_hangs = 3
        with mock.patch.object(A, "STOP_WAIT", 0.5):
            self.record()
            time.sleep(0.3)
            self.lose()
            self.wait(lambda: A._device_lock.locked(), 5)
            began = time.monotonic()
            self.post("/stop")
            self.assertLess(time.monotonic() - began, 1.5)
            self.assertFalse(self.http.post("/start", json={"language": "en", "backend": "local"}).json["ok"])
        A._mic_thread.join(10)
        self.assertEqual(self.pa.open, [])
        self.start()
        self.assertEqual(self.pa.open, ["built-in"])
        self.post("/stop")


if __name__ == "__main__":
    unittest.main()
