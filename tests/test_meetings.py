"""The meeting library: storage, HTTP API, the old page's draft, migration."""
import json
import os
import stat
import threading
import unittest
from datetime import datetime
from unittest import mock

from _app import A, AppCase, meetings


def line(text, **kw):
    return meetings.make_line(ts="10:00:00", text=text, **kw)


class Library(AppCase):
    def test_list_is_light_and_newest_first(self):
        old = self.stored("a", when=datetime(2026, 1, 1, 9), title="Old")
        new = self.stored("b", "c", when=datetime(2026, 3, 1, 9), title="New")
        got = self.get("/meetings")["meetings"]
        self.assertEqual([m["id"] for m in got], [new, old])
        self.assertNotIn("lines", got[0])
        self.assertEqual((got[0]["line_count"], got[0]["state"], got[0]["has_audio"]), (2, "ready", False))

    def test_get_one_and_unknown_or_unsafe_ids(self):
        mid = self.stored("hello")
        self.assertEqual(self.get(f"/meetings/{mid}")["meeting"]["lines"][0]["text"], "hello")
        for bad in ("20260101-000000-aaaaaa", "x", "..", "..%2f..%2f.config.json"):
            self.assertEqual(self.http.get(f"/meetings/{bad}").status_code, 404, bad)
        with self.assertRaises(meetings.MeetingNotFound):
            self.library.dir("../../etc")

    def test_file_is_private_and_complete(self):
        mid = self.stored("hello", language="zh", backend="cloud")
        path = os.path.join(self.library.root, mid, "meeting.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as f:
            data = json.load(f)
        self.assertEqual((data["schema"], data["language"], data["backend"]), (1, "zh", "cloud"))
        self.assertEqual(set(data), set(meetings._DEFAULTS))

    def test_default_titles(self):
        rec = self.library.create(when=datetime(2026, 1, 2, 9, 5))
        up = self.library.create(kind="upload", filename="weekly sync.m4a")
        self.assertEqual((rec["title"], up["title"]), ("會議 2026-01-02 09:05", "weekly sync"))

    def test_rename_and_back_to_default(self):
        mid = self.stored("a", when=datetime(2026, 1, 2, 9, 5))
        r = self.http.patch(f"/meetings/{mid}", json={"title": "  Planning "})
        self.assertEqual(r.json["meeting"]["title"], "Planning")
        self.assertEqual(self.on_disk(mid)["title"], "Planning")
        self.http.patch(f"/meetings/{mid}", json={"title": " "})
        self.assertEqual(self.on_disk(mid)["title"], "會議 2026-01-02 09:05")

    def test_corrupt_meetings_do_not_break_list_or_search(self):
        good = self.stored("find me")
        for i, content in enumerate(("{", "[]", '{"lines": 3}', "", '{"lines": [1, null]}')):
            d = os.path.join(self.library.root, f"20260101-00000{i}-aaaaaa")
            os.mkdir(d)
            with open(os.path.join(d, "meeting.json"), "w") as f:
                f.write(content)
        os.mkdir(os.path.join(self.library.root, "20260102-000000-aaaaaa"))  # no file at all
        os.mkdir(os.path.join(self.library.root, "something else"))
        self.assertIn(good, [m["id"] for m in self.get("/meetings")["meetings"]])
        self.assertEqual([r["meeting"]["id"] for r in self.get("/meetings/search?q=find")["results"]], [good])
        self.library.recover(lambda _: None)

    def test_search_titles_and_lines(self):
        a = self.stored("The budget", "nothing", "our BUDGET again", title="Weekly")
        b = self.stored("nothing here", title="Budget review")
        self.stored("unrelated", title="Other")
        got = {r["meeting"]["id"]: (r["title_match"], r["lines"])
               for r in self.get("/meetings/search?q=budget")["results"]}
        self.assertEqual(got, {a: (False, [0, 2]), b: (True, [])})
        zh = self.stored("下週再討論預算")
        self.assertEqual([r["meeting"]["id"] for r in self.get("/meetings/search?q=預算")["results"]], [zh])
        self.assertEqual(self.get("/meetings/search?q=%20")["results"], [])

    def test_edit_a_line_of_a_stored_meeting(self):
        mid = self.stored("teh plan", "second")
        r = self.http.patch(f"/meetings/{mid}/lines/0", json={"text": "the plan", "tr": "計畫", "ts": "x"})
        self.assertEqual((r.json["line"]["text"], r.json["line"]["ts"]), ("the plan", "10:00:00"))
        self.assertEqual([l["text"] for l in self.on_disk(mid)["lines"]], ["the plan", "second"])
        self.assertEqual(self.http.patch(f"/meetings/{mid}/lines/2", json={"text": "x"}).status_code, 404)

    def test_a_line_that_reads_differently_by_now_is_not_changed(self):
        mid = self.stored(line("one", tr="一", start=0.0), line("two", start=2.55))
        url = f"/meetings/{mid}/lines/1"
        was = {"text": "two", "tr": "", "start": 2.55}
        for index, seen in ((1, {**was, "text": "zwei"}), (1, {**was, "tr": "二"}), (1, {**was, "start": 2.0}),
                            (0, was), (2, was)):
            r = self.http.patch(f"/meetings/{mid}/lines/{index}", json={"text": "TWO", "was": seen})
            self.assertEqual((r.status_code, r.json["ok"]), (409, False), seen)
        self.assertEqual([l["text"] for l in self.on_disk(mid)["lines"]], ["one", "two"])
        for bad in ("two", {}, {"ts": "x"}, []):
            self.assertEqual(self.http.patch(url, json={"text": "TWO", "was": bad}).status_code, 400)
        self.assertEqual(self.http.patch(url, json={"text": "TWO", "was": was}).status_code, 200)
        self.assertEqual(self.http.patch(url, json={"text": "Two"}).status_code, 200)   # the caller vouches for it
        self.assertEqual([l["text"] for l in self.on_disk(mid)["lines"]], ["one", "Two"])

    def test_export(self):
        mid = self.stored(line("Hello", tr="你好"), title="A/B: plan", when=datetime(2026, 1, 2, 9, 5))
        txt = self.http.get(f"/meetings/{mid}/export?format=txt")
        self.assertEqual(txt.data.decode(), "[10:00:00] Hello\n    ↳ 你好")
        md = self.http.get(f"/meetings/{mid}/export?format=md")
        self.assertIn("# A/B: plan", md.data.decode())
        self.assertIn("2026-01-02 09:05", md.data.decode())
        self.assertIn("A-B- plan.md", md.headers["Content-Disposition"])
        self.assertEqual(self.http.get(f"/meetings/{mid}/export?format=pdf").status_code, 400)


class Delete(AppCase):
    def test_goes_to_the_trash_whole(self):
        mid = self.stored("a")
        self.assertTrue(self.http.delete(f"/meetings/{mid}").json["ok"])
        self.assertEqual(os.listdir(os.path.join(self.trash, mid)), ["meeting.json"])
        self.assertEqual(self.get("/meetings")["meetings"], [])
        self.assertEqual(self.http.delete(f"/meetings/{mid}").status_code, 404)

    def test_real_trash_call(self):
        """The macOS call itself, without letting it move anything."""
        from Foundation import NSFileManager
        manager = mock.Mock()
        manager.trashItemAtURL_resultingItemURL_error_.return_value = (True, None, None)
        with mock.patch("Foundation.NSFileManager") as cls:
            cls.defaultManager.return_value = manager
            meetings.move_to_trash("/some/meeting")
            url = manager.trashItemAtURL_resultingItemURL_error_.call_args[0][0]
            self.assertEqual(url.path(), "/some/meeting")
            manager.trashItemAtURL_resultingItemURL_error_.return_value = (False, None, None)
            with self.assertRaises(OSError):
                meetings.move_to_trash("/some/meeting")
        self.assertTrue(NSFileManager.instancesRespondToSelector_("trashItemAtURL:resultingItemURL:error:"))

    def test_failure_keeps_the_meeting(self):
        mid = self.stored("a")
        self.library._trash = mock.Mock(side_effect=OSError("no"))
        self.assertEqual(self.http.delete(f"/meetings/{mid}").status_code, 500)
        self.assertEqual(self.on_disk(mid)["lines"][0]["text"], "a")

    def test_nothing_outside_the_library_can_be_reached(self):
        """Wrong ids, names and folders: whatever is deleted is <library>/<id>
        or a named file in it."""
        outside = os.path.join(self.tmp, "precious")
        os.mkdir(outside)
        for name in ("audio.wav", "meeting.json"):
            with open(os.path.join(outside, name), "w") as f:
                f.write("x")
        mid = self.stored("a")
        link = "20260101-000000-aaaaaa"
        os.symlink(outside, os.path.join(self.library.root, link))
        import meeting_audio as MA
        for bad in ("", ".", "..", "../precious", "/", "/etc", outside, "*", None, link,
                    mid + "/..", mid + "/../../precious", mid + "\n", mid[:-1]):
            for call in (lambda: self.library.delete(bad), lambda: MA.remove(self.library, bad, "user"),
                         lambda: MA.remove(self.library, bad, "expired"), lambda: MA.discard(self.library, bad),
                         lambda: self.library.discard(bad), lambda: MA.convert(self.library, bad),
                         lambda: self.library.replace_lines(bad, []),
                         lambda: self.library.restore_version(mid, bad)):
                with self.subTest(id=bad), self.assertRaises(meetings.MeetingNotFound):
                    call()
        for bad in ("", ".", "..", "../precious", "a/b", outside):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                self.library.trash_file(mid, bad)
        for path in ("%2e%2e", "%2e%2e%2fprecious", "..%2fprecious", "%20", link):
            self.assertIn(self.http.delete(f"/meetings/{path}").status_code, (404, 405), path)
            self.assertIn(self.http.delete(f"/meetings/{path}/audio").status_code, (404, 405), path)
        A.open_library()
        self._wait_idle()
        self.assertEqual(sorted(os.listdir(outside)), ["audio.wav", "meeting.json"])
        self.assertEqual(os.listdir(self.trash), [])
        self.assertEqual(self.on_disk(mid)["lines"][0]["text"], "a")

    def test_audio_name_in_the_file_is_not_trusted(self):
        import meeting_audio as MA
        mid = self.stored("a", audio={"file": "../../.config.json", "channels": 2})
        with open(A.CONFIG_FILE, "w") as f:
            f.write("{}")
        self.assertIsNone(MA.path_of(self.library, self.library.get(mid)))
        self.assertEqual(self.http.get(f"/meetings/{mid}/audio").status_code, 404)
        self.http.delete(f"/meetings/{mid}/audio")
        self.assertTrue(os.path.exists(A.CONFIG_FILE))

    def test_unusable_folders_are_refused(self):
        for root in ("", ".", "meetings", "/", "//"):
            with self.subTest(root), self.assertRaises(ValueError):
                meetings.MeetingStore(root)
        for d in ("", "  ", "/"):
            with self.subTest(d), mock.patch.dict(os.environ, MT_DATA_DIR=d), self.assertRaises(SystemExit):
                A._user_data_dir()

    def test_no_recursive_delete_anywhere(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        word = "rm" + "tree"
        for folder in (root, os.path.join(root, "tests")):
            for name in os.listdir(folder):
                if name.endswith(".py"):
                    with open(os.path.join(folder, name), encoding="utf-8") as f:
                        self.assertNotIn(word, f.read(), name)

    def test_refused_while_recording(self):
        m = self.library.create()
        with mock.patch.object(A, "_recording", True), \
                mock.patch.object(A, "_session", A.Session(m, A.RecordingTrack(), None)):
            r = self.http.delete(f"/meetings/{m['id']}")
        self.assertEqual((r.status_code, os.listdir(self.trash)), (409, []))

    def test_removes_its_lines_from_the_page(self):
        a, b = self.library.create(), self.library.create()
        A._view.extend([a, b])
        A._append_line("one", meeting=a)
        A._append_line("two", meeting=b)
        a["ended"] = b["ended"] = meetings.now_iso()
        self.http.delete(f"/meetings/{a['id']}")
        self.assertEqual([l["text"] for l in A._lines], ["two"])


class Page(AppCase):
    """What today's page relies on: one running transcript and a draft."""

    def session(self, *texts):
        m = self.library.create(unsaved=True)
        A._view.append(m)
        for t in texts:
            A._append_line(t, meeting=m)
        m["ended"] = meetings.now_iso()
        self.library.save(m)
        return m["id"]

    def relaunch(self):
        self.library._live.clear()
        A._lines.clear()
        A._view.clear()
        A.open_library()
        self._wait_idle()

    def test_every_line_is_saved_as_it_arrives(self):
        m = self.library.create()
        A._view.append(m)
        A._append_line("one", meeting=m, start=1.234, end=2.0, source="sys")
        got = self.on_disk(m["id"])["lines"][0]
        self.assertEqual((got["text"], got["start"], got["end"], got["source"]), ("one", 1.23, 2.0, "sys"))
        self.assertEqual({k: self.sent("transcript")[0][k] for k in ("text", "meeting", "index")},
                         {"text": "one", "meeting": m["id"], "index": 0})

    def test_sessions_without_clearing_stay_apart_but_share_the_page(self):
        a, b = self.session("a1", "a2"), self.session("b1")
        self.assertEqual([l["text"] for l in A._lines], ["a1", "a2", "b1"])
        self.assertEqual([len(self.on_disk(m)["lines"]) for m in (a, b)], [2, 1])
        self.post("/line", index=2, text="b1 fixed")
        self.assertEqual(self.on_disk(b)["lines"][0]["text"], "b1 fixed")
        self.assertEqual(self.on_disk(a)["lines"][0]["text"], "a1")
        self.assertFalse(self.post("/line", index=3, text="x")["ok"])
        # …and an edit through the library shows on the page.
        self.http.patch(f"/meetings/{a}/lines/1", json={"text": "a2 fixed"})
        self.assertEqual(A._lines[1]["text"], "a2 fixed")

    def test_clear_empties_the_page_not_the_library(self):
        mid = self.session("a")
        self.post("/clear")
        self.assertEqual((A._lines, len(self.on_disk(mid)["lines"])), ([], 1))
        self.relaunch()
        self.assertIsNone(A._draft_summary())

    def test_late_line_reaches_its_own_meeting_only(self):
        m = self.library.create()
        A._view.append(m)
        self.post("/clear")
        A._append_line("late", meeting=m)
        self.assertEqual((A._lines, self.on_disk(m["id"])["lines"][0]["text"]), ([], "late"))

    def test_unsaved_transcript_offered_and_restored(self):
        mid = self.session("a", "b")
        self.relaunch()
        self.assertEqual(A._draft_summary()["count"], 2)
        self.assertEqual([l["text"] for l in self.post("/draft/restore")["lines"]], ["a", "b"])
        self.assertIsNone(A._draft_summary())
        self.post("/line", index=1, text="b2")
        self.assertEqual(self.on_disk(mid)["lines"][1]["text"], "b2")
        self.assertFalse(self.post("/draft/restore")["ok"])

    def test_exported_transcript_is_not_offered_until_changed(self):
        self.session("a")
        self.http.get("/transcript")
        self.relaunch()
        self.assertIsNone(A._draft_summary())

    def test_discard_keeps_the_meeting(self):
        mid = self.session("a")
        self.relaunch()
        self.post("/draft/discard")
        self.relaunch()
        self.assertIsNone(A._draft_summary())
        self.assertEqual(len(self.on_disk(mid)["lines"]), 1)

    def test_edits_and_new_lines_do_not_overwrite_each_other(self):
        m = self.library.create()
        A._view.append(m)
        A._append_line("first", meeting=m)

        def edit():
            for i in range(60):
                self.http.patch(f"/meetings/{m['id']}/lines/0", json={"text": f"edit {i}"})

        t = threading.Thread(target=edit)
        t.start()
        for i in range(60):
            A._append_line(str(i), meeting=m)
        t.join()
        got = [l["text"] for l in self.on_disk(m["id"])["lines"]]
        self.assertEqual(got, ["edit 59", *map(str, range(60))])


class Access(AppCase):
    def test_library_needs_the_session_token_and_our_origin(self):
        mid = self.stored("private")
        paths = ("/meetings", f"/meetings/{mid}", f"/meetings/{mid}/audio", "/meetings/search?q=private")
        with mock.patch.dict(os.environ, MT_NO_TOKEN="0"):
            for p in paths:
                self.assertEqual(self.http.get(p).status_code, 403, p)
            self.assertEqual(self.http.delete(f"/meetings/{mid}").status_code, 403)
        for p in paths:
            self.assertEqual(self.http.get(p, headers={"Origin": "https://example.com"}).status_code, 403, p)
        self.assertEqual(os.listdir(self.trash), [])

    def test_first_event_has_what_todays_page_reads(self):
        A._append_line("hello")
        r = self.http.get("/events")
        first = json.loads(next(iter(r.response)).decode().removeprefix("data: "))
        r.close()
        self.assertEqual((first["type"], first["lines"][0]["text"], first["draft"]), ("init", "hello", None))
        self.assertEqual((first["meeting"], first["audio_retention"]), (None, "keep"))
        self.assertLessEqual({"ts", "text", "tr", "tag"}, set(first["lines"][0]))


class Migration(AppCase):
    def draft(self, lines, saved=False, updated="2026-05-04T10:30:00", raw=None):
        with open(A.DRAFT_FILE, "w", encoding="utf-8") as f:
            f.write(raw or json.dumps({"saved": saved, "updated": updated, "lines": lines}))

    def launch(self):
        A.open_library()
        self._wait_idle()
        return self.get("/meetings")["meetings"]

    LINES = [{"ts": "10:00:05", "text": "第一段", "tr": "one", "tag": ""},
             {"ts": "10:12:00", "text": "⚠ gap", "tr": "", "tag": "dropped"}]

    def test_draft_becomes_a_meeting_once(self):
        self.draft(self.LINES)
        (m,) = self.launch()
        self.assertEqual((m["started"], m["ended"], m["line_count"], m["in_person"]),
                         ("2026-05-04T10:00:05", "2026-05-04T10:30:00", 1, None))
        lines = self.get(f"/meetings/{m['id']}")["meeting"]["lines"]
        self.assertEqual([{k: l[k] for k in ("ts", "text", "tr", "tag")} for l in lines], self.LINES)
        self.assertEqual((lines[0]["start"], lines[0]["source"]), (None, ""))
        self.assertFalse(os.path.exists(A.DRAFT_FILE))
        self.assertEqual(A._draft_summary()["count"], 1)     # the page still offers it
        self.assertEqual(len(self.launch()), 1)

    def test_crash_before_the_draft_was_removed(self):
        self.draft(self.LINES)
        with mock.patch.object(meetings.os, "unlink", side_effect=OSError("crash")):
            self.launch()
        self.assertTrue(os.path.exists(A.DRAFT_FILE))
        self.assertEqual(len(self.launch()), 1)
        self.assertFalse(os.path.exists(A.DRAFT_FILE))

    def test_failed_write_keeps_the_draft(self):
        self.draft(self.LINES)
        with mock.patch.object(meetings, "write_json", side_effect=OSError("disk full")):
            self.assertEqual(self.launch(), [])
        self.assertTrue(os.path.exists(A.DRAFT_FILE))

    def test_exported_draft_is_kept_but_not_offered(self):
        self.draft(self.LINES, saved=True)
        self.assertEqual(len(self.launch()), 1)
        self.assertIsNone(A._draft_summary())

    def test_uploaded_draft(self):
        self.draft([{"ts": "00:00:00", "text": "x", "tr": "", "tag": "call.mp3"}])
        (m,) = self.launch()
        self.assertEqual((m["kind"], m["title"]), ("upload", "call"))

    def test_meeting_past_midnight(self):
        self.draft([{"ts": "23:50:00", "text": "x", "tr": "", "tag": ""}], updated="2026-05-04T00:20:00")
        self.assertEqual(self.launch()[0]["started"], "2026-05-03T23:50:00")

    def test_unreadable_draft_is_set_aside(self):
        self.draft(None, raw="{broken")
        self.assertEqual(self.launch(), [])
        with open(A.DRAFT_FILE + ".unreadable") as f:
            self.assertEqual(f.read(), "{broken")


class Versions(AppCase):
    def test_replacing_keeps_the_old_lines_with_edits(self):
        mid = self.stored("teh old")
        self.http.patch(f"/meetings/{mid}/lines/0", json={"text": "the old"})
        self.library.replace_lines(mid, [line("new")], language="en")
        (v,) = self.get(f"/meetings/{mid}/versions")["versions"]
        self.assertEqual((v["lines"][0]["text"], v["language"]), ("the old", "auto"))

        m = self.post(f"/meetings/{mid}/versions/{v['id']}/restore")["meeting"]
        self.assertEqual((m["lines"][0]["text"], m["language"]), ("the old", "auto"))
        texts = {v["lines"][0]["text"] for v in self.get(f"/meetings/{mid}/versions")["versions"]}
        self.assertEqual(texts, {"the old", "new"})     # so restoring can be undone
        self.post(f"/meetings/{mid}/versions/{v['id']}/restore")
        self.assertEqual(len(self.library.versions(mid)), 2)  # and doesn't pile up copies

    def test_says_which_one_is_on_the_page(self):
        mid = self.stored("one")
        for text in ("two", "three"):
            self.library.replace_lines(mid, [line(text)])
        versions = lambda: {v["lines"][0]["text"]: v for v in self.get(f"/meetings/{mid}/versions")["versions"]}
        for text in ("one", "two", "three", "one"):     # each can be reached from any other
            if text in versions():
                self.post(f"/meetings/{mid}/versions/{versions()[text]['id']}/restore")
            self.assertEqual(self.on_disk(mid)["lines"][0]["text"], text)
            self.assertEqual({t for t, v in versions().items() if not v["current"]}, {"one", "two", "three"} - {text})

    def test_nothing_changes_when_the_old_version_cannot_be_kept(self):
        mid = self.stored("old")
        with mock.patch.object(meetings, "write_json", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.library.replace_lines(mid, [line("new")])
        self.assertEqual(self.on_disk(mid)["lines"][0]["text"], "old")

    def test_unknown_version(self):
        mid = self.stored("old")
        for v in ("20260101-000000-aaaaaa", "x"):
            self.post(f"/meetings/{mid}/versions/{v}/restore", status=404)


if __name__ == "__main__":
    unittest.main()
