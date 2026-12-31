"""Uploaded files, transcribing a stored meeting again, and Groq's answers."""
import io
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from _app import A, SR, AppCase, meetings, noise, place, say, silence, write_wav
import meeting_audio as MA
import speakers

ME = "I think we should ship the simple version first and collect feedback."
THEM = "The export button is hidden when the window is small, so people cannot find it."


class Worker:
    """Local worker stand-in. *answer*: audio → Transcript."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def transcribe(self, audio, language, prompt):
        self.calls.append((len(audio) / SR, language, prompt))
        return self.answer(audio)


def transcript(*segs):
    segs = [speakers.Segment(*s) for s in segs]
    return A.Transcript(" ".join(s.text for s in segs), segs)


class Base(AppCase):
    def use(self, answer):
        self.worker = Worker(answer)
        p = mock.patch.object(A, "_ensure_local_worker", lambda path: self.worker)
        p.start()
        self.addCleanup(p.stop)

    def upload(self, audio, name="weekly call.wav", **form):
        path = write_wav(os.path.join(self.tmp, "in.wav"), audio)
        with open(path, "rb") as f:
            r = self.http.post("/upload", data={"file": (io.BytesIO(f.read()), name), "language": "en", **form})
        self.assertTrue(r.json["ok"], r.json)
        self.wait(lambda: self.sent("upload_done"))
        self._wait_idle()
        return r.json["meeting"]


class Upload(Base):
    def test_becomes_a_meeting_with_times_and_audio(self):
        a, b = say("me", ME), say("me", THEM)
        audio = place(16, (1, a), (9, b))
        self.use(lambda x: transcript((0, 9, ME), (9, 16, THEM)))
        mid = self.upload(audio)
        m = self.get(f"/meetings/{mid}")["meeting"]
        self.assertEqual((m["kind"], m["title"], m["filename"], m["in_person"], m["state"]),
                         ("upload", "weekly call", "weekly call.wav", None, "ready"))
        self.assertEqual([(l["text"], l["source"], l["tag"]) for l in m["lines"]],
                         [(ME, "", "weekly call.wav"), (THEM, "", "weekly call.wav")])
        self.assertAlmostEqual(m["lines"][0]["start"], 1, delta=0.2)
        self.assertAlmostEqual(m["lines"][0]["end"], 1 + len(a) / SR, delta=0.3)
        self.assertAlmostEqual(m["lines"][1]["start"], 9, delta=0.2)
        self.assertIn(m["lines"][1]["ts"], ("00:00:08", "00:00:09"))
        self.assertAlmostEqual(m["duration"], 16, delta=0.1)
        self.assertEqual((m["audio"]["file"], m["audio"]["channels"]), ("audio.m4a", 1))
        self.assertEqual(sorted(os.listdir(self.library.dir(mid))), ["audio.m4a", "meeting.json"])

    def test_audio_not_kept_when_off(self):
        A.save_audio_retention("off")
        self.use(lambda x: transcript((0, 5, ME)))
        audio = place(6, (0.5, say("me", ME)))
        with mock.patch.object(A.tempfile, "tempdir", self.tmp):    # other tests may be running
            mid = self.upload(audio)
        self.assertEqual(os.listdir(self.library.dir(mid)), ["meeting.json"])
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith("mt_")], [])

    def test_unreadable_file(self):
        r = self.http.post("/upload", data={"file": (io.BytesIO(b"not audio"), "x.mp3"), "language": "en"})
        self.wait(lambda: self.sent("upload_done"))
        self._wait_idle()
        m = self.get(f"/meetings/{r.json['meeting']}")["meeting"]
        self.assertEqual(([l["tag"] for l in m["lines"]], m["has_audio"], m["state"]), (["dropped"], False, "ready"))

    def test_small_file_goes_to_groq_directly_and_is_still_kept(self):
        with open(A.CONFIG_FILE, "w") as f:
            f.write('{"backend": "cloud"}')
        sent = []

        def groq(fileobj, fname, key, language, prompt):
            sent.append(fname)
            return transcript((1, 5, ME))

        with mock.patch.object(A, "load_api_key", return_value="k"), \
                mock.patch.object(A, "_groq_transcribe_file", groq):
            mid = self.upload(place(6, (1, say("me", ME))))
        self.assertEqual(sent, ["weekly call.wav"])
        self.assertEqual(self.on_disk(mid)["audio"]["file"], "audio.m4a")

    def test_name_with_a_path(self):
        self.use(lambda x: transcript((0, 5, ME)))
        mid = self.upload(place(6, (0.5, say("me", ME))), name="../../evil.wav")
        self.assertEqual(self.on_disk(mid)["title"], "evil")


class FileLines(Base):
    def lines(self, *segs, language="en", **kw):
        return [(l["start"], l["end"], l["text"]) for l in A._file_lines(transcript(*segs), 100, language, "", **kw)]

    def test_split_at_pauses_and_length(self):
        got = self.lines((0, 10, "a one."), (10, 20, "b two."), (20, 30, "c three."), (33, 35, "d four."))
        self.assertEqual(got, [(100, 120, "a one. b two."), (120, 130, "c three."), (133, 135, "d four.")])

    def test_repeated_segments_and_boilerplate(self):
        got = self.lines(*[(i, i + 1, "Same thing.") for i in range(9)], (9, 10, "Thanks for watching!"),
                         (10, 11, "Okay."), (11, 12, "Next."))
        self.assertEqual(" ".join(t for *_, t in got), "Same thing. Same thing. Okay. Next.")
        self.assertEqual(self.lines((0, 1, "Thank you."), language="zh"), [])


class Retranscribe(Base):
    def setUp(self):
        super().setUp()
        self.me, self.them = say("me", ME, -30), say("them", THEM, -22)
        self.t1 = 1 + len(self.me) / SR + 0.5
        self.mid = self.meeting()

    def meeting(self, **fields):
        mid = self.stored("teh old text", title="Plan", sys_speech=4.0, language="zh",
                          clock=[[0.0, 1767229200.0], [3.0, 1767232800.0]],
                          audio={"file": "audio.wav", "channels": 2, "seconds": 13, "state": "ready"}, **fields)
        write_wav(os.path.join(self.library.dir(mid), "audio.wav"),
                  np.stack([place(13, (1, self.me)), place(13, (self.t1, self.them))], 1))
        return mid

    def run_job(self, mid=None, **data):
        r = self.post(f"/meetings/{mid or self.mid}/retranscribe", backend="local", language="en", **data)
        self.assertTrue(r["ok"], r)
        self._wait_idle()
        return self.sent("retranscribe")[-1]

    def test_replaces_lines_and_keeps_the_old_ones(self):
        self.http.patch(f"/meetings/{self.mid}/lines/0", json={"text": "the old text"})
        self.use(lambda x: transcript((0, 13, ME + " " + THEM)))
        self.assertEqual(self.run_job()["state"], "done")
        m = self.on_disk(self.mid)
        self.assertEqual([(l["source"], l["text"]) for l in m["lines"]], [("mic", ME), ("sys", THEM)])
        self.assertAlmostEqual(m["lines"][0]["start"], 1, delta=0.2)
        self.assertAlmostEqual(m["lines"][1]["start"], self.t1, delta=0.3)
        self.assertEqual(m["lines"][0]["ts"], A._clock(1767229200.0 + m["lines"][0]["start"]))
        self.assertEqual(m["lines"][1]["ts"], A._clock(1767232800.0 + m["lines"][1]["start"] - 3))
        self.assertEqual((m["title"], m["language"], m["backend"]), ("Plan", "en", "local"))
        self.assertFalse(meetings.in_person(m))
        (v,) = self.library.versions(self.mid)
        self.assertEqual((v["lines"][0]["text"], v["language"]), ("the old text", "zh"))
        steps = [(e["state"], e["done"], e["total"]) for e in self.sent("retranscribe")]
        self.assertEqual(steps, [("running", 0, 0), ("running", 0, 1), ("running", 1, 1), ("done", 1, 1)])

    def test_nobody_is_named_where_the_other_side_was_missing(self):
        self.use(lambda x: transcript((0, 13, ME + " " + THEM)))
        for fields, want in ((dict(sys_gaps=[[0.5, 2.0]]), ["", "sys"]), (dict(sys_lost_at=self.t1 - 0.5), ["mic", ""])):
            mid = self.meeting(**fields)
            self.assertEqual(self.run_job(mid)["state"], "done")
            self.assertEqual([l["source"] for l in self.on_disk(mid)["lines"]], want)

    def test_failure_leaves_everything_as_it_was(self):
        before = self.on_disk(self.mid)

        def broken(_):
            raise RuntimeError("model died")

        def fails_late(_):
            if len(self.worker.calls) > 1:
                raise RuntimeError("model died")
            return transcript((0, 5, ME))

        for answer in (broken, fails_late, lambda x: transcript()):
            self.use(answer)
            with mock.patch.dict(A.RETRANSCRIBE_PIECE, local=6):
                last = self.run_job()
            self.assertEqual((last["state"], last["active"], bool(last["error"])), ("failed", False, True))
            self.assertEqual(self.on_disk(self.mid), before)
            self.assertEqual(self.library.versions(self.mid), [])

    def test_unreadable_audio(self):
        with open(os.path.join(self.library.dir(self.mid), "audio.wav"), "wb") as f:
            f.write(b"junk")
        before = self.on_disk(self.mid)
        self.assertEqual(self.run_job()["state"], "failed")
        self.assertEqual(self.on_disk(self.mid), before)

    def test_edit_during_the_job_is_kept(self):
        def answer(_):
            self.http.patch(f"/meetings/{self.mid}/lines/0", json={"text": "edited meanwhile"})
            return transcript((0, 4, "New text."))

        self.use(answer)
        self.run_job()
        self.assertEqual(self.on_disk(self.mid)["lines"][0]["text"], "New text.")
        self.assertEqual(self.library.versions(self.mid)[0]["lines"][0]["text"], "edited meanwhile")

    def test_cancel_and_busy(self):
        started, go = threading.Event(), threading.Event()

        def answer(_):
            started.set()
            go.wait(10)
            return transcript((0, 4, "New text."))

        self.use(answer)
        other = self.meeting()
        url = f"/meetings/{self.mid}/retranscribe"
        self.post(url, backend="local", language="en")
        started.wait(10)
        self.assertEqual(self.get("/meetings/" + self.mid)["meeting"]["state"], "retranscribing")
        for r in (self.http.post(url, json={"backend": "local"}), self.http.delete(f"/meetings/{self.mid}"),
                  self.http.delete(f"/meetings/{self.mid}/audio"),
                  self.http.post(f"/meetings/{other}/retranscribe", json={"backend": "local"})):
            self.assertEqual(r.status_code, 409)
        self.http.delete(url)
        go.set()
        self._wait_idle()
        self.assertEqual(self.sent("retranscribe")[-1]["state"], "cancelled")
        self.assertEqual(self.on_disk(self.mid)["lines"][0]["text"], "teh old text")

    def test_waits_for_a_live_recording(self):
        self.use(lambda x: transcript((0, 4, "New text.")))
        with mock.patch.object(A, "_recording", True):
            self.post(f"/meetings/{self.mid}/retranscribe", backend="local", language="en")
            self.wait(lambda: any(e["state"] == "waiting" for e in self.sent("retranscribe")))
            self.assertEqual(self.worker.calls, [])
        self._wait_idle()
        self.assertEqual(self.sent("retranscribe")[-1]["state"], "done")

    def test_recording_that_takes_the_worker_does_not_fail_the_job(self):
        def answer(_):
            if len(self.worker.calls) == 1:
                A._recording = True
                threading.Timer(0.6, lambda: setattr(A, "_recording", False)).start()
                raise RuntimeError("worker was closed")
            return transcript((0, 4, "New text."))

        self.use(answer)
        self.assertEqual(self.run_job()["state"], "done")

    def test_long_silence_is_not_sent_and_inventions_in_it_are_dropped(self):
        write_wav(os.path.join(self.library.dir(self.mid), "audio.wav"),
                  np.stack([place(70, (62, self.me)), silence(70)], 1))
        self.use(lambda x: transcript((0, 5, "Made up."), (len(x) / SR - 10, len(x) / SR, ME)))
        with mock.patch.dict(A.RETRANSCRIBE_PIECE, local=30):
            self.run_job()
        self.assertEqual(len(self.worker.calls), 1)
        m = self.on_disk(self.mid)
        self.assertEqual([l["text"] for l in m["lines"]], [ME])
        self.assertTrue(meetings.in_person(m))

    def test_page_shows_the_new_lines(self):
        m = self.library.open(self.mid)
        other = self.library.create()
        for x, text in ((other, "before"), (m, None), (other, "after")):
            if text:
                A._append_line(text, meeting=x)
        A._view[:] = [other, m]
        A._lines[:] = [other["lines"][0], *m["lines"], other["lines"][1]]
        self.use(lambda x: transcript((0, 4, "New text.")))
        self.run_job()
        self.assertEqual([l["text"] for l in A._lines], ["before", "New text.", "after"])

    def test_uploads_keep_their_tag_and_have_no_source(self):
        mid = self.stored("old", kind="upload", filename="call.mp3",
                          audio={"file": "audio.wav", "channels": 1, "seconds": 13, "state": "ready"})
        write_wav(os.path.join(self.library.dir(mid), "audio.wav"), place(13, (1, self.me)))
        self.use(lambda x: transcript((0, 4, "New text.")))
        self.run_job(mid)
        (l,) = self.on_disk(mid)["lines"]
        self.assertEqual((l["tag"], l["source"]), ("call.mp3", ""))
        self.assertIn(l["ts"], ("00:00:00", "00:00:01"))
        self.assertIsNone(meetings.in_person(self.on_disk(mid)))

    def test_bad_requests(self):
        url = f"/meetings/{self.mid}/retranscribe"
        self.post(url, status=400, backend="other")
        self.post(url, status=400, backend="local", language="xx")
        with mock.patch.object(A, "load_api_key", return_value=""):
            self.post(url, status=400, backend="cloud", language="en")


class StoredMix(unittest.TestCase):
    def test_does_not_touch_the_live_gains(self):
        speech = say("me", ME, -40)
        before = A._mix_gain_mic, A._mix_gain_sys
        out = A.StoredMixer().mix(speech, np.zeros_like(speech))
        self.assertEqual((A._mix_gain_mic, A._mix_gain_sys), before)
        self.assertEqual(len(out), len(speech))
        self.assertGreater(np.std(out), np.std(speech))


class Groq(AppCase):
    """Shapes of verbose_json. (Groq itself is never called.)"""

    def test_segments_with_leading_spaces(self):
        tr = A._groq_transcript(SimpleNamespace(text=" Hello there. How are you?", segments=[
            {"id": 0, "start": 0.0, "end": 1.5, "text": " Hello there."},
            {"id": 1, "start": 1.5, "end": 3.0, "text": " How are you?"}]))
        self.assertEqual([(s.start, s.end) for s in tr.segments], [(0, 1.5), (1.5, 3)])
        self.assertEqual(tr.joiner.join(s.text for s in tr.segments), tr.text)

    def test_chinese_segments(self):
        tr = A._groq_transcript(SimpleNamespace(text="大家早我們開始", segments=[
            SimpleNamespace(start=0, end=1, text="大家早"), SimpleNamespace(start=1, end=2, text="我們開始")]))
        self.assertEqual((len(tr.segments), tr.joiner), (2, ""))

    def test_anything_unexpected_keeps_the_text_whole(self):
        for segs in (None, [], [{"start": 0, "end": 1, "text": "Something else"}],
                     [{"text": "Hello."}], [{"start": "x", "end": 1, "text": "Hello."}]):
            tr = A._groq_transcript(SimpleNamespace(text="Hello.", segments=segs, duration=2.0))
            self.assertEqual([s.text for s in tr.segments], ["Hello."], segs)

    def test_request(self):
        """Live chunks ask for segments, and the answer reaches the library
        cut by speaker."""
        me, them = say("me", ME, -30), say("them", THEM, -22)
        t1 = 0.5 + len(me) / SR + 0.5
        mic, sys = place(11.5, (0.5, me)), place(11.5, (t1, them))
        client = mock.Mock()
        client.return_value.audio.transcriptions.create.return_value = SimpleNamespace(
            text=f" {ME} {THEM}", segments=[{"start": 0.0, "end": t1, "text": " " + ME},
                                            {"start": t1, "end": 11.5, "text": " " + THEM}])
        m = self.library.create()
        info = A.ChunkInfo(A.Session(m, A.RecordingTrack(), speakers.SourceLabeler(A._speech_frames)), 20.0, mic, sys)
        with mock.patch.object(A, "Groq", client), mock.patch.object(A, "_backend", "cloud"):
            A._transcribe(A._mix_buffers(sys, mic), "k", "pause", time.time(), info)
        kw = client.return_value.audio.transcriptions.create.call_args.kwargs
        self.assertEqual((kw["response_format"], kw["language"], kw["model"]),
                         ("verbose_json", "en", A.CLOUD_MODEL_LIVE))
        self.assertEqual([(l["source"], l["text"]) for l in m["lines"]], [("mic", ME), ("sys", THEM)])
        self.assertAlmostEqual(m["lines"][1]["start"], 20 + t1, delta=0.3)


if __name__ == "__main__":
    unittest.main()
