"""Meetings named by the calendar, and the calendar entry and the instructions in
an export. No test comes near the
real calendar: EventKit's store is a stand-in, and macOS is never asked."""
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from _app import AppCase, Recording, silence, A
import calendar_events as C

START = datetime(2026, 3, 2, 10, 0).timestamp()


def at(minutes):
    return START + minutes * 60


def event(title, start, end, people=(), **kw):
    return {"title": title, "start": at(start), "end": at(end), "all_day": False, "declined": False,
            "mine": False, "people": list(people), **kw}


class Choice(unittest.TestCase):
    def pick(self, *events, start=0, end=30):
        found = C.pick(list(events), at(start), at(end))
        return found and found["title"]

    def test_most_overlap_wins(self):
        self.assertEqual(self.pick(event("before", -30, 10, "abc"), event("this", 8, 45)), "this")

    def test_a_long_block_does_not_beat_the_meeting_that_ran_over(self):
        self.assertEqual(self.pick(event("focus", -60, 180), event("meeting", 0, 30, "ab"), end=35), "meeting")

    def test_equal_overlap_goes_to_more_attendees(self):
        for order in (1, -1):
            two = [event("few", 0, 30, "ab"), event("many", 0, 30, "abc")][::order]
            self.assertEqual(self.pick(*two), "many")

    def test_a_colleagues_calendar_comes_second(self):
        self.assertEqual(self.pick(event("theirs", 0, 30, "abcd"), event("mine", 0, 30, "ab", mine=True)), "mine")

    def test_all_day_and_declined_events_are_ignored(self):
        self.assertIsNone(self.pick(event("holiday", -600, 840, "ab", all_day=True),
                                    event("no", 0, 30, "ab", declined=True)))
        self.assertEqual(self.pick(event("no", 0, 30, "abc", declined=True), event("yes", 5, 30)), "yes")

    def test_the_end_of_another_meeting_is_not_this_one(self):
        self.assertIsNone(self.pick(event("previous", -60, 5), end=40))
        self.assertIsNone(self.pick(event("next", 30, 60)))
        self.assertIsNone(self.pick())

    def test_a_short_recording_of_a_long_meeting(self):
        self.assertEqual(self.pick(event("long", 0, 120), end=2), "long")


class Names(unittest.TestCase):
    def test_no_addresses_and_no_links(self):
        self.assertEqual(C.person("Jonas Weber"), "Jonas Weber")
        self.assertEqual(C.person("Jonas Weber <jonas@example.com>"), "Jonas Weber")
        self.assertEqual(C.person("林小安 (xiaoan@example.com)"), "林小安")
        self.assertEqual(C.person("jonas.weber@example.com"), "jonas.weber")
        self.assertEqual(C.person(None, "mailto:mia@mail.example.com"), "mia")
        self.assertEqual(C.person(None, "/principal/12"), "")

    def test_titles(self):
        self.assertEqual(C.clean("網站週會https://meet.example.com/abc?x=1 （線上）"), "網站週會 （線上）")
        self.assertEqual(C.clean("Weekly\nsync - meet.example.com/abc"), "Weekly sync")
        self.assertEqual(C.clean("Call (ask help@example.com)"), "Call (ask )")
        self.assertEqual(C.clean("v1.2 and/or Node.js"), "v1.2 and/or Node.js")
        self.assertEqual(C.clean(None), "")


class Date:
    def __init__(self, t):
        self.timeIntervalSince1970 = lambda: t


def guest(name, address="", me=False, status=2, kind=1):
    return SimpleNamespace(name=lambda: name, URL=lambda: address, isCurrentUser=lambda: me,
                           participantStatus=lambda: status, participantType=lambda: kind)


def entry(title, start, end, *guests, all_day=False, status=1, host=None):
    """An EKEvent. It also has what an export must not contain."""
    return SimpleNamespace(
        title=lambda: title, startDate=lambda: Date(at(start)), endDate=lambda: Date(at(end)),
        isAllDay=lambda: all_day, status=lambda: status, attendees=lambda: list(guests) or None,
        organizer=lambda: host, notes=lambda: "SECRET", location=lambda: "SECRET", URL=lambda: "SECRET")


class Store:
    """EKEventStore: *status* is the access macOS reports, *answer* what the
    user says when asked."""

    def __init__(self, *entries, status=3, answer=True):
        self.entries, self.status, self.answer = entries, status, answer
        self.asked = self.read = 0
        self.wait = None

    def authorizationStatusForEntityType_(self, _):
        return self.status

    def alloc(self):
        return self

    init = alloc

    def predicateForEventsWithStartDate_endDate_calendars_(self, start, end, calendars):
        return None

    def eventsMatchingPredicate_(self, _):
        self.read += 1
        if self.wait:
            self.wait.wait(20)
        return list(self.entries)

    def requestFullAccessToEventsWithCompletion_(self, done):
        self.asked += 1
        self.status = 3 if self.answer else 2
        done(self.answer, None)


MEETING = entry("網站改版週會 https://meet.example.com/abc", 0, 30,
                guest("林小安", me=True), guest("Jonas Weber"), guest("mia@example.com", "mailto:mia@example.com"),
                guest("Room 5", kind=2), guest("Jonas Weber"))


class CalendarCase(AppCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, C, "_stuck", None)

    def calendar(self, *entries, declared=True, **kw):
        store = Store(*entries, **kw)
        for name, value in (("_store_class", lambda: store), ("_declared", lambda: declared)):
            p = mock.patch.object(C, name, value)
            p.start()
            self.addCleanup(p.stop)
        return store

    def meeting(self, **kw):
        line = lambda **k: A.meetings.make_line(**k)
        fields = dict(title="Plan", started="2026-03-02T10:00:05", duration=1700, sys_speech=30.0,
                      clock=[[0.0, at(0) + 5]])
        return self.stored(line(ts="10:00:07", text="Hello", source="sys"),
                           line(ts="10:00:09", text="Hi", source="mic"), **{**fields, **kw})

    def text(self, mid, query="&details=1", fmt="txt"):
        r = self.http.get(f"/meetings/{mid}/export?format={fmt}{query}")
        self.assertEqual(r.status_code, 200)
        return r.get_data(as_text=True)


class Details(CalendarCase):
    ZH = "會議：Plan\n時間：2026-03-02 10:00\n長度：28 分鐘\n"
    BODY = "\n[10:00:07] 對方: Hello\n[10:00:09] 我: Hi"

    def test_in_chinese(self):
        self.calendar(MEETING)
        self.assertEqual(self.text(self.meeting()), self.ZH + "行事曆名稱：網站改版週會\n"
                         "排定時間：2026-03-02 10:00 - 10:30\n受邀的人：林小安、Jonas Weber、mia\n" + self.BODY)

    def test_in_english(self):
        self.calendar(MEETING)
        self.post("/look", lang="en")
        self.assertIn("Length: 28 min\nCalendar entry: 網站改版週會\nScheduled: 2026-03-02 10:00 - 10:30\n"
                      "Invited: 林小安, Jonas Weber, mia\n\n[10:00:07] Them: Hello", self.text(self.meeting()))

    def test_in_markdown(self):
        self.calendar(MEETING)
        out = self.text(self.meeting(), fmt="md")
        self.assertTrue(out.startswith("# Plan\n\n- 長度：28 分鐘\n- 行事曆名稱：網站改版週會\n"), out)
        self.assertIn("- 受邀的人：林小安、Jonas Weber、mia\n- 會議時間：2026-03-02 10:00\n", out)

    def test_nothing_else_of_the_entry(self):
        self.calendar(MEETING)
        for query in ("&details=1", "&details=1&brief=1"):
            for fmt in ("txt", "md"):
                out = self.text(self.meeting(), query, fmt)
                for word in ("SECRET", "@", "example.com", "Room 5"):
                    self.assertNotIn(word, out)

    def test_renaming_the_meeting_changes_nothing_else(self):
        self.calendar(MEETING)
        mid = self.meeting()
        before = self.text(mid)
        self.http.patch(f"/meetings/{mid}", json={"title": "Other"})
        self.assertEqual(self.text(mid), before.replace("Plan", "Other"))
        self.assertNotIn("Jonas", repr(self.on_disk(mid)))

    def test_only_details_look_at_the_calendar(self):
        store = self.calendar(MEETING)
        for query in ("", "&brief=1", "&details=0"):
            self.assertNotIn("Jonas", self.text(self.meeting(), query))
        self.assertEqual(store.read, 0)

    def test_declined_cancelled_and_all_day_entries(self):
        me = lambda status: guest("林小安", me=True, status=status)
        self.calendar(entry("declined", 0, 30, me(3)), entry("cancelled", 0, 30, me(2), status=3),
                      entry("holiday", -600, 840, all_day=True))
        mid = self.meeting()
        self.assertEqual(self.get(f"/meetings/{mid}/calendar")["state"], "none")
        self.assertEqual(self.text(mid), self.ZH + self.BODY)

    def test_imported_files_and_old_drafts_have_no_known_time(self):
        store = self.calendar(MEETING)
        for mid in (self.meeting(kind="upload", filename="a.mp3", clock=[]), self.meeting(clock=[])):
            self.assertEqual(self.get(f"/meetings/{mid}/calendar")["state"], "unknown")
            self.assertNotIn("Jonas", self.text(mid))
        self.assertEqual(store.read, 0)

    def test_the_time_counts_pauses(self):
        self.calendar(entry("late", 50, 80))
        # 10 minutes, a break of 40, then 20 more
        mid = self.meeting(clock=[[0.0, at(0)], [600.0, at(50)]], duration=1800)
        self.assertEqual(self.get(f"/meetings/{mid}/calendar")["title"], "late")


class Access(CalendarCase):
    def plain(self, mid):
        self.assertEqual(self.text(mid), Details.ZH + Details.BODY)

    def test_not_allowed(self):
        mid = self.meeting()
        for status, state in ((0, "ask"), (1, "denied"), (2, "denied"), (4, "ask")):
            store = self.calendar(MEETING, status=status)
            self.assertEqual(self.get(f"/meetings/{mid}/calendar")["state"], state)
            self.plain(mid)
            self.assertEqual((store.asked, store.read), (0, 0))     # an export never asks

    def test_allowed_from_the_menu(self):
        store, mid = self.calendar(MEETING, status=0), self.meeting()
        self.assertEqual(self.post("/calendar/access")["state"], "granted")
        self.assertEqual(self.get(f"/meetings/{mid}/calendar"),
                         {"ok": True, "state": "found", "title": "網站改版週會", "people": 3})
        self.assertEqual(store.asked, 1)

    def test_refused_from_the_menu(self):
        store = self.calendar(MEETING, status=0, answer=False)
        self.assertEqual(self.post("/calendar/access")["state"], "denied")
        self.assertEqual(self.post("/calendar/access")["state"], "denied")
        self.assertEqual(store.asked, 1)

    def test_never_asks_without_a_reason_in_the_plist(self):
        store = self.calendar(MEETING, status=0, declared=False)
        self.assertEqual(self.post("/calendar/access")["state"], "off")
        self.assertEqual(store.asked, 0)

    def test_eventkit_fails(self):
        mid = self.meeting()
        with mock.patch.object(C, "_store_class", side_effect=ImportError):
            self.assertEqual(self.get(f"/meetings/{mid}/calendar")["state"], "off")
            self.assertEqual(self.post("/calendar/access")["state"], "off")
            self.plain(mid)

    def test_eventkit_hangs(self):
        store, mid = self.calendar(MEETING), self.meeting()
        store.wait = threading.Event()
        self.addCleanup(store.wait.set)
        with mock.patch.object(C, "TIMEOUT", 0.05):
            self.assertEqual(self.get(f"/meetings/{mid}/calendar")["state"], "off")
            self.plain(mid)
        self.assertEqual(store.read, 1)         # the second time it didn't even try
        store.wait.set()
        C._stuck.join(5)
        self.assertEqual(self.get(f"/meetings/{mid}/calendar")["state"], "found")

    def test_not_loaded_until_needed(self):
        out = subprocess.run([sys.executable, "-c", "import _env, app, sys; print('calendar_events' in sys.modules)"],
                             cwd=__file__.rpartition("/")[0], capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "False", out.stderr)


class Named(CalendarCase):
    """Recordings that take their name from the calendar."""
    DEFAULT = "會議 2026-03-02 10:00"

    def recorded(self, **kw):
        return self.meeting(**{"title": "", **kw})

    def title(self, mid):
        return self.on_disk(mid)["title"]

    def patch(self, mid, title):
        return self.http.patch(f"/meetings/{mid}", json={"title": title}).json["meeting"]["title"]

    def test_nothing_happens_until_it_is_turned_on(self):
        store, mid = self.calendar(MEETING), self.recorded()
        A._name_soon(mid)
        A._name_the_rest()
        self._wait_idle()
        self.assertEqual((self.title(mid), store.read, store.asked), (self.DEFAULT, 0, 0))

    def test_turning_it_on_names_what_is_there(self):
        store = self.calendar(MEETING, status=0)
        plain, typed = self.recorded(), self.meeting()
        upload = self.recorded(kind="upload", filename="talk.mp3", clock=[])
        self.assertEqual(self.post("/calendar", calendar="on"), {"ok": True, "calendar": "on", "state": "granted"})
        self._wait_idle()
        self.assertEqual([self.title(m) for m in (plain, typed, upload)], ["網站改版週會", "Plan", "talk"])
        self.assertIn(("calendar", "on"), self.events)
        self.assertIn("網站改版週會", [m["title"] for m in self.sent("meeting")])
        self.assertEqual(self.on_disk(typed)["event"]["people"], ["林小安", "Jonas Weber", "mia"])
        A._name_the_rest()                      # each is looked up once
        self._wait_idle()
        self.assertEqual((store.read, store.asked), (2, 1))

    def test_a_refusal_leaves_it_undecided(self):
        self.calendar(MEETING, status=0, answer=False)
        mid = self.recorded()
        self.assertEqual(self.post("/calendar", calendar="on"), {"ok": True, "calendar": "", "state": "denied"})
        self._wait_idle()
        self.assertEqual(self.title(mid), self.DEFAULT)

    def test_access_from_the_export_menu_turns_it_on_unless_it_was_turned_off(self):
        self.calendar(MEETING, status=0)
        self.post("/calendar", calendar="off")
        self.post("/calendar/access")
        self.assertEqual(A.load_calendar(), "off")
        A._save_setting("calendar", "")
        self.post("/calendar/access")
        self.assertEqual(A.load_calendar(), "on")

    def test_access_taken_away_later(self):
        store, mid = self.calendar(MEETING), self.recorded()
        A.save_calendar("on")
        store.status = 2
        self.assertEqual(A._name_by_calendar(mid), "denied")
        m = self.on_disk(mid)
        self.assertEqual((m["title"], m["event"]), (self.DEFAULT, None))    # tried again another time

    def test_a_typed_name_stays_and_clearing_it_brings_the_calendars_back(self):
        self.calendar(MEETING)
        mid = self.recorded()
        A._name_by_calendar(mid)
        self.assertEqual(self.patch(mid, "Mine"), "Mine")
        A._name_by_calendar(mid)
        self.assertEqual(self.title(mid), "Mine")
        self.assertEqual(self.patch(mid, ""), "網站改版週會")

    def test_nothing_in_the_calendar(self):
        store, mid = self.calendar(entry("later", 120, 150)), self.recorded()
        self.assertEqual(A._name_by_calendar(mid), "none")
        self.assertEqual((self.title(mid), self.on_disk(mid)["event"]), (self.DEFAULT, {}))

    def test_starting_early_does_not_take_the_meeting_before(self):
        self.calendar(entry("before", -30, 2, guest("a"), guest("b")), entry("this", 2, 32))
        mid = self.recorded(clock=[[0.0, at(0)]], duration=0.0)
        with self.library.edit(mid) as m:
            m["ended"] = None
        A._name_by_calendar(mid, A.CALENDAR_AHEAD)
        self.assertEqual(self.title(mid), "this")

    def test_the_end_corrects_the_start(self):
        self.calendar(entry("first", 0, 15), entry("second", 15, 75))
        mid = self.recorded(clock=[[0.0, at(8)]], duration=0.0)
        with self.library.edit(mid) as m:
            m["ended"] = None
        A._name_by_calendar(mid, 60.0)
        self.assertEqual(self.title(mid), "first")
        with self.library.edit(mid) as m:
            m.update(ended="2026-03-02T11:10:00", duration=3600.0)
        A._name_by_calendar(mid)
        self.assertEqual(self.title(mid), "second")
        A._name_by_calendar(mid, 60.0)          # a slow first look comes too late
        self.assertEqual(self.title(mid), "second")

    def devices(self):
        """What /start and /stop need besides the calendar. The microphone
        delivers in real time; system audio is ready after a moment."""
        class Mic:
            def __init__(self, callback, blocksize, **_):
                self.on = False
                self.run = lambda: [callback(silence(0.1).reshape(-1, 1), blocksize, None, None) or time.sleep(0.02)
                                    for _ in iter(lambda: self.on, False)]

            def start(self):
                self.on = True
                threading.Thread(target=self.run, daemon=True).start()

            def stop(self):
                self.on = False

            close = stop

        for on, name, value in ((A.sd, "InputStream", Mic), (A, "BINARY", __file__),
                                (A, "_sys_capture_supervisor", lambda watch: (time.sleep(0.3), A._sys_ready.set())),
                                (A, "_system_audio_permission", lambda: "authorized"),
                                (A, "_ensure_local_worker", lambda path: None),
                                (A, "_start_caffeinate", lambda: None), (A, "_stop_caffeinate", lambda: None)):
            p = mock.patch.object(on, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_the_name_is_there_during_the_meeting(self):
        """Through /start and /stop. When /start answers there is no sound yet,
        and so no time to look up."""
        self.devices()
        self.calendar(entry("現在的會議", 0, 60))
        A.save_calendar("on")
        looks = []
        find = lambda start, end: (looks.append(round(end - start)), time.sleep(0.3)) and (
            "found", {"title": "現在的會議", "start": start, "end": end, "people": []})
        with mock.patch.object(C, "find", find):
            mid = self.post("/start", language="en", backend="local")["meeting"]
            self.wait(lambda: self.title(mid) == "現在的會議", 5)
            self.assertEqual((self.on_disk(mid)["ended"], looks), (None, [A.CALENDAR_AHEAD]))
            self.assertIn("現在的會議", [m["title"] for m in self.sent("meeting")])
            self.patch(mid, "Mine")
            time.sleep(1)
            self.post("/stop")
            self._wait_idle()
        self.assertEqual(len(looks), 2)
        m = self.on_disk(mid)
        self.assertEqual((m["title"], m["event"]["title"], m["event_guess"]), ("Mine", "現在的會議", False))

    def test_looking_does_not_hold_up_the_recording(self):
        """The calendar hangs; the audio still gets to the disk."""
        self.devices()
        store = self.calendar(MEETING)
        store.wait = threading.Event()
        self.addCleanup(store.wait.set)
        A.save_calendar("on")
        mid = self.post("/start", language="en", backend="local")["meeting"]
        self.wait(lambda: store.read == 1, 5)
        before = A._session.track.seconds
        self.wait(lambda: A._session.track.seconds > before + 0.3, C.TIMEOUT - 0.5)
        self.assertIsNone(self.on_disk(mid)["event"])   # it still hangs
        store.wait.set()
        self.post("/stop")

    def crashed(self, title=""):
        """Named when it began, then the app died. It ran for an hour."""
        self.calendar(entry("first", 0, 15), entry("second", 15, 75))
        mid = self.recorded(clock=[[0.0, at(8)]], duration=0.0)
        with self.library.edit(mid) as m:
            m["ended"] = None
        A.save_calendar("on")
        A._name_by_calendar(mid, 60.0)
        self.assertEqual(self.title(mid), "first")
        if title:
            self.patch(mid, title)
        self.library.recover(lambda _: 3600.0)
        A._name_the_rest()
        self._wait_idle()
        return self.on_disk(mid)

    def test_a_guess_is_looked_up_again_after_a_crash(self):
        m = self.crashed()
        self.assertEqual((m["title"], m["event"]["title"], m["event_guess"]), ("second", "second", False))
        self.assertNotIn("event_guess", self.get("/meetings")["meetings"][0])

    def test_a_typed_name_survives_the_crash(self):
        m = self.crashed("Mine")
        self.assertEqual((m["title"], m["event"]["title"]), ("Mine", "second"))

    def test_a_real_recording(self):
        self.calendar(entry("現在的會議", 0, 60))
        A.save_calendar("on")
        with mock.patch.object(C, "pick", lambda events, start, end: events[0]):
            with Recording(self, lambda *a: A.Transcript("")) as r:
                r.feed(mic=silence(2.0))
        self._wait_idle()
        self.assertEqual(self.title(r.meeting["id"]), "現在的會議")

    def test_the_export_uses_what_was_kept_and_names_it_once(self):
        store, mid = self.calendar(MEETING), self.recorded()
        A._name_by_calendar(mid)
        store.status = 2
        self.assertEqual(self.text(mid), "會議：網站改版週會\n時間：2026-03-02 10:00\n長度：28 分鐘\n"
                         "排定時間：2026-03-02 10:00 - 10:30\n受邀的人：林小安、Jonas Weber、mia\n" + Details.BODY)
        self.assertEqual(store.read, 1)

    def test_the_list_does_not_carry_the_guests(self):
        self.calendar(MEETING)
        mid = self.recorded()
        A._name_by_calendar(mid)
        self.assertNotIn("Jonas", repr(self.get("/meetings")))

    def test_bad_values(self):
        self.post("/calendar", 400, calendar="maybe")


class Instructions(CalendarCase):
    def test_in_chinese(self):
        self.calendar(MEETING)
        out = self.text(self.meeting(), "&details=1&brief=1")
        self.assertTrue(out.startswith("整理說明\n下面是一場會議的逐字稿。"), out)
        self.assertIn("\n\n背景資料\n會議：Plan\n", out)
        self.assertTrue(out.endswith("\n\n逐字稿" + Details.BODY), out)
        for word in ("3 到 5 句", "聽錯", "「我」是麥克風", "「背景資料」只用來", "真正談定", "留空", "標明", "時間", "不要加入"):
            self.assertIn(word, out)

    def test_in_english(self):
        self.calendar(MEETING)
        self.post("/look", lang="en")
        out = self.text(self.meeting(), "&details=1&brief=1")
        self.assertTrue(out.startswith("Instructions\nBelow is the transcript of a meeting."), out)
        self.assertIn("\n\nBackground\nMeeting: Plan\n", out)
        self.assertIn("\n\nTranscript\n[10:00:07] Them: Hello", out)
        for word in ("3 to 5 sentences", "misheard", '"Me" is what the microphone', 'Use "Background" only',
                     "really settled", "empty when unsure", "Give the time", "Do not add"):
            self.assertIn(word, out)

    def test_only_mentions_what_is_there(self):
        out = self.text(self.meeting(sys_speech=0.0), "&brief=1")       # one room: no names on the lines
        self.assertNotIn("背景資料", out)
        self.assertNotIn("對方", out)
        self.assertIn("\n\n逐字稿\n[10:00:07] Hello", out)

    def test_in_markdown(self):
        self.calendar(MEETING)
        out = self.text(self.meeting(), "&details=1&brief=1", "md")
        heads = [l for l in out.splitlines() if l.startswith("#")]
        self.assertEqual(heads, ["# Plan", "## 整理說明", "## 背景資料", "## 逐字稿"])
        self.assertIn("## 逐字稿\n\n**10:00:07** · 對方", out)

    def test_untouched_menu_exports_as_before(self):
        self.calendar(MEETING)
        self.assertEqual(self.text(self.meeting(), ""), Details.BODY[1:])
        self.assertTrue(self.text(self.meeting(), "", "md").startswith("# Plan\n\n- 會議時間：2026-03-02 10:00\n- 匯出時間："))


if __name__ == "__main__":
    unittest.main()
