"""Tests for what the live path does with audio: speech detection, pause cuts,
chunking when one stream dies, timestamps, and the local decoder's parameters.

fixtures/jfk.wav is the public-domain sample from whisper.cpp (11 s, 16 kHz).
"""
import os
import subprocess
import sys
import threading
import time
import unittest
import wave
from datetime import datetime
from unittest import mock

import numpy as np

import _env  # noqa: F401  (before app: points it at a temporary data folder)
import app as A  # noqa: E402

SR = A.SAMPLE_RATE


def _load(name):
    with wave.open(os.path.join(os.path.dirname(__file__), "fixtures", name), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768


def at_level(audio, dbfs):
    return audio * (10 ** (dbfs / 20) / float(np.sqrt(np.mean(audio ** 2))))


def silence(seconds):
    return np.zeros(int(seconds * SR), np.float32)


def noise(seconds, dbfs):
    return at_level(np.random.default_rng(0).normal(size=int(seconds * SR)).astype(np.float32), dbfs)


SPEECH = _load("jfk.wav")
# The same speech with its pauses cut out: someone talking without a break.
_f = np.repeat(A._speech_frames(SPEECH), A.VAD_FRAME)[: len(SPEECH)]
NONSTOP = SPEECH[: len(_f)][_f]


class SpeechDetection(unittest.TestCase):
    def test_model_loads(self):
        self.assertIsNotNone(A._get_speech_detector())

    def test_speech_found_at_any_level(self):
        loud = A._speech_seconds(A._speech_frames(at_level(SPEECH, -20)))
        self.assertGreater(loud, 5)
        for dbfs in (-40, -50, -60):
            got = A._speech_seconds(A._speech_frames(at_level(SPEECH, dbfs)))
            self.assertGreater(got, 0.9 * loud, f"{dbfs} dBFS")

    def test_noise_and_silence_are_not_speech(self):
        hum = np.sin(2 * np.pi * 120 * np.arange(10 * SR) / SR).astype(np.float32)
        for a in (silence(10), noise(10, -20), noise(10, -50), at_level(hum, -25), silence(0.01)):
            self.assertLess(A._speech_seconds(A._speech_frames(a)), A.MIN_ACTIVE_SPEECH)

    def test_falls_back_to_loudness_without_the_model(self):
        with mock.patch.object(A, "_get_speech_detector", return_value=None):
            self.assertTrue(A._speech_frames(at_level(SPEECH, -20)).any())
            self.assertFalse(A._speech_frames(silence(2)).any())


    def test_failed_load_does_not_break_later_whisper_calls(self):
        # In a child process: the failure this guards against is a segfault.
        code = ("import gc, app as A\n"
                "try: A.SpeechDetector('/nonexistent.bin')\n"
                "except FileNotFoundError: pass\n"
                "bad = A.os.path.join(A._resource_dir(), 'requirements.txt')\n"
                "try: A.SpeechDetector(bad)\n"
                "except RuntimeError: pass\n"
                "gc.collect()\n"
                # Any whisper call that logs; a new SpeechDetector would hide it.
                "import _pywhispercpp as w\n"
                "import ctypes\n"
                "f = ctypes.CDLL(w.__file__).whisper_vad_init_from_file_with_params\n"
                "f.restype, f.argtypes = ctypes.c_void_p, [ctypes.c_char_p, A._VadContextParams]\n"
                "f(b'/nonexistent.bin', A._VadContextParams(1, False, 0))\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        self.assertEqual(r.returncode, 0, r.stderr[-500:])


def pause_at(*streams):
    """Feed the streams in 100 ms steps; the time of the first pause, or None."""
    det = A.PauseDetector()
    n = max(len(s) for s in streams)
    for i in range(int(3.5 * SR), n + 1, SR // 10):
        if det.check(*(s[:i] for s in streams)):
            return i / SR
    return None


class Pauses(unittest.TestCase):
    def test_cut_after_speech_ends(self):
        for dbfs in (-20, -38, -50):
            a = np.concatenate([at_level(NONSTOP, dbfs), silence(4)])
            at = pause_at(a, silence(0))
            self.assertIsNotNone(at)
            self.assertAlmostEqual(at, len(NONSTOP) / SR + A.PAUSE_DURATION, delta=0.5)

    def test_no_cut_inside_nonstop_speech_however_quiet(self):
        for dbfs in (-20, -37, -38, -50):
            self.assertIsNone(pause_at(at_level(NONSTOP, dbfs), silence(0)), f"{dbfs} dBFS")

    def test_no_cut_without_speech(self):
        self.assertIsNone(pause_at(noise(10, -30), silence(10)))

    def test_speech_on_either_stream_holds_the_cut(self):
        talk_then_stop = np.concatenate([NONSTOP[: 4 * SR], silence(4)])
        other_answers = np.concatenate([silence(4), at_level(NONSTOP[: 4 * SR], -45)])
        self.assertIsNone(pause_at(talk_then_stop, other_answers))


class ChunkWorker(unittest.TestCase):
    def _run(self, sys_left, seconds=30):
        """Mic speech with pauses while system audio is stuck at *sys_left* s."""
        got = []
        turn = np.concatenate([NONSTOP[: 4 * SR], silence(2)])
        mic = np.tile(turn, 10)[: seconds * SR]
        with mock.patch.object(A, "_queue_chunk", lambda m, r, d, t, info: got.append((len(m) / SR, r))), \
                mock.patch.object(A, "CHUNK_POLL", 0.001):
            A._sys_buf[:] = [silence(sys_left)] if sys_left else []
            A._mic_buf.clear()
            A._recording, A._paused = True, False
            t = threading.Thread(target=A._chunk_worker, args=("",))
            t.start()
            try:
                for i in range(0, len(mic), SR // 10):
                    with A._buf_lock:
                        A._mic_buf.append(mic[i: i + SR // 10])
                    time.sleep(0.01)
                time.sleep(0.1)
                live = list(got)
            finally:
                A._recording = False
                t.join(10)
        return live

    def test_mic_keeps_being_cut_when_system_audio_stalls(self):
        self.assertGreaterEqual(len(self._run(sys_left=0)), 4)
        self.assertGreaterEqual(len(self._run(sys_left=1)), 4)


    def test_lock_is_not_held_during_speech_detection(self):
        held = []
        real = A._speech_frames

        def spy(audio):
            held.append(A._buf_lock.locked())
            return real(audio)

        with mock.patch.object(A, "_speech_frames", spy):
            self._run(sys_left=0, seconds=8)
        self.assertTrue(held)
        self.assertFalse(any(held))

    def test_every_sample_is_sent_once_across_cap_cuts(self):
        # 60 s without a pause, appended while the worker is cutting.
        audio = np.resize(NONSTOP, 60 * SR)
        got = []
        with mock.patch.object(A, "_queue_chunk", lambda m, r, d, t, info: got.append((m, r))), \
                mock.patch.object(A, "_mix_buffers", lambda sa, ma: ma), \
                mock.patch.object(A, "CHUNK_POLL", 0.001):
            A._sys_buf.clear()
            A._mic_buf.clear()
            A._recording, A._paused = True, False
            t = threading.Thread(target=A._chunk_worker, args=("",))
            t.start()
            try:
                for i in range(0, len(audio), SR // 10):
                    with A._buf_lock:
                        A._mic_buf.append(audio[i: i + SR // 10])
                    time.sleep(0.003)
            finally:
                A._recording = False
                t.join(10)
        self.assertGreaterEqual(sum(r == "cap-clean" for _, r in got), 2)
        np.testing.assert_array_equal(np.concatenate([m for m, _ in got]), audio)

    def test_reconnect_while_a_chunk_is_being_mixed(self):
        """System audio stalled at 1 s comes back between the snapshot and the
        removal: both buffers must be left with the same amount."""
        real_mix = A._mix_buffers
        for name, mic in (("pause", np.concatenate([NONSTOP[: 4 * SR], silence(2)])),
                          ("cap", np.resize(NONSTOP, 26 * SR))):
            left = []

            def mix(sa, ma):
                with A._buf_lock:
                    A._mic_buf.append(silence(0.1))
                    A._align_sys_buf(SR // 10)
                    A._sys_buf.append(silence(0.1))
                return real_mix(sa, ma)

            def queued(*_):
                left.extend(sum(map(len, b)) for b in (A._sys_buf, A._mic_buf))
                A._recording = False

            with self.subTest(name), mock.patch.object(A, "_queue_chunk", queued), \
                    mock.patch.object(A, "_mix_buffers", mix), \
                    mock.patch.object(A, "_flush_pending_audio", lambda *_: None), \
                    mock.patch.object(A, "_sys_buf", [silence(1)]), \
                    mock.patch.object(A, "_mic_buf", [mic]), \
                    mock.patch.object(A, "_recording", True), \
                    mock.patch.object(A, "_paused", False):
                A._chunk_worker("")
                self.assertEqual(left[0], left[1])

    def test_late_system_audio_is_lined_up_with_the_mic(self):
        with mock.patch.object(A, "_sys_buf", []), \
                mock.patch.object(A, "_mic_buf", [silence(2)]):
            A._align_sys_buf(SR // 10)
            self.assertEqual(sum(map(len, A._sys_buf)), 2 * SR - SR // 10)
            A._align_sys_buf(SR // 10)  # already lined up
            self.assertEqual(len(A._sys_buf), 1)


class TranscribeChunk(unittest.TestCase):
    def setUp(self):
        self.lines, self.sent = [], []
        for p in (
            mock.patch.object(A, "_backend", "local"),
            mock.patch.object(A, "_language", "en"),
            mock.patch.object(A, "_transcribe_local",
                              lambda audio, prompt: self.sent.append(audio)
                              or A._whole("We ship on Friday.", len(audio) / SR)),
            mock.patch.object(A, "_append_line",
                              lambda text, ts=None, **_: self.lines.append((ts, text))),
            mock.patch.object(A, "_prompt_chain", []),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_quiet_speech_is_transcribed(self):
        A._transcribe(at_level(SPEECH, -50), "", "pause", time.time())
        self.assertEqual(len(self.lines), 1)

    def test_audio_without_speech_is_not(self):
        for a in (silence(5), noise(5, -25)):
            A._transcribe(a, "", "pause", time.time())
        self.assertEqual((self.sent, self.lines), ([], []))

    def test_line_is_stamped_when_speech_began(self):
        # Chunk started a minute ago (backlog), with 10 s of silence in front.
        started = datetime(2026, 1, 1, 9, 0, 0).timestamp()
        A._transcribe(np.concatenate([silence(10), NONSTOP]), "", "pause", started)
        self.assertIn(self.lines[0][0], ("09:00:09", "09:00:10"))


class LocalDecodeParameters(unittest.TestCase):
    """pywhispercpp keeps parameters between calls, and its language default is
    English, so every call has to set both explicitly."""

    def test_language_and_prompt_always_passed(self):
        calls = []

        class Model:
            def transcribe(self, audio, **kw):
                calls.append(kw)
                return []

        with mock.patch.object(A, "_pool_model", Model()):
            A._pool_transcribe(SPEECH, "en", "old prompt")
            A._pool_transcribe(SPEECH, "auto", "")
        self.assertEqual((calls[1]["language"], calls[1]["initial_prompt"]), ("auto", ""))

    @unittest.skipUnless(A.bundled_model_path(), "bundled model not downloaded")
    def test_nothing_carries_over_in_the_real_library(self):
        from pywhispercpp.model import Model
        model = Model(A.bundled_model_path(), params_sampling_strategy=1,
                      print_progress=False, print_realtime=False)
        with mock.patch.object(A, "_pool_model", model):
            A._pool_transcribe(SPEECH[:SR], "zh", "old prompt")
            text = A._pool_transcribe(SPEECH, "auto", "")
            params = model.get_params()
        self.assertIn(params["language"], ("", "auto"))  # both mean "detect"
        self.assertFalse(params["initial_prompt"])
        self.assertIn("country", " ".join(t for *_, t in text).lower())


if __name__ == "__main__":
    unittest.main()
