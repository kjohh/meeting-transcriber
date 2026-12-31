"""Shared pieces for the tests that drive the app: an isolated library per test,
a stand-in for the audio devices, and synthetic voices."""
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock

import numpy as np

import _env
import app as A
import meetings



class _NoDevice:
    """A test that forgets its stand-in must not record from a real microphone."""

    def __init__(self, *_, **__):
        raise RuntimeError("no audio devices in tests")


A.sd.InputStream = _NoDevice
A.sd._terminate = A.sd._initialize = lambda: None
A.sd._initialized = 0

SR = A.SAMPLE_RATE
BLOCK = SR // 10


def silence(seconds):
    return np.zeros(int(seconds * SR), np.float32)


def at_level(audio, dbfs):
    return (audio * (10 ** (dbfs / 20) / float(np.sqrt(np.mean(audio ** 2))))).astype(np.float32)


def noise(seconds, dbfs, seed=0):
    return at_level(np.random.default_rng(seed).normal(size=int(seconds * SR)).astype(np.float32), dbfs)


_voices = os.path.join(tempfile.gettempdir(), "mt-test-voices")


def say(who, text, dbfs=-25):
    """Speech from macOS's own synthesizer, written to a file (makes no sound).
    who: "me" or "them", two different voices."""
    voice = {"me": "Samantha", "them": "Daniel"}[who]
    os.makedirs(_voices, exist_ok=True)
    path = os.path.join(_voices, hashlib.md5((voice + text).encode()).hexdigest() + ".wav")
    if not os.path.exists(path):
        r = subprocess.run(["say", "-v", voice, "-o", path, "--data-format=LEI16@16000", text],
                           capture_output=True)
        if r.returncode or not os.path.exists(path):
            raise unittest.SkipTest(f"voice {voice} not available")
    audio = read_wav(path)[:, 0]
    loud = np.flatnonzero(np.abs(audio) > 1e-3)
    return at_level(audio[loud[0]: loud[-1] + 1], dbfs)


def read_wav(path):
    with wave.open(path, "rb") as w:
        return (np.frombuffer(w.readframes(w.getnframes()), np.int16)
                .reshape(-1, w.getnchannels()).astype(np.float32) / 32768)


def write_wav(path, audio):
    audio = audio.reshape(len(audio), -1)
    with wave.open(path, "wb") as w:
        w.setnchannels(audio.shape[1])
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
    return path


def place(total, *parts):
    """place(10, (1.5, speech), …): the parts at their times in *total* s."""
    out = silence(total)
    for at, audio in parts:
        i = int(at * SR)
        out[i: i + len(audio)] += audio[: len(out) - i]
    return out


class AppCase(unittest.TestCase):
    """An app with an empty library and nothing running."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix=self._testMethodName[:40] + "-", dir=_env.RUN_DIR)
        self.trash = os.path.join(self.tmp, "trash")
        os.mkdir(self.trash)
        self.events = []
        self.library = meetings.MeetingStore(
            os.path.join(self.tmp, "meetings"),
            trash=lambda p: shutil.move(p, os.path.join(self.trash, os.path.basename(p))),
            on_unsaved=lambda on: A._unsaved_changed(on))
        for name, value in {
            "_library": self.library, "_notices": [], "_finishing": set(), "_lines": [], "_view": [], "_pending_draft": [],
            "_session": None, "_uploading": set(), "_recording": False, "_paused": False,
            "_mic_end": None, "_mic_gap": False, "_mic_thread": None, "_sys_capture_thread": None, "_sys_audio": None,
            "_mic_buf": [], "_sys_buf": [], "_prompt_chain": [], "_backend": "local", "_language": "en",
            "CONFIG_FILE": os.path.join(self.tmp, ".config.json"),
            "DRAFT_FILE": os.path.join(self.tmp, ".draft.json"),
            "VOCAB_FILE": os.path.join(self.tmp, ".vocab.local"),
            "_broadcast": lambda kind, data: self.events.append((kind, data)),
            "resolve_local_model": lambda lang: (A.BUNDLED_MODEL, A.bundled_model_path() or "x"),
        }.items():
            p = mock.patch.object(A, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self._wait_idle)
        self.addCleanup(self._stop_devices)
        self.http = A.app.test_client()

    def _stop_devices(self):
        """A test may end in the middle of a recording."""
        if A._session is not None:
            A._session.stop.set()
            for t in (A._mic_thread, A._sys_capture_thread):
                if t is not None:
                    t.join(10)

    def _wait_idle(self):
        for t in threading.enumerate():
            if t.name in ("convert-audio", "retranscribe", "tidy-audio", "upload", "calendar-name"):
                t.join(60)

    def get(self, path, status=200):
        r = self.http.get(path)
        self.assertEqual(r.status_code, status, r.data[:300])
        return r.json

    def post(self, path, status=200, **data):
        r = self.http.post(path, json=data)
        self.assertEqual(r.status_code, status, r.data[:300])
        return r.json

    def sent(self, kind):
        return [d for k, d in self.events if k == kind]

    def stored(self, *lines, **fields):
        """A finished meeting on disk that this process hasn't opened."""
        m = self.library.create(ended=meetings.now_iso(), **fields)
        with self.library.edit(m["id"]) as e:
            e["lines"] = [l if isinstance(l, dict) else meetings.make_line(ts="10:00:00", text=l)
                          for l in lines]
        self.library._live.clear()
        return m["id"]

    def on_disk(self, mid):
        return meetings.MeetingStore(self.library.root).get(mid)

    def wait(self, what, seconds=30):
        end = time.time() + seconds
        while time.time() < end:
            if what():
                return
            time.sleep(0.02)
        self.fail("timed out")


class Recording:
    """A recording session fed by hand, through the real buffers, faster than
    real time. Runs the real chunk worker and transcription consumer; *decode*
    stands in for Whisper: (audio, prompt) → Transcript."""

    def __init__(self, case, decode=None, keep_audio=True):
        self.case = case
        A.save_audio_retention("keep" if keep_audio else "off")
        self.patches = [mock.patch.object(A, "CHUNK_POLL", 0.001),
                        mock.patch.object(A, "_transcribe_queue", A.queue.Queue(maxsize=50)),
                        mock.patch.object(A, "_consumer_should_exit", threading.Event())]
        if decode:
            self.patches.append(mock.patch.object(A, "_transcribe_local", decode))
        self.connected = False

    def __enter__(self):
        for p in self.patches:
            p.start()
        A._recording, A._paused = True, False
        A._sys_ready.set()
        self.session = A._session = A._begin_session("en", "local")
        self.meeting = self.session.meeting
        self.threads = [threading.Thread(target=A._chunk_worker, args=("", self.session), daemon=True),
                        threading.Thread(target=A._transcribe_consumer, args=("",), daemon=True)]
        for t in self.threads:
            t.start()
        return self

    def feed(self, mic=None, sys=None):
        """Both streams, 100 ms at a time. None: that stream delivers nothing."""
        n = max(len(a) for a in (mic, sys) if a is not None)
        for i in range(0, n, BLOCK):
            if mic is not None:
                A._mic_cb(mic[i: i + BLOCK].reshape(-1, 1), BLOCK, None, None)
            if sys is None:
                self.connected = False
            else:
                with A._buf_lock:
                    if not self.connected:
                        A._align_sys_buf(len(sys[i: i + BLOCK]))
                    A._sys_buf.append(sys[i: i + BLOCK])
                self.connected = True
            time.sleep(0.004)

    def pause(self):
        A._paused = True
        self.connected = False
        time.sleep(0.1)      # the chunk worker notices and flushes

    def resume(self):
        A._paused = False
        time.sleep(0.05)

    def __exit__(self, *exc):
        try:
            time.sleep(0.05)
            A._recording = False
            self.threads[0].join(30)
            A._consumer_should_exit.set()
            self.threads[1].join(120)
            if exc[0] is None:
                A._end_session(self.session)
                self.case._wait_idle()
        finally:
            A._recording = False
            for p in self.patches:
                p.stop()

    @property
    def track_seconds(self):
        return self.session.track.seconds

    def audio(self):
        """What was kept, as (samples, [mic, sys])."""
        out = os.path.join(self.case.tmp, "decoded.wav")
        A.meeting_audio.decode(A._library, self.meeting["id"], out)
        return read_wav(out)
