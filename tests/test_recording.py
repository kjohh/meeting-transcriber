"""A recording from the buffers to the library: timeline, audio file, crash
recovery, speaker labels. Whisper is replaced by a stand-in that returns the
sentences whose audio is really in the chunk, except in RealDecoder."""
import os
import signal
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

import numpy as np

from _app import (A, SR, AppCase, Recording, at_level, meetings, noise, place, read_wav, say, silence,
                  write_wav)
import meeting_audio as MA
import speakers

ME = "I think we should ship the simple version first and collect feedback."
THEM = "The export button is hidden when the window is small, so people cannot find it."


def one_line(audio, prompt=""):
    return A._whole("Some words.", len(audio) / SR)


def where(haystack, needle):
    """Seconds at which *needle* sits in *haystack*."""
    n = 1 << int(np.ceil(np.log2(len(haystack) + len(needle))))
    cc = np.fft.irfft(np.fft.rfft(haystack, n) * np.conj(np.fft.rfft(needle, n)), n)
    return int(np.argmax(cc[: len(haystack)])) / SR


class Timeline(AppCase):
    def setUp(self):
        super().setUp()
        self.me, self.them = say("me", ME, -30), say("them", THEM, -22)

    def check_lines_match_audio(self, rec, *spoken):
        """Every line starts and ends where its speech is in the kept file.
        spoken: (channel, speech, roughly when)."""
        audio = rec.audio()
        lines = [l for l in rec.meeting["lines"] if l["tag"] != "dropped"]
        self.assertEqual(len(lines), len(spoken))
        for l, (ch, speech, about) in zip(lines, spoken):
            a = max(0, int((about - 1) * SR))
            at = a / SR + where(audio[a: a + 2 * SR + len(speech), ch], speech)
            # _align_sys_buf leaves gaps under 0.2 s alone, so after a reconnect
            # system audio may sit that much early (in the file and the line).
            self.assertAlmostEqual(at, about, delta=0.25 if ch else 0.05)
            self.assertAlmostEqual(l["start"], at, delta=0.3)
            self.assertAlmostEqual(l["end"], at + len(speech) / SR, delta=0.4)
        return audio

    def test_streams_land_on_their_channels_in_step(self):
        with Recording(self, one_line) as rec:
            rec.feed(place(12, (1, self.me)), place(12, (7, self.them)))
        audio = rec.audio()
        self.assertAlmostEqual(len(audio) / SR, 12, delta=0.01)
        self.assertAlmostEqual(where(audio[:, 0], self.me), 1, delta=0.01)
        self.assertAlmostEqual(where(audio[:, 1], self.them), 7, delta=0.01)
        m = self.on_disk(rec.meeting["id"])
        self.assertEqual((m["audio"]["file"], m["audio"]["channels"], m["audio"]["state"]),
                         ("audio.m4a", 2, "ready"))
        self.assertAlmostEqual(m["duration"], 12, delta=0.05)
        self.assertEqual(sorted(os.listdir(self.library.dir(m["id"]))), ["audio.m4a", "meeting.json"])

    def test_paused_time_is_not_on_the_timeline(self):
        with Recording(self, one_line) as rec:
            rec.feed(place(8, (1, self.me)), silence(8))
            rec.pause()
            A._mic_cb(np.ones((1600, 1), np.float32), 1600, None, None)   # ignored
            time.sleep(1.2)
            rec.resume()
            rec.feed(silence(1), None)                        # system audio reconnects late
            rec.feed(place(10, (1, self.me)), place(10, (7, self.them[: 2 * SR])))
        audio = self.check_lines_match_audio(rec, (0, self.me, 1), (0, self.me, 10), (1, self.them[: 2 * SR], 16))
        self.assertAlmostEqual(len(audio) / SR, 19, delta=0.05)
        self.assertLess(np.abs(audio).max(), 0.9)
        # The clock skips the pause; positions on the timeline don't.
        (at0, t0), (at1, t1) = rec.meeting["clock"]
        self.assertEqual((at0, round(at1, 1)), (0.0, 8.0))
        self.assertGreater(t1, t0 + 1.2)
        self.assertEqual(A._clock_at(rec.meeting, 10.0), A._clock(t1 + 2.0))
        self.assertEqual(A._clock_at(rec.meeting, 3.0), A._clock(t0 + 3.0))

    def test_reconnect_padding(self):
        """System audio drops out for 4 s, across a cut, and comes back."""
        first, second = self.them[: 2 * SR], self.them[2 * SR: 4 * SR]
        with Recording(self, one_line) as rec:
            rec.feed(place(4, ), place(4, (1, first)))
            rec.feed(place(6, (1, self.me)), None)
            rec.feed(silence(6), place(6, (2, second)))
        self.check_lines_match_audio(rec, (1, first, 1), (0, self.me, 5), (1, second, 12))

    def test_timeline_starts_when_the_mic_gate_opens(self):
        with Recording(self, one_line) as rec:
            A._sys_ready.clear()
            with mock.patch.object(A, "_mic_gate_deadline", time.monotonic() + 100):
                rec.feed(at_level(noise(2, -20), -20), None)
            A._sys_ready.set()
            rec.feed(place(6, (1, self.me)), silence(6))
        self.check_lines_match_audio(rec, (0, self.me, 1))

    def test_no_drift_over_many_uneven_chunks(self):
        """The streams arrive up to 0.2 s apart; 12 cuts must not add that up."""
        turn = place(6, (0.5, self.me[: 3 * SR]))
        mic, sys = np.tile(turn, 12), silence(72)
        rng = np.random.default_rng(1)
        with Recording(self, one_line) as rec:
            rec.connected = True
            sent = 0
            for i in range(0, len(mic), 1600):
                A._mic_cb(mic[i: i + 1600].reshape(-1, 1), 1600, None, None)
                upto = max(sent, i + 1600 - int(rng.integers(0, 3)) * 1600)
                with A._buf_lock:
                    if upto > sent:
                        A._sys_buf.append(sys[sent: upto])
                sent = upto
                time.sleep(0.004)
        self.assertEqual(len(rec.meeting["lines"]), 12)
        self.assertAlmostEqual(rec.track_seconds, 72, delta=0.3)
        for i, l in enumerate(rec.meeting["lines"]):
            self.assertAlmostEqual(l["start"], 6 * i + 0.5, delta=0.3)

    def test_memory_stays_bounded_and_disk_keeps_up(self):
        with Recording(self, one_line) as rec:
            path = os.path.join(self.library.dir(rec.meeting["id"]), "audio.wav")
            talk = np.resize(np.concatenate([self.me, self.them]), 40 * SR)
            rec.feed(talk, silence(40))
            self.wait(lambda: os.path.getsize(path) >= 44 + 40 * SR * 4, 5)
            self.assertLess(sum(map(len, A._mic_buf)), 26 * SR)

    def test_no_disk_access_in_callbacks_or_under_the_buffer_lock(self):
        held = []
        real = MA.StereoWriter.write

        def write(self_, *a):
            held.append((A._buf_lock.locked(), A.threading.current_thread() is A.threading.main_thread()))
            time.sleep(0.002)
            return real(self_, *a)

        with mock.patch.object(MA.StereoWriter, "write", write), Recording(self, one_line) as rec:
            rec.feed(place(6, (1, self.me)), silence(6))
        self.assertTrue(held)
        # locked() may catch the feeding thread's own brief hold, so not all().
        self.assertLess(np.mean([a for a, _ in held]), 0.2)
        self.assertFalse(any(b for _, b in held))

    def test_full_disk_does_not_stop_the_transcript(self):
        with mock.patch.object(MA.StereoWriter, "write", side_effect=OSError("disk full")), \
                Recording(self, one_line) as rec:
            rec.feed(place(6, (1, self.me)), silence(6))
        self.assertEqual(len(rec.meeting["lines"]), 1)


class Sources(AppCase):
    def setUp(self):
        super().setUp()
        self.me, self.them = say("me", ME, -30), say("them", THEM, -22)

    def test_chunk_is_split_where_the_speaker_changes(self):
        mic = place(11, (0.5, self.me))
        at = 0.5 + len(self.me) / SR + 0.4
        sys = place(11, (at, self.them))

        def decode(audio, prompt):
            return A.Transcript(ME + " " + THEM, [speakers.Segment(0, len(audio) / SR, ME + " " + THEM)])

        with Recording(self, decode) as rec:
            rec.feed(mic, sys)
        self.assertEqual([(l["source"], l["text"]) for l in rec.meeting["lines"]], [("mic", ME), ("sys", THEM)])
        self.assertAlmostEqual(rec.meeting["lines"][1]["start"], at, delta=0.3)
        self.assertEqual(self.get(f"/meetings/{rec.meeting['id']}")["meeting"]["in_person"], False)
        # The next prompt continues from the whole chunk, as before.
        self.assertEqual(A._prompt_chain, [ME + " " + THEM])

    def test_in_person_flag(self):
        with Recording(self, one_line) as rec:
            rec.feed(place(6, (0.5, self.me)), silence(6))
            self.wait(lambda: rec.meeting["lines"])
            self.assertTrue(self.get(f"/meetings/{rec.meeting['id']}")["meeting"]["in_person"])
            rec.feed(silence(8), place(8, (0.5, self.them)))
            self.wait(lambda: len(rec.meeting["lines"]) == 2)
        self.assertEqual([l["source"] for l in rec.meeting["lines"]], ["mic", "sys"])
        self.assertFalse(self.on_disk(rec.meeting["id"])["sys_speech"] < 1)
        self.assertIn(("recording", False),     # the page was told during the meeting
                      [(m["state"], m["in_person"]) for m in self.sent("meeting")])

    def test_unknown_once_system_audio_is_given_up(self):
        with Recording(self, one_line) as rec:
            rec.feed(silence(7), place(7, (0.5, self.them)))
            self.wait(lambda: rec.meeting["lines"])
            A._note_system_audio(lost=True)
            rec.feed(place(6, (0.5, self.me)), None)
        self.assertEqual([l["source"] for l in rec.meeting["lines"]], ["sys", ""])
        self.assertAlmostEqual(rec.meeting["sys_lost_at"], 7, delta=0.3)

    def test_labelling_failure_does_not_lose_text(self):
        with mock.patch.object(speakers.SourceLabeler, "analyse", side_effect=ValueError("x")), \
                Recording(self, one_line) as rec:
            rec.feed(place(6, (0.5, self.me)), silence(6))
        self.assertEqual([(l["text"], l["source"]) for l in rec.meeting["lines"]], [("Some words.", "")])


class CleanUp(AppCase):
    """The old text clean-up, now with timed segments and several speakers."""

    def setUp(self):
        super().setUp()
        self.me, self.them = say("me", ME, -30), say("them", THEM, -22)
        self.t1 = 0.5 + len(self.me) / SR + 0.4
        self.mic = place(11, (0.5, self.me))
        self.sys = place(11, (self.t1, self.them))
        self.meeting = self.library.create()

    def run_chunk(self, *segs, language="en", reason="pause"):
        """segs: (start, end, text)"""
        A._lines.clear()
        segs = [speakers.Segment(*s) for s in segs]
        info = A.ChunkInfo(A.Session(self.meeting, A.RecordingTrack(), speakers.SourceLabeler(A._speech_frames)),
                           0.0, self.mic, self.sys)
        with mock.patch.object(A, "_language", language), mock.patch.object(
                A, "_transcribe_local",
                lambda *_: A.Transcript(" ".join(s.text for s in segs), segs)):
            before = len(self.meeting["lines"])
            A._transcribe(A._mix_buffers(self.sys, self.mic), "", reason, time.time(), info)
        return [l["text"] for l in self.meeting["lines"][before:]]

    def both(self, a, b):
        return (0.0, self.t1, a), (self.t1, 11.0, b)

    def test_filler_dropped_as_a_whole_but_not_as_an_answer(self):
        self.assertEqual(self.run_chunk(*self.both("Thank you.", "Thank you."), language="zh"), [])
        self.assertEqual(self.run_chunk(*self.both("我們星期五上線。", "OK."), language="zh"),
                         ["我們星期五上線。", "OK."])

    def test_hesitation_does_not_undo_the_split(self):
        # "..." and "對對對" used to pass for a decoder loop: the whole chunk
        # became one line with one speaker.
        for a, b in (("那我想一下...", "你先說好了。"), ("你有幾個例子啊?", "對對對, 有十個。")):
            got = self.run_chunk(*self.both(a, b), language="zh")
            self.assertEqual(len(got), 2)
            self.assertEqual([l["source"] for l in self.meeting["lines"][-2:]], ["mic", "sys"])

    def test_boilerplate_between_real_lines(self):
        self.assertEqual(self.run_chunk(*self.both("我們星期五上線。", "中文字幕志愿者 王小明"), language="zh"),
                         ["我們星期五上線。"])

    def test_loops(self):
        loop = "we need to check the report, " * 6
        self.assertEqual(self.run_chunk((0, 11, loop)), [])
        # A loop spread over segments has meaningless times: one line, trimmed.
        got = self.run_chunk(*[(i * 1.5, i * 1.5 + 1.5, "Okay.") for i in range(7)], (10.5, 11, "Next topic."))
        self.assertEqual(len(got), 1)
        self.assertLessEqual(got[0].count("Okay."), 2)
        self.assertEqual(A._prompt_chain, [])

    def test_markers_labels_corrections_and_cjk_drift(self):
        A.save_vocab("repport=>report\n")
        self.assertEqual(self.run_chunk(*self.both("[Music] John: the repport is ready.", "謝謝大家 Great.")),
                         ["the report is ready.", "Great."])

    def test_seam_echo_removed_from_the_first_line_only(self):
        with mock.patch.object(A, "_dedup_boundary", wraps=A._dedup_boundary) as dedup:
            self.run_chunk(*self.both("One.", "Two."), reason="cap")
        self.assertEqual([c.kwargs["from_cap"] for c in dedup.call_args_list], [True, False])

    def test_one_translation_request_per_chunk(self):
        asked = []

        def translate(text, key):
            asked.append(text)
            return "[1] 一\n[2] 二"

        with mock.patch.object(A, "_translate_enabled", True), mock.patch.object(A, "_maybe_translate", translate):
            self.assertEqual(A._translate_lines(["One.", "中文", "Two."], "k"), ["一", "", "二"])
            self.assertEqual(len(asked), 1)
            self.assertEqual(A._translate_lines(["One."], "k"), ["[1] 一\n[2] 二"])

    def test_translation_that_loses_the_numbering_is_asked_again_per_line(self):
        answers = iter(["一 二", "一", "二"])
        with mock.patch.object(A, "_translate_enabled", True), \
                mock.patch.object(A, "_maybe_translate", lambda *_: next(answers)):
            self.assertEqual(A._translate_lines(["One.", "Two."], "k"), ["一", "二"])

    def test_failed_translation_is_not_repeated(self):
        with mock.patch.object(A, "_translate_enabled", True), \
                mock.patch.object(A, "_maybe_translate", return_value=A.TRANSLATE_FAILED) as ask:
            self.assertEqual(A._translate_lines(["One.", "Two."], "k"), [A.TRANSLATE_FAILED] * 2)
        self.assertEqual(ask.call_count, 1)


class Crash(AppCase):
    def test_killed_while_recording(self):
        """The app dies mid-meeting (SIGKILL). At the next launch the meeting
        is there, closed, with its lines and its audio."""
        code = f"""
import sys, time
sys.path[:0] = {[os.path.dirname(os.path.abspath(__file__))]!r}
import _env, app as A, meetings, numpy as np
A.meeting_audio.SYNC_INTERVAL = 999     # the header never gets corrected while running
A._library = meetings.MeetingStore({self.library.root!r})
s = A._begin_session("en", "local")
A._recording = True
A.threading.Thread(target=A._chunk_worker, args=("", s), daemon=True).start()
tone = (0.1 * np.sin(np.arange(1600) / 5)).astype(np.float32)
for i in range(40):
    with A._buf_lock:
        A._mic_buf.append(tone); A._sys_buf.append(tone / 2)
    time.sleep(0.02)
A._append_line("said before the crash", meeting=s.meeting, start=1.0, end=2.0, source="mic")
until = time.monotonic() + 20
while s.track.seconds < 4 and time.monotonic() < until:     # a busy machine takes longer
    time.sleep(0.02)
print(s.meeting["id"], flush=True)
time.sleep(60)
"""
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        try:
            mid = p.stdout.readline().strip()
        finally:
            p.send_signal(signal.SIGKILL)
            p.wait()
            p.stdout.close()
        self.assertTrue(mid)
        self.assertIsNone(self.on_disk(mid)["ended"])
        self.assertEqual(MA.wav_seconds(os.path.join(self.library.dir(mid), "audio.wav")), 0)  # stale header

        A.open_library()
        (m,) = self.get("/meetings")["meetings"]
        self.assertEqual((m["id"], m["interrupted"], m["line_count"]), (mid, True, 1))
        self.assertIsNotNone(m["ended"])
        self._wait_idle()
        m = self.get(f"/meetings/{mid}")["meeting"]
        self.assertEqual((m["lines"][0]["text"], m["audio"]["file"], m["audio"]["state"]),
                         ("said before the crash", "audio.m4a", "ready"))
        self.assertAlmostEqual(m["duration"], 4.0, delta=0.15)
        self.assertAlmostEqual(m["audio"]["seconds"], 4.0, delta=0.15)
        self.assertEqual(self.http.get(f"/meetings/{mid}/audio").status_code, 200)

    def test_second_launch_changes_nothing(self):
        mid = self.stored("a")
        before = self.on_disk(mid)
        for _ in range(2):
            A.open_library()
            self._wait_idle()
        self.assertEqual(self.on_disk(mid), before)


class Files(AppCase):
    """Writer, conversion, retention, streaming."""

    def meeting_with_audio(self, seconds=3.0, name="audio.wav", **fields):
        mid = self.stored("a", audio={"file": name, "channels": 2, "seconds": seconds, "state": "ready"}, **fields)
        wav = os.path.join(self.library.dir(mid), "audio.wav")
        t = np.arange(int(seconds * SR)) / SR
        write_wav(wav, np.stack([0.2 * np.sin(2 * np.pi * 220 * t), 0.1 * np.sin(2 * np.pi * 330 * t)], 1))
        if name == "audio.m4a":
            self.assertTrue(MA.convert(self.library, mid))
        return mid

    def files(self, mid):
        return sorted(os.listdir(self.library.dir(mid)))

    def test_writer_places_streams_by_position(self):
        path = os.path.join(self.tmp, "x.wav")
        w = MA.StereoWriter(path)
        one = np.full(100, 0.5, np.float32)
        w.write(MA.MIC, 0, one)
        w.write(MA.SYS, 50, one)          # overlaps what the mic wrote
        w.write(MA.SYS, 300, one * 4)     # leaves a gap; too loud: clipped
        w.close()
        a = read_wav(path)
        self.assertEqual(len(a), 400)
        for ch, want in ((0, [(0, 100, 0.5)]), (1, [(50, 150, 0.5), (300, 400, 1.0)])):
            expect = np.zeros(400)
            for i, j, v in want:
                expect[i:j] = v
            np.testing.assert_allclose(a[:, ch], expect, atol=1e-3)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_failed_conversion_keeps_the_wav(self):
        mid = self.meeting_with_audio()
        for broken in (mock.patch.object(MA, "_run", side_effect=RuntimeError("no")),
                       mock.patch.object(MA, "wav_seconds", return_value=99.0)):   # wrong length
            with broken:
                self.assertFalse(MA.convert(self.library, mid))
            self.assertEqual(self.files(mid), ["audio.wav", "meeting.json"])
            self.assertEqual(self.on_disk(mid)["audio"]["file"], "audio.wav")
        self.assertEqual(self.http.get(f"/meetings/{mid}/audio").mimetype, "audio/wav")
        MA.finish_leftovers(self.library)                      # next launch tries again
        self.assertEqual(self.files(mid), ["audio.m4a", "meeting.json"])

    def test_conversion_keeps_length_and_sides(self):
        mid = self.meeting_with_audio(name="audio.m4a")
        out = os.path.join(self.tmp, "o.wav")
        self.assertEqual(MA.decode(self.library, mid, out), 2)
        a = read_wav(out)
        self.assertEqual(len(a), 3 * SR)
        self.assertAlmostEqual(np.sqrt(np.mean(a[:, 0] ** 2)) / np.sqrt(np.mean(a[:, 1] ** 2)), 2, delta=0.1)

    def test_audio_deleted_while_converting(self):
        mid = self.meeting_with_audio()
        real = MA.encode_m4a

        def encode(*a):
            real(*a)
            MA.remove(self.library, mid, "user")

        with mock.patch.object(MA, "encode_m4a", encode):
            self.assertFalse(MA.convert(self.library, mid))
        self.assertEqual(self.files(mid), ["meeting.json"])
        self.assertEqual(self.on_disk(mid)["audio"], {"file": None, "removed": "user"})

    def test_retention_setting(self):
        self.assertEqual(self.get("/audio_retention")["audio_retention"], "keep")
        for v in ("30d", "off", "keep"):
            self.assertEqual(self.post("/audio_retention", audio_retention=v)["audio_retention"], v)
        self.post("/audio_retention", status=400, audio_retention="1d")
        self.assertEqual(self.get("/audio_retention")["audio_retention"], "keep")

    def test_off_writes_no_audio_but_keeps_times(self):
        with Recording(self, one_line, keep_audio=False) as rec:
            rec.feed(place(6, (1, say("me", ME, -30))), silence(6))
        self.assertEqual(self.files(rec.meeting["id"]), ["meeting.json"])
        self.assertAlmostEqual(rec.meeting["lines"][0]["start"], 1, delta=0.3)
        self.assertAlmostEqual(self.on_disk(rec.meeting["id"])["duration"], 6, delta=0.1)
        self.assertEqual(self.http.get(f"/meetings/{rec.meeting['id']}/audio").status_code, 404)
        self.post(f"/meetings/{rec.meeting['id']}/retranscribe", status=404, backend="local", language="en")

    def test_30_day_purge_removes_audio_only(self):
        old = self.meeting_with_audio(when=datetime.now() - timedelta(days=31))
        new = self.meeting_with_audio(when=datetime.now() - timedelta(days=29))
        A.open_library()                                       # "keep": nothing expires
        self._wait_idle()
        self.assertIn("audio.m4a", self.files(old))
        self.post("/audio_retention", audio_retention="30d")
        A.open_library()
        self._wait_idle()
        self.assertEqual((self.files(old), self.files(new)), (["meeting.json"], ["audio.m4a", "meeting.json"]))
        m = self.get(f"/meetings/{old}")["meeting"]
        self.assertEqual((m["has_audio"], m["audio"]["removed"], m["lines"][0]["text"]), (False, "expired", "a"))
        self.assertEqual(os.listdir(self.trash), [])

    def test_delete_only_the_audio(self):
        mid = self.meeting_with_audio(name="audio.m4a")
        r = self.http.delete(f"/meetings/{mid}/audio")
        self.assertFalse(r.json["meeting"]["has_audio"])
        self.assertEqual((os.listdir(self.trash), self.files(mid)), (["audio.m4a"], ["meeting.json"]))
        self.assertEqual(len(self.on_disk(mid)["lines"]), 1)

    def test_range_requests(self):
        mid = self.meeting_with_audio(name="audio.m4a")
        url = f"/meetings/{mid}/audio"
        with open(os.path.join(self.library.dir(mid), "audio.m4a"), "rb") as f:
            whole = f.read()
        full = self.http.get(url)
        self.assertEqual((full.status_code, full.data, full.mimetype, full.headers["Accept-Ranges"]),
                         (200, whole, "audio/mp4", "bytes"))
        for ask, want in (("bytes=0-1", whole[:2]), ("bytes=100-199", whole[100:200]),
                          ("bytes=500-", whole[500:]), ("bytes=-64", whole[-64:])):
            r = self.http.get(url, headers={"Range": ask})
            self.assertEqual((r.status_code, r.data), (206, want), ask)
            self.assertEqual(int(r.headers["Content-Length"]), len(want))
        self.assertEqual(self.http.get(url, headers={"Range": "bytes=0-1"}).headers["Content-Range"],
                         f"bytes 0-1/{len(whole)}")
        self.assertEqual(self.http.get(url, headers={"Range": f"bytes={len(whole)}-"}).status_code, 416)

    def test_not_served_while_recording(self):
        with Recording(self, one_line) as rec:
            rec.feed(silence(1), silence(1))
            self.wait(lambda: os.path.getsize(os.path.join(self.library.dir(rec.meeting["id"]), "audio.wav")) > 44)
            self.assertEqual(self.http.get(f"/meetings/{rec.meeting['id']}/audio").status_code, 409)
            self.assertEqual(self.get("/meetings")["meetings"][0]["state"], "recording")

    def test_false_start_leaves_nothing(self):
        with Recording(self, one_line) as rec:
            rec.feed(silence(0.5), silence(0.5))
        self.assertEqual(self.get("/meetings")["meetings"], [])
        self.assertEqual(os.listdir(self.library.root), [])
        self.assertEqual(self.sent("meeting_deleted"), [{"id": rec.meeting["id"]}])


class Routes(AppCase):
    """/start … /stop with stand-ins for the devices only."""

    class Mic:
        def __init__(self, callback, **_):
            Routes.mic = staticmethod(callback)

        start = stop = close = lambda self: None

    def test_two_meetings_back_to_back_without_clearing(self):
        speech = say("me", ME, -30)
        with mock.patch.object(A.sd, "InputStream", self.Mic), \
                mock.patch.object(A, "BINARY", __file__), \
                mock.patch.object(A, "_system_audio_permission", return_value="denied"), \
                mock.patch.object(A, "_sys_capture_supervisor", lambda watch: None), \
                mock.patch.object(A, "_start_caffeinate"), mock.patch.object(A, "_stop_caffeinate"), \
                mock.patch.object(A, "_ensure_local_worker"), \
                mock.patch.object(A, "_transcribe_local", one_line), \
                mock.patch.object(A, "CHUNK_POLL", 0.001):
            ids = []
            for n in range(2):
                r = self.post("/start", language="en", backend="local")
                self.assertTrue(r["ok"], r)
                ids.append(r["meeting"])
                self.assertFalse(self.post("/start", language="en", backend="local")["ok"])
                audio = place(6, (1, speech))
                for i in range(0, len(audio), 1600):
                    self.mic(audio[i: i + 1600].reshape(-1, 1), 1600, None, None)
                    time.sleep(0.002)
                self.assertTrue(self.post("/stop")["ok"])
        self._wait_idle()
        got = self.get("/meetings")["meetings"]
        self.assertEqual({m["id"] for m in got}, set(ids))
        self.assertEqual([(m["line_count"], m["has_audio"], m["state"]) for m in got], [(1, True, "ready")] * 2)
        self.assertEqual(len(A._lines), 2)      # today's page keeps showing both


@unittest.skipUnless(A.bundled_model_path(), "bundled model not downloaded")
class RealDecoder(AppCase):
    def test_conversation_over_speakers(self):
        """Real buffers, chunker, whisper model and labels; the remote voice
        also comes back through the microphone."""
        from test_speakers import through_the_room
        turns = [("me", "Good morning everyone, shall we start with the status of the new report?"),
                 ("them", "Yes, the first draft is finished and I will send it this afternoon."),
                 ("me", ME), ("them", THEM)]
        t, me, them, spoken = 1.0, [], [], []
        for who, text in turns:
            a = say(who, text, -30 if who == "me" else -22)
            (me if who == "me" else them).append((t, a))
            spoken.append((t, "mic" if who == "me" else "sys", text))
            t += len(a) / SR + 0.6
        sys_ = place(t + 1, *them)
        mic = place(t + 1, *me) + through_the_room(sys_)
        worker = A.LocalWhisperWorker(A.bundled_model_path())
        worker.start()
        self.addCleanup(worker.close)
        with mock.patch.object(A, "_local_worker", worker), Recording(self) as rec:
            rec.feed(mic, sys_)
        got = [(l["source"], l["text"]) for l in rec.meeting["lines"]]
        for (at, source, text), key in zip(spoken, ("report", "draft", "feedback", "button")):
            lines = [l for l in rec.meeting["lines"] if key in l["text"].lower()]
            self.assertEqual([l["source"] for l in lines], [source], got)
            self.assertAlmostEqual(lines[0]["start"], at, delta=1.0)
        self.assertFalse(meetings.in_person(rec.meeting))


if __name__ == "__main__":
    unittest.main()
