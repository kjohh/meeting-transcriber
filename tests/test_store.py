"""Nothing gets lost: a full disk, a power cut, a second copy of the app, and
ending the app while it is still busy."""
import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import numpy as np

import _env
from _app import A, SR, AppCase, Recording, meetings, noise, place, silence, write_wav
from test_live import FakeDevices
import meeting_audio as MA

FULL = OSError(errno.ENOSPC, "No space left on device")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FullDisk(FakeDevices):
    def setUp(self):
        super().setUp()
        self.gate.set()
        p = mock.patch.object(A, "SAVE_RETRY", 0.05)
        p.start()
        self.addCleanup(p.stop)
        self.full = mock.patch.object(meetings, "write_json", side_effect=FULL)

    def notices(self, key):
        return [n["on"] for n in self.sent("notice") if n["key"] == key]

    def test_a_transcript_is_written_once_there_is_room(self):
        """The room comes back only after the meeting is over, and no line follows."""
        mid = self.start()
        self.full.start()
        self.talk()
        self.post("/stop")
        self.assertEqual((self.notices("not_saved"), A._notices), ([True], ["not_saved"]))
        self.assertEqual(self.on_disk(mid)["lines"], [])
        time.sleep(0.2)                             # goes on trying
        self.assertEqual(self.notices("not_saved"), [True])
        self.full.stop()
        self.wait(lambda: self.notices("not_saved") == [True, False], 5)
        m = self.on_disk(mid)
        self.assertEqual([l["text"] for l in m["lines"]], ["chunk 1"])
        self.assertIsNotNone(m["ended"])
        self.assertEqual(A._notices, [])

    def test_the_last_attempt_is_when_the_app_ends(self):
        m = self.library.create()
        with mock.patch.object(A, "SAVE_RETRY", 60), self.full:
            A._append_line("said", meeting=m)
        self.assertEqual(A._unfinished(), "unsaved")
        self.assertFalse(self.library.retry())
        self.assertEqual((A._unfinished(), self.on_disk(m["id"])["lines"][0]["text"]), ("", "said"))

    def test_an_edit_of_a_running_meeting_is_kept_for_later(self):
        m = self.library.create()
        A._append_line("sad", meeting=m)
        with self.full:
            r = self.http.patch(f"/meetings/{m['id']}/lines/0", json={"text": "said", "was": {"text": "sad"}})
            self.assertEqual(r.status_code, 200)
        self.wait(lambda: self.on_disk(m["id"])["lines"][0]["text"] == "said", 5)

    def test_an_edit_of_any_other_is_refused(self):
        mid = self.stored("sad")
        with self.full:
            r = self.http.patch(f"/meetings/{mid}/lines/0", json={"text": "said"})
            self.assertEqual((r.status_code, r.json["ok"]), (507, False))
            self.assertEqual(self.http.patch(f"/meetings/{mid}", json={"title": "x"}).status_code, 507)
        self.assertEqual(self.get(f"/meetings/{mid}")["meeting"]["lines"][0]["text"], "sad")

    def test_a_deleted_meeting_is_not_waited_for(self):
        m = self.library.create()
        m["ended"] = meetings.now_iso()
        with mock.patch.object(A, "SAVE_RETRY", 60), self.full:
            A._append_line("said", meeting=m)
        self.library.delete(m["id"])
        self.assertEqual((self.library.unsaved(), A._notices), (False, []))

    def test_half_a_file_does_not_stay(self):
        path = os.path.join(self.tmp, "x.json")
        meetings.write_json(path, {"a": 1})
        with mock.patch.object(meetings.json, "dump", side_effect=FULL), self.assertRaises(OSError):
            meetings.write_json(path, {"a": 2})
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith("x")], ["x.json"])
        with open(path) as f:
            self.assertEqual(json.load(f), {"a": 1})

    def test_a_recording_that_can_not_be_written_is_told_until_the_next(self):
        with mock.patch.object(MA.StereoWriter, "write", side_effect=FULL):
            self.start()
            self.talk()
            self.wait(lambda: A._notices == ["audio_lost"])
            self.post("/stop")
        self._wait_idle()
        self.assertEqual(A._notices, ["audio_lost"])
        self.start()
        self.assertEqual(A._notices, [])
        self.post("/stop")

    def test_the_converted_recording_replaces_the_other_only_when_that_is_on_disk(self):
        m = self.library.create(ended=meetings.now_iso())
        folder = self.library.dir(m["id"])
        write_wav(os.path.join(folder, MA.WAV), np.stack([noise(1, -30)] * 2, 1))
        m["audio"] = {"file": MA.WAV, "channels": 2, "state": "converting"}
        self.library.save(m)
        with mock.patch.object(A, "SAVE_RETRY", 60), self.full:
            MA.convert(self.library, m["id"])
        self.assertIn(self.on_disk(m["id"])["audio"]["file"], os.listdir(folder))


class PowerCut(AppCase):
    def damage(self, mid, content=""):
        path = os.path.join(self.library.dir(mid), "meeting.json")
        if content is None:
            os.unlink(path)
        else:
            with open(path, "w") as f:
                f.write(content)
        return path

    def with_audio(self, *lines, name=MA.WAV, channels=2, **fields):
        mid = self.stored(*lines, when=datetime(2026, 3, 2, 10, 0, 5), audio={
            "file": MA.WAV, "channels": channels, "seconds": 3, "state": "ready"}, **fields)
        write_wav(os.path.join(self.library.dir(mid), MA.WAV),
                  np.stack([noise(3, -30)] + [silence(3)] * (channels - 1), 1))
        if name == MA.M4A:
            self.assertTrue(MA.convert(self.library, mid))
        return mid

    def again(self, mid):
        """Transcribe it again; Whisper hears "back"."""
        def heard(wav, backend, key, language, on_lines, *_, **__):
            on_lines([meetings.make_line(text="back", start=1.0, end=2.0)])
        with mock.patch.object(A, "transcribe_file", heard):
            self.post(f"/meetings/{mid}/retranscribe", backend="local", language="en")
            self._wait_idle()
        return self.sent("retranscribe")[-1]["state"]

    def test_the_file_is_on_disk_before_it_takes_the_name(self):
        done = []
        real = os.replace
        with mock.patch.object(meetings, "_to_disk", lambda fd: done.append(os.fstat(fd).st_size)), \
                mock.patch.object(meetings.os, "replace", lambda a, b: (done.append("named"), real(a, b))):
            meetings.write_json(os.path.join(self.tmp, "x.json"), {"a": 1})
        self.assertEqual(done, [8, "named"])
        with open(os.path.join(self.tmp, "x.json")) as f:       # the real one, and where it isn't offered
            meetings._to_disk(f.fileno())
            with mock.patch.object(meetings.fcntl, "fcntl", side_effect=OSError(errno.ENOTSUP, "x")), \
                    mock.patch.object(meetings.os, "fsync") as fsync:
                meetings._to_disk(f.fileno())
            fsync.assert_called_once()

    def test_listed_as_damaged_and_left_alone(self):
        good = self.stored("fine")
        A.save_calendar("on")
        A.save_audio_retention("30d")
        for content in ("", "{", '{"lines": 3}', '{"sys_speech": "x"}', None):
            with self.subTest(content):
                mid = self.with_audio("gone")
                path = self.damage(mid, content)
                m = next(m for m in self.get("/meetings")["meetings"] if m["id"] == mid)
                self.assertEqual((m["damaged"], m["has_audio"], m["state"], m["started"], m["title"]),
                                 (True, True, "ready", "2026-03-02T10:00:05", "會議 2026-03-02 10:00"))
                self.assertEqual(self.get(f"/meetings/{mid}")["meeting"]["lines"], [])
                with self.http.get(f"/meetings/{mid}/audio") as r:
                    self.assertEqual(r.status_code, 200)
                A.open_library()                                    # nothing that runs by itself writes it over
                self._wait_idle()
                self.assertEqual(self.http.patch(f"/meetings/{mid}", json={"title": "x"}).status_code, 409)
                if content is None:
                    self.assertFalse(os.path.exists(path))
                else:
                    with open(path) as f:
                        self.assertEqual(f.read(), content)
                self.assertIn(MA.WAV, os.listdir(self.library.dir(mid)))
        self.assertNotIn("damaged", next(m for m in self.get("/meetings")["meetings"] if m["id"] == good))

    def test_transcribed_again_from_its_recording(self):
        for name, channels, kind in ((MA.WAV, 2, "recording"), (MA.M4A, 2, "recording"), (MA.M4A, 1, "upload")):
            with self.subTest(name=name, channels=channels):
                mid = self.with_audio("gone", name=name, channels=channels)
                self.damage(mid, "{broken")
                self.assertEqual(self.again(mid), "done")
                m = self.on_disk(mid)
                self.assertEqual((m["lines"][0]["text"], m["audio"]["file"], m["audio"]["channels"], m["kind"]),
                                 ("back", name, channels, kind))
                self.assertEqual((m["started"], m["ended"]), ("2026-03-02T10:00:05", "2026-03-02T10:00:08"))
                self.assertNotIn("damaged", m)
                folder = self.library.dir(mid)
                with open(os.path.join(folder, "meeting.damaged.json")) as f:
                    self.assertEqual(f.read(), "{broken")
                self.damage(mid, "again")               # a second time: neither is lost
                self.assertEqual(self.again(mid), "done")
                kept = sorted(n for n in os.listdir(folder) if n.startswith("meeting.damaged"))
                self.assertEqual(kept, ["meeting.damaged-2.json", "meeting.damaged.json"])

    def test_nothing_changes_when_that_fails(self):
        mid = self.with_audio("gone")
        path = self.damage(mid, "{broken")
        with mock.patch.object(A, "transcribe_file", side_effect=RuntimeError("no")):
            self.post(f"/meetings/{mid}/retranscribe", backend="local", language="en")
            self._wait_idle()
        with open(path) as f:
            self.assertEqual(f.read(), "{broken")
        self.assertEqual(sorted(os.listdir(self.library.dir(mid))), [MA.WAV, "meeting.json"])

    def test_an_earlier_version_can_be_brought_back(self):
        mid = self.with_audio("first")
        self.library.replace_lines(mid, [meetings.make_line(text="second")])
        self.damage(mid)
        (v,) = self.get(f"/meetings/{mid}/versions")["versions"]
        m = self.post(f"/meetings/{mid}/versions/{v['id']}/restore")["meeting"]
        self.assertEqual((m["lines"][0]["text"], m["has_audio"]), ("first", True))
        self.assertIsNotNone(self.on_disk(mid)["ended"])

    def test_an_empty_folder_is_not_a_meeting(self):
        os.makedirs(os.path.join(self.library.root, "20260102-000000-aaaaaa"))
        self.assertEqual(self.get("/meetings")["meetings"], [])
        self.get("/meetings/20260102-000000-aaaaaa", 404)


class SecondCopy(AppCase):
    """The data folder of the test run as a whole; its lock is only used here."""

    CHILD = """
import subprocess, sys, time
sys.path[:0] = [%r]
import app as A
print(A.claim_data_folder(0), flush=True)
subprocess.Popen(["sleep", "3"])        # a helper of its own may live on a little
time.sleep(60)
""" % ROOT

    def copy(self):
        p = subprocess.Popen([sys.executable, "-c", self.CHILD], stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p, p.stdout.readline().strip()

    def test_one_at_a_time_and_free_again_after_a_crash(self):
        first, got = self.copy()
        self.assertEqual(got, "True")
        with open(os.path.join(os.environ["MT_DATA_DIR"], ".lock")) as f:
            self.assertEqual(int(f.read()), first.pid)
        self.assertIs(A.claim_data_folder(0), False)
        first.send_signal(signal.SIGKILL)
        first.wait()
        third, got = self.copy()
        self.assertEqual(got, "True")

    def test_waits_for_a_copy_that_is_quitting(self):
        first, _ = self.copy()
        threading.Timer(0.3, first.kill).start()
        self.assertIs(A.claim_data_folder(5), True)
        A._data_lock.close()

    def test_the_second_ends_before_it_touches_anything(self):
        """app.py as it is launched. If it got past the lock, the first thing
        it would meet is a stand-in for pywebview that ends it: no window."""
        first, _ = self.copy()
        stub = os.path.join(self.tmp, "stub")
        os.mkdir(stub)
        with open(os.path.join(stub, "webview.py"), "w") as f:
            f.write("raise SystemExit(33)\n")
        env = {**os.environ, "PYTHONPATH": stub, "PYTHONDONTWRITEBYTECODE": "1"}
        run = lambda: subprocess.run([sys.executable, os.path.join(ROOT, "app.py")], env=env, capture_output=True, timeout=60)
        self.assertEqual(run().returncode, 0)
        first.kill()
        first.wait()
        self.assertEqual(run().returncode, 33)

    def test_the_running_copy_comes_to_the_front(self):
        import AppKit
        with open(os.path.join(os.environ["MT_DATA_DIR"], ".lock"), "w") as f:
            f.write("4321")
        other = mock.Mock()
        other.bundleURL().path.return_value = "/Applications/X.app"
        apps = mock.Mock()
        apps.runningApplicationWithProcessIdentifier_.return_value = other
        with mock.patch.object(AppKit, "NSRunningApplication", apps), \
                mock.patch.object(A, "_is_frozen_bundle", return_value=True), \
                mock.patch.object(A.subprocess, "run") as run:
            A.bring_up_other_copy()
        apps.runningApplicationWithProcessIdentifier_.assert_called_once_with(4321)
        other.unhide.assert_called_once()
        other.activateWithOptions_.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["open", "/Applications/X.app"])

    def test_without_the_lock_nothing_is_recovered_or_tidied(self):
        m = self.library.create()
        self.library._live.clear()
        A.open_library(False)
        self._wait_idle()
        self.assertIsNone(self.on_disk(m["id"])["ended"])
        A.open_library(True)
        self.assertIsNotNone(self.on_disk(m["id"])["ended"])

    def test_a_volume_without_locks(self):
        with mock.patch.object(A.fcntl, "flock", side_effect=OSError(errno.ENOTSUP, "x")):
            self.assertIsNone(A.claim_data_folder(0))


class Quitting(FakeDevices):
    """What the question says, and that there is one."""

    def asked(self):
        """pywebview's own steps when the window closes, up to the question."""
        from webview.platforms.cocoa import BrowserView
        said = []
        window = mock.Mock(localization=A.WindowWords(A.UI_LOCALIZATION), confirm_close=False)
        window.events.closing.set = lambda: A._set_quit_guard(bool(A._unfinished()))     # as _before_quit
        with mock.patch.object(A, "_main_window", window), mock.patch.object(
                BrowserView, "display_confirmation_dialog", lambda ok, cancel, text: said.append((cancel, text))):
            BrowserView.should_close(window)
        return said[0] if said else None

    def test_until_the_last_chunk_is_through(self):
        self.assertIsNone(self.asked())
        self.start()
        self.talk()
        cancel, text = self.asked()
        self.assertEqual((cancel, text), ("繼續錄音", A.UI_LOCALIZATION["global.quitConfirmation"]))
        nothing, over = [], threading.Event()

        def watch():
            while not over.is_set():
                if not A._unfinished():
                    nothing.append(1)
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        stop = self.stop_in_background()
        self.wait(lambda: A._finishing and not A._recording)
        over.set()
        watcher.join()
        self.assertEqual(nothing, [])
        self.assertIn("最後幾句", self.asked()[1])
        self.gate.set()
        stop.join(10)
        self._wait_idle()
        self.assertIsNone(self.asked())

    def test_a_file_and_a_second_transcription(self):
        with mock.patch.object(A, "_uploading", {"x"}):
            self.assertIn("匯入的檔案", self.asked()[1])
        with mock.patch.dict(A._retranscribe, active=True):
            self.assertIn("重新轉錄", self.asked()[1])
            self.post("/look", lang="en")
            cancel, text = self.asked()
            self.assertIn("transcribed again", text)
            self.assertEqual(cancel, "Keep going")

    def test_words_for_everything_in_both_languages(self):
        self.assertEqual(A.QUIT_WORDS["zh"].keys(), A.QUIT_WORDS["en"].keys())
        self.assertEqual(A.WindowWords(A.UI_LOCALIZATION)["global.cancel"], A.UI_LOCALIZATION["global.cancel"])


class Deleting(AppCase):
    def test_a_meeting_deleted_while_its_audio_is_converted_stays_away(self):
        m = self.library.create(ended=meetings.now_iso())
        write_wav(os.path.join(self.library.dir(m["id"]), MA.WAV), np.stack([noise(1, -30)] * 2, 1))
        m["audio"] = {"file": MA.WAV, "channels": 2, "state": "converting"}
        self.library.save(m)
        real, started = MA.encode_m4a, threading.Event()

        def encode(*a):
            real(*a)
            started.set()
            time.sleep(0.3)

        with mock.patch.object(MA, "encode_m4a", encode):
            A._convert_audio(m)
            started.wait(10)
            self.assertEqual(self.http.delete(f"/meetings/{m['id']}").status_code, 200)
            self._wait_idle()
        self.assertEqual(self.sent("meeting"), [])
        self.assertEqual(self.sent("meeting_deleted"), [{"id": m["id"]}])


if __name__ == "__main__":
    unittest.main()
