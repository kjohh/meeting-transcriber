"""Around a recording: stopping while the transcription is behind, what the
wave shows, and the settings of the look."""
import json
import os
import pathlib
import re
import threading
import time
import unittest
import wave
from datetime import datetime
from unittest import mock

import numpy as np

from _app import A, SR, AppCase, noise, silence


class FakeDevices(AppCase):
    """/start and /stop as the page calls them; the test plays the microphone.
    *decode* stands in for Whisper."""

    def setUp(self):
        super().setUp()
        self.gate = threading.Event()   # transcription waits for this
        self.heard = []

        def decode(audio, prompt):
            self.gate.wait(20)
            self.heard.append(len(audio))
            return A._whole(f"chunk {len(self.heard)}", len(audio) / SR)

        speech = lambda audio: np.ones(max(1, len(audio) // 512), bool)
        self.real_local = A._transcribe_local
        for name, value in {
            "_transcribe_local": decode, "_speech_frames": speech,
            "_ensure_local_worker": lambda path: None, "_system_audio_permission": lambda: "denied",
            "_sys_capture_supervisor": lambda watch: None, "_start_caffeinate": lambda: None,
            "_stop_caffeinate": lambda: None, "BINARY": __file__, "_session_key": "",
            "CHUNK_POLL": 0.005, "_transcribe_queue": A.queue.Queue(maxsize=8),
            "_consumer_should_exit": threading.Event(), "_transcribe_consumer_thread": None,
            "_chunk_worker_thread": None, "_mic_stream": None, "_finishing": set(),
        }.items():
            p = mock.patch.object(A, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(A.sd, "InputStream", mock.MagicMock())
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self._end_consumer)
        self.addCleanup(self.gate.set)

    def _end_consumer(self):
        """Or it goes on with the chunks of the next test."""
        A._consumer_should_exit.set()
        if A._transcribe_consumer_thread is not None:
            A._transcribe_consumer_thread.join(10)

    def start(self):
        r = self.post("/start", language="en", backend="local")
        self.assertTrue(r["ok"], r)
        return r["meeting"]

    def talk(self, seconds=2):
        for _ in range(int(seconds * 10)):
            A._mic_cb(noise(0.1, -25).reshape(-1, 1), SR // 10, None, None)
        time.sleep(0.05)

    def stop_in_background(self):
        t = threading.Thread(target=lambda: self.post("/stop"), daemon=True)
        t.start()
        return t

    def state(self, mid):
        return next(m["state"] for m in self.get("/meetings")["meetings"] if m["id"] == mid)


class Stopping(FakeDevices):
    def test_meeting_is_finishing_until_all_is_transcribed(self):
        mid = self.start()
        self.talk()
        stop = self.stop_in_background()
        self.wait(lambda: self.state(mid) == "finishing")
        self.wait(lambda: {"recording": False, "paused": False} in self.sent("state"))
        self.assertIsNone(self.library.get(mid)["ended"])
        self.gate.set()
        stop.join(10)
        self.assertEqual(self.state(mid), "ready")
        self.assertEqual([l["text"] for l in self.on_disk(mid)["lines"]], ["chunk 1"])

    def test_next_recording_starts_while_the_last_is_behind(self):
        """Nothing of the first is lost, nothing of it lands in the second, and
        the lines stay in order (one consumer)."""
        first = self.start()
        self.talk(3)
        stop1 = self.stop_in_background()
        self.wait(lambda: self.state(first) == "finishing")
        second = self.start()
        self.assertEqual((self.state(first), self.state(second)), ("finishing", "recording"))
        self.talk(2)
        stop2 = self.stop_in_background()
        self.wait(lambda: self.state(second) == "finishing")
        self.gate.set()
        stop1.join(10)
        stop2.join(10)
        self.assertFalse(stop1.is_alive() or stop2.is_alive())
        self.assertEqual([[l["text"] for l in self.on_disk(m)["lines"]] for m in (first, second)],
                         [["chunk 1"], ["chunk 2"]])
        self.assertEqual([self.state(m) for m in (first, second)], ["ready", "ready"])

    def test_other_settings_wait_for_the_last_chunks(self):
        """They were spoken in the old language, for the old model."""
        first = self.start()
        self.talk()
        stop = self.stop_in_background()
        self.wait(lambda: self.state(first) == "finishing")
        t = threading.Thread(target=lambda: self.post("/start", language="zh", backend="local"), daemon=True)
        t.start()
        time.sleep(0.3)
        self.assertEqual((A._recording, A._language), (False, "en"))
        self.gate.set()
        t.join(10)
        stop.join(10)
        self.assertEqual((A._recording, A._language), (True, "zh"))
        self.assertEqual([l["text"] for l in self.on_disk(first)["lines"]], ["chunk 1"])
        self.post("/stop")

    def test_a_better_model_waits_for_the_last_chunks(self):
        """Same language, but its model has been downloaded meanwhile: loading
        that ends the one the last chunks are being transcribed with."""
        first = self.start()
        self.talk()
        stop = self.stop_in_background()
        self.wait(lambda: self.state(first) == "finishing")
        loaded = mock.Mock()
        with mock.patch.object(A, "resolve_local_model", lambda lang: ("breeze-q8", "better")), \
                mock.patch.object(A, "_ensure_local_worker", loaded):
            t = threading.Thread(target=self.start, daemon=True)
            t.start()
            time.sleep(0.3)
            self.assertEqual((A._recording, loaded.called), (False, False))
            self.gate.set()
            t.join(10)
            stop.join(10)
        loaded.assert_called_once_with("better")
        self.assertEqual([l["text"] for l in self.on_disk(first)["lines"]], ["chunk 1"])
        self.post("/stop")

    def test_a_language_chosen_after_the_end_is_for_the_next(self):
        used = []

        class Worker:
            def transcribe(_, audio, language, prompt):
                self.gate.wait(20)
                used.append((language, A._BILINGUAL_PROMPT in prompt))
                return A._whole("OK then.", len(audio) / SR)

        with mock.patch.object(A, "_transcribe_local", self.real_local), mock.patch.object(A, "_local_worker", Worker()):
            self.start()
            self.talk()
            stop = self.stop_in_background()
            self.wait(lambda: not A._recording)         # not yet cut into a chunk
            self.post("/language", language="zh")
            self.gate.set()
            stop.join(10)
        self.assertEqual(used, [("en", False)])
        self.assertEqual((A._language, A.load_language()), ("zh", "zh"))

    def test_a_chunk_of_the_cloud_keeps_its_language(self):
        """There it can be changed during the recording, with chunks waiting."""
        used, transcript = [], A._whole("Fine.", 2.0)
        with mock.patch.object(A, "_transcribe_cloud", lambda *a: used.append(A._spoken) or transcript), \
                mock.patch.object(A, "_transcribe_local", side_effect=AssertionError):
            m = self.library.create()
            session = A.Session(m, A.RecordingTrack(), A.speakers.SourceLabeler(A._speech_frames))
            some = noise(2, -25)
            for language in ("zh", "en"):
                A._transcribe(some, "k", "pause", time.time(), A.ChunkInfo(session, 0.0, some, some, language, "cloud"))
        self.assertEqual(used, ["zh", "en"])

    def test_a_file_waits_for_the_last_chunks_too(self):
        """It may need another model, and loading that ends the worker."""
        first = self.start()
        self.talk()
        loaded, waited = [], threading.Event()

        class Worker:
            transcribe = lambda *_: A._whole("from the file", 1.0)

        with mock.patch.object(A, "_ensure_local_worker", lambda path: loaded.append(path) or Worker()):
            job = threading.Thread(target=A._transcribe_when_free, daemon=True,
                                   args=(silence(1), "zh", "", lambda: False, waited.set))
            job.start()
            waited.wait(5)
            slow = A._stop_caffeinate
            with mock.patch.object(A, "_stop_caffeinate", lambda: (time.sleep(0.7), slow())):   # inside /stop
                stop = self.stop_in_background()
                self.wait(lambda: self.state(first) == "finishing")
            time.sleep(0.7)
            self.assertEqual(loaded, [])
            self.gate.set()
            stop.join(10)
            job.join(10)
        self.assertEqual(len(loaded), 1)

    def test_a_model_loading_for_a_file_holds_up_nobody(self):
        """Neither the pause nor the end of a recording that doesn't need it. One
        that does waits, and gets its own."""
        self.gate.set()
        loaded, loading, go = [], threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def load(path):
            loaded.append(path)
            if path == "zh":
                loading.set()
                go.wait(20)
            return mock.Mock(transcribe=lambda *_: A._whole("from the file", 1.0))
        with mock.patch.object(A, "_ensure_local_worker", load), mock.patch.object(A, "load_api_key", lambda: "k"), \
                mock.patch.object(A, "resolve_local_model", lambda lang: (lang, lang)):
            self.assertTrue(self.post("/start", language="en", backend="cloud")["ok"])
            job = threading.Thread(target=A._transcribe_when_free, daemon=True,
                                   args=(silence(1), "zh", "", lambda: False, lambda: None))
            job.start()
            self.assertTrue(loading.wait(5))
            began = time.monotonic()
            self.post("/pause")
            self.post("/pause")
            self.post("/stop")
            self.assertLess(time.monotonic() - began, 2)
            t = threading.Thread(target=self.start, daemon=True)
            t.start()
            time.sleep(0.3)
            self.assertEqual((loaded, A._recording), (["zh"], False))
            go.set()
            t.join(10)
            job.join(10)
            self.assertEqual((loaded, A._recording), (["zh", "en"], True))
            self.post("/stop")

    def test_thrown_away_while_the_last_chunks_wait(self):
        """The one under way can't be called back, the others are not begun, and
        nothing of the meeting is written again."""
        mid = self.start()
        self.talk()
        A.app.test_client().post("/pause")          # each a chunk of its own
        self.wait(lambda: A._session.pending == 1)
        A.app.test_client().post("/pause")
        self.talk()
        self.assertEqual(self.http.delete(f"/meetings/{mid}").status_code, 409)     # still recording
        stop = self.stop_in_background()
        self.wait(lambda: {"recording": False, "paused": False} in self.sent("state"))
        self.assertEqual((self.state(mid), A._unfinished()), ("finishing", "finishing"))
        self.assertEqual(self.http.delete(f"/meetings/{mid}").status_code, 200)
        self.assertEqual((A._unfinished(), self.get("/meetings")["meetings"]), ("", []))
        self.gate.set()
        stop.join(10)
        self._wait_idle()
        self.assertEqual((len(self.heard), A._finishing), (1, set()))
        self.assertEqual((self.sent("transcript"), self.sent("meeting_deleted")), ([], [{"id": mid}]))
        self.assertEqual((os.listdir(self.library.root), os.listdir(self.trash)), ([], [mid]))
        with open(os.path.join(self.trash, mid, "meeting.json")) as f:
            self.assertEqual(json.load(f)["lines"], [])
        with wave.open(os.path.join(self.trash, mid, "audio.wav")) as w:            # and can be put back
            self.assertAlmostEqual(w.getnframes() / SR, 4, delta=0.5)
        second = self.start()                       # the next one is not affected
        self.talk()
        self.post("/stop")
        self.assertEqual([l["text"] for l in self.on_disk(second)["lines"]], ["chunk 2"])

    def test_consumer_that_has_left_is_replaced(self):
        self.gate.set()
        for n in (1, 2):
            mid = self.start()
            self.talk()
            self.post("/stop")
            self.assertEqual([l["text"] for l in self.on_disk(mid)["lines"]], [f"chunk {n}"])
            time.sleep(0.8 * (n == 1))

    def test_stop_without_a_word(self):
        mid = self.start()
        self.post("/stop")
        self.assertNotIn(mid, [m["id"] for m in self.get("/meetings")["meetings"]])
        self.assertEqual(A._finishing, set())


class Wave(AppCase):
    def tone(self, hz, dbfs=-20):
        t = np.arange(SR // 10) / SR
        return (np.sqrt(2) * 10 ** (dbfs / 20) * np.sin(2 * np.pi * hz * t)).astype(np.float32)

    def test_each_band_answers_to_its_pitch(self):
        for band, hz in enumerate((200, 900, 3000)):
            b = A._bands(self.tone(hz))
            self.assertEqual(int(np.argmax(b)), band)
            self.assertGreater(b[band], 0.8)

    def test_quiet_room_is_flat_and_nothing_exceeds_one(self):
        self.assertEqual(max(A._bands(silence(0.1))), 0)
        self.assertLess(max(A._bands(noise(0.1, -65))), 0.05)
        self.assertLessEqual(max(A._bands(np.ones(SR // 10, np.float32))), 1)

    def test_event_says_who_is_louder(self):
        A._recording = True
        A._sys_ready.set()
        for mic, sys_, who in ((-20, -45, "mic"), (-45, -20, "sys")):
            A._sys_bands = A._bands(self.tone(300, sys_))
            A._mic_cb(self.tone(300, mic).reshape(-1, 1), SR // 10, None, None)
            self.assertEqual(self.sent("level")[-1]["who"], who)
        # system audio that stops arriving doesn't leave the wave hanging
        A._mic_cb(silence(0.1).reshape(-1, 1), SR // 10, None, None)
        self.assertEqual(self.sent("level")[-1]["bands"], [0, 0, 0])


class Look(AppCase):
    def test_saved_and_announced(self):
        self.assertEqual(A.load_look(), {"palette": "mist", "lang": "zh"})
        self.post("/look", palette="mono")
        self.post("/look", lang="en")
        self.assertEqual(A.load_look(), {"palette": "mono", "lang": "en"})
        self.assertEqual(self.sent("look")[-1], {"palette": "mono", "lang": "en"})

    def test_the_strip_comes_back_as_it_was_left(self):
        self.assertEqual(A.load_strip(), {"mode": "notch", "rows": 1, "captions": False, "talk": False})
        self.post("/strip", captions=True)
        self.post("/strip", rows=4)
        self.post("/strip", mode="time")
        left = {"mode": "time", "rows": 4, "captions": True, "talk": False}
        self.assertEqual(A.load_strip(), left)
        self.assertEqual(self.sent("strip")[-1], left)
        for bad in ({"mode": "wall"}, {"rows": 0}, {"rows": 6}, {"rows": True}, {"captions": 1}, {"size": 3}, {}):
            self.post("/strip", 400, **bad)
        A._save_setting("strip", {"mode": "wall", "rows": 2})      # from another version
        self.assertEqual(A.load_strip(), {"mode": "notch", "rows": 2, "captions": False, "talk": False})

    def test_unknown_values_change_nothing(self):
        self.post("/look", 400, palette="neon")
        self.post("/look", 400, lang="fr")
        self.assertEqual(A.load_look(), {"palette": "mist", "lang": "zh"})

    def test_settings_changed_at_once_all_survive(self):
        jobs = [threading.Thread(target=f, args=(v,)) for f, v in (
            (A.save_backend, "cloud"), (A.save_translate, True), (A.save_audio_retention, "30d"),
            (A.save_export_format, "md"), (A.save_zh_model, "large-v3-turbo-q8_0")) for _ in range(6)]
        for j in jobs:
            j.start()
        for j in jobs:
            j.join()
        self.assertEqual((A.load_backend(), A.load_translate(), A.load_audio_retention(), A.load_export_format()),
                         ("cloud", True, "30d", "md"))

    def test_language_of_the_last_meeting_is_remembered(self):
        self.assertEqual(A.load_language(), "zh")
        self.post("/language", language="en")
        self.assertEqual(A.load_language(), "en")


class Export(AppCase):
    def meeting(self, sys_speech):
        line = lambda **kw: A.meetings.make_line(ts="10:00:00", **kw)
        return self.stored(line(text="Hello", tr="你好", source="sys"), line(text="Hi", source="mic"),
                           title="Plan", duration=600, sys_speech=sys_speech)

    def text(self, mid, query=""):
        return self.http.get(f"/meetings/{mid}/export?format=txt{query}").get_data(as_text=True)

    def test_names_the_speakers_of_a_call_only(self):
        self.assertEqual(self.text(self.meeting(30.0)), "[10:00:00] 對方: Hello\n    ↳ 你好\n[10:00:00] 我: Hi")
        self.assertNotIn("對方", self.text(self.meeting(0.0)))      # everyone in one room

    def test_translation_and_details_are_optional(self):
        mid = self.meeting(30.0)
        self.assertNotIn("你好", self.text(mid, "&translation=0"))
        A.save_vocab("# note\nBerlin\njonas=>Jonas\n")
        out = self.text(mid, "&details=1")
        self.assertTrue(out.startswith("會議：Plan\n時間："), out)
        self.assertIn("長度：10 分鐘\n詞彙：", out)
        self.assertIn("Berlin", out)
        self.assertNotIn("# note", out)
        self.assertIn("Hello", out)

    def test_markdown_with_details_keeps_its_header_once(self):
        out = self.http.get(f"/meetings/{self.meeting(30.0)}/export?format=md&details=1").get_data(as_text=True)
        self.assertEqual((out.count("# Plan"), out.count("會議時間"), out.count("長度")), (1, 1, 1))

    def test_markdown_in_english_is_in_english(self):
        self.post("/look", lang="en")
        mid = self.stored(A.meetings.make_line(ts="10:00:00", text="Hello"), duration=600,
                          when=datetime(2026, 3, 2, 10, 0))
        out = self.http.get(f"/meetings/{mid}/export?format=md&details=1&brief=1")
        text = out.get_data(as_text=True)
        self.assertEqual(re.findall(r"[\u4e00-\u9fff：（）]", text), [])
        self.assertTrue(text.startswith("# Meeting 2026-03-02 10:00\n"), text)
        self.assertIn("- Meeting time: 2026-03-02 10:00\n- Exported: ", text)
        self.assertIn("- Lines: 1\n", text)
        self.assertIn("Meeting 2026-03-02 10-00.md", out.headers["Content-Disposition"])

    def test_a_name_without_letters_still_gives_a_file_name(self):
        for title in ("...", "/", " - "):
            m = {**self.library.create(when=datetime(2026, 3, 2, 10, 0)), "title": title}
            self.assertEqual(A._export_name(m, "md"), "會議 2026-03-02 10-00.md")
        self.assertEqual(A._export_name({**m, "title": "A/B: plan."}, "txt"), "A-B- plan.txt")

    def test_search_finds_translations(self):
        mid = self.meeting(30.0)
        (hit,) = self.get("/meetings/search?q=你好")["results"]
        self.assertEqual((hit["meeting"]["id"], hit["lines"], hit["snippet"]), (mid, [0], "你好"))


class Corrections(AppCase):
    def test_latin_words_are_replaced_whole(self):
        A.save_vocab("side=>site\nC++=>Cpp\n訂未=>訂位\nopen a i=>OpenAI\n")
        self.assertEqual(A.apply_vocab_corrections("Side by side, inside 的side頁 and C++, 訂未頁 by open a I."),
                         "site by site, inside 的site頁 and Cpp, 訂位頁 by OpenAI.")


class Words(unittest.TestCase):
    """The interface says the same things in both languages."""

    def test_menus_go_back_and_forth(self):
        for zh in ("隱藏 Meeting Transcriber", "設定…", "錄音", "匯入錄音檔…", "Window"):
            en = A.menu_title(zh, "en")
            self.assertEqual((A.menu_title(en, "zh"), A.menu_title(en, "en")), (zh, en))
        self.assertEqual(A.UI_LOCALIZATION.keys(), A.UI_LOCALIZATION_EN.keys())

    def test_page_text_exists_in_both(self):
        static = pathlib.Path(A.__file__).parent / "static"
        read = lambda name: (static / name).read_text(encoding="utf-8")
        with_quotes = r"'(?:[^'\\\\]|\\\\.)*'|`[^`]*`"
        zh, en = re.search(r"\nzh: \{(.*?)\n\},\nen: \{(.*?)\n\}\};", read("text.js"), re.S).groups()
        keys = []
        for block in (zh, en):
            flat = re.sub(with_quotes, "''", block)
            while re.search(r"[\[({][^\[\](){}]*[\])}]", flat):
                flat = re.sub(r"[\[({][^\[\](){}]*[\])}]", "", flat)
            keys.append(set(re.findall(r"(\w+):", flat)))
        self.assertEqual(keys[0] ^ keys[1], set())
        self.assertGreater(len(keys[0]), 150)
        used = set(re.findall(r"tx\('(\w+)'[,)]", read("app.js") + read("strip.html")))
        used |= set(re.findall(r'data-(?:i|al|ph)="(\w+)"', read("index.html")))
        self.assertEqual(used - keys[0], set())


if __name__ == "__main__":
    unittest.main()
