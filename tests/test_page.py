"""The page: what it shows stays what the server has, and what the user typed
is not lost."""
import os
import threading
import time
import unittest
from unittest import mock

from _app import A, SR, meetings, silence, write_wav
from _page import PageCase, spin
from test_live import FakeDevices
import meeting_audio as MA


def swap(mid, *texts):
    """Transcribed again: the server's part, before the page hears of it."""
    A._swap_lines(mid, lambda: A._library.replace_lines(mid, [
        meetings.make_line(ts="10:00:00", text=t, start=i * 3.0, end=i * 3.0 + 2, source="mic")
        for i, t in enumerate(texts)]))


class Again(PageCase):
    """A transcript replaced while the user is somewhere in the page."""

    def setUp(self):
        super().setUp()
        self.mid = self.meeting("alpha", "bravo", "charlie")
        self.open()
        A._retranscribe_event(active=True, meeting=self.mid, state="running", done=0, total=1, error="")
        spin(0.1)

    def done(self):
        A._retranscribe_event(active=False, state="done")
        spin(0.3)

    def test_the_new_text_is_shown(self):
        swap(self.mid, "x", "y")
        self.done()
        self.assertEqual(self.lines(), ["0 x", "1 y"])

    def old_text_on_its_way(self, fetch):
        """The page asks for the meeting, it is transcribed again and the page
        hears of that, and only then it gets the answer, from before."""
        asked, go, real = threading.Event(), threading.Event(), A.app.view_functions["route_meeting"]
        self.addCleanup(go.set)

        def slow(mid):
            r = real(mid)
            if not asked.is_set():
                asked.set()
                go.wait(10)
            return r

        with mock.patch.dict(A.app.view_functions, route_meeting=slow):
            fetch()
            self.until(asked.is_set)
            swap(self.mid, "x", "y")
            self.done()
            go.set()
            self.until(lambda: self.lines() == ["0 x", "1 y"])

    def test_done_while_the_page_catches_up(self):
        self.old_text_on_its_way(lambda: self.js("""
            Object.defineProperty(document, 'hidden', {value: false, configurable: true});
            document.dispatchEvent(new Event('visibilitychange', {bubbles: true}));"""))

    def test_done_while_the_meeting_is_opened(self):
        A._broadcast_meeting(self.library.get(other := self.meeting("other")))
        spin(0.1)
        self.click(f'.m[data-m="{other}"]')
        self.until(lambda: self.lines() == ["0 other"])
        self.old_text_on_its_way(lambda: self.click(f'.m[data-m="{self.mid}"]'))

    def test_done_while_the_page_still_catches_up_with_another(self):
        A._broadcast_meeting(self.library.get(other := self.meeting("other")))
        spin(0.1)
        go, asked, real = threading.Event(), threading.Event(), A.app.view_functions["route_meeting"]
        self.addCleanup(go.set)

        def slow(mid):
            r = real(mid)
            if mid == self.mid and not asked.is_set():
                asked.set()
                go.wait(10)
            return r
        with mock.patch.dict(A.app.view_functions, route_meeting=slow):
            self.js("""Object.defineProperty(document, 'hidden', {value: false, configurable: true});
                       document.dispatchEvent(new Event('visibilitychange', {bubbles: true}));""")
            self.until(asked.is_set)
            self.click(f'.m[data-m="{other}"]')
            self.until(lambda: self.lines() == ["0 other"])
            spin(0.3)
            swap(other, "x")
            A._retranscribe_event(active=True, meeting=other, state="running", done=0, total=1, error="")
            self.done()
            go.set()
            self.until(lambda: self.lines() == ["0 x"])

    def test_typing_goes_on_and_is_kept(self):
        self.edit('[data-l="1"] p', "bravo and more", leave=False)
        self.until(lambda: self.texts(self.mid)[1] == "bravo and more")
        self.edit('[data-l="1"] p', "bravo and much more", leave=False)
        swap(self.mid, "x", "y", "z")
        self.done()
        # Still in the line: nothing under it changed, and the space bar is not the record button.
        self.assertEqual(self.js("return document.activeElement.textContent"), "bravo and much more")
        self.js("document.activeElement.blur()")
        self.until(lambda: self.lines() == ["0 x", "1 y", "2 z"])
        self.assertEqual(self.texts(self.mid), ["x", "y", "z"])
        self.assertIn("bravo and much more", self.bars())
        self.click("[data-hide^=kept]")
        self.assertEqual(self.bars(), "")

    def test_leaving_a_line_between_the_swap_and_the_news_of_it(self):
        self.edit('[data-l="1"] p', "bravo corrected", leave=False)
        swap(self.mid, "x", "y", "z")
        self.js("document.activeElement.blur()")
        self.until(lambda: self.lines() == ["0 x", "1 y", "2 z"])
        self.assertEqual(self.texts(self.mid), ["x", "y", "z"])
        self.assertIn("bravo corrected", self.bars())

    def test_the_settings_stay_and_so_does_half_a_key(self):
        self.click("#setb")
        self.js("document.querySelector('#prefs #key').value = 'half typed'")
        swap(self.mid, "x")
        self.done()
        shown = "const p = document.querySelector('#prefs'); return p.classList.contains('off') ? '' : p.querySelector('#key').value"
        self.assertEqual(self.js(shown), "half typed")
        self.click('[data-a="meeting"]')
        self.assertEqual(self.lines(), ["0 x"])
        self.click("#setb")
        self.assertEqual(self.js(shown), "half typed")

    def test_the_title_being_typed_is_saved(self):
        self.edit("#title", "Weekly", leave=False)
        swap(self.mid, "x")
        self.done()
        self.assertEqual((self.js("return document.activeElement.value"), self.lines()), ("Weekly", ["0 x"]))
        self.js("document.activeElement.blur()")
        self.until(lambda: self.on_disk(self.mid)["title"] == "Weekly")


class Typing(PageCase):
    def test_saved_without_leaving_the_field(self):
        """The app can end at any moment, and then nothing tells the page."""
        mid = self.meeting("one", "two")
        self.open()
        self.edit('[data-l="0"] p', "one and a half", leave=False)
        self.until(lambda: self.on_disk(mid)["lines"][0]["text"] == "one and a half", 2)
        self.edit("#title", "Plan", leave=False)
        self.until(lambda: self.on_disk(mid)["title"] == "Plan", 2)

    def test_a_typo_in_the_title_that_was_already_saved(self):
        """Taken back, and the field left before the next save."""
        named, unnamed = self.meeting("one", title="Plan"), self.meeting("two")
        self.open()
        for mid in (named, unnamed):
            self.click(f'.m[data-m="{mid}"]')
            self.until(f"return document.querySelector('.m[aria-current=true]').dataset.m === '{mid}'")
            spin(0.5)
            was, shown = self.on_disk(mid)["title"], self.js("return document.querySelector('#title').value")
            self.edit("#title", "Plxan", leave=False)
            self.until(lambda: self.on_disk(mid)["title"] == "Plxan")
            self.edit("#title", shown)
            self.until(lambda: self.on_disk(mid)["title"] == was, 2)
        self.assertEqual(self.bars(), "")

    def test_the_command_key_does_not_undo_a_name_from_the_calendar(self):
        mid = self.meeting("one")
        self.open()
        self.js("document.querySelector('#title').focus()")
        with A._library.edit(mid) as m:
            m["title"] = "Weekly"
        A._broadcast_meeting(m)
        spin(0.2)
        self.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Meta', bubbles: true}))")
        self.js("document.querySelector('#title').blur()")
        spin(0.3)
        self.assertEqual(self.on_disk(mid)["title"], "Weekly")

    def test_the_page_catches_up_while_a_line_is_being_saved(self):
        """It must not go back to the line of before, or the next correction is refused."""
        mid = self.meeting("one", "two")
        self.open()
        go, real = threading.Event(), A.app.view_functions["route_meeting_line"]
        self.addCleanup(go.set)

        with mock.patch.dict(A.app.view_functions, route_meeting_line=lambda mid, index: (go.wait(5), real(mid, index))[1]):
            self.edit('[data-l="0"] p', "uno")
            self.js("""Object.defineProperty(document, 'hidden', {value: false, configurable: true});
                       document.dispatchEvent(new Event('visibilitychange', {bubbles: true}));""")
            spin(0.3)
            go.set()
            self.until(lambda: self.texts(mid) == ["uno", "two"])
            spin(0.3)
            self.edit('[data-l="0"] p', "ein")
            self.until(lambda: self.texts(mid) == ["ein", "two"])
        self.assertEqual((self.bars(), self.lines()), ("", ["0 ein", "1 two"]))

    def test_the_command_key_saves_at_once(self):
        mid = self.meeting("one")
        self.open()
        self.js("window.setTimeout = () => 0")          # nothing is saved a moment later
        self.edit('[data-l="0"] p', "uno", leave=False)
        self.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key: 'Meta', bubbles: true}))")
        self.until(lambda: self.texts(mid) == ["uno"])

    def test_an_emptied_line_comes_back_whole(self):
        mid = self.meeting("one")
        self.open()
        self.edit('[data-l="0"] p', "on", leave=False)
        self.until(lambda: self.texts(mid) == ["on"])
        self.js("const e = document.activeElement; getSelection().selectAllChildren(e); document.execCommand('delete'); e.blur()")
        self.until(lambda: self.texts(mid) == ["one"])
        self.assertEqual(self.lines(), ["0 one"])

    def test_a_line_that_cannot_be_written(self):
        mid = self.meeting("one")
        self.open()
        with mock.patch.object(meetings, "write_json", side_effect=OSError(28, "disk full")):
            self.edit('[data-l="0"] p', "uno")
            self.until(self.bars)
        self.assertIn("uno", self.bars())
        self.assertEqual((self.lines(), self.texts(mid)), (["0 one"], ["one"]))

    def test_enter_that_picks_a_character_does_not_leave(self):
        self.meeting("one")
        self.open()
        enter = """document.activeElement.dispatchEvent(
            new KeyboardEvent('keydown', {key: 'Enter', keyCode: number, bubbles: true, cancelable: true}));
            return document.activeElement.dataset.e || ''"""
        self.edit('[data-l="0"] p', "一", leave=False)
        self.assertEqual(self.js(enter, number=229), "text")
        self.assertEqual(self.js(enter, number=13), "")

    def test_a_name_from_the_calendar_shows_after_leaving_the_title(self):
        mid = self.meeting("one")
        self.open()
        self.js("document.querySelector('#title').focus()")
        with A._library.edit(mid) as m:
            m["title"] = "Weekly"
        A._broadcast_meeting(m)
        spin(0.2)
        self.js("document.querySelector('#title').blur()")
        spin(0.1)
        self.assertEqual(self.js("return document.querySelector('#title').value"), "Weekly")
        self.assertEqual(self.on_disk(mid)["title"], "Weekly")

    def test_the_key_typed_in_the_guide_over_the_settings(self):
        self.meeting("one")
        self.open()
        self.click("#setb")
        self.click('[data-a="guide"]')
        self.js("guide(3)")
        self.click('[data-way="cloud"]')
        self.js("document.querySelector('#dlg #key').value = 'typed here'")
        saved = []
        with mock.patch.object(A, "Groq"), mock.patch.object(A, "save_api_key", saved.append):
            self.click('[data-a="obNext"]')
            self.until(lambda: saved == ["typed here"])

    def test_several_words_at_once(self):
        A.save_vocab("Berlin\n")
        self.open(ready="return !!document.querySelector('.blank')")
        self.click('[data-q="voc"]')
        self.until("return !!document.querySelector('#vi')")
        self.js("""const data = new DataTransfer(); data.setData('text/plain', t);
                   document.querySelector('#vi').dispatchEvent(
                       new ClipboardEvent('paste', {clipboardData: data, bubbles: true, cancelable: true}))""",
                t="# names\r\nJonas\n Mia Wong \n\nBerlin\nrepport → report")
        self.until(lambda: A.read_vocab_raw() == "Berlin\nJonas\nMia Wong\nrepport=>report\n")
        self.assertEqual(self.js("return document.querySelectorAll('#tags button').length"), 4)


class Live(PageCase, FakeDevices):
    """A recording, followed by a page that nobody sees."""

    def say(self, *texts):
        m = A._session.meeting
        for t in texts:
            n = len(m["lines"])
            A._append_line(t, start=n * 5.0, end=n * 5.0 + 4, source="mic", meeting=m)

    def test_from_the_first_line_on_although_the_window_went_away(self):
        """The last meeting is still being transcribed, so the answer to
        /start comes when the window has gone and nothing moves any more."""
        self.meeting("old one", "old two", "old three")
        self.open()
        busy = threading.Thread(target=time.sleep, args=(2,), daemon=True)
        busy.start()
        with mock.patch.object(A, "_transcribe_consumer_thread", busy):
            self.click("#rec")
            self.until(lambda: A._session is not None)
            self.say("said 0", "said 1")
            spin(1)
        self.say("said 2")
        self.until(lambda: self.lines() == ["0 said 0", "1 said 1", "2 said 2"])
        self.edit('[data-l="2"] p', "said 2, corrected")
        self.until(lambda: self.texts(A._session.meeting["id"]) == ["said 0", "said 1", "said 2, corrected"])
        self.gate.set()
        self.stop_in_background()
        spin(0.5)

    def running(self):
        """A recording, and the page still at an earlier meeting."""
        self.gate.set()
        self.old = self.meeting("old")
        self.open()
        mid = self.start()
        self.until(f"return !!document.querySelector('.m[data-m=\"{mid}\"]')")
        return mid

    def test_a_line_that_comes_while_the_meeting_is_opened(self):
        mid = self.running()
        self.say("0", "1")
        real = A.app.view_functions["route_meeting"]

        def slow(mid):
            r = real(mid)
            self.say("2")
            time.sleep(0.2)
            return r

        with mock.patch.dict(A.app.view_functions, route_meeting=slow):
            self.click(f'.m[data-m="{mid}"]')
            self.until(lambda: len(self.lines()) == 3)
        self.say("3")
        self.until(lambda: self.lines() == ["0 0", "1 1", "2 2", "3 3"])
        self.post("/stop")

    def test_nothing_of_it_lands_in_the_meeting_still_on_the_page(self):
        mid = self.running()
        go, real = threading.Event(), A.app.view_functions["route_meeting"]
        self.addCleanup(go.set)
        with mock.patch.dict(A.app.view_functions, route_meeting=lambda mid: (go.wait(10), real(mid))[1]):
            self.click(f'.m[data-m="{mid}"]')
            self.say("0", "1")                  # as many as the other one has, and one more
            A._broadcast_meeting(A._session.meeting)
            spin(0.3)
            self.assertEqual(self.lines(), ["0 old"])
            self.edit('[data-l="0"] p', "older")
            self.until(lambda: self.texts(self.old) == ["older"])
            go.set()
            self.until(lambda: self.lines() == ["0 0", "1 1"])
        self.assertEqual(self.texts(mid), ["0", "1"])
        self.post("/stop")

    def test_a_line_that_never_reached_the_page(self):
        mid = self.running()
        self.click(f'.m[data-m="{mid}"]')
        spin(0.3)
        clients, A._sse_clients[:] = A._sse_clients[:], []      # as when its queue is full
        self.say("0")
        A._sse_clients[:] = clients
        self.say("1")
        self.until(lambda: self.lines() == ["0 0", "1 1"])
        self.post("/stop")

    def test_can_be_exported_from_the_first_line_on(self):
        mid = self.running()
        self.click(f'.m[data-m="{mid}"]')
        spin(0.3)
        off = "return document.querySelector('#expb').disabled"
        self.assertTrue(self.js(off))
        self.say("0")
        self.until(lambda: not self.js(off))
        self.post("/stop")

    def test_the_end_takes_nobody_out_of_the_settings(self):
        mid = self.running()
        self.click("#setb")
        self.js("document.querySelector('#prefs #key').value = 'half typed'")
        self.say("0")
        self.post("/stop")
        spin(0.4)
        self.assertEqual(self.js("return [...document.querySelector('#prefs').classList].includes('off')"), False)
        self.assertEqual(self.js("return document.querySelector('#prefs #key').value"), "half typed")
        self.click('[data-a="meeting"]')
        self.assertEqual(self.js("return document.querySelector('.m[aria-current=true]').dataset.m"), mid)

    def test_thrown_away_right_after_the_end(self):
        mid = self.running()
        self.gate.clear()
        self.talk()
        self.click(f'.m[data-m="{mid}"]')
        spin(0.3)
        offered = lambda: "剛錄完的這場會自動存好" in self.bars()
        self.assertFalse(offered())
        stop = self.stop_in_background()
        self.until(offered)
        self.click(f'.m[data-m="{self.old}"]')          # about that one only
        self.until(lambda: not offered())
        self.click(f'.m[data-m="{mid}"]')
        self.until(offered)
        self.click('[data-a="drop"]')
        self.until(f"return !document.querySelector('.m[data-m=\"{mid}\"]')")
        self.until(lambda: self.lines() == ["0 old"])
        self.assertEqual((offered(), os.listdir(self.trash)), (False, [mid]))
        self.gate.set()
        while stop.is_alive():
            spin(0.05)
        spin(0.3)
        self.assertEqual(len(self.js("return [...document.querySelectorAll('.m')].map(e => e.dataset.m)")), 1)

    def test_the_end_does_not_interrupt_typing(self):
        self.running()
        self.js("document.hasFocus = () => true")       # in front, and not left with the cursor in it
        self.edit('[data-l="0"] p', "older", leave=False)
        self.say("0")
        self.post("/stop")
        spin(0.4)
        self.assertEqual(self.js("return document.activeElement.textContent"), "older")
        self.assertEqual(self.texts(self.old), ["older"])


class List(PageCase):
    """Right click, and picking several with Command or Shift."""

    def setUp(self):
        super().setUp()
        for i in range(5):
            self.meeting("text %d" % i, title="M%d" % i, started="2026-01-0%dT10:00:00+08:00" % (i + 1))
        self.open()
        self.ids = list(self.js("return [...document.querySelectorAll('.m')].map(e => e.dataset.m)"))
        self.assertEqual(len(self.ids), 5)
        self.show(0)

    def show(self, i):
        self.press(i)
        self.until(lambda: self.current() == self.ids[i])
        spin(0.3)

    def press(self, i, kind="click", **how):
        self.js("""document.querySelector(s).dispatchEvent(new MouseEvent(kind,
                   {bubbles: true, cancelable: true, clientX: 60, clientY: 200, ...how}))""",
                s=f'.m[data-m="{self.ids[i]}"]', kind=kind, how=how)
        spin(0.05)

    def key(self, name):
        self.js("document.body.dispatchEvent(new KeyboardEvent('keydown', {key: k, bubbles: true, cancelable: true}))", k=name)
        spin(0.05)

    def current(self):
        return self.js("return document.querySelector('.m[aria-current=true]')?.dataset.m || ''")

    def picked(self):
        on = list(self.js("return [...document.querySelectorAll('.m.on')].map(e => e.dataset.m)"))
        shown = self.js("const b = document.querySelector('#selbar'); return b.inert ? '' : b.querySelector('b').textContent")
        self.assertEqual(shown, "已選 %d 場" % len(on) if on else "")
        return [self.ids.index(i) for i in on]

    def menu(self):
        return list(self.js("""const c = document.querySelector('#ctx');
            return c.classList.contains('off') ? [] : [...c.querySelectorAll('button:not(:disabled)')].map(e => e.dataset.c)"""))

    def asked(self):
        """The heading of the question on screen, or ""."""
        return self.js("return document.querySelector('#veil').classList.contains('off') ? '' : document.querySelector('#dlg h2').textContent")

    def yes(self):
        self.click("#dlg .btn.d")

    def left(self):
        return [i for i, mid in enumerate(self.ids) if self.library.exists(mid)]

    def test_command_adds_and_takes_away(self):
        self.press(2, metaKey=True)
        self.assertEqual(self.picked(), [0, 2])             # the one on screen counts
        self.press(4, metaKey=True)
        self.press(0, metaKey=True)
        self.assertEqual(self.picked(), [2, 4])
        self.assertEqual(self.current(), self.ids[0])       # nothing was opened

    def test_shift_takes_all_between(self):
        self.press(3, shiftKey=True)
        self.assertEqual(self.picked(), [0, 1, 2, 3])
        self.press(1, shiftKey=True)                        # still from the first one
        self.assertEqual(self.picked(), [0, 1])

    def test_a_click_or_escape_ends_it(self):
        self.press(2, metaKey=True)
        self.key("Escape")
        self.assertEqual(self.picked(), [])
        self.press(2, metaKey=True)
        self.show(3)
        self.assertEqual(self.picked(), [])
        self.press(4, shiftKey=True)
        self.assertEqual(self.picked(), [3, 4])
        self.click('[data-a="unpick"]')
        self.assertEqual(self.picked(), [])

    def test_a_range_begins_at_the_one_on_screen(self):
        """Also when the app went there by itself. Too many picked is too many deleted."""
        self.show(2)
        self.http.delete(f"/meetings/{self.ids[2]}")
        self.until(lambda: self.current() == self.ids[3])
        self.press(4, shiftKey=True)
        self.assertEqual(self.picked(), [3, 4])
        self.key("Escape")
        self.press(0, metaKey=True)                         # and not at one taken back
        self.key("Escape")
        self.press(4, shiftKey=True)
        self.assertEqual(self.picked(), [3, 4])

    def test_only_those_in_the_list_are_picked(self):
        self.press(1, metaKey=True)
        self.press(3, metaKey=True)
        self.assertEqual(self.picked(), [0, 1, 3])
        self.js("const q = document.querySelector('#q'); q.value = 'M1'; q.dispatchEvent(new Event('input', {bubbles: true}))")
        self.until(lambda: self.js("return document.querySelectorAll('.m').length") == 1)
        self.assertEqual(self.picked(), [3])
        self.key("Backspace")
        self.yes()
        self.until(lambda: self.left() == [0, 1, 2, 4])

    def test_delete_several(self):
        self.press(2, shiftKey=True)
        self.key("Backspace")
        self.assertIn("3", self.asked())
        self.assertEqual(self.left(), [0, 1, 2, 3, 4])      # not before the answer
        self.yes()
        self.until(lambda: self.left() == [3, 4])
        self.until(lambda: self.current() == self.ids[3])   # not one that was going too
        self.until(lambda: self.lines() == ["0 text 1"])
        self.assertEqual(self.picked(), [])
        self.assertEqual(len(os.listdir(self.trash)), 3)

    def test_the_delete_key_belongs_to_the_text_while_typing(self):
        self.press(2, metaKey=True)
        self.js("""const t = document.querySelector('#title'); t.focus();
                   t.dispatchEvent(new KeyboardEvent('keydown', {key: 'Backspace', bubbles: true}))""")
        self.assertEqual(self.asked(), "")

    def test_one_still_being_transcribed_stays(self):
        A._finishing.add(self.ids[1])
        self.addCleanup(A._finishing.discard, self.ids[1])
        A._broadcast_meeting(self.library.get(self.ids[1]))
        spin(0.1)
        self.press(1, "contextmenu")
        self.assertNotIn("del", self.menu())
        self.key("Escape")
        self.press(2, shiftKey=True)
        self.click('[data-a="delPicked"]')
        self.assertIn("2", self.asked())
        self.yes()
        self.until(lambda: self.left() == [1, 3, 4])

    def test_the_menu_of_one(self):
        self.press(2, "contextmenu")
        self.assertEqual(self.menu(), ["name", "export", "del"])    # no audio, nothing to transcribe
        self.click('#ctx [data-c="name"]')
        self.until("return document.activeElement.id === 'title'")
        self.assertEqual((self.current(), self.menu()), (self.ids[2], []))
        self.assertEqual(self.js("return document.activeElement.value"), "M2")
        self.press(4, "contextmenu")
        self.click('#ctx [data-c="del"]')
        self.yes()
        self.until(lambda: self.left() == [0, 1, 2, 3])
        self.assertEqual(self.current(), self.ids[2])               # stays where it was

    def test_the_menu_of_several(self):
        self.press(2, metaKey=True)
        self.press(3, "contextmenu")                        # not one of them: only this one
        self.assertIn("name", self.menu())
        self.press(2, "contextmenu")
        self.assertEqual(self.menu(), ["del"])
        self.click('#ctx [data-c="del"]')
        self.yes()
        self.until(lambda: self.left() == [1, 3, 4])


class Player(PageCase):
    def test_the_converted_file_takes_over_where_the_other_was(self):
        mid = self.meeting("a", "b")
        write_wav(os.path.join(self.library.dir(mid), "audio.wav"), silence(20).reshape(-1, 1).repeat(2, 1))
        with A._library.edit(mid) as m:
            m["audio"] = {"file": "audio.wav", "channels": 2, "seconds": 20, "state": "converting"}
        self.open()
        state = "const a = document.querySelector('#audio'); return a.readyState > 0 ? a.getAttribute('src').split('?')[1] + ' ' + a.currentTime : ''"
        self.until(lambda: self.js(state) == "file=audio.wav 0")
        self.js("document.querySelector('#audio').currentTime = 12")
        self.assertTrue(MA.convert(A._library, mid))
        url = f"/meetings/{mid}/audio"
        for name, status in (("audio.wav", 404), ("audio.m4a", 200)):   # never the bytes of the other
            with self.http.get(url + "?file=" + name) as r:
                self.assertEqual(r.status_code, status)
        A._broadcast_meeting(A._library.get(mid))
        self.until(lambda: self.js(state) == "file=audio.m4a 12")
        self.assertEqual(self.js("return document.querySelector('#sk').value"), "12")


class Versions(PageCase):
    def offered(self):
        self.click("#more")
        self.until("return !document.querySelector('#menu').classList.contains('off')")
        return sorted(self.js("return [...document.querySelectorAll('[data-v] small')].map(e => e.textContent)"))

    def choose(self, small):
        self.js("[...document.querySelectorAll('[data-v]')].find(e => e.querySelector('small').textContent === s).click()", s=small)

    def test_every_other_version_can_be_reached(self):
        mid = self.meeting("mine, edited", "b", "c", language="zh")
        for texts in (("second", "b"), ("third",)):
            self.library.replace_lines(mid, [meetings.make_line(ts="1", text=t) for t in texts],
                                       backend="cloud", model="whisper-large-v3")
        self.open()
        self.assertEqual(self.offered(), ["2 句，雲端", "3 句，本機"])
        self.choose("3 句，本機")
        self.until(lambda: self.texts(mid)[0] == "mine, edited")
        self.until(lambda: len(self.lines()) == 3)
        self.assertEqual(self.offered(), ["1 句，雲端", "2 句，雲端"])       # and never the one on screen
        self.choose("1 句，雲端")
        self.until(lambda: self.lines() == ["0 third"])


class Damaged(PageCase):
    def test_says_so_and_offers_what_is_left(self):
        mid = self.meeting("gone")
        folder = self.library.dir(mid)
        write_wav(os.path.join(folder, "audio.wav"), silence(3).reshape(-1, 1).repeat(2, 1))
        with open(os.path.join(folder, "meeting.json"), "w"):
            pass                            # what a power cut can leave
        self.open()
        self.assertEqual(self.js("return document.querySelector('.m span').textContent"), "內容損壞")
        self.assertIn("錄音還在", self.js("return document.querySelector('.blank').textContent"))
        self.assertTrue(self.js("return document.querySelector('#title').disabled"))
        with mock.patch.object(A, "transcribe_file", lambda *a, **k: a[4]([meetings.make_line(text="back", start=1.0)])):
            self.click('.blank [data-a="retr"]')
            self.until(lambda: self.lines() == ["0 back"])


class Notices(PageCase):
    def test_come_go_and_are_there_after_a_reload(self):
        self.meeting("a")
        A._notice("not_saved", True)
        self.open()
        self.assertIn("逐字稿還沒存到磁碟", self.bars())
        A._notice("mic_lost", True)
        A._notice("from_a_later_version", True)
        self.until(lambda: "麥克風" in self.bars())
        self.click('[data-hide="mic_lost"]')
        self.assertNotIn("麥克風", self.bars())
        A._notice("not_saved", False)
        self.until(lambda: self.bars() == "")
        A._notice("sys_silent", True)
        self.until(lambda: "沒錄到" in self.bars())
        self.assertTrue(self.js("return !!document.querySelector('.barn [data-a=sysSettings]')"))

    def test_on_the_strip(self):
        A._notice("audio_lost", True)
        self.open("/strip?demo=185x32", "return document.body.classList.contains('on')")
        said = "return document.body.classList.contains('tell') ? document.querySelector('#msg').textContent : ''"
        self.assertIn("錄音存不進去", self.js(said))
        A._notice("mic_lost", True)
        self.until(lambda: "麥克風" in self.js(said))
        dot = "return document.body.classList.contains('deaf')"
        A._notice("mic_lost", False)
        self.until(lambda: "錄音存不進去" in self.js(said))
        self.assertTrue(self.js(dot))
        A._notice("audio_lost", False)
        self.until(lambda: not self.js(dot))
        self.assertEqual(self.js(said), "")


if __name__ == "__main__":
    unittest.main()
